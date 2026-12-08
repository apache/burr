"""
Based on code from https://github.com/langchain-ai/local-deep-researcher/tree/005db90331e116eb3edb4e9b43822136b211444e/src/ollama_deep_researcher
Copied under the MIT License.
"""
import asyncio
import json
import os

PARALLEL_MCP_URL = "https://mcp.parallel.ai/mcp"
PARALLEL_MCP_TIMEOUT_SECONDS = 30
SEARCH_PROVIDER_ENV_VAR = "DEEP_RESEARCHER_SEARCH_PROVIDER"
SUPPORTED_SEARCH_PROVIDERS = {"auto", "parallel", "tavily"}


class SearchProviderError(RuntimeError):
    """Raised when the configured web search provider cannot serve a request."""


try:
    from tavily import TavilyClient
except ImportError:
    TavilyClient = None


def get_search_provider():
    """Return the configured search provider.

    ``auto`` preserves the existing Tavily experience when its key is available,
    while letting new installations use Parallel's keyless MCP server.
    """
    provider = os.getenv(SEARCH_PROVIDER_ENV_VAR, "auto").lower()
    if provider not in SUPPORTED_SEARCH_PROVIDERS:
        supported_providers = ", ".join(sorted(SUPPORTED_SEARCH_PROVIDERS))
        raise SearchProviderError(
            f"Unsupported {SEARCH_PROVIDER_ENV_VAR} value {provider!r}. "
            f"Choose one of: {supported_providers}."
        )
    if provider == "auto":
        return "tavily" if os.getenv("TAVILY_API_KEY") else "parallel"
    return provider


def validate_search_provider_environment():
    """Return an actionable configuration error, or ``None`` when search is ready."""
    try:
        provider = get_search_provider()
    except SearchProviderError as error:
        return str(error)

    if provider == "tavily" and not os.getenv("TAVILY_API_KEY"):
        return (
            "Tavily Search is selected but `TAVILY_API_KEY` is not set. "
            f"Set the key or choose `{SEARCH_PROVIDER_ENV_VAR}=parallel`."
        )
    return None


def deduplicate_and_format_sources(
    search_response, max_tokens_per_source, include_raw_content=False
):
    """
    Takes either a single search response or list of responses from search APIs and formats them.
    Limits the raw_content to approximately max_tokens_per_source.
    include_raw_content specifies whether to include the raw_content from Tavily in the formatted string.

    Args:
        search_response: Either:
            - A dict with a 'results' key containing a list of search results
            - A list of dicts, each containing search results

    Returns:
        str: Formatted string with deduplicated sources
    """
    # Convert input to list of results
    if isinstance(search_response, dict):
        sources_list = search_response["results"]
    elif isinstance(search_response, list):
        sources_list = []
        for response in search_response:
            if isinstance(response, dict) and "results" in response:
                sources_list.extend(response["results"])
            else:
                sources_list.extend(response)
    else:
        raise ValueError("Input must be either a dict with 'results' or a list of search results")

    # Deduplicate by URL
    unique_sources = {}
    for source in sources_list:
        if source["url"] not in unique_sources:
            unique_sources[source["url"]] = source

    # Format output
    formatted_text = "Sources:\n\n"
    for i, source in enumerate(unique_sources.values(), 1):
        formatted_text += f"Source {source['title']}:\n===\n"
        formatted_text += f"URL: {source['url']}\n===\n"
        formatted_text += f"Most relevant content from source: {source['content']}\n===\n"
        if include_raw_content:
            # Using rough estimate of 4 characters per token
            char_limit = max_tokens_per_source * 4
            # Handle None raw_content
            raw_content = source.get("raw_content", "")
            if raw_content is None:
                raw_content = ""
                print(f"Warning: No raw_content found for source {source['url']}")
            if len(raw_content) > char_limit:
                raw_content = raw_content[:char_limit] + "... [truncated]"
            formatted_text += (
                f"Full source content limited to {max_tokens_per_source} tokens: {raw_content}\n\n"
            )

    return formatted_text.strip()


def format_sources(search_results):
    """Format search results into a bullet-point list of sources.

    Args:
        search_results (dict): Tavily search response containing results

    Returns:
        str: Formatted string with sources and their URLs
    """
    return "\n".join(
        f"* {source['title']} : {source['url']}" for source in search_results["results"]
    )


def tavily_search(query, include_raw_content=True, max_results=3):
    """Search the web using the Tavily API.

    Args:
        query (str): The search query to execute
        include_raw_content (bool): Whether to include the raw_content from Tavily in the formatted string
        max_results (int): Maximum number of results to return

    Returns:
        dict: Search response containing:
            - results (list): List of search result dictionaries, each containing:
                - title (str): Title of the search result
                - url (str): URL of the search result
                - content (str): Snippet/summary of the content
                - raw_content (str): Full content of the page if available"""

    if TavilyClient is None:
        raise SearchProviderError(
            "Tavily Search requires `tavily-python`. Install the example requirements."
        )

    tavily_client = TavilyClient()
    return tavily_client.search(
        query, max_results=max_results, include_raw_content=include_raw_content
    )


def _parallel_query(query):
    return {
        "objective": f"Find reliable web sources relevant to: {query}",
        "search_queries": [query],
    }


def _normalize_parallel_results(search_response, max_results=None):
    """Convert Parallel MCP structured search results to the example's result shape."""
    results = []
    for result in search_response.get("results", []):
        excerpts = result.get("excerpts") or []
        results.append(
            {
                "title": result.get("title") or result["url"],
                "url": result["url"],
                "content": "\n".join(excerpts),
                "raw_content": None,
            }
        )
    if max_results is not None:
        results = results[:max_results]
    return {"results": results}


def _tool_result_payload(tool_result):
    structured_content = getattr(tool_result, "structured_content", None)
    if structured_content is None:
        structured_content = getattr(tool_result, "structuredContent", None)
    if structured_content is not None:
        return structured_content

    text_content = "".join(
        content.text for content in tool_result.content if hasattr(content, "text")
    )
    try:
        return json.loads(text_content)
    except json.JSONDecodeError as error:
        raise SearchProviderError("Parallel Search returned an unexpected response.") from error


def _search_error_message(error):
    nested_errors = getattr(error, "exceptions", None)
    if nested_errors:
        return " ".join(_search_error_message(nested_error) for nested_error in nested_errors)
    return str(error)


async def _call_parallel_search(query):
    try:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
    except ImportError as error:
        raise SearchProviderError(
            "Parallel Search requires `mcp`. Install the example requirements."
        ) from error

    async with streamable_http_client(PARALLEL_MCP_URL) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            return await session.call_tool("web_search", _parallel_query(query))


async def _parallel_search_async(query, max_results=3):
    try:
        tool_result = await asyncio.wait_for(
            _call_parallel_search(query), timeout=PARALLEL_MCP_TIMEOUT_SECONDS
        )
    except TimeoutError as error:
        raise SearchProviderError("Parallel Search timed out. Please try again.") from error
    except Exception as error:
        raise SearchProviderError(
            f"Parallel Search failed: {_search_error_message(error)}"
        ) from error

    if tool_result.is_error:
        message = "".join(
            content.text for content in tool_result.content if hasattr(content, "text")
        )
        raise SearchProviderError(f"Parallel Search failed: {message}")
    return _normalize_parallel_results(_tool_result_payload(tool_result), max_results=max_results)


def parallel_search(query, max_results=3):
    """Search Parallel's keyless MCP server and return Tavily-compatible results."""
    return asyncio.run(_parallel_search_async(query, max_results=max_results))


def web_search(query, include_raw_content=True, max_results=3):
    """Search with the configured provider without falling back after a provider failure."""
    provider = get_search_provider()
    if provider == "tavily":
        return tavily_search(
            query, include_raw_content=include_raw_content, max_results=max_results
        )
    return parallel_search(query, max_results=max_results)

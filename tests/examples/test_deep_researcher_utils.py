# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

import importlib.util
from pathlib import Path

import pytest


UTILS_PATH = Path(__file__).parents[2] / "examples/deep-researcher/deep_researcher_utils.py"
SPEC = importlib.util.spec_from_file_location("deep_researcher_utils", UTILS_PATH)
utils = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(utils)


def test_auto_provider_prefers_tavily_when_configured(monkeypatch):
    monkeypatch.delenv(utils.SEARCH_PROVIDER_ENV_VAR, raising=False)
    monkeypatch.setenv("TAVILY_API_KEY", "test-key")

    assert utils.get_search_provider() == "tavily"


def test_auto_provider_uses_keyless_parallel_without_tavily(monkeypatch):
    monkeypatch.delenv(utils.SEARCH_PROVIDER_ENV_VAR, raising=False)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)

    assert utils.get_search_provider() == "parallel"
    assert utils.validate_search_provider_environment() is None


def test_explicit_tavily_requires_its_api_key(monkeypatch):
    monkeypatch.setenv(utils.SEARCH_PROVIDER_ENV_VAR, "tavily")
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)

    assert "TAVILY_API_KEY" in utils.validate_search_provider_environment()


def test_invalid_provider_returns_actionable_validation_error(monkeypatch):
    monkeypatch.setenv(utils.SEARCH_PROVIDER_ENV_VAR, "unknown")

    assert "Unsupported" in utils.validate_search_provider_environment()


def test_parallel_results_are_normalized_for_existing_formatters():
    response = {
        "results": [
            {
                "title": "Burr documentation",
                "url": "https://burr.apache.org/",
                "excerpts": ["Build stateful applications.", "Inspect transitions."],
            }
        ]
    }

    assert utils._normalize_parallel_results(response) == {
        "results": [
            {
                "title": "Burr documentation",
                "url": "https://burr.apache.org/",
                "content": "Build stateful applications.\nInspect transitions.",
                "raw_content": None,
            }
        ]
    }


def test_parallel_results_honor_max_results():
    response = {
        "results": [
            {"title": "First", "url": "https://example.com/1", "excerpts": ["One"]},
            {"title": "Second", "url": "https://example.com/2", "excerpts": ["Two"]},
        ]
    }

    results = utils._normalize_parallel_results(response, max_results=1)

    assert results["results"] == [
        {
            "title": "First",
            "url": "https://example.com/1",
            "content": "One",
            "raw_content": None,
        }
    ]


def test_web_search_passes_max_results_to_parallel(monkeypatch):
    monkeypatch.setenv(utils.SEARCH_PROVIDER_ENV_VAR, "parallel")
    calls = {}

    def fake_parallel_search(query, max_results):
        calls["query"] = query
        calls["max_results"] = max_results
        return {"results": []}

    monkeypatch.setattr(utils, "parallel_search", fake_parallel_search)

    assert utils.web_search("Burr release notes", max_results=1) == {"results": []}
    assert calls == {"query": "Burr release notes", "max_results": 1}


def test_parallel_failure_does_not_fall_back_to_tavily(monkeypatch):
    monkeypatch.setenv(utils.SEARCH_PROVIDER_ENV_VAR, "parallel")

    def fail_parallel_search(query, max_results):
        raise utils.SearchProviderError("rate limited")

    monkeypatch.setattr(utils, "parallel_search", fail_parallel_search)
    monkeypatch.setattr(utils, "tavily_search", pytest.fail)

    with pytest.raises(utils.SearchProviderError, match="rate limited"):
        utils.web_search("Burr release notes")


def test_nested_mcp_errors_preserve_the_provider_message():
    class NestedError(Exception):
        exceptions = (ValueError("free-tier rate limit"),)

    assert utils._search_error_message(NestedError()) == "free-tier rate limit"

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

import asyncio
import importlib
import importlib.metadata
import logging
import os
from contextlib import asynccontextmanager
from importlib.resources import files
from typing import Optional, Sequence

from starlette import status

# TODO -- remove this, just for testing
from burr.log_setup import setup_logging
from burr.tracking.server.backend import (
    AnnotationsBackendMixin,
    BackendBase,
    EventDrivenBackendMixin,
    IndexingBackendMixin,
    SnapshottingBackendMixin,
)

setup_logging(logging.INFO)

logger = logging.getLogger(__name__)

try:
    import uvicorn
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.staticfiles import StaticFiles
    from fastapi_utils.tasks import repeat_every

    from burr.tracking.server import schema
    from burr.tracking.server.schema import (  # AnnotationUpdate,
        AnnotationCreate,
        AnnotationOut,
        AnnotationUpdate,
        ApplicationLogs,
        ApplicationPage,
        BackendSpec,
        IndexingJob,
    )

    # dynamic importing due to the dashes (which make reading the examples on github easier)
    email_assistant = importlib.import_module("burr.examples.email-assistant.server")
    chatbot = importlib.import_module("burr.examples.multi-modal-chatbot.server")
    streaming_chatbot = importlib.import_module("burr.examples.streaming-fastapi.server")
    deep_researcher = importlib.import_module("burr.examples.deep-researcher.server")
    counter = importlib.import_module("burr.examples.hello-world-counter.server")

except ImportError as e:
    raise e
    # require_plugin(
    #     e,
    #     [
    #         "click",
    #         "fastapi",
    #         "uvicorn",
    #         "pydantic",
    #         "fastapi-pagination",
    #         "aiofiles",
    #         "requests",
    #         "jinja2",
    #     ],
    #     "tracking",
    # )

SERVE_STATIC = os.getenv("BURR_SERVE_STATIC", "true").lower() == "true"

SENTINEL_PARTITION_KEY = "__none__"

backend = BackendBase.create_from_env()


# if it is an indexing backend we want to expose a few endpoints


# TODO -- add a health check for intialization


async def sync_index():
    if app_spec.indexing:
        logger.info("Updating backend index...")
        await backend.update()
        logger.info("Updated backend index...")


async def download_snapshot():
    if app_spec.snapshotting:
        logger.info("Downloading snapshot of DB for backend to use")
        await backend.load_snapshot()
        logger.info("Downloaded snapshot of DB for backend to use")


first_snapshot = True


async def save_snapshot():
    # is_first is due to the weirdness of the repeat_every decorator
    # It has to be called but we don't want this to run every time
    # So we just skip the first
    global first_snapshot
    if first_snapshot:
        first_snapshot = False
        return
    if app_spec.snapshotting:
        logger.info("Saving snapshot of DB for recovery")
        await backend.snapshot()
        logger.info("Saved snapshot of DB for recovery")


initialized = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Download if it does it
    # For now we do this before the lifespan
    await download_snapshot()
    # No yield from allowed
    await backend.lifespan(app).__anext__()
    await sync_index()  # this will trigger the repeat every N seconds
    await save_snapshot()  # this will trigger the repeat every N seconds
    # Start event consumer for event-driven tracking when configured
    event_consumer_task = None
    if isinstance(backend, EventDrivenBackendMixin) and backend.is_event_driven():
        event_consumer_task = asyncio.create_task(backend.start_event_consumer())
    global initialized
    initialized = True
    yield
    # Graceful shutdown: cancel event consumer task
    if event_consumer_task is not None:
        event_consumer_task.cancel()
        try:
            await event_consumer_task
        except asyncio.CancelledError:
            pass
    await backend.lifespan(app).__anext__()


def _get_app_spec() -> BackendSpec:
    """Computes the backend spec from the current backend configuration."""
    is_indexing_backend = isinstance(backend, IndexingBackendMixin)
    is_snapshotting_backend = isinstance(backend, SnapshottingBackendMixin)
    is_annotations_backend = isinstance(backend, AnnotationsBackendMixin)
    supports_demos = backend.supports_demos()
    return BackendSpec(
        indexing=is_indexing_backend,
        snapshotting=is_snapshotting_backend,
        supports_demos=supports_demos,
        supports_annotations=is_annotations_backend,
    )


app_spec = _get_app_spec()

logger = logging.getLogger(__name__)

if app_spec.indexing:
    # Only use polling when not in event-driven mode
    _event_driven = isinstance(backend, EventDrivenBackendMixin) and backend.is_event_driven()
    if not _event_driven:
        sync_index = repeat_every(
            seconds=backend.update_interval_milliseconds() / 1000,
            wait_first=True,
            logger=logger,
        )(sync_index)

if app_spec.snapshotting:
    save_snapshot = repeat_every(
        seconds=backend.snapshot_interval_milliseconds() / 1000,
        wait_first=True,
        logger=logger,
    )(save_snapshot)


def _mount_mcp(ui_app: FastAPI) -> None:
    """Serves the MCP endpoint at /mcp, depending on these environment variables:

    - ``BURR_MCP_ENABLED``: ``false`` (default) never serves it, ``true`` serves it and fails at
      startup if mcp>=2 isn't installed.
    - ``BURR_MCP_GROUPS``: comma-separated tool groups, ``inspect`` (default) and/or ``annotate``.
    - ``BURR_MCP_MAX_CHARS``: the most characters of any one value a tool returns, which callers
      cannot raise. Unset (default) means no limit.
    """
    setting = os.getenv("BURR_MCP_ENABLED", "false").lower()
    if setting not in ("true", "false"):
        raise ValueError(f"BURR_MCP_ENABLED must be true or false, not {setting!r}")
    if setting == "false":
        return
    try:
        found = importlib.metadata.version("mcp")
    except importlib.metadata.PackageNotFoundError:
        found = None
    if found is None or int(found.split(".")[0]) < 2:
        hint = "Burr's MCP endpoint needs mcp>=2: pip install 'apache-burr[mcp]'"
        raise RuntimeError(hint if found is None else f"{hint} (found mcp {found})")

    from burr.tracking.server.mcp_endpoint import mount_mcp

    groups = [g.strip() for g in os.getenv("BURR_MCP_GROUPS", "inspect").split(",") if g.strip()]
    if not groups:
        raise ValueError("BURR_MCP_GROUPS is empty; to turn MCP off, set BURR_MCP_ENABLED=false")
    max_chars = os.getenv("BURR_MCP_MAX_CHARS")
    if max_chars is not None and (not max_chars.isdigit() or int(max_chars) < 1):
        raise ValueError(f"BURR_MCP_MAX_CHARS must be a positive integer, not {max_chars!r}")
    if "annotate" in groups and not isinstance(backend, AnnotationsBackendMixin):
        logger.warning(
            "Not serving the annotate tools: %s has no annotations", type(backend).__name__
        )
        groups.remove("annotate")
        if not groups:
            return
    mount_mcp(ui_app, backend, groups, max_chars_limit=int(max_chars) if max_chars else None)
    logger.info("Serving MCP at /mcp (tool groups: %s)", ", ".join(groups))


def create_burr_ui_app(serve_static: bool = SERVE_STATIC) -> FastAPI:
    """Create a fully-configured Burr UI FastAPI application.

    This factory creates a new FastAPI instance with all Burr UI routes,
    demo routers, and (optionally) static file serving configured.

    :param serve_static: Whether to serve the React UI static files. Defaults to
        the BURR_SERVE_STATIC environment variable (true by default).
    :return: A fully-configured FastAPI application.
    """
    ui_app = FastAPI(lifespan=lifespan)

    @ui_app.get("/ready")
    def is_ready():
        if not initialized:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Backend is not ready yet.",
            )
        return {"ready": True}

    @ui_app.get("/api/v0/metadata/app_spec", response_model=BackendSpec)
    def get_app_spec():
        return _get_app_spec()

    @ui_app.get("/api/v0/projects", response_model=Sequence[schema.Project])
    async def get_projects(request: Request) -> Sequence[schema.Project]:
        """Gets all projects visible by the user.

        :param request: FastAPI request
        :return:  a list of projects visible by the user
        """
        return await backend.list_projects(request)

    @ui_app.get(
        "/api/v0/apps/{project_id}/list",
        response_model=ApplicationPage,
        operation_id="list_apps_by_partition_query",
    )
    async def list_apps_by_partition_query(
        request: Request,
        project_id: str,
        partition_key: Optional[str] = None,
        none_partition: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> ApplicationPage:
        """List applications with an unambiguous partition identity.

        Passing neither parameter keeps the historical behaviour (no partition filter).
        `none_partition=true` selects only the `None` partition. `partition_key` selects the
        exact string, including `""` and `"__none__"`.
        """
        if none_partition and partition_key is not None:
            raise HTTPException(
                status_code=400, detail="partition_key and none_partition are mutually exclusive."
            )
        if not none_partition:
            applications, total_count = await backend.list_apps(
                request, project_id, partition_key=partition_key, limit=limit, offset=offset
            )
            return ApplicationPage(
                applications=list(applications),
                total=total_count,
                has_another_page=total_count > offset + limit,
            )

        # The backend represents partition_key=None as "no filter", so filter explicitly.
        matching = []
        page_offset = 0
        while True:
            page, total_count = await backend.list_apps(
                request, project_id, partition_key=None, limit=100, offset=page_offset
            )
            matching.extend(app for app in page if app.partition_key is None)
            page_offset += len(page)
            if not page or page_offset >= total_count:
                break
        return ApplicationPage(
            applications=matching[offset : offset + limit],
            total=len(matching),
            has_another_page=len(matching) > offset + limit,
        )

    @ui_app.get(
        "/api/v0/apps/{project_id}/{app_id}/detail",
        operation_id="get_application_logs_by_partition_query",
    )
    async def get_application_logs_by_partition_query(
        request: Request,
        project_id: str,
        app_id: str,
        partition_key: Optional[str] = None,
        none_partition: bool = False,
    ) -> ApplicationLogs:
        """Get steps for an application with an unambiguous partition identity."""
        if none_partition and partition_key is not None:
            raise HTTPException(
                status_code=400, detail="partition_key and none_partition are mutually exclusive."
            )
        if not none_partition and partition_key is None:
            raise HTTPException(
                status_code=400, detail="partition_key or none_partition must be supplied."
            )
        effective = None if none_partition else partition_key
        return await backend.get_application_logs(
            request, project_id=project_id, app_id=app_id, partition_key=effective
        )

    @ui_app.get("/api/v0/{project_id}/{partition_key}/apps", response_model=ApplicationPage)
    async def get_apps(
        request: Request,
        project_id: str,
        partition_key: str,
        limit: int = 100,
        offset: int = 0,
    ) -> ApplicationPage:
        """Gets all apps visible by the user

        :param request: FastAPI request
        :param project_id: project name
        :return: a list of projects visible by the user
        """
        if partition_key == SENTINEL_PARTITION_KEY:
            partition_key = None
        applications, total_count = await backend.list_apps(
            request, project_id, partition_key=partition_key, limit=limit, offset=offset
        )
        return ApplicationPage(
            applications=list(applications),
            total=total_count,
            has_another_page=total_count > offset + limit,
        )

    @ui_app.get("/api/v0/{project_id}/{app_id}/{partition_key}/apps")
    async def get_application_logs(
        request: Request, project_id: str, app_id: str, partition_key: str
    ) -> ApplicationLogs:
        """Lists steps for a given App.
        TODO: add streaming capabilities for bi-directional communication
        TODO: add pagination for quicker loading

        :param request: FastAPI
        :param project_id: ID of the project
        :param app_id: ID of the assIndociated application
        :return: A list of steps with all associated step data
        """
        if partition_key == SENTINEL_PARTITION_KEY:
            partition_key = None
        return await backend.get_application_logs(
            request, project_id=project_id, app_id=app_id, partition_key=partition_key
        )

    @ui_app.post(
        "/api/v0/apps/{project_id}/{app_id}/annotations/{sequence_id}",
        response_model=AnnotationOut,
        operation_id="create_annotation_by_partition_query",
    )
    async def create_annotation_by_partition_query(
        request: Request,
        project_id: str,
        app_id: str,
        sequence_id: int,
        annotation: AnnotationCreate,
        partition_key: Optional[str] = None,
        none_partition: bool = False,
    ):
        """Create an annotation with an unambiguous partition identity."""
        if none_partition and partition_key is not None:
            raise HTTPException(
                status_code=400, detail="partition_key and none_partition are mutually exclusive."
            )
        if not none_partition and partition_key is None:
            raise HTTPException(
                status_code=400, detail="partition_key or none_partition must be supplied."
            )
        spec = _get_app_spec()
        if not spec.supports_annotations:
            return []  # empty default -- the case that we don't support annotations
        effective = None if none_partition else partition_key
        return await backend.create_annotation(
            annotation, project_id, effective, app_id, sequence_id
        )

    @ui_app.post(
        "/api/v0/{project_id}/{app_id}/{partition_key}/{sequence_id}/annotations",
        response_model=AnnotationOut,
    )
    async def create_annotation(
        request: Request,
        project_id: str,
        app_id: str,
        partition_key: str,
        sequence_id: int,
        annotation: AnnotationCreate,
    ):
        if partition_key == SENTINEL_PARTITION_KEY:
            partition_key = None
        spec = _get_app_spec()
        if not spec.supports_annotations:
            return []  # empty default -- the case that we don't support annotations
        return await backend.create_annotation(
            annotation, project_id, partition_key, app_id, sequence_id
        )

    #
    # # TODO -- take out these parameters cause we have the annotation ID
    @ui_app.put(
        "/api/v0/{project_id}/{annotation_id}/update_annotations",
        response_model=AnnotationOut,
    )
    async def update_annotation(
        request: Request,
        project_id: str,
        annotation_id: int,
        annotation: AnnotationUpdate,
    ):
        return await backend.update_annotation(
            annotation_id=annotation_id, annotation=annotation, project_id=project_id
        )

    @ui_app.get(
        "/api/v0/apps/{project_id}/annotations",
        response_model=Sequence[AnnotationOut],
        operation_id="get_annotations_by_partition_query",
    )
    async def get_annotations_by_partition_query(
        request: Request,
        project_id: str,
        app_id: Optional[str] = None,
        partition_key: Optional[str] = None,
        step_sequence_id: Optional[int] = None,
        none_partition: bool = False,
    ):
        """Get annotations with an unambiguous partition identity.

        Unlike the legacy route, this endpoint never interprets a literal ``"__none__"``
        as Python ``None``. An explicit identity is required.
        """
        if none_partition and partition_key is not None:
            raise HTTPException(
                status_code=400, detail="partition_key and none_partition are mutually exclusive."
            )
        if not none_partition and partition_key is None:
            raise HTTPException(
                status_code=400, detail="partition_key or none_partition must be supplied."
            )
        spec = _get_app_spec()
        if not spec.supports_annotations:
            return []
        effective = None if none_partition else partition_key
        annotations = await backend.get_annotations(
            project_id, effective, app_id, step_sequence_id
        )
        if none_partition:
            return [annotation for annotation in annotations if annotation.partition_key is None]
        return [annotation for annotation in annotations if annotation.partition_key == partition_key]

    @ui_app.get("/api/v0/{project_id}/annotations", response_model=Sequence[AnnotationOut])
    async def get_annotations(
        request: Request,
        project_id: str,
        app_id: Optional[str] = None,
        partition_key: Optional[str] = None,
        step_sequence_id: Optional[int] = None,
        none_partition: bool = False,
    ):
        # Handle the sentinel value for partition_key
        if partition_key == SENTINEL_PARTITION_KEY:
            partition_key = None
        if none_partition and partition_key is not None:
            raise HTTPException(
                status_code=400, detail="partition_key and none_partition are mutually exclusive."
            )
        backend_spec = _get_app_spec()

        if not backend_spec.supports_annotations:
            # makes it easier to wire through to the FE
            return []

        # Logic to retrieve the annotations
        annotations = await backend.get_annotations(
            project_id, partition_key, app_id, step_sequence_id
        )
        if none_partition:
            return [annotation for annotation in annotations if annotation.partition_key is None]
        return annotations

    @ui_app.get("/api/v0/ready")
    async def ready() -> bool:
        return True

    @ui_app.get("/api/v0/indexing_jobs", response_model=Sequence[IndexingJob])
    async def get_indexing_jobs(
        offset: int = 0, limit: int = 100, filter_empty: bool = True
    ) -> Sequence[IndexingJob]:
        if not app_spec.indexing:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="This backend does not support indexing jobs.",
            )
        return await backend.indexing_jobs(offset=offset, limit=limit, filter_empty=filter_empty)

    @ui_app.get("/api/v0/version")
    async def version() -> dict:
        """Returns the burr version"""
        # importlib.metadata rather than pkg_resources: setuptools is not a
        # declared dependency, is absent from a modern venv, and dropped
        # pkg_resources in 81.0. Using it here made this endpoint raise
        # ModuleNotFoundError on a clean install.
        from importlib.metadata import PackageNotFoundError
        from importlib.metadata import version as _version

        try:
            burr_version = _version("apache-burr")
        except PackageNotFoundError:
            try:
                # Fallback for older installations or development
                burr_version = _version("burr")
            except PackageNotFoundError:
                burr_version = "unknown"
        return {"version": burr_version}

    # Examples -- todo -- put them behind `if` statements
    ui_app.include_router(chatbot.router, prefix="/api/v0/chatbot")
    ui_app.include_router(email_assistant.router, prefix="/api/v0/email_assistant")
    ui_app.include_router(streaming_chatbot.router, prefix="/api/v0/streaming_chatbot")
    ui_app.include_router(deep_researcher.router, prefix="/api/v0/deep_researcher")
    ui_app.include_router(counter.router, prefix="/api/v0/counter")

    # Before the React catch-all route below
    _mount_mcp(ui_app)

    if serve_static:
        base_asset_directory = str(files("burr").joinpath("tracking/server/build"))
        assets_directory = os.path.join(base_asset_directory, "assets")

        ui_app.mount(
            "/assets",
            StaticFiles(directory=assets_directory),
            "/assets",
        )
        # public assets (favicon, manifest, logo, etc.) are in the build root,
        # routed under /public for the UI to reference
        ui_app.mount("/public", StaticFiles(directory=base_asset_directory, html=True), "/public")

        # Read index.html once at startup
        with open(os.path.join(base_asset_directory, "index.html")) as f:
            _index_html_template = f.read()

        @ui_app.get("/manifest.json")
        async def manifest_json():
            """Serve manifest.json from the build directory."""
            from starlette.responses import FileResponse

            return FileResponse(
                os.path.join(base_asset_directory, "manifest.json"),
                media_type="application/manifest+json",
            )

        @ui_app.get("/{rest_of_path:path}")
        async def react_app(req: Request, rest_of_path: str):
            """Serves the React app, rewriting asset paths to respect the mount prefix.

            When mounted as a sub-app (e.g. under /burr), the build's hardcoded
            absolute paths (/assets/..., /api/v0/...) need to be prefixed with the
            mount path so the browser fetches them from the correct location.

            This rewrites both the HTML (href/src attributes) and injects a script that
            sets the OpenAPI client's BASE to the mount prefix, so all API calls are
            also correctly routed.
            """
            from starlette.responses import HTMLResponse

            root_path = req.scope.get("root_path", "")
            if root_path:
                # Rewrite absolute paths to include the mount prefix
                html = _index_html_template.replace('href="/', f'href="{root_path}/')
                html = html.replace('src="/', f'src="{root_path}/')
                # Inject a script before </head> that patches the OpenAPI BASE config
                # so all runtime API calls (fetch) go to the correct mount path.
                # Also patches image/asset references that use /public/.
                patch_script = f"<script>" f"window.__BURR_BASE_PATH__='{root_path}';" f"</script>"
                html = html.replace("</head>", f"{patch_script}</head>")
            else:
                html = _index_html_template
            return HTMLResponse(html)

    return ui_app


def mount_burr_ui(
    parent_app: FastAPI,
    path: str = "/burr",
    name: str = "burr-ui",
    serve_static: bool = SERVE_STATIC,
) -> FastAPI:
    """Mount the Burr UI inside another FastAPI app.

    The Burr UI's startup and shutdown run inside the parent app's lifespan, so this
    must be called before the parent app starts.

    :param parent_app: The parent FastAPI application to mount onto.
    :param path: URL path prefix for the Burr UI. Defaults to "/burr".
    :param name: Name for the mounted sub-application. Defaults to "burr-ui".
    :param serve_static: Whether to serve the React UI static files. Defaults to
        the BURR_SERVE_STATIC environment variable (true by default).
    :return: The mounted Burr UI FastAPI app instance.
    """
    ui_app = create_burr_ui_app(serve_static=serve_static)
    parent_app.mount(path, ui_app, name=name)

    # Starlette does not run the lifespan of a mounted app, so without this the backend
    # never starts and /ready keeps returning 503.
    parent_lifespan = parent_app.router.lifespan_context

    @asynccontextmanager
    async def lifespan_with_burr_ui(app: FastAPI):
        async with ui_app.router.lifespan_context(ui_app):
            async with parent_lifespan(app) as state:
                yield state

    parent_app.router.lifespan_context = lifespan_with_burr_ui
    return ui_app


# Module-level app for backwards compatibility (used by uvicorn, CLI, etc.)
app = create_burr_ui_app()


if __name__ == "__main__":
    port = int(os.getenv("PORT", 8000))  # Default to 8000 if no PORT environment variable is set
    uvicorn.run(app, host="0.0.0.0", port=port)

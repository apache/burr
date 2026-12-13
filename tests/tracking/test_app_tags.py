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

import json
import os

import pytest
from fastapi.testclient import TestClient

from burr.core import ApplicationBuilder, State, action, default
from burr.tracking import LocalTrackingClient
from burr.tracking.common.models import ApplicationMetadataModel
from burr.tracking.server.backend import BackendBase, LocalBackend

# The module-level app serves the built UI, which a source checkout does not have
os.environ.setdefault("BURR_SERVE_STATIC", "false")

from burr.tracking.server import run  # noqa: E402

PROJECT = "support-bot"
APPS_URL = f"/api/v0/{PROJECT}/__none__/apps"


@action(reads=["count"], writes=["count"])
def count(state: State) -> State:
    return state.update(count=state["count"] + 1)


def _run(storage_dir: str, app_id: str, tags: dict) -> None:
    """Runs one step of an app, resuming it if it was tracked before."""
    tracker = LocalTrackingClient(project=PROJECT, storage_dir=storage_dir)
    app = (
        ApplicationBuilder()
        .with_actions(count)
        .with_transitions(("count", "count", default))
        .with_tags(tags)
        .with_identifiers(app_id=app_id)
        .initialize_from(
            tracker,
            resume_at_next_action=True,
            default_state={"count": 0},
            default_entrypoint="count",
        )
        .with_tracker(tracker)
        .build()
    )
    app.step()


def _metadata(storage_dir: str, app_id: str) -> ApplicationMetadataModel:
    path = os.path.join(storage_dir, PROJECT, app_id, LocalTrackingClient.METADATA_FILENAME)
    with open(path, encoding="utf-8") as f:
        return ApplicationMetadataModel.model_validate(json.load(f))


@pytest.fixture
def data_dir(tmp_path):
    storage_dir = str(tmp_path)
    _run(storage_dir, "prod-v3", {"env": "prod", "prompt": "v3"})
    _run(storage_dir, "prod-v2", {"env": "prod", "prompt": "v2"})
    _run(storage_dir, "dev-v3", {"env": "dev", "prompt": "v3", "url": "http://localhost:8000"})
    _run(storage_dir, "untagged", {})
    return storage_dir


@pytest.fixture
def backend(data_dir):
    return LocalBackend(path=data_dir)


class UntaggedBackend(BackendBase):
    """A backend without tag support, like the S3 one or a custom one."""

    def __init__(self, backend: BackendBase):
        self._backend = backend

    async def list_projects(self, request):
        return await self._backend.list_projects(request)

    async def list_apps(self, request, project_id, partition_key, limit=100, offset=0):
        return await self._backend.list_apps(request, project_id, partition_key, limit, offset)

    async def get_application_logs(self, request, project_id, app_id, partition_key):
        return await self._backend.get_application_logs(request, project_id, app_id, partition_key)

    @classmethod
    def settings_model(cls):
        raise NotImplementedError


def test_tracker_stores_tags(data_dir):
    assert _metadata(data_dir, "prod-v3").tags == {"env": "prod", "prompt": "v3"}
    assert _metadata(data_dir, "untagged").tags == {}


def test_tags_of_a_resumed_app_are_added_to_the_stored_ones(data_dir):
    _run(data_dir, "prod-v3", {"prompt": "v4", "user": "a"})
    assert _metadata(data_dir, "prod-v3").tags == {"env": "prod", "prompt": "v4", "user": "a"}
    _run(data_dir, "prod-v3", {})
    assert _metadata(data_dir, "prod-v3").tags == {"env": "prod", "prompt": "v4", "user": "a"}


def test_resuming_with_the_same_tags_does_not_rewrite_the_metadata(data_dir, monkeypatch):
    replaced = []
    monkeypatch.setattr(os, "replace", lambda *args: replaced.append(args))
    _run(data_dir, "prod-v3", {"env": "prod"})
    assert replaced == []


def test_adding_tags_leaves_no_temporary_files(data_dir):
    _run(data_dir, "prod-v3", {"user": "a"})
    assert sorted(os.listdir(os.path.join(data_dir, PROJECT, "prod-v3"))) == sorted(
        [LocalTrackingClient.GRAPH_FILENAME, LocalTrackingClient.METADATA_FILENAME, "log.jsonl"]
    )


def test_tags_are_added_when_only_the_metadata_was_tracked(data_dir):
    # graph.json is missing (for example, deleted), so the tracker rewrites it and keeps the metadata
    os.remove(os.path.join(data_dir, PROJECT, "prod-v3", LocalTrackingClient.GRAPH_FILENAME))
    _run(data_dir, "prod-v3", {"user": "a"})
    assert _metadata(data_dir, "prod-v3").tags == {"env": "prod", "prompt": "v3", "user": "a"}


def test_adding_tags_keeps_metadata_fields_from_newer_versions(data_dir):
    # A newer Burr may store fields this one doesn't know; re-tagging must not delete them
    path = os.path.join(data_dir, PROJECT, "prod-v3", LocalTrackingClient.METADATA_FILENAME)
    with open(path, encoding="utf-8") as f:
        stored = json.load(f)
    stored["added_later"] = {"x": 1}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(stored, f)
    _run(data_dir, "prod-v3", {"user": "a"})
    with open(path, encoding="utf-8") as f:
        rewritten = json.load(f)
    assert rewritten["added_later"] == {"x": 1}
    assert rewritten["tags"] == {"env": "prod", "prompt": "v3", "user": "a"}


def test_failing_to_write_tags_does_not_stop_the_app_from_building(data_dir, monkeypatch, caplog):
    path = os.path.join(data_dir, PROJECT, "prod-v3", LocalTrackingClient.METADATA_FILENAME)
    with open(path, encoding="utf-8") as f:
        before = f.read()

    def fail(*args, **kwargs):
        raise OSError("disk full")

    # The temporary file is written, then swapping it in fails
    monkeypatch.setattr(os, "replace", fail)
    with caplog.at_level("WARNING", logger="burr.tracking.client"):
        _run(data_dir, "prod-v3", {"user": "a"})
    assert "Could not add tags" in caplog.text and "disk full" in caplog.text
    monkeypatch.undo()
    with open(path, encoding="utf-8") as f:
        assert f.read() == before
    assert not [n for n in os.listdir(os.path.dirname(path)) if n.endswith(".tmp")]


def test_resuming_cannot_remove_a_stored_tag(data_dir):
    # Documented: a rebuild adds and replaces tags, but leaving one out doesn't remove it
    _run(data_dir, "prod-v3", {"prompt": "v4"})
    assert _metadata(data_dir, "prod-v3").tags == {"env": "prod", "prompt": "v4"}


def test_resuming_never_stores_more_than_max_tags(data_dir, caplog):
    from burr.core.application import MAX_TAGS

    _run(data_dir, "many", {f"a{i}": "v" for i in range(40)})
    with caplog.at_level("WARNING", logger="burr.tracking.client"):
        _run(data_dir, "many", {f"b{i}": "v" for i in range(40)})
    assert f"more than {MAX_TAGS}" in caplog.text
    # The stored tags are left as they were rather than cut down to an arbitrary subset
    assert _metadata(data_dir, "many").tags == {f"a{i}": "v" for i in range(40)}


@pytest.mark.parametrize(
    "contents",
    [
        '{"type": "application_metadata", "partition_key": ',  # cut off mid-write
        '{"type": "application_metadata", "tags": {"env": 1}}',  # not a valid model
    ],
)
def test_unreadable_metadata_does_not_stop_a_tagged_app_from_building(data_dir, contents, caplog):
    # The tracker must not break the application: it warns and leaves the file alone.
    path = os.path.join(data_dir, PROJECT, "prod-v3", LocalTrackingClient.METADATA_FILENAME)
    with open(path, "w", encoding="utf-8") as f:
        f.write(contents)
    with caplog.at_level("WARNING", logger="burr.tracking.client"):
        _run(data_dir, "prod-v3", {"env": "dev"})
    assert "Could not add tags" in caplog.text
    with open(path, encoding="utf-8") as f:
        assert f.read() == contents


@pytest.mark.asyncio
async def test_an_app_tracked_before_tags_existed(data_dir):
    path = os.path.join(data_dir, PROJECT, "untagged", LocalTrackingClient.METADATA_FILENAME)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"type": "application_metadata", "partition_key": None}, f)
    apps, _ = await LocalBackend(path=data_dir).list_apps(None, PROJECT, None)
    assert {a.app_id: a.tags for a in apps}["untagged"] == {}

    _run(data_dir, "untagged", {"env": "dev"})
    assert _metadata(data_dir, "untagged").tags == {"env": "dev"}


@pytest.mark.asyncio
async def test_local_backend_lists_apps_by_tags(backend):
    apps, total = await backend.list_apps(None, PROJECT, None)
    assert total == 4
    assert {a.app_id: a.tags for a in apps}["prod-v2"] == {"env": "prod", "prompt": "v2"}

    apps, total = await backend.list_apps_by_tags(None, PROJECT, None, {"env": "prod"})
    assert total == 2
    assert {a.app_id for a in apps} == {"prod-v3", "prod-v2"}

    apps, total = await backend.list_apps_by_tags(
        None, PROJECT, None, {"env": "prod", "prompt": "v3"}
    )
    assert [a.app_id for a in apps] == ["prod-v3"]

    # The filter applies before paging, so the total counts only the matching apps
    apps, total = await backend.list_apps_by_tags(
        None, PROJECT, None, {"prompt": "v3"}, limit=1, offset=1
    )
    assert total == 2
    assert len(apps) == 1


@pytest.mark.asyncio
async def test_local_backend_tag_filter_respects_the_partition_key(tmp_path):
    storage_dir = str(tmp_path)
    for app_id, partition_key in [("a-prod", "a"), ("b-prod", "b")]:
        tracker = LocalTrackingClient(project=PROJECT, storage_dir=storage_dir)
        (
            ApplicationBuilder()
            .with_actions(count)
            .with_transitions(("count", "count", default))
            .with_state(count=0)
            .with_entrypoint("count")
            .with_tags({"env": "prod"})
            .with_identifiers(app_id=app_id, partition_key=partition_key)
            .with_tracker(tracker)
            .build()
            .step()
        )
    apps, total = await LocalBackend(path=storage_dir).list_apps_by_tags(
        None, PROJECT, "a", {"env": "prod"}
    )
    assert (total, [a.app_id for a in apps]) == (1, ["a-prod"])


@pytest.fixture
def client(backend, monkeypatch):
    monkeypatch.setattr(run, "backend", backend)
    with TestClient(run.create_burr_ui_app(serve_static=False)) as client:
        yield client


def _app_ids(response) -> set:
    assert response.status_code == 200, response.text
    return {a["app_id"] for a in response.json()["applications"]}


def test_apps_route_filters_by_tags(client):
    assert _app_ids(client.get(APPS_URL)) == {"prod-v3", "prod-v2", "dev-v3", "untagged"}
    assert _app_ids(client.get(APPS_URL, params={"tag": "env:prod"})) == {"prod-v3", "prod-v2"}

    response = client.get(APPS_URL, params={"tag": ["env:prod", "prompt:v3"]})
    assert _app_ids(response) == {"prod-v3"}
    assert response.json()["total"] == 1

    # The value is everything after the first ':'
    response = client.get(APPS_URL, params={"tag": "url:http://localhost:8000"})
    assert _app_ids(response) == {"dev-v3"}


def test_apps_route_matches_tag_values_exactly(client, data_dir):
    # Values may hold spaces and characters that need encoding in a URL
    value = " a&b #1 50% "
    _run(data_dir, "odd", {"note": value})
    assert _app_ids(client.get(APPS_URL, params={"tag": f"note:{value}"})) == {"odd"}
    assert _app_ids(client.get(APPS_URL, params={"tag": f"note:{value.strip()}"})) == set()


@pytest.mark.parametrize(
    "tags, detail",
    [
        (["env"], "written as name:value"),
        ([":prod"], "written as name:value"),
        (["env:prod", "env:dev"], "more than once"),
    ],
)
def test_apps_route_rejects_bad_tag_filters(client, tags, detail):
    response = client.get(APPS_URL, params={"tag": tags})
    assert response.status_code == 400
    assert detail in response.json()["detail"]


def test_apps_route_tag_filter_needs_a_backend_with_tags(client, backend, monkeypatch):
    monkeypatch.setattr(run, "backend", UntaggedBackend(backend))
    assert len(_app_ids(client.get(APPS_URL))) == 4
    response = client.get(APPS_URL, params={"tag": "env:prod"})
    assert response.status_code == 400
    assert "does not support filtering apps by tags" in response.json()["detail"]


def _mcp_server(backend: BackendBase):
    pytest.importorskip("mcp.server.mcpserver", reason="the MCP endpoint needs mcp>=2")
    from burr.tracking.server.mcp_endpoint import create_mcp_server

    return create_mcp_server(backend)


@pytest.mark.asyncio
async def test_mcp_list_apps_filters_by_tags(backend):
    server = _mcp_server(backend)
    from mcp import Client

    async with Client(server) as mcp_client:
        result = await mcp_client.call_tool(
            "list_apps", {"project_id": PROJECT, "tags": {"env": "prod", "prompt": "v3"}}
        )
        assert not result.is_error, result.content[0].text
        listing = result.structured_content
        assert listing["total"] == 1
        assert [(a["app_id"], a["tags"]) for a in listing["apps"]] == [
            ("prod-v3", {"env": "prod", "prompt": "v3"})
        ]


@pytest.mark.asyncio
async def test_mcp_tag_filter_needs_a_backend_with_tags(backend):
    server = _mcp_server(UntaggedBackend(backend))
    from mcp import Client

    async with Client(server) as mcp_client:
        result = await mcp_client.call_tool(
            "list_apps", {"project_id": PROJECT, "tags": {"env": "prod"}}
        )
        assert result.is_error
        assert "does not support filtering apps by tags" in result.content[0].text
        result = await mcp_client.call_tool("list_apps", {"project_id": PROJECT})
        assert result.structured_content["total"] == 4

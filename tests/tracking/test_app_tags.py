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
from importlib.resources import files

import pytest
from fastapi.testclient import TestClient

from burr.core import ApplicationBuilder, State, action, default
from burr.tracking import LocalTrackingClient
from burr.tracking.common.tags import (
    TagAssertion,
    aggregate_tags,
    parse_tag_filters,
    read_tag_lines,
)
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


def _app_dir(storage_dir: str, app_id: str) -> str:
    return os.path.join(storage_dir, PROJECT, app_id)


def _tags_path(storage_dir: str, app_id: str) -> str:
    return os.path.join(_app_dir(storage_dir, app_id), LocalTrackingClient.TAGS_FILENAME)


def _stored_tags(storage_dir: str, app_id: str) -> dict:
    path = _tags_path(storage_dir, app_id)
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return aggregate_tags(read_tag_lines(f.read()))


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


def test_tracker_appends_one_line_per_tag(data_dir):
    with open(_tags_path(data_dir, "prod-v3"), encoding="utf-8") as f:
        lines = [json.loads(line) for line in f]
    assert [(line["name"], line["value"], line["source"]) for line in lines] == [
        ("env", "prod", "tracker"),
        ("prompt", "v3", "tracker"),
    ]
    assert all(line["at"] for line in lines)


def test_untagged_app_has_no_tags_file(data_dir):
    assert not os.path.exists(_tags_path(data_dir, "untagged"))


def test_metadata_has_no_tags(data_dir):
    # metadata.json stays exactly as before tags existed, so older readers are unaffected
    path = os.path.join(_app_dir(data_dir, "prod-v3"), LocalTrackingClient.METADATA_FILENAME)
    with open(path, encoding="utf-8") as f:
        assert set(json.load(f)) == {
            "type",
            "partition_key",
            "parent_pointer",
            "spawning_parent_pointer",
        }


def test_resuming_adds_tags_and_keeps_every_value(data_dir):
    _run(data_dir, "prod-v3", {"prompt": "v4", "user": "a"})
    assert _stored_tags(data_dir, "prod-v3") == {
        "env": ["prod"],
        "prompt": ["v3", "v4"],
        "user": ["a"],
    }


def test_resuming_without_tags_keeps_the_stored_ones(data_dir):
    _run(data_dir, "prod-v3", {})
    assert _stored_tags(data_dir, "prod-v3") == {"env": ["prod"], "prompt": ["v3"]}


def test_resuming_with_the_same_tags_changes_nothing_when_read(data_dir):
    _run(data_dir, "prod-v3", {"env": "prod", "prompt": "v3"})
    assert _stored_tags(data_dir, "prod-v3") == {"env": ["prod"], "prompt": ["v3"]}


def test_tagging_an_app_first_tracked_without_tags(data_dir):
    _run(data_dir, "untagged", {"env": "dev"})
    assert _stored_tags(data_dir, "untagged") == {"env": ["dev"]}


def test_tags_are_added_when_only_the_metadata_was_tracked(data_dir):
    # graph.json is missing (for example, deleted), so the tracker rewrites it and keeps the metadata
    os.remove(os.path.join(_app_dir(data_dir, "prod-v3"), LocalTrackingClient.GRAPH_FILENAME))
    _run(data_dir, "prod-v3", {"user": "a"})
    assert _stored_tags(data_dir, "prod-v3")["user"] == ["a"]


def test_tags_of_one_build_are_written_in_a_single_write(data_dir, monkeypatch):
    writes = []
    real_write = os.write

    def recording_write(fd, data):
        writes.append(data)
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", recording_write)
    _run(data_dir, "batch", {"a": "1", "b": "2", "c": "3"})
    tag_writes = [w for w in writes if b'"name"' in w]
    assert len(tag_writes) == 1 and tag_writes[0].count(b"\n") == 3


def test_failing_to_write_tags_does_not_stop_the_app(data_dir, monkeypatch, caplog):
    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(os, "write", fail)
    with caplog.at_level("WARNING", logger="burr.tracking.client"):
        _run(data_dir, "prod-v3", {"user": "a"})
    assert "Could not store tags" in caplog.text and "disk full" in caplog.text
    monkeypatch.undo()
    assert _stored_tags(data_dir, "prod-v3") == {"env": ["prod"], "prompt": ["v3"]}


def test_a_partly_written_line_does_not_hide_the_others(data_dir, caplog):
    with open(_tags_path(data_dir, "prod-v3"), "a", encoding="utf-8") as f:
        f.write('{"name": "cut", "va')
    _run(data_dir, "prod-v3", {"user": "a"})
    with caplog.at_level("WARNING"):
        tags = _stored_tags(data_dir, "prod-v3")
    # the resume's line lands after the partial one, and both good lines survive
    assert tags == {"env": ["prod"], "prompt": ["v3"]}
    assert "unreadable" in caplog.text


@pytest.mark.asyncio
async def test_an_app_tracked_before_tags_existed(data_dir):
    path = os.path.join(_app_dir(data_dir, "untagged"), LocalTrackingClient.METADATA_FILENAME)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"type": "application_metadata", "partition_key": None}, f)
    apps, _ = await LocalBackend(path=data_dir).list_apps(None, PROJECT, None)
    assert {a.app_id: a.tags for a in apps}["untagged"] == {}


@pytest.mark.asyncio
async def test_metadata_written_by_an_unreleased_build_with_tags_is_still_readable(data_dir):
    # Earlier builds of this branch stored tags in metadata.json; they are ignored, not an error
    path = os.path.join(_app_dir(data_dir, "untagged"), LocalTrackingClient.METADATA_FILENAME)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"type": "application_metadata", "tags": {"old": "x"}}, f)
    apps, _ = await LocalBackend(path=data_dir).list_apps(None, PROJECT, None)
    assert {a.app_id: a.tags for a in apps}["untagged"] == {}


async def _list_by_tags(backend, *filters, partition_key=None, limit=100, offset=0):
    apps, total = await backend.list_apps_by_tags(
        None, PROJECT, partition_key, parse_tag_filters(filters), limit=limit, offset=offset
    )
    return {a.app_id for a in apps}, total


@pytest.mark.asyncio
async def test_local_backend_lists_aggregated_tags(backend, data_dir):
    _run(data_dir, "prod-v2", {"prompt": "v2.1"})
    apps, total = await backend.list_apps(None, PROJECT, None)
    assert total == 4
    tags = {a.app_id: a.tags for a in apps}
    assert tags["prod-v2"] == {"env": ["prod"], "prompt": ["v2", "v2.1"]}
    assert tags["untagged"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filters, expected",
    [
        (["env:prod"], {"prod-v3", "prod-v2"}),
        (["env:prod", "prompt:v3"], {"prod-v3"}),
        (["env:*"], {"prod-v3", "prod-v2", "dev-v3"}),
        (["url:*"], {"dev-v3"}),
        (["url:http://*"], {"dev-v3"}),
        (["prompt:v*"], {"prod-v3", "prod-v2", "dev-v3"}),
        (["prompt:v3*", "env:d*"], {"dev-v3"}),
        (["env:Prod"], set()),
        (["env:P*"], set()),
        (["missing:*"], set()),
    ],
)
async def test_local_backend_tag_filters(backend, filters, expected):
    app_ids, total = await _list_by_tags(backend, *filters)
    assert app_ids == expected
    assert total == len(expected)


@pytest.mark.asyncio
async def test_local_backend_matches_any_value_of_a_multi_valued_tag(backend, data_dir):
    _run(data_dir, "prod-v2", {"prompt": "v3"})
    assert (await _list_by_tags(backend, "prompt:v2"))[0] == {"prod-v2"}
    assert (await _list_by_tags(backend, "prompt:v3"))[0] == {"prod-v3", "prod-v2", "dev-v3"}


@pytest.mark.asyncio
async def test_local_backend_tag_filter_applies_before_paging(backend):
    app_ids, total = await _list_by_tags(backend, "prompt:v3", limit=1, offset=1)
    assert total == 2
    assert len(app_ids) == 1


@pytest.mark.asyncio
async def test_local_backend_reads_tags_added_by_hand_as_a_user(backend, data_dir):
    # How editing tags in the UI would store them: one more line, from the user
    with open(_tags_path(data_dir, "untagged"), "a", encoding="utf-8") as f:
        f.write(TagAssertion(name="reviewed", value="yes", source="user").to_json_line())
    assert (await _list_by_tags(backend, "reviewed:yes"))[0] == {"untagged"}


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
    backend = LocalBackend(path=storage_dir)
    assert await _list_by_tags(backend, "env:prod", partition_key="a") == ({"a-prod"}, 1)


@pytest.mark.asyncio
async def test_local_backend_subclass_overriding_app_summaries_applies_to_tag_filters(backend):
    # list_apps and list_apps_by_tags share one source of apps, so overriding it covers both
    class _HidesDev(LocalBackend):
        async def _iter_app_summaries(self, project_id, partition_key):
            async for summary in super()._iter_app_summaries(project_id, partition_key):
                if summary.app_id != "dev-v3":
                    yield summary

    hides_dev = _HidesDev(path=backend.path)
    apps, _ = await hides_dev.list_apps(None, PROJECT, None)
    assert "dev-v3" not in {a.app_id for a in apps}
    assert (await _list_by_tags(hides_dev, "env:*"))[0] == {"prod-v3", "prod-v2"}


@pytest.mark.asyncio
async def test_shipped_counter_demo_data_is_tagged():
    # ``burr`` copies this demo data for the UI. Regenerating it without tags would leave the tags
    # column and its filters with nothing to show.
    demo_data = str(files("burr").joinpath("tracking/server/demo_data"))
    backend = LocalBackend(path=demo_data)
    apps, _ = await backend.list_apps(None, "demo_counter", None)
    assert {a.app_id: a.tags for a in apps} == {
        "count-to-1": {"size": ["small"], "count_to": ["1"]},
        "count-to-10": {"size": ["small"], "count_to": ["10"]},
        "count-to-42": {"size": ["large"], "count_to": ["42"]},
        "count-to-50": {"size": ["large"], "count_to": ["50"]},
        "count-to-100": {"size": ["large"], "count_to": ["100"]},
    }
    large, total = await backend.list_apps_by_tags(
        None, "demo_counter", None, parse_tag_filters(["size:large"])
    )
    assert ({a.app_id for a in large}, total) == ({"count-to-42", "count-to-50", "count-to-100"}, 3)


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

    assert _app_ids(client.get(APPS_URL, params={"tag": "url:*"})) == {"dev-v3"}
    assert _app_ids(client.get(APPS_URL, params={"tag": "prompt:v*"})) == {
        "prod-v3",
        "prod-v2",
        "dev-v3",
    }


def test_apps_route_returns_every_value_of_a_tag(client, data_dir):
    _run(data_dir, "prod-v2", {"prompt": "v2.1"})
    apps = client.get(APPS_URL, params={"tag": "prompt:v2.1"}).json()["applications"]
    assert [(a["app_id"], a["tags"]) for a in apps] == [
        ("prod-v2", {"env": ["prod"], "prompt": ["v2", "v2.1"]})
    ]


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
        (["env:*prod"], "only allowed at the end"),
        (["env:p*d"], "only allowed at the end"),
        (["e*:prod"], "can't contain"),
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
            "list_apps", {"project_id": PROJECT, "tags": ["env:prod", "prompt:v3*"]}
        )
        assert not result.is_error, result.content[0].text
        listing = result.structured_content
        assert listing["total"] == 1
        assert [(a["app_id"], a["tags"]) for a in listing["apps"]] == [
            ("prod-v3", {"env": ["prod"], "prompt": ["v3"]})
        ]


@pytest.mark.asyncio
async def test_mcp_list_apps_rejects_bad_tag_filters(backend):
    server = _mcp_server(backend)
    from mcp import Client

    async with Client(server) as mcp_client:
        result = await mcp_client.call_tool(
            "list_apps", {"project_id": PROJECT, "tags": ["env:*prod"]}
        )
        assert result.is_error
        assert "only allowed at the end" in result.content[0].text


@pytest.mark.asyncio
async def test_mcp_tag_filter_needs_a_backend_with_tags(backend):
    server = _mcp_server(UntaggedBackend(backend))
    from mcp import Client

    async with Client(server) as mcp_client:
        result = await mcp_client.call_tool(
            "list_apps", {"project_id": PROJECT, "tags": ["env:prod"]}
        )
        assert result.is_error
        assert "does not support filtering apps by tags" in result.content[0].text
        result = await mcp_client.call_tool("list_apps", {"project_id": PROJECT})
        assert result.structured_content["total"] == 4

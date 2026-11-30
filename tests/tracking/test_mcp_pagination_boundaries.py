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

"""Regression tests for non-positive MCP pagination parameters."""

import pytest

pytest.importorskip("mcp.server.mcpserver", reason="the MCP endpoint needs mcp>=2")

from mcp import Client  # noqa: E402

from burr.core import ApplicationBuilder, State, action  # noqa: E402
from burr.tracking import LocalTrackingClient  # noqa: E402
from burr.tracking.server.backend import LocalBackend  # noqa: E402
from burr.tracking.server.mcp_endpoint import create_mcp_server  # noqa: E402

PROJECT = "mcp-pagination"


@action(reads=[], writes=["n"])
def first(state: State) -> State:
    return state.update(n=1)


@action(reads=[], writes=["n"])
def second(state: State) -> State:
    return state.update(n=2)


@action(reads=[], writes=["n"])
def third(state: State) -> State:
    return state.update(n=3)


def _make_backend(storage_dir) -> LocalBackend:
    app = (
        ApplicationBuilder()
        .with_actions(first, second, third)
        .with_transitions(("first", "second"), ("second", "third"))
        .with_entrypoint("first")
        .with_identifiers(app_id="three-steps")
        .with_tracker(LocalTrackingClient(project=PROJECT, storage_dir=str(storage_dir)))
        .build()
    )
    app.run(halt_after=["third"])
    return LocalBackend(path=str(storage_dir))


async def _error_text(client, tool, args) -> str:
    result = await client.call_tool(tool, args)
    assert result.is_error, result.structured_content
    return result.content[0].text


IDS = {"project_id": PROJECT, "app_id": "three-steps"}

# Each case carries its own expected message so a failure identifies the exact argument.
INVALID_CALLS = [
    pytest.param(
        "get_app", {**IDS, "limit": 0}, "limit must be a positive integer", id="get_app-limit-0"
    ),
    pytest.param(
        "get_app", {**IDS, "limit": -1}, "limit must be a positive integer", id="get_app-limit-neg"
    ),
    pytest.param(
        "key_history",
        {**IDS, "key": "n", "limit": 0},
        "limit must be a positive integer",
        id="key_history-limit-0",
    ),
    pytest.param(
        "key_history",
        {**IDS, "key": "n", "limit": -1},
        "limit must be a positive integer",
        id="key_history-limit-neg",
    ),
    pytest.param(
        "list_apps",
        {"project_id": PROJECT, "limit": 0},
        "limit must be a positive integer",
        id="list_apps-limit-0",
    ),
    pytest.param(
        "list_apps",
        {"project_id": PROJECT, "limit": -1},
        "limit must be a positive integer",
        id="list_apps-limit-neg",
    ),
    pytest.param(
        "list_apps",
        {"project_id": PROJECT, "limit": 1, "offset": -1},
        "offset must be non-negative",
        id="list_apps-offset-neg",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, arguments, message", INVALID_CALLS)
async def test_non_positive_limits_and_offsets_are_rejected(tmp_path, tool, arguments, message):
    async with Client(create_mcp_server(_make_backend(tmp_path))) as client:
        assert message in await _error_text(client, tool, arguments)


@pytest.mark.asyncio
async def test_positive_limits_keep_existing_behavior(tmp_path):
    async with Client(create_mcp_server(_make_backend(tmp_path))) as client:
        app = await client.call_tool("get_app", {**IDS, "limit": 1})
        assert not app.is_error
        assert len(app.structured_content["steps"]) == 1
        apps = await client.call_tool("list_apps", {"project_id": PROJECT, "limit": 2, "offset": 0})
        assert not apps.is_error
        assert apps.structured_content["total"] == 1

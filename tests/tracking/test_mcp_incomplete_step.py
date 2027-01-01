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

"""Regressions for unobserved (unfinished) steps in the MCP inspect tools.

These tests use real Burr runs with real LocalTrackingClient/LocalBackend logs.
The expected values come from the begin/end records in the log, not from the
production helper that is under test.
"""

import copy
import threading

import pytest

pytest.importorskip("mcp.server.mcpserver", reason="the MCP endpoint needs mcp>=2")

from mcp import Client  # noqa: E402

from burr.core import ApplicationBuilder, State, action  # noqa: E402
from burr.tracking import LocalTrackingClient  # noqa: E402
from burr.tracking.server.backend import BackendBase, LocalBackend  # noqa: E402
from burr.tracking.server.mcp_endpoint import create_mcp_server  # noqa: E402

PROJECT = "mcp-incomplete"


@action(reads=[], writes=["x", "y"])
def seed(state: State) -> State:
    return state.update(x=1, y=2)


RUN_ENTERED = threading.Event()
RUN_RELEASE = threading.Event()


@action(reads=[], writes=["z"])
def blocked(state: State) -> State:
    RUN_ENTERED.set()
    if not RUN_RELEASE.wait(15):
        raise TimeoutError("release event was never set")
    return state.update(z=3)


@action(reads=[], writes=[])
def noop1(state: State) -> State:
    return state


@action(reads=[], writes=[])
def noop2(state: State) -> State:
    return state


@action(reads=[], writes=[])
def noop3(state: State) -> State:
    return state


@action(reads=[], writes=["z"])
def add_z(state: State) -> State:
    return state.update(z=3)


@action(reads=[], writes=["x"])
def write_x(state: State) -> State:
    return state.update(x=1)


@action(reads=["x"], writes=[])
def wipe_x(state: State) -> State:
    return state.wipe(delete=["x"])


@action(reads=[], writes=["x"])
def restore_x(state: State) -> State:
    return state.update(x=1)


@action(reads=["x"], writes=[])
def faulty(state: State) -> State:
    raise ValueError("deliberate failure in faulty")


async def _logs_from_run(storage_dir, app_id, actions, transitions, halt_after):
    app = (
        ApplicationBuilder()
        .with_actions(*actions)
        .with_transitions(*transitions)
        .with_entrypoint(actions[0].__name__)
        .with_identifiers(app_id=app_id)
        .with_tracker(LocalTrackingClient(project=PROJECT, storage_dir=storage_dir))
        .build()
    )
    app.run(halt_after=halt_after)
    return await LocalBackend(path=storage_dir).get_application_logs(None, PROJECT, app_id, None)


class _LogsBackend(BackendBase):
    """A backend fixture that serves a single in-memory ApplicationLogs snapshot."""

    def __init__(self, logs):
        self.logs = logs

    async def get_application_logs(self, request, project_id, app_id, partition_key):
        return self.logs

    async def list_projects(self, request):
        return []

    async def list_apps(self, request, project_id, partition_key, limit=100, offset=0):
        return [], 0

    @classmethod
    def settings_model(cls):
        return LocalBackend.settings_model()


async def _call(client, tool, **arguments):
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content[0].text
    content = result.structured_content
    return content["result"] if list(content) == ["result"] else content


async def _error(client, tool, **arguments):
    result = await client.call_tool(tool, arguments)
    assert result.is_error, result.structured_content
    return result.content[0].text


@pytest.mark.asyncio
async def test_running_step_has_no_state_and_no_fabricated_diff(tmp_path):
    RUN_ENTERED.clear()
    RUN_RELEASE.clear()
    errors = []
    ids = {"project_id": PROJECT, "app_id": "running"}

    def run():
        try:
            app = (
                ApplicationBuilder()
                .with_actions(seed, blocked)
                .with_transitions(("seed", "blocked"))
                .with_entrypoint("seed")
                .with_identifiers(app_id="running")
                .with_tracker(LocalTrackingClient(project=PROJECT, storage_dir=str(tmp_path)))
                .build()
            )
            app.run(halt_after=["blocked"])
        except BaseException as exc:
            errors.append(repr(exc))
        finally:
            RUN_RELEASE.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert RUN_ENTERED.wait(15), "the blocking action never started"
        backend = LocalBackend(path=str(tmp_path))
        async with Client(create_mcp_server(backend)) as client:
            app_summary = await _call(client, "get_app", **ids)
            step = await _call(client, "get_step", **ids, sequence_id=1)
            diff_error = await _error(
                client,
                "diff_state",
                **ids,
                from_sequence_id=0,
                to_sequence_id=1,
            )
            export_error = await _error(client, "export_test_case", **ids, sequence_id=1)
            running_history = await _call(client, "key_history", **ids, key="x")
        raw_log = (tmp_path / PROJECT / "running" / "log.jsonl").read_text(encoding="utf-8")
        assert raw_log.count('"type":"begin_entry"') == 2
        assert raw_log.count('"type":"end_entry"') == 1
        assert app_summary["steps"][-1]["status"] == "running"
        assert step["state"] is None
        assert "step(s) 1" in diff_error
        assert "has not ended" in export_error
        assert running_history["total_changes"] == 1
    finally:
        RUN_RELEASE.set()
        thread.join(timeout=15)
    assert not errors
    assert not thread.is_alive()

    async with Client(create_mcp_server(LocalBackend(path=str(tmp_path)))) as client:
        finished = await _call(client, "get_step", **ids, sequence_id=1)
        diff = await _call(client, "diff_state", **ids, from_sequence_id=0, to_sequence_id=1)
        export_case = await _call(client, "export_test_case", **ids, sequence_id=1)
        finished_history = await _call(client, "key_history", **ids, key="x")
    assert finished["state"] == {"x": 1, "y": 2, "z": 3}
    assert diff == {"added": {"z": 3}, "removed": [], "changed": {}}
    # The fixture uses the real end record of step 0 as input_state and of step 1 as
    # expected_state, both from the log rather than from the tool under test.
    assert export_case["input_state"] == {"x": 1, "y": 2}
    assert export_case["expected_state"] == {"x": 1, "y": 2, "z": 3}
    assert finished_history == running_history


@pytest.mark.asyncio
async def test_unobserved_step_does_not_reset_key_history(tmp_path):
    logs = await _logs_from_run(
        str(tmp_path),
        "gap",
        [seed, noop1, noop2, noop3],
        [("seed", "noop1"), ("noop1", "noop2"), ("noop2", "noop3")],
        ["noop3"],
    )
    logs = copy.deepcopy(logs)
    logs.steps[2].step_end_log = None  # schema-level fixture: no end record for seq 2
    async with Client(create_mcp_server(_LogsBackend(logs))) as client:
        history = await _call(
            client,
            "key_history",
            project_id=PROJECT,
            app_id="gap",
            key="x",
        )
    assert history == {
        "total_changes": 1,
        "changes": [{"sequence_id": 0, "action": "seed", "value": 1}],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unobserved, expected",
    [([1], "step(s) 1"), ([0], "step(s) 0"), ([0, 1], "step(s) 0, 1")],
)
async def test_diff_rejects_unobserved_endpoint(tmp_path, unobserved, expected):
    app_id = "diff-" + "-".join(str(i) for i in unobserved)
    logs = await _logs_from_run(
        str(tmp_path),
        app_id,
        [seed, add_z],
        [("seed", "add_z")],
        ["add_z"],
    )
    logs = copy.deepcopy(logs)
    for sequence_id in unobserved:
        logs.steps[sequence_id].step_end_log = None
    async with Client(create_mcp_server(_LogsBackend(logs))) as client:
        error = await _error(
            client,
            "diff_state",
            project_id=PROJECT,
            app_id=app_id,
            from_sequence_id=0,
            to_sequence_id=1,
        )
    assert expected in error


@pytest.mark.asyncio
async def test_export_rejects_unobserved_prior_state(tmp_path):
    logs = await _logs_from_run(
        str(tmp_path),
        "gap-prior",
        [seed, add_z],
        [("seed", "add_z")],
        ["add_z"],
    )
    logs = copy.deepcopy(logs)
    logs.steps[0].step_end_log = None
    async with Client(create_mcp_server(_LogsBackend(logs))) as client:
        error = await _error(
            client,
            "export_test_case",
            project_id=PROJECT,
            app_id="gap-prior",
            sequence_id=1,
        )
    assert "Step 0 has not ended" in error


@pytest.mark.asyncio
async def test_completed_empty_state_remains_empty(tmp_path):
    logs = await _logs_from_run(str(tmp_path), "empty", [noop1], [], ["noop1"])
    async with Client(create_mcp_server(_LogsBackend(logs))) as client:
        step = await _call(client, "get_step", project_id=PROJECT, app_id="empty", sequence_id=0)
    assert step["state"] == {}


@pytest.mark.asyncio
async def test_recorded_empty_state_preserves_deletion_and_key_reappearance(tmp_path):
    """A real recorded ``{}`` is a state, not an unobserved step (review comment #7646668046)."""
    app_id = "wipe-run"
    logs = await _logs_from_run(
        str(tmp_path),
        app_id,
        [write_x, wipe_x, restore_x],
        [("write_x", "wipe_x"), ("wipe_x", "restore_x")],
        ["restore_x"],
    )

    # Expectations below are written independently from the real backend records.
    assert [step.step_start_log.action for step in logs.steps] == [
        "write_x",
        "wipe_x",
        "restore_x",
    ]
    for sequence_id, step in enumerate(logs.steps):
        assert step.step_start_log is not None
        assert step.step_start_log.sequence_id == sequence_id
        assert step.step_end_log is not None
        assert step.step_end_log.sequence_id == sequence_id
        assert step.step_end_log.exception is None
        recorded_state = step.step_end_log.state
        # Burr's private bookkeeping survives the wipe; only user keys are removed.
        assert "__SEQUENCE_ID" in recorded_state
        assert "__PRIOR_STEP" in recorded_state
        user_state = {
            key: value for key, value in recorded_state.items() if not key.startswith("__")
        }
        assert user_state == [{"x": 1}, {}, {"x": 1}][sequence_id]

    ids = {"project_id": PROJECT, "app_id": app_id}
    async with Client(create_mcp_server(LocalBackend(path=str(tmp_path)))) as client:
        step = await _call(client, "get_step", **ids, sequence_id=1)
        into_clear = await _call(client, "diff_state", **ids, from_sequence_id=0, to_sequence_id=1)
        out_of_clear = await _call(
            client, "diff_state", **ids, from_sequence_id=1, to_sequence_id=2
        )
        history = await _call(client, "key_history", **ids, key="x")

    assert step["state"] == {}
    assert into_clear == {"added": {}, "removed": ["x"], "changed": {}}
    assert out_of_clear == {"added": {"x": 1}, "removed": [], "changed": {}}
    assert history == {
        "total_changes": 2,
        "changes": [
            {"sequence_id": 0, "action": "write_x", "value": 1},
            {"sequence_id": 2, "action": "restore_x", "value": 1},
        ],
    }


@pytest.mark.asyncio
async def test_export_failed_step_with_unobserved_predecessor(tmp_path):
    """Failed targets use their own state; only successful targets need an ended predecessor.

    The failed target comes from a real Burr run. Removing the predecessor's end
    record is a schema-level fixture, not a naturally occurring trajectory.
    """
    app_id = "failed-run"
    app = (
        ApplicationBuilder()
        .with_actions(write_x, faulty)
        .with_transitions(("write_x", "faulty"))
        .with_entrypoint("write_x")
        .with_identifiers(app_id=app_id)
        .with_tracker(LocalTrackingClient(project=PROJECT, storage_dir=str(tmp_path)))
        .build()
    )
    with pytest.raises(ValueError, match="deliberate failure in faulty"):
        app.run(halt_after=["faulty"])

    real_logs = await LocalBackend(path=str(tmp_path)).get_application_logs(
        None, PROJECT, app_id, None
    )
    failed_step = real_logs.steps[1]
    assert failed_step.step_start_log.action == "faulty"
    assert failed_step.step_end_log is not None
    assert "deliberate failure in faulty" in failed_step.step_end_log.exception
    recorded_state = failed_step.step_end_log.state
    assert "__SEQUENCE_ID" in recorded_state
    user_state = {key: value for key, value in recorded_state.items() if not key.startswith("__")}
    assert user_state == {"x": 1}

    logs = copy.deepcopy(real_logs)
    logs.steps[0].step_end_log = None  # schema-level fixture: predecessor was never observed
    async with Client(create_mcp_server(_LogsBackend(logs))) as client:
        fixture = await _call(
            client, "export_test_case", project_id=PROJECT, app_id=app_id, sequence_id=1
        )

    assert fixture == {
        "action": "faulty",
        "name": f"faulty_{app_id[:8]}_1",
        "input_state": {"x": 1},
        "expected_state": {"TODO:": "fill this in"},
    }

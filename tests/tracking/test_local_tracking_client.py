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
import json
import os
import uuid
from datetime import datetime
from typing import Literal, Optional, Tuple

import pytest

import burr
from burr import lifecycle
from burr.core import Action, Application, ApplicationBuilder, Result, State, action, default, expr
from burr.core.action import streaming_action
from burr.core.persistence import BaseStatePersister, PersistedStateData
from burr.lifecycle.base import PreStartStreamHook, PreStartStreamHookAsync
from burr.tracking import LocalTrackingClient
from burr.tracking.client import _allowed_project_name
from burr.tracking.common.models import (
    ApplicationMetadataModel,
    ApplicationModel,
    AttributeModel,
    BeginEntryModel,
    BeginSpanModel,
    ChildApplicationModel,
    EndEntryModel,
    EndSpanModel,
    EndStreamModel,
    InitializeStreamModel,
    PointerModel,
)
from burr.visibility import TracerFactory


@action(reads=["counter", "break_at"], writes=["counter"])
def counter(state: State, __tracer: TracerFactory) -> Tuple[dict, State]:
    with __tracer("increment") as t:
        result = {"counter": state["counter"] + 1}
        t.log_attributes(counter=result["counter"])
    if state["break_at"] == result["counter"]:
        raise ValueError("Broken")
    return result, state.update(**result)


def sample_application(
    project_name: str,
    log_dir: str,
    app_id: str,
    broken: bool = False,
    spawn_from: Tuple[Optional[str], Optional[int]] = (None, None),
):
    return (
        burr.core.ApplicationBuilder()
        .with_state(counter=0, break_at=2 if broken else -1)
        .with_actions(counter=counter, result=Result("counter"))
        .with_transitions(
            ("counter", "counter", expr("counter < 2")),  # just count to two for testing
            ("counter", "result", default),
        )
        .with_entrypoint("counter")
        .with_tracker(project=project_name, tracker="local", params={"storage_dir": log_dir})
        .with_identifiers(app_id=app_id)
        .with_spawning_parent(
            app_id=spawn_from[0],
            sequence_id=spawn_from[1],  # no need to test the partition key here really
        )
        .build()
    )


def test_application_tracks_end_to_end(tmpdir: str):
    app_id = str(uuid.uuid4())
    log_dir = os.path.join(tmpdir, "tracking")
    project_name = "test_application_tracks_end_to_end"
    app = sample_application(project_name, log_dir, app_id)
    app.run(halt_after=["result"])
    results_dir = os.path.join(log_dir, project_name, app_id)
    assert os.path.exists(results_dir)
    assert os.path.exists(log_output := os.path.join(results_dir, LocalTrackingClient.LOG_FILENAME))
    assert os.path.exists(
        graph_output := os.path.join(results_dir, LocalTrackingClient.GRAPH_FILENAME)
    )
    with open(log_output) as f:
        log_contents = [json.loads(item) for item in f.readlines()]
    with open(graph_output) as f:
        graph_contents = json.load(f)
    assert graph_contents["type"] == "application"
    app_model = ApplicationModel.parse_obj(graph_contents)
    assert app_model.entrypoint == "counter"
    assert app_model.actions[0].name == "counter"
    assert app_model.actions[1].name == "result"
    pre_run = [
        BeginEntryModel.model_validate(line)
        for line in log_contents
        if line["type"] == "begin_entry"
    ]
    post_run = [
        EndEntryModel.model_validate(line) for line in log_contents if line["type"] == "end_entry"
    ]
    span_start_model = [
        BeginSpanModel.model_validate(line) for line in log_contents if line["type"] == "begin_span"
    ]
    span_end_model = [
        EndSpanModel.model_validate(line) for line in log_contents if line["type"] == "end_span"
    ]
    attributes = [
        AttributeModel.model_validate(line) for line in log_contents if line["type"] == "attribute"
    ]
    assert len(pre_run) == 3
    assert len(post_run) == 3
    assert len(span_start_model) == 2  # two custom-defined spans
    assert len(span_end_model) == 2  # ditto
    assert not any(item.exception for item in post_run)
    assert len(attributes) == 2  # two attributes logged


def test_application_tracks_end_to_end_broken(tmpdir: str):
    app_id = str(uuid.uuid4())
    log_dir = os.path.join(tmpdir, "tracking")
    project_name = "test_application_tracks_end_to_end"
    app = sample_application(project_name, log_dir, app_id, broken=True)
    with pytest.raises(ValueError):
        app.run(halt_after=["result"])
    results_dir = os.path.join(log_dir, project_name, app_id)
    assert os.path.exists(results_dir)
    assert os.path.exists(log_output := os.path.join(results_dir, LocalTrackingClient.LOG_FILENAME))
    assert os.path.exists(
        graph_output := os.path.join(results_dir, LocalTrackingClient.GRAPH_FILENAME)
    )
    with open(log_output) as f:
        log_contents = [json.loads(item) for item in f.readlines()]
    with open(graph_output) as f:
        graph_contents = json.load(f)
    assert graph_contents["type"] == "application"
    app_model = ApplicationModel.model_validate(graph_contents)
    assert app_model.entrypoint == "counter"
    assert app_model.actions[0].name == "counter"
    assert app_model.actions[1].name == "result"
    pre_run = [
        BeginEntryModel.model_validate(line)
        for line in log_contents
        if line["type"] == "begin_entry"
    ]
    post_run = [
        EndEntryModel.model_validate(line) for line in log_contents if line["type"] == "end_entry"
    ]
    assert len(pre_run) == 2
    assert len(post_run) == 2
    assert len(post_run[-1].exception) > 0 and "Broken" in post_run[-1].exception


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
async def test_astream_result_preserves_non_streaming_action_exception(tmpdir: str, is_async: bool):
    """A non-streaming action failure must reach the caller unchanged when tracking is on.

    Regression test for https://github.com/apache/burr/issues/999 -- the local tracking client
    used to raise ``KeyError`` from ``post_end_stream`` for a stream that was never started,
    masking the exception the action raised.
    """
    app_id = str(uuid.uuid4())
    log_dir = os.path.join(tmpdir, "tracking")

    # The synchronous failing action case originates from xihaian251's PR #1000
    # (test_astream_result_failing_action_keeps_original_exception).
    if is_async:

        @action(reads=[], writes=[])
        async def fail(state: State) -> State:
            raise ValueError("original failure")

    else:

        @action(reads=[], writes=[])
        def fail(state: State) -> State:
            raise ValueError("original failure")

    app = (
        ApplicationBuilder()
        .with_actions(fail)
        .with_entrypoint("fail")
        .with_tracker(
            project="test_astream_result_preserves_exception",
            tracker="local",
            params={"storage_dir": log_dir},
        )
        .with_identifiers(app_id=app_id)
        .build()
    )

    with pytest.raises(ValueError, match="original failure"):
        await app.astream_result(halt_after=["fail"])


async def test_astream_result_streaming_action_exception_cleans_up_local_tracker(tmpdir: str):
    """A failing async streaming action must still close the local tracker's stream state."""
    app_id = str(uuid.uuid4())
    log_dir = os.path.join(tmpdir, "tracking")
    tracker = LocalTrackingClient(
        project="test_astream_result_streaming_failure",
        storage_dir=log_dir,
    )

    @streaming_action(reads=[], writes=["response"])
    async def fail_stream(state: State):
        yield {"response": "chunk"}, None
        raise ValueError("stream failure")

    app = (
        ApplicationBuilder()
        .with_actions(fail_stream)
        .with_entrypoint("fail_stream")
        .with_tracker(tracker)
        .with_identifiers(app_id=app_id)
        .build()
    )

    _, container = await app.astream_result(halt_after=["fail_stream"])
    with pytest.raises(ValueError, match="stream failure"):
        await container.get()

    assert tracker.stream_state == {}
    log_path = os.path.join(tracker.storage_dir, app_id, LocalTrackingClient.LOG_FILENAME)
    with open(log_path, "r") as f:
        events = [json.loads(line) for line in f]
    init_events = [
        InitializeStreamModel.model_validate(e) for e in events if e["type"] == "begin_stream"
    ]
    end_events = [EndStreamModel.model_validate(e) for e in events if e["type"] == "end_stream"]
    assert len(init_events) == 1
    assert len(end_events) == 1
    assert end_events[0].items_streamed == 1


async def test_astream_result_partial_pre_start_stream_cleans_up_local_tracker(tmpdir: str):
    """Partial ``pre_start_stream`` failure must clean up already-started trackers without
    calling ``post_end_stream`` on uninitialized trackers (which would mask the error)."""
    app_id = str(uuid.uuid4())
    tracker_before = LocalTrackingClient(
        project="test_partial_init_before",
        storage_dir=os.path.join(tmpdir, "before"),
    )
    tracker_after = LocalTrackingClient(
        project="test_partial_init_after",
        storage_dir=os.path.join(tmpdir, "after"),
    )

    class FailingPreStartHook(PreStartStreamHook):
        def pre_start_stream(self, **future_kwargs):
            raise RuntimeError("pre_start_stream boom")

    @streaming_action(reads=[], writes=["response"])
    async def stream_act(state: State):
        yield {"response": "done"}, state.update(response="done")

    app = (
        ApplicationBuilder()
        .with_actions(stream_act)
        .with_entrypoint("stream_act")
        .with_hooks(tracker_before, FailingPreStartHook(), tracker_after)
        .with_identifiers(app_id=app_id)
        .build()
    )

    with pytest.raises(RuntimeError, match="pre_start_stream boom"):
        await app.astream_result(halt_after=["stream_act"])

    assert tracker_before.stream_state == {}
    assert tracker_after.stream_state == {}

    before_log = os.path.join(tracker_before.storage_dir, app_id, LocalTrackingClient.LOG_FILENAME)
    with open(before_log, "r") as f:
        before_types = [json.loads(line)["type"] for line in f]
    assert before_types.count("begin_stream") == 1
    assert before_types.count("end_stream") == 1

    after_log = os.path.join(tracker_after.storage_dir, app_id, LocalTrackingClient.LOG_FILENAME)
    with open(after_log, "r") as f:
        after_types = [json.loads(line)["type"] for line in f]
    assert after_types.count("begin_stream") == 0
    assert after_types.count("end_stream") == 0


async def test_astream_result_cancellation_closes_the_started_tracker(tmpdir: str):
    """A cancelled ``astream_result`` must close the stream the tracker already started.

    ``asyncio.CancelledError`` derives from ``BaseException``, so the handler for action
    failures never sees it and the tracker keeps a begin event with no matching end event.
    The cancellation lands while a later hook is still waiting, after the tracker has
    completed its own ``pre_start_stream``.
    """
    app_id = str(uuid.uuid4())
    tracker = LocalTrackingClient(
        project="test_cancellation_closes_stream",
        storage_dir=os.path.join(tmpdir, "tracking"),
    )
    waiting = asyncio.Event()
    release = asyncio.Event()

    class WaitingPreStartHook(PreStartStreamHookAsync):
        async def pre_start_stream(self, **future_kwargs):
            waiting.set()
            await release.wait()

    @streaming_action(reads=[], writes=["response"])
    async def stream_act(state: State):
        yield {"response": "done"}, state.update(response="done")

    app = (
        ApplicationBuilder()
        .with_actions(stream_act)
        .with_entrypoint("stream_act")
        .with_hooks(tracker, WaitingPreStartHook())
        .with_identifiers(app_id=app_id)
        .build()
    )

    call = asyncio.create_task(app.astream_result(halt_after=["stream_act"]))
    await asyncio.wait_for(waiting.wait(), timeout=5)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    release.set()

    assert tracker.stream_state == {}
    log_path = os.path.join(tracker.storage_dir, app_id, LocalTrackingClient.LOG_FILENAME)
    with open(log_path, "r") as f:
        types = [json.loads(line)["type"] for line in f]
    assert types.count("begin_stream") == 1
    assert types.count("end_stream") == 1


@pytest.mark.parametrize(
    "input_string, on_windows, expected_result",
    [
        ("Hello-World_123", False, True),
        ("Hello:World_123", False, True),
        ("Hello:World_123", True, False),
        ("Invalid:Chars*", False, False),
        ("Just$ymbols", True, False),
        ("Normal_Text", True, True),
    ],
)
def test__allowed_project_name(input_string, on_windows, expected_result):
    assert _allowed_project_name(input_string, on_windows) == expected_result


class DummyPersister(BaseStatePersister):
    """Dummy persistor."""

    def load(
        self, partition_key: str, app_id: Optional[str], sequence_id: Optional[int] = None, **kwargs
    ) -> Optional[PersistedStateData]:
        return PersistedStateData(
            partition_key="user123",
            app_id="123",
            sequence_id=5,
            position="counter",
            state=State({"count": 5}),
            created_at="",
            status="completed",
        )

    def list_app_ids(self, partition_key: str, **kwargs) -> list[str]:
        return ["123"]

    def save(
        self,
        partition_key: Optional[str],
        app_id: str,
        sequence_id: int,
        position: str,
        state: State,
        status: Literal["completed", "failed"],
        **kwargs,
    ):
        return


def test_persister_tracks_parent(tmpdir):
    result = Result("count").with_name("result")
    old_app_id = "old"
    new_app_id = "new"
    log_dir = os.path.join(tmpdir, "tracking")
    results_dir = os.path.join(log_dir, "test_persister_tracks_parent", new_app_id)
    project_name = "test_persister_tracks_parent"
    app: Application = (
        ApplicationBuilder()
        .with_actions(counter, result)
        .with_transitions(("counter", "result", default))
        .initialize_from(
            DummyPersister(),
            resume_at_next_action=True,
            default_state={},
            default_entrypoint="counter",
            fork_from_app_id=old_app_id,
            fork_from_partition_key="user123",
            fork_from_sequence_id=5,
        )
        .with_identifiers(app_id=new_app_id, partition_key="user123")
        .with_tracker(project=project_name, tracker="local", params={"storage_dir": log_dir})
        .build()
    )
    app.run(halt_after=["result"])
    assert os.path.exists(
        graph_output := os.path.join(results_dir, LocalTrackingClient.METADATA_FILENAME)
    )
    with open(graph_output) as f:
        metadata = json.load(f)
    metadata_parsed = ApplicationMetadataModel.model_validate(metadata)
    assert metadata_parsed.partition_key == "user123"
    assert metadata_parsed.parent_pointer.app_id == old_app_id
    assert metadata_parsed.parent_pointer.sequence_id == 5
    assert metadata_parsed.parent_pointer.partition_key == "user123"


def test_persister_resume_without_fork_has_no_parent(tmpdir):
    """Resuming an app from a persister (no fork) into a tracking directory that has not
    seen it yet must build, and must not record a fork parent."""
    app_id = "123"
    log_dir = os.path.join(tmpdir, "tracking")
    project_name = "test_persister_resume_without_fork_has_no_parent"
    app: Application = (
        ApplicationBuilder()
        .with_actions(counter, Result("count").with_name("result"))
        .with_transitions(("counter", "result", default))
        .initialize_from(
            DummyPersister(),
            resume_at_next_action=True,
            default_state={},
            default_entrypoint="counter",
        )
        .with_identifiers(app_id=app_id, partition_key="user123")
        .with_tracker(project=project_name, tracker="local", params={"storage_dir": log_dir})
        .build()
    )
    assert app.state["count"] == 5
    assert app.parent_pointer is None
    metadata_path = os.path.join(
        log_dir, project_name, app_id, LocalTrackingClient.METADATA_FILENAME
    )
    with open(metadata_path) as f:
        metadata_parsed = ApplicationMetadataModel.model_validate(json.load(f))
    assert metadata_parsed.parent_pointer is None


def test_fork_children_have_correct_partition_key(tmpdir):
    """Tests that children.jsonl in the parent app directory has the correct
    partition_key for the forked child app. Regression test for #518."""
    old_app_id = "parent_app"
    new_app_id = "forked_app"
    partition_key = "user123"
    log_dir = os.path.join(tmpdir, "tracking")
    project_name = "test_fork_children_partition_key"
    tracking_client = LocalTrackingClient(project=project_name, storage_dir=log_dir)

    # Create the parent app first
    parent_app: Application = (
        ApplicationBuilder()
        .with_actions(counter, Result("count").with_name("result"))
        .with_transitions(
            ("counter", "counter", expr("counter < 3")),
            ("counter", "result", default),
        )
        .with_state(counter=0, break_at=-1)
        .with_entrypoint("counter")
        .with_identifiers(app_id=old_app_id, partition_key=partition_key)
        .with_tracker(tracking_client)
        .build()
    )
    parent_app.run(halt_after=["result"])

    # Fork from the parent
    forked_app: Application = (
        ApplicationBuilder()
        .with_actions(counter, Result("count").with_name("result"))
        .with_transitions(
            ("counter", "counter", expr("counter < 5")),
            ("counter", "result", default),
        )
        .initialize_from(
            tracking_client,
            resume_at_next_action=True,
            default_state={"counter": 0, "break_at": -1},
            default_entrypoint="counter",
            fork_from_app_id=old_app_id,
            fork_from_partition_key=partition_key,
            fork_from_sequence_id=2,
        )
        .with_identifiers(app_id=new_app_id, partition_key=partition_key)
        .with_tracker(tracking_client)
        .build()
    )
    forked_app.run(halt_after=["result"])

    # Check children.jsonl in the parent app directory
    children_path = os.path.join(
        log_dir, project_name, old_app_id, LocalTrackingClient.CHILDREN_FILENAME
    )
    assert os.path.exists(children_path), "children.jsonl should exist for the parent app"

    with open(children_path) as f:
        children = [ChildApplicationModel.model_validate(json.loads(line)) for line in f]

    assert len(children) == 1
    child = children[0]
    assert child.child.app_id == new_app_id
    assert (
        child.child.partition_key == partition_key
    ), f"Child partition_key should be '{partition_key}', got '{child.child.partition_key}'"
    assert child.event_type == "fork"


def test_local_backend_reads_utf8_annotations_graph_and_children(tmpdir, monkeypatch):
    # Server backend imports require the tracking-server extra (aiofiles); skip
    # cleanly where it is not installed so this module still collects with only
    # tracking-client present.
    pytest.importorskip("aiofiles")
    # Guard against missed call sites in a host-independent way: a round-trip
    # assertion alone would pass on a UTF-8 default host even if a text open
    # dropped encoding="utf-8". So wrap the backend's aiofiles.open and assert
    # every text-mode (non-binary) open is explicitly UTF-8. Binary opens
    # (log/metadata, mode "rb") are intentionally exempt.
    import burr.tracking.server.backend as backend_module
    from burr.tracking.server.backend import LocalBackend
    from burr.tracking.server.schema import (
        AnnotationCreate,
        AnnotationDataPointer,
        AnnotationObservation,
    )

    real_aiofiles_open = backend_module.aiofiles.open

    def _utf8_guarded_open(file, mode="r", *args, **kwargs):
        if "b" not in mode:
            assert (
                kwargs.get("encoding") == "utf-8"
            ), f"text-mode open of {file} (mode={mode!r}) must pass encoding='utf-8'"
        return real_aiofiles_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(backend_module.aiofiles, "open", _utf8_guarded_open)

    project_name = "test_local_backend_utf8"
    app_id = "app-unicode"
    partition_key = "partici\u00f3n-ni\u00f1a"
    step_name = "an\u00e1lisis caf\u00e9 \u65e5\u672c\u8a9e"
    tag = "ni\u00f1o"
    note = "acci\u00f3n termin\u00f3 con \u00e9xito \u4f60\u597d"
    entrypoint = "inicio-caf\u00e9-\u4e16\u754c"
    child_app_id = "hijo-ni\u00f1o-\u6f22\u5b57"
    child_partition_key = "clave-ni\u00f1a"
    log_dir = os.path.join(tmpdir, "tracking")
    project_dir = os.path.join(log_dir, project_name)
    app_dir = os.path.join(project_dir, app_id)
    os.makedirs(app_dir)

    backend = LocalBackend(path=log_dir)

    annotation = AnnotationCreate(
        span_id="span-1",
        step_name=step_name,
        tags=["revision", tag],
        observations=[
            AnnotationObservation(
                data_fields={"note": note},
                thumbs_up_thumbs_down=True,
                data_pointers=[
                    AnnotationDataPointer(
                        type="state_field",
                        field_name="resultado_final",
                        span_id=None,
                    )
                ],
            )
        ],
    )

    created_annotation = asyncio.run(
        backend.create_annotation(annotation, project_name, partition_key, app_id, 1)
    )
    annotations = asyncio.run(
        backend.get_annotations(project_name, partition_key, app_id, step_sequence_id=1)
    )

    assert created_annotation.step_name == step_name
    assert annotations[0].tags == ["revision", tag]
    assert annotations[0].observations[0].data_fields["note"] == note

    application = ApplicationModel(entrypoint=entrypoint, actions=[], transitions=[])
    child = ChildApplicationModel(
        child=PointerModel(app_id=child_app_id, sequence_id=2, partition_key=child_partition_key),
        event_time=datetime.now(),
        event_type="fork",
        sequence_id=1,
    )

    with open(
        os.path.join(app_dir, LocalTrackingClient.GRAPH_FILENAME), "w", encoding="utf-8"
    ) as f:
        f.write(application.model_dump_json())
    with open(os.path.join(app_dir, LocalTrackingClient.LOG_FILENAME), "w", encoding="utf-8"):
        pass
    with open(
        os.path.join(app_dir, LocalTrackingClient.CHILDREN_FILENAME), "w", encoding="utf-8"
    ) as f:
        f.write(child.model_dump_json() + "\n")

    logs = asyncio.run(backend.get_application_logs(None, project_name, app_id, partition_key))

    assert logs.application.entrypoint == entrypoint
    assert logs.children[0].child.app_id == child_app_id
    assert logs.children[0].child.partition_key == child_partition_key


def test_multi_fork_tracking_client(tmpdir):
    """This is more of an end-to-end test. We should probably break it out
    into smaller tests but the local tracking client being used as a persister is
    a bit of a complex case, and we don't want to get lost in the details.
    """
    common_app_id = uuid.uuid4()
    initial_app_id = f"new_{common_app_id}"
    # newer_app_id = "newer"
    log_dir = os.path.join(tmpdir, "tracking")
    # results_dir = os.path.join(log_dir, "test_persister_tracks_parent", new_app_id)
    project_name = "test_persister_tracks_parent"

    tracking_client = LocalTrackingClient(project=project_name, storage_dir=log_dir)

    class CallTracker(lifecycle.PostRunStepHook):
        def __init__(self):
            self.count = 0

        def post_run_step(self, action: Action, **kwargs):
            if action.name == "counter":
                self.count += 1

    def create_application(
        old_app_id: Optional[str], new_app_id: str, old_sequence_id: Optional[int], max_count: int
    ) -> Tuple[Application, CallTracker]:
        tracker = CallTracker()
        app: Application = (
            ApplicationBuilder()
            .with_actions(counter, Result("count").with_name("result"))
            .with_transitions(
                ("counter", "counter", expr(f"counter < {max_count}")),
                ("counter", "result", default),
            )
            .initialize_from(
                tracking_client,
                resume_at_next_action=True,
                default_state={"counter": 0, "break_at": -1},  # never break
                default_entrypoint="counter",
                fork_from_app_id=old_app_id,
                fork_from_sequence_id=old_sequence_id,
            )
            .with_identifiers(app_id=new_app_id)
            .with_tracker(tracking_client)
            .with_hooks(tracker)
            .build()
        )
        return app, tracker

    # create an initial one
    app_initial, tracker = create_application(None, initial_app_id, None, max_count=10)
    action_, result, state = app_initial.run(halt_after=["result"])  # Run all the way through
    assert state["counter"] == 10  # should have counted to 10
    assert tracker.count == 10  # 10 counts

    # create a new one from position 5

    forked_app_id = f"fork_1_{common_app_id}"
    forked_app_1, tracker = create_application(initial_app_id, forked_app_id, 5, max_count=15)
    assert forked_app_1.sequence_id == 5
    action_, result, state = forked_app_1.run(halt_after=["result"])  # Run all the way through
    assert state["counter"] == 15  # should have counted to 15
    assert tracker.count == 9  # start at 6, go to 15
    assert forked_app_1.parent_pointer.app_id == initial_app_id
    assert forked_app_1.parent_pointer.sequence_id == 5

    forked_forked_app_id = f"fork_2_{common_app_id}"
    forked_app_2, tracker = create_application(
        forked_app_id, forked_forked_app_id, 10, max_count=25
    )
    assert forked_app_2.sequence_id == 10
    action_, result, state = forked_app_2.run(halt_after=["result"])  # Run all the way through
    assert state["counter"] == 25  # should have counted to 15
    assert tracker.count == 14  # start at 11, go to 20

    assert forked_app_2.parent_pointer.app_id == forked_app_id
    assert forked_app_2.parent_pointer.sequence_id == 10

    # fork from latest
    # TODO -- break this up -- this test tests too much at once
    # This is a quick addition to test that forking from sequence_id=None picks up where the last one left off

    forked_forked_forked_app_id = f"fork_3_{common_app_id}"
    forked_app_3, tracker = create_application(
        forked_forked_app_id, forked_forked_forked_app_id, None, max_count=35
    )
    assert (
        forked_app_3.sequence_id == forked_app_2.sequence_id == 25
    )  # this should pick up where the last one left off
    assert forked_app_3.parent_pointer.app_id == forked_forked_app_id


def test_application_tracks_link_to_spawning_parent(tmpdir: str):
    """Tests that we record the parent of the spawned application in the metadata file for the spawned application."""
    app_id = str(uuid.uuid4())
    log_dir = os.path.join(tmpdir, "tracking_parent_test")
    project_name = "test_application_tracks_end_to_end_with_spawning_parent"
    # constructing this will cause the desired side-effect
    sample_application(project_name, log_dir, app_id, spawn_from=(f"spawn_{app_id}", 5))
    results_dir = os.path.join(log_dir, project_name, app_id)
    assert os.path.exists(results_dir)
    assert os.path.exists(
        metadata_output := os.path.join(results_dir, LocalTrackingClient.METADATA_FILENAME)
    )
    with open(metadata_output) as f:
        metadata = json.load(f)
    metadata_parsed = ApplicationMetadataModel.model_validate(metadata)
    assert metadata_parsed.spawning_parent_pointer.app_id == f"spawn_{app_id}"
    assert metadata_parsed.spawning_parent_pointer.sequence_id == 5


def test_application_tracks_link_from_spawning_parent(tmpdir: str):
    """Tests that we record the child in the parent's directory when instantiated."""
    spawning_parent_app_id = str(uuid.uuid4())
    project_name = "test_application_tracks_link_from_spawning_parent"
    log_dir = os.path.join(tmpdir, "tracking_child_test")
    # creates the directory for the parent
    # technically not needed (it'll create an empty directory), but nice to have
    sample_application(project_name, log_dir, spawning_parent_app_id)
    parent_result_dir = os.path.join(log_dir, project_name, spawning_parent_app_id)
    spawned_children = [str(uuid.uuid4()), str(uuid.uuid4())]
    for child_app_id in spawned_children:
        # constructing this will cause the desired side effect -- crating the pointer to the child in the parent's directory
        sample_application(
            project_name, log_dir, child_app_id, spawn_from=(spawning_parent_app_id, 5)
        )
        assert os.path.exists(
            children_output := os.path.join(
                parent_result_dir, LocalTrackingClient.CHILDREN_FILENAME
            )
        )
        with open(children_output) as f:
            children = [json.loads(line) for line in f.readlines()]
    children_parsed = [ChildApplicationModel.model_validate(child) for child in children]
    assert set(child.child.app_id for child in children_parsed) == set(spawned_children)
    assert all(child.event_type == "spawn_start" for child in children_parsed)


def test_that_we_fail_on_non_unicode_characters(tmp_path):
    """This is a test to log expected behavior.

    Right now it is on the developer to ensure that state can be encoded into UTF-8.

    This test is here to capture this assumption.
    """

    @action(reads=["test"], writes=["test"])
    def state_1(state: State) -> State:
        return state.update(test="test")

    @action(reads=["test"], writes=["test"])
    def state_2(state: State) -> State:
        return state.update(test="\ud800")  # Invalid UTF-8 byte sequence

    tracker = LocalTrackingClient(project="test", storage_dir=tmp_path)
    app: Application = (
        ApplicationBuilder()
        .with_actions(state_1, state_2)
        .with_transitions(("state_1", "state_2"), ("state_2", "state_1"))
        .with_tracker(tracker=tracker)
        .initialize_from(
            initializer=tracker,
            resume_at_next_action=False,
            default_entrypoint="state_1",
            default_state={},
        )
        .with_identifiers(app_id="3")
        .build()
    )

    with pytest.raises(ValueError):
        app.run(halt_after=["state_2"])


def test_that_we_can_read_write_local_tracker(tmp_path):
    """Integration like test to ensure we can write and then read what was written"""

    @action(
        reads=[],
        writes=[
            "text",
            "greek",
            "cyrillic",
            "hebrew",
            "arabic",
            "hindi",
            "chinese",
            "japanese",
            "korean",
            "emoji",
        ],
    )
    def state_1(state: State) -> State:
        text = "á, é, í, ó, ú, ñ, ü"
        greek = "α, β, γ, δ"
        cyrillic = "ж, ы, б, ъ"
        hebrew = "א, ב, ג, ד"
        arabic = "خ, د, ذ, ر"
        hindi = "अ, आ, इ, ई"
        chinese = "中, 国, 文"
        japanese = "日, 本, 語"
        korean = "한, 국, 어"
        emoji = "😀, 👍, 🚀, 🌍"
        return state.update(
            text=text,
            greek=greek,
            cyrillic=cyrillic,
            hebrew=hebrew,
            arabic=arabic,
            hindi=hindi,
            chinese=chinese,
            japanese=japanese,
            korean=korean,
            emoji=emoji,
        )

    @action(reads=["text"], writes=["text"])
    def state_2(state: State) -> State:
        return state.update(text="\x9d")  # encode-able UTF-8 sequence

    tracker = LocalTrackingClient(
        project="test",
        storage_dir=tmp_path,
    )

    for i in range(2):
        # reloads from log.jsonl in the second run and errors
        app: Application = (
            ApplicationBuilder()
            .with_actions(state_1, state_2)
            .with_transitions(("state_1", "state_2"), ("state_2", "state_1"))
            .with_tracker(tracker=tracker)
            .initialize_from(
                initializer=tracker,
                resume_at_next_action=False,
                default_entrypoint="state_1",
                default_state={},
            )
            .with_identifiers(app_id="3")
            .build()
        )

        app.run(halt_after=["state_2"])


@pytest.mark.parametrize("sequence_id, expected_n, max_parsed", [(None, 21, 2), (18, 19, 6)])
def test_load_only_parses_log_lines_after_the_requested_step(
    tmp_path, monkeypatch, sequence_id, expected_n, max_parsed
):
    @action(reads=["n"], writes=["n"])
    def increment(state: State) -> State:
        return state.update(n=state["n"] + 1)

    tracker = LocalTrackingClient(project="project", storage_dir=str(tmp_path))
    app = (
        ApplicationBuilder()
        .with_actions(increment)
        .with_transitions(("increment", "increment", expr("n < 21")))
        .with_entrypoint("increment")
        .with_state(n=0)
        .with_identifiers(app_id="app")
        .with_tracker(tracker)
        .build()
    )
    for _ in range(21):
        app.step()

    parsed = []
    loads = json.loads
    monkeypatch.setattr(
        "burr.tracking.client.json.loads", lambda line: parsed.append(line) or loads(line)
    )
    loaded = tracker.load(partition_key=None, app_id="app", sequence_id=sequence_id)

    assert loaded["state"]["n"] == expected_n
    assert loaded["sequence_id"] == expected_n - 1
    assert len(parsed) <= max_parsed


def test_load_uses_the_last_entry_with_the_requested_sequence_id(tmp_path):
    app_dir = tmp_path / "project" / "app"
    app_dir.mkdir(parents=True)
    entries = [
        dict(type="end_entry", sequence_id=i, action="a", state={"n": n}, exception=None)
        for n, i in enumerate([0, 1, 1, 2])
    ]
    log = "".join(json.dumps(entry) + "\n" for entry in entries)
    (app_dir / "log.jsonl").write_text(log, encoding="utf-8")

    tracker = LocalTrackingClient(project="project", storage_dir=str(tmp_path))
    loaded = tracker.load(partition_key=None, app_id="app", sequence_id=1)

    assert loaded["state"]["n"] == 2


def test_local_tracking_client_copy():
    """Tests tracking client .copy() method for serialization/parallelism.
    Internal-facing contracts but we want coverage here."""
    tracking_client = LocalTrackingClient("foo", "storage_dir", serde_kwargs={"foo": "bar"})
    copy = tracking_client.copy()
    assert copy.project_id == tracking_client.project_id
    assert copy.serde_kwargs == tracking_client.serde_kwargs
    assert copy.storage_dir == tracking_client.storage_dir

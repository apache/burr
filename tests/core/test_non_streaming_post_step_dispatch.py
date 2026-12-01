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
"""F3: a non-streaming step must be reported to post_run_step exactly once."""
from typing import List, Optional

import pytest

from burr.core import ApplicationBuilder, State, action
from burr.core.persistence import InMemoryPersister, PersisterHook
from burr.lifecycle.base import PostRunStepHook, PostRunStepHookAsync


class HookError(Exception):
    pass


class ActionError(Exception):
    pass


class CountingHook(PostRunStepHook):
    def __init__(self, raises: Optional[BaseException] = None, once: bool = False) -> None:
        self.raises = raises
        self.once = once
        self.exceptions: List[Optional[str]] = []
        self.calls = 0
        self.identity: List[Optional[int]] = []

    def post_run_step(self, *, exception=None, **kwargs):
        self.calls += 1
        self.exceptions.append(type(exception).__name__ if exception is not None else None)
        self.identity.append(id(exception) if exception is not None else None)
        if self.raises is not None and (not self.once or self.calls == 1):
            raise self.raises


class CountingHookAsync(PostRunStepHookAsync):
    def __init__(self, raises: Optional[BaseException] = None) -> None:
        self.raises = raises
        self.exceptions: List[Optional[str]] = []
        self.calls = 0

    async def post_run_step(self, *, exception=None, **kwargs):
        self.calls += 1
        self.exceptions.append(type(exception).__name__ if exception is not None else None)
        if self.raises is not None:
            raise self.raises


class RecordingPersister(InMemoryPersister):
    def __init__(self) -> None:
        super().__init__()
        self.saves: List[dict] = []

    def save(self, partition_key, app_id, sequence_id, position, state, status, **kwargs):
        self.saves.append(
            {
                "sequence_id": sequence_id,
                "status": status,
                "state": dict(state.get_all()),
            }
        )
        return super().save(
            partition_key=partition_key,
            app_id=app_id,
            sequence_id=sequence_id,
            position=position,
            state=state,
            status=status,
            **kwargs,
        )


@action(reads=[], writes=["x"])
def increment(state: State) -> State:
    return state.update(x=state.get("x", 0) + 1)


@action(reads=[], writes=["x"])
async def increment_async(state: State) -> State:
    return state.update(x=state.get("x", 0) + 1)


@action(reads=[], writes=["x"])
def boom(state: State) -> State:
    raise ActionError("action exploded")


def build(act, hooks, persister=None):
    builder = ApplicationBuilder().with_actions(a=act).with_entrypoint("a").with_hooks(*hooks)
    if persister is not None:
        builder = builder.with_state_persister(persister)
    return builder.build()


def test_sync_hook_failure_reports_step_once():
    exc = HookError("hook exploded")
    hook = CountingHook(raises=exc)
    app = build(increment, [hook])
    with pytest.raises(HookError) as caught:
        app.stream_result(halt_after=["a"])
    assert hook.calls == 1
    assert hook.exceptions == [None]
    assert caught.value is exc


@pytest.mark.parametrize("persister_first", [False, True])
def test_sync_hook_failure_keeps_committed_state(persister_first):
    """A hook failure must not undo the committed state or add a second report.

    ``LifecycleAdapterSet.call_all_lifecycle_hooks_sync`` fans out serially in
    registration order. A persister registered before the failing hook is called
    once and records ``completed``; one registered after it is skipped. Both are
    the existing fan-out contract, not a F3 behavior change.
    """
    action_calls = []

    @action(reads=[], writes=["x"])
    def counted(state: State) -> State:
        action_calls.append(dict(state.get_all()))
        return state.update(x=state.get("x", 0) + 1)

    exc = HookError("hook exploded")
    hook = CountingHook(raises=exc)
    persister = RecordingPersister()
    builder = ApplicationBuilder().with_actions(a=counted).with_entrypoint("a")
    if persister_first:
        builder = builder.with_hooks(PersisterHook(persister), hook)
    else:
        builder = builder.with_hooks(hook).with_state_persister(persister)
    app = builder.build()

    with pytest.raises(HookError) as caught:
        app.stream_result(halt_after=["a"])

    assert caught.value is exc
    assert len(action_calls) == 1, "the action must run exactly once"
    assert app.state["x"] == 1, "the successful state update must remain committed"
    assert hook.calls == 1, "no second false failed report"
    assert hook.exceptions == [None], "the single report must be the successful step"
    if persister_first:
        assert persister.saves == [
            {
                "sequence_id": 0,
                "status": "completed",
                "state": {"__SEQUENCE_ID": 0, "x": 1, "__PRIOR_STEP": "a"},
            }
        ], "the persister before the failing hook saves the committed state once"
    else:
        assert (
            persister.saves == []
        ), "a persister after the failing hook is skipped by serial fan-out"


def test_async_entry_sync_action_hook_failure_reports_once():
    exc = HookError("async entry hook exploded")
    hook = CountingHook(raises=exc)
    app = build(increment, [hook])
    with pytest.raises(HookError) as caught:
        import asyncio

        asyncio.run(app.astream_result(halt_after=["a"]))
    assert hook.calls == 1
    assert caught.value is exc


async def test_async_entry_async_action_async_hook_failure_keeps_exception():
    """Without a stateful tracker, the hook's own error reaches the caller.

    With a real LocalTrackingClient, an independent upstream #999/#1000 defect
    can still replace it via post_end_stream; that configuration is outside the
    scope of this tracker-free unit test.
    """
    exc = HookError("async hook exploded")
    hook = CountingHookAsync(raises=exc)
    app = build(increment_async, [hook])
    with pytest.raises(HookError) as caught:
        await app.astream_result(halt_after=["a"])
    assert hook.calls == 1
    assert caught.value is exc


def test_real_action_failure_still_reported_once():
    hook = CountingHook()
    app = build(boom, [hook])
    with pytest.raises(ActionError):
        app.stream_result(halt_after=["a"])
    assert hook.calls == 1
    assert hook.exceptions == ["ActionError"]


def test_second_invocation_after_hook_failure_is_not_suppressed():
    """A failed post-step hook must not suppress the next legal step.

    Execute-call pre/post pairing on the failing step is already pinned by the
    permanent tests in ``tests/core/test_application.py``; this test records the
    observable state/sequence/call-count consequences specific to F3.
    """
    action_calls = []

    @action(reads=[], writes=["x"])
    def counted(state: State) -> State:
        action_calls.append(dict(state.get_all()))
        return state.update(x=state.get("x", 0) + 1)

    exc = HookError("first only")
    hook = CountingHook(raises=exc, once=True)
    app = (
        ApplicationBuilder()
        .with_actions(a=counted, b=counted)
        .with_transitions(("a", "b"))
        .with_entrypoint("a")
        .with_hooks(hook)
        .build()
    )
    with pytest.raises(HookError) as caught:
        app.stream_result(halt_after=["a"])
    assert caught.value is exc
    assert app.state["__SEQUENCE_ID"] == 0
    assert app.state["x"] == 1

    _, container = app.stream_result(halt_after=["b"])
    results = list(container)
    assert results == [], "the non-streaming container is empty"
    assert app.state["__SEQUENCE_ID"] == 1, "sequence ids must be continuous"
    assert app.state["x"] == 2, "the second action's state update must be committed"
    assert len(action_calls) == 2
    assert action_calls[0].get("x", 0) == 0, "first action saw the initial state"
    assert action_calls[1]["x"] == 1, "second action saw the first action's committed state"
    assert hook.calls == 2, "one report for each of the two steps"
    assert hook.exceptions == [None, None]
    assert hook.identity == [None, None]

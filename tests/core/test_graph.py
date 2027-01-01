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

from typing import Callable

import pytest

from burr.core import Action, Condition, Result, State, default, when
from burr.core.graph import GraphBuilder, _validate_actions, _validate_transitions


# TODO -- share versions among tests, this is duplicated in test_application.py
class PassedInAction(Action):
    def __init__(
        self,
        reads: list[str],
        writes: list[str],
        fn: Callable[..., dict],
        update_fn: Callable[[dict, State], State],
        inputs: list[str],
        tags: list[str] = None,
    ):
        super(PassedInAction, self).__init__()
        self._reads = reads
        self._writes = writes
        self._fn = fn
        self._update_fn = update_fn
        self._inputs = inputs
        self._tags = tags

    def run(self, state: State, **run_kwargs) -> dict:
        return self._fn(state, **run_kwargs)

    @property
    def inputs(self) -> list[str]:
        return self._inputs

    def update(self, result: dict, state: State) -> State:
        return self._update_fn(result, state)

    @property
    def reads(self) -> list[str]:
        return self._reads

    @property
    def writes(self) -> list[str]:
        return self._writes

    @property
    def tags(self) -> list[str]:
        return self._tags or []


def test__validate_transitions_correct():
    _validate_transitions(
        [("counter", "counter", Condition.expr("count < 10")), ("counter", "result", default)],
        {"counter", "result"},
    )


def test__validate_transitions_missing_action():
    with pytest.raises(ValueError, match="not found"):
        _validate_transitions(
            [
                ("counter", "counter", Condition.expr("count < 10")),
                ("counter", "result", default),
            ],
            {"counter"},
        )


def test__validate_transitions_redundant_transition():
    with pytest.raises(ValueError, match="redundant"):
        _validate_transitions(
            [
                ("counter", "counter", Condition.expr("count < 10")),
                ("counter", "result", default),
                ("counter", "counter", default),  # this is unreachable as we already have a default
            ],
            {"counter", "result"},
        )


def test__validate_actions_valid():
    _validate_actions([Result("test")])


def test__validate_actions_empty():
    with pytest.raises(ValueError, match="at least one"):
        _validate_actions([])


def test__validate_actions_duplicated():
    with pytest.raises(ValueError, match="duplicated"):
        _validate_actions([Result("test"), Result("test")])


base_counter_action = PassedInAction(
    reads=["count"],
    writes=["count"],
    fn=lambda state: {"count": state.get("count", 0) + 1},
    update_fn=lambda result, state: state.update(**result),
    inputs=[],
    tags=["tag1", "tag2"],
)


def test_graph_builder_builds():
    graph = (
        GraphBuilder()
        .with_actions(counter=base_counter_action, result=Result("count"))
        .with_transitions(
            ("counter", "counter", Condition.expr("count < 10")), ("counter", "result")
        )
        .build()
    )
    assert len(graph.actions) == 2
    assert len(graph.transitions) == 2


def test_graph_builder_with_graph():
    graph1 = (
        GraphBuilder()
        .with_actions(counter=base_counter_action)
        .with_transitions(("counter", "counter", Condition.expr("count < 10")))
        .build()
    )
    graph2 = (
        GraphBuilder()
        .with_actions(counter2=base_counter_action)
        .with_transitions(("counter2", "counter2", Condition.expr("count < 20")))
        .build()
    )
    graph = (
        GraphBuilder()
        .with_graph(graph1)
        .with_graph(graph2)
        .with_actions(result=Result("count"))
        .with_transitions(
            ("counter", "counter2"),
            ("counter2", "result"),
        )
    )
    assert len(graph.actions) == 3
    assert len(graph.transitions) == 4


def test_graph_builder_get_next_node():
    graph = (
        GraphBuilder()
        .with_actions(counter=base_counter_action, result=Result("count"))
        .with_transitions(
            ("counter", "counter", Condition.expr("count < 10")), ("counter", "result")
        )
        .build()
    )
    assert len(graph.actions) == 2
    assert len(graph.transitions) == 2
    assert graph.get_next_node(None, State({"count": 0}), entrypoint="counter").name == "counter"


def test_graph_validate_valid():
    graph = (
        GraphBuilder()
        .with_actions(counter=base_counter_action, result=Result("count"))
        .with_transitions(
            ("counter", "counter", Condition.expr("count < 10")), ("counter", "result")
        )
        .build()
    )
    assert graph.validate() == []


def test_graph_validate_reports_unset_action_read():
    reads_unset = PassedInAction(
        reads=["count", "never_set"],
        writes=["count"],
        fn=lambda state: {"count": state["count"] + 1},
        update_fn=lambda result, state: state.update(**result),
        inputs=[],
    )
    graph = (
        GraphBuilder()
        .with_actions(counter=reads_unset)
        .with_transitions(("counter", "counter"))
        .build()
    )
    problems = graph.validate()
    assert len(problems) == 1
    assert "`counter`" in problems[0]
    assert "['never_set']" in problems[0]


def test_graph_validate_reports_unset_condition_key():
    graph = (
        GraphBuilder()
        .with_actions(counter=base_counter_action, result=Result("count"))
        .with_transitions(
            ("counter", "counter", Condition.expr("limit > count")), ("counter", "result")
        )
        .build()
    )
    problems = graph.validate()
    assert len(problems) == 1
    assert "`counter` -> `counter`" in problems[0]
    assert "['limit']" in problems[0]


def test_graph_validate_accepts_initial_state_keys():
    graph = (
        GraphBuilder()
        .with_actions(counter=base_counter_action, result=Result("count"))
        .with_transitions(
            ("counter", "counter", Condition.expr("limit > count")), ("counter", "result")
        )
        .build()
    )
    assert graph.validate(initial_state_keys=["limit"]) == []


def test_graph_validate_skips_internal_keys():
    reads_internal = PassedInAction(
        reads=["__PRIOR_STEP"],
        writes=[],
        fn=lambda state: {},
        update_fn=lambda result, state: state,
        inputs=[],
    )
    graph = (
        GraphBuilder().with_actions(noop=reads_internal).with_transitions(("noop", "noop")).build()
    )
    assert graph.validate() == []


def test_get_actions_by_tag():
    action_with_tags = PassedInAction(
        reads=["count"],
        writes=["count"],
        fn=lambda state: {"count": state.get("count", 0) + 1},
        update_fn=lambda result, state: state.update(**result),
        inputs=[],
        tags=["tag1", "tag2"],
    )

    action_with_tags_2 = PassedInAction(
        reads=["count"],
        writes=["count"],
        fn=lambda state: {"count": state.get("count", 0) + 1},
        update_fn=lambda result, state: state.update(**result),
        inputs=[],
        tags=["tag1", "tag3"],
    )
    graph = (
        GraphBuilder()
        .with_actions(counter1=action_with_tags, counter2=action_with_tags_2)
        .with_transitions(("counter1", "counter2"))
        .with_transitions(("counter2", "counter1"))
        .build()
    )
    # tag1 is in both actions, tag2 is in one, tag3 is in one
    assert len(graph.get_actions_by_tag("tag1")) == 2
    assert len(graph.get_actions_by_tag("tag2")) == 1
    assert len(graph.get_actions_by_tag("tag3")) == 1
    with pytest.raises(ValueError, match="not found"):
        graph.get_actions_by_tag("tag4")


def test_graph_builder_reuse_does_not_mutate_built_graph():
    builder = GraphBuilder().with_actions(first=Result("value"))
    old_graph = builder.build()
    builder.with_actions(second=Result("value")).with_transitions(("first", "second"))
    new_graph = builder.build()

    assert [action.name for action in old_graph.actions] == ["first"]
    assert old_graph.transitions == []
    with pytest.raises(ValueError, match="not found"):
        old_graph.get_action("second")
    assert [action.name for action in new_graph.actions] == ["first", "second"]
    assert new_graph.get_action("second").name == "second"


def _routing_graph():
    return (
        GraphBuilder()
        .with_actions(
            start=base_counter_action,
            small=Result("count"),
            big=Result("count"),
            fallback=Result("count"),
        )
        .with_transitions(
            ("start", "small", Condition.expr("count < 10")),
            ("start", "big", Condition.expr("count >= 5")),
            ("start", "fallback"),
        )
        .build()
    )


def test_evaluate_transitions_first_match_wins():
    graph = _routing_graph()
    evaluations = graph.evaluate_transitions("start", State({"count": 7}))
    assert [(e.to_action, e.result, e.selected) for e in evaluations] == [
        ("small", True, True),
        ("big", True, False),
        ("fallback", True, False),
    ]
    assert evaluations[0].from_action == "start"
    assert evaluations[0].condition == "count < 10"
    assert evaluations[0].is_default is False
    assert evaluations[2].condition == "default"
    assert evaluations[2].is_default is True
    # The selected evaluation agrees with the runtime selection path
    selected = [e for e in evaluations if e.selected]
    assert len(selected) == 1
    assert graph.get_next_node("start", State({"count": 7}), "start").name == selected[0].to_action


def test_evaluate_transitions_default_fallback():
    graph_no_default_match = (
        GraphBuilder()
        .with_actions(start=base_counter_action, big=Result("count"), fallback=Result("count"))
        .with_transitions(
            ("start", "big", Condition.expr("count >= 5")),
            ("start", "fallback"),
        )
        .build()
    )
    evaluations = graph_no_default_match.evaluate_transitions("start", State({"count": 3}))
    assert [(e.to_action, e.result, e.selected, e.is_default) for e in evaluations] == [
        ("big", False, False, False),
        ("fallback", True, True, True),
    ]


def test_evaluate_transitions_no_match():
    graph = (
        GraphBuilder()
        .with_actions(start=base_counter_action, big=Result("count"))
        .with_transitions(("start", "big", Condition.expr("count >= 5")))
        .build()
    )
    evaluations = graph.evaluate_transitions("start", State({"count": 3}))
    assert [(e.to_action, e.result, e.selected) for e in evaluations] == [("big", False, False)]
    assert graph.get_next_node("start", State({"count": 3}), "start") is None


@pytest.mark.parametrize("make_condition", [Condition.expr, Condition.safe_expr])
def test_evaluate_transitions_predicate_named_default_is_not_default(make_condition):
    # A predicate whose expression happens to be "default" reads a state key
    # named "default"; it is not the built-in unconditional fallback.
    graph = (
        GraphBuilder()
        .with_actions(start=base_counter_action, big=Result("count"))
        .with_transitions(("start", "big", make_condition("default")))
        .build()
    )
    (evaluation,) = graph.evaluate_transitions("start", State({"count": 1, "default": False}))
    assert evaluation.condition == "default"
    assert evaluation.result is False
    assert evaluation.selected is False
    assert evaluation.is_default is False


def test_evaluate_transitions_no_outgoing_and_unknown_action():
    graph = _routing_graph()
    assert graph.evaluate_transitions("small", State({"count": 1})) == []
    with pytest.raises(ValueError, match="not found"):
        graph.evaluate_transitions("nope", State({"count": 1}))


def test_evaluate_transitions_error_in_later_condition_is_reported_not_raised():
    # The first condition matches, so at runtime the second condition --
    # which reads a key missing from the state -- is never evaluated and
    # the application runs fine. evaluate_transitions checks every edge,
    # so the error must be reported on that edge instead of raised, and
    # must not hide the selected transition.
    graph = (
        GraphBuilder()
        .with_actions(check=Result("done"), finish=Result("done"), retry=Result("done"))
        .with_transitions(
            ("check", "finish", when(done=True)),
            ("check", "retry", Condition.expr("score < 3")),
        )
        .build()
    )
    evaluations = graph.evaluate_transitions("check", State({"done": True}))
    assert [(e.to_action, e.result, e.selected) for e in evaluations] == [
        ("finish", True, True),
        ("retry", None, False),
    ]
    assert evaluations[0].error is None
    assert evaluations[1].error is not None
    assert "score" in evaluations[1].error
    # The selected evaluation still agrees with the runtime selection path
    assert graph.get_next_node("check", State({"done": True}), "check").name == "finish"


def test_evaluate_transitions_error_before_any_match_selects_nothing():
    # When the erroring condition comes first, the application would raise
    # there at runtime rather than take a later transition, so no edge is
    # selected -- but every edge is still reported.
    graph = (
        GraphBuilder()
        .with_actions(check=Result("done"), finish=Result("done"), retry=Result("done"))
        .with_transitions(
            ("check", "retry", Condition.expr("score < 3")),
            ("check", "finish", when(done=True)),
        )
        .build()
    )
    evaluations = graph.evaluate_transitions("check", State({"done": True}))
    assert [(e.to_action, e.result, e.selected) for e in evaluations] == [
        ("retry", None, False),
        ("finish", True, False),
    ]
    assert evaluations[0].error is not None
    assert "score" in evaluations[0].error
    assert evaluations[1].error is None
    assert not any(e.selected for e in evaluations)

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

import pytest

from burr.core import Condition, Result, State, expr
from burr.core.application import ApplicationBuilder


@pytest.mark.parametrize(
    "expression, values, reads, expected",
    [
        (
            "any(call['name'] == 'search' for call in tool_calls)",
            {"tool_calls": [{"name": "search"}]},
            {"tool_calls"},
            True,
        ),
        (
            "any(call['name'] == 'search' for call in tool_calls)",
            {"tool_calls": []},
            {"tool_calls"},
            False,
        ),
        (
            "[score for score in scores if score > minimum] == [3]",
            {"scores": [1, 3], "minimum": 2},
            {"scores", "minimum"},
            True,
        ),
        ("[x for x in x] == [1, 2]", {"x": [1, 2]}, {"x"}, True),
        (
            "[x for x in rows] + [x for y in rows] == [1, 2, 9, 9]",
            {"rows": [1, 2], "x": 9},
            {"rows", "x"},
            True,
        ),
        (
            "any(score > minimum for group in groups for score in group)",
            {"groups": [[1], [3]], "minimum": 2},
            {"groups", "minimum"},
            True,
        ),
        (
            "[[x for x in group if x > minimum] for group in groups] == [[3]]",
            {"groups": [[1, 3]], "minimum": 2},
            {"groups", "minimum"},
            True,
        ),
        (
            "{name: score for name, score in pairs if score > minimum} == {'search': 3}",
            {"pairs": [("search", 3), ("skip", 1)], "minimum": 2},
            {"pairs", "minimum"},
            True,
        ),
        (
            "{name for name, score in pairs if score > minimum} == {'search'}",
            {"pairs": [("search", 3), ("skip", 1)], "minimum": 2},
            {"pairs", "minimum"},
            True,
        ),
        (
            "any(id in allowed_ids for id in candidate_ids)",
            {"allowed_ids": [1], "candidate_ids": [1, 2]},
            {"allowed_ids", "candidate_ids"},
            True,
        ),
        (
            "any((lambda value=call['name']: value == wanted)() for call in tool_calls)",
            {"tool_calls": [{"name": "search"}], "wanted": "search"},
            {"tool_calls", "wanted"},
            True,
        ),
        (
            "(lambda group: any(score > minimum for score in group))(scores)",
            {"scores": [1, 3], "minimum": 2},
            {"scores", "minimum"},
            True,
        ),
    ],
)
def test_expr_comprehension_scopes(expression, values, reads, expected):
    state = State(values)
    condition = expr(expression)

    assert set(condition.reads) == reads
    assert condition.run(state) == {Condition.KEY: expected}
    assert state.get_all() == values
    assert "__builtins__" not in state


def test_expr_comprehension_requires_external_state():
    condition = expr("any(score > minimum for score in scores)")

    with pytest.raises(ValueError, match="minimum"):
        condition.run(State({"scores": [3]}))


def test_expr_comprehension_subscript_target_reads_state():
    condition = expr("[values[0] for values[0] in candidates] == [3]")
    state = State({"values": [0], "candidates": [3]})

    assert set(condition.reads) == {"values", "candidates"}
    assert condition.run(state) == {Condition.KEY: True}
    assert state["values"] == [3]

    with pytest.raises(ValueError, match="values"):
        condition.run(State({"candidates": [3]}))


def test_expr_comprehension_routes_application():
    app = (
        ApplicationBuilder()
        .with_actions(start=Result("tool_calls"), search=Result("tool_calls"))
        .with_state(tool_calls=[{"name": "search"}])
        .with_transitions(
            ("start", "search", expr("any(call['name'] == 'search' for call in tool_calls)"))
        )
        .with_entrypoint("start")
        .build(validate=True)
    )

    action, result, state = app.run(halt_after=["search"])

    assert action.name == "search"
    assert result == {"tool_calls": [{"name": "search"}]}
    assert state["tool_calls"] == result["tool_calls"]

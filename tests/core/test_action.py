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
import time
from typing import AsyncGenerator, Generator, Optional, Tuple, cast

import pytest

from burr.core import State
from burr.core.action import (
    Action,
    AsyncStreamingAction,
    AsyncStreamingResultContainer,
    Condition,
    Function,
    Input,
    Result,
    SingleStepAction,
    SingleStepStreamingAction,
    StreamingAction,
    StreamingResultContainer,
    action,
    create_action,
    default,
    derive_inputs_from_fn,
    streaming_action,
    type_eraser,
)


def test_is_async_true():
    class AsyncFunction(Function):
        @property
        def inputs(self) -> list[str]:
            return []

        @property
        def reads(self) -> list[str]:
            return []

        async def run(self, state: State, **run_kwargs) -> dict:
            return {}

    func = AsyncFunction()
    assert func.is_async()


def test_is_async_false():
    class SyncFunction(Function):
        def reads(self) -> list[str]:
            return []

        def run(self, state: State, **run_kwargs) -> dict:
            return {}

    func = SyncFunction()
    assert not func.is_async()


class BasicAction(Action):
    @property
    def reads(self) -> list[str]:
        return ["input_variable"]

    def run(self, state: State) -> dict:
        return {"output_variable": state["input_variable"]}

    @property
    def writes(self) -> list[str]:
        return ["output_variable"]

    def update(self, result: dict, state: State) -> State:
        return state.update(**result)

    @property
    def tags(self) -> list[str]:
        return ["tag1", "tag2"]


def test_with_name():
    action = BasicAction()
    assert action.name is None  # Nothing set initially
    with_name = action.with_name("my_action")
    assert with_name.name == "my_action"  # Name set on copy
    assert with_name.reads == action.reads
    assert with_name.writes == action.writes
    assert with_name.tags == action.tags


def test_condition():
    cond = Condition(["foo"], lambda state: state["foo"] == "bar", name="foo")
    assert cond.name == "foo"
    assert cond.reads == ["foo"]
    assert cond.run(State({"foo": "bar"})) == {Condition.KEY: True}
    assert cond.run(State({"foo": "baz"})) == {Condition.KEY: False}


def test_condition_when():
    cond = Condition.when(foo="bar")
    assert cond.name == "foo=bar"
    assert cond.reads == ["foo"]
    assert cond.run(State({"foo": "bar"})) == {Condition.KEY: True}
    assert cond.run(State({"foo": "baz"})) == {Condition.KEY: False}


def test_condition_when_complex():
    cond = Condition.when(foo="bar", baz="qux")
    assert cond.name == "baz=qux, foo=bar"
    assert sorted(cond.reads) == ["baz", "foo"]
    assert cond.run(State({"foo": "bar", "baz": "qux"})) == {Condition.KEY: True}
    assert cond.run(State({"foo": "baz", "baz": "qux"})) == {Condition.KEY: False}
    assert cond.run(State({"foo": "bar", "baz": "corge"})) == {Condition.KEY: False}
    assert cond.run(State({"foo": "baz", "baz": "corge"})) == {Condition.KEY: False}


# --- when() operator tests ---


@pytest.mark.parametrize(
    "kwargs,state_dict,expected",
    [
        # __eq (explicit equality)
        ({"age__eq": 18}, {"age": 18}, True),
        ({"age__eq": 18}, {"age": 19}, False),
        # __ne (not equal)
        ({"age__ne": 0}, {"age": 5}, True),
        ({"age__ne": 0}, {"age": 0}, False),
        # __gt (greater than)
        ({"age__gt": 18}, {"age": 19}, True),
        ({"age__gt": 18}, {"age": 18}, False),
        ({"age__gt": 18}, {"age": 17}, False),
        # __gte (greater than or equal)
        ({"age__gte": 18}, {"age": 19}, True),
        ({"age__gte": 18}, {"age": 18}, True),
        ({"age__gte": 18}, {"age": 17}, False),
        # __lt (less than)
        ({"age__lt": 18}, {"age": 17}, True),
        ({"age__lt": 18}, {"age": 18}, False),
        ({"age__lt": 18}, {"age": 19}, False),
        # __lte (less than or equal)
        ({"age__lte": 18}, {"age": 17}, True),
        ({"age__lte": 18}, {"age": 18}, True),
        ({"age__lte": 18}, {"age": 19}, False),
        # __in (membership)
        ({"status__in": ["active", "pending"]}, {"status": "active"}, True),
        ({"status__in": ["active", "pending"]}, {"status": "pending"}, True),
        ({"status__in": ["active", "pending"]}, {"status": "banned"}, False),
        # __notin (not in)
        ({"status__notin": ["banned", "suspended"]}, {"status": "active"}, True),
        ({"status__notin": ["banned", "suspended"]}, {"status": "banned"}, False),
        # __contains (collection contains value)
        ({"tags__contains": "python"}, {"tags": ["python", "java"]}, True),
        ({"tags__contains": "go"}, {"tags": ["python", "java"]}, False),
        ({"text__contains": "hello"}, {"text": "say hello world"}, True),
        ({"text__contains": "goodbye"}, {"text": "say hello world"}, False),
        # __is (identity)
        ({"value__is": None}, {"value": None}, True),
        ({"value__is": None}, {"value": 0}, False),
        ({"value__is": True}, {"value": True}, True),
        ({"value__is": True}, {"value": 1}, False),
        # __isnot (not identity)
        ({"value__isnot": None}, {"value": "hello"}, True),
        ({"value__isnot": None}, {"value": None}, False),
    ],
    ids=[
        "eq-match",
        "eq-no-match",
        "ne-different",
        "ne-same",
        "gt-above",
        "gt-equal",
        "gt-below",
        "gte-above",
        "gte-equal",
        "gte-below",
        "lt-below",
        "lt-equal",
        "lt-above",
        "lte-below",
        "lte-equal",
        "lte-above",
        "in-first",
        "in-second",
        "in-missing",
        "notin-absent",
        "notin-present",
        "contains-list-match",
        "contains-list-no-match",
        "contains-str-match",
        "contains-str-no-match",
        "is-none-match",
        "is-none-no-match",
        "is-true-match",
        "is-true-not-identical",
        "isnot-not-none",
        "isnot-is-none",
    ],
)
def test_condition_when_operators(kwargs, state_dict, expected):
    cond = Condition.when(**kwargs)
    assert cond.run(State(state_dict)) == {Condition.KEY: expected}


@pytest.mark.parametrize(
    "kwargs,expected_reads",
    [
        ({"age__gte": 18}, ["age"]),
        ({"status__in": ["a"]}, ["status"]),
        ({"tags__contains": "x"}, ["tags"]),
        ({"age__gte": 18, "status": "active"}, ["age", "status"]),
        # same key with different operators
        ({"age__gte": 10, "age__lt": 20}, ["age"]),
    ],
    ids=["gte", "in", "contains", "mixed", "same-key-two-ops"],
)
def test_condition_when_operators_reads(kwargs, expected_reads):
    cond = Condition.when(**kwargs)
    assert sorted(cond.reads) == sorted(expected_reads)


@pytest.mark.parametrize(
    "kwargs,expected_name",
    [
        ({"age__gte": 18}, "age>=18"),
        ({"age__lt": 5}, "age<5"),
        ({"age__ne": 0}, "age!=0"),
        ({"status__in": ["a", "b"]}, "status in ['a', 'b']"),
        ({"status__notin": ["x"]}, "status not in ['x']"),
        ({"tags__contains": "py"}, "tags contains 'py'"),
        ({"value__is": None}, "value is None"),
        ({"value__isnot": None}, "value is not None"),
        # plain equality still uses old format
        ({"foo": "bar"}, "foo=bar"),
        ({"foo": "bar", "baz": "qux"}, "baz=qux, foo=bar"),
    ],
    ids=["gte", "lt", "ne", "in", "notin", "contains", "is", "isnot", "plain-eq", "plain-multi"],
)
def test_condition_when_operators_name(kwargs, expected_name):
    cond = Condition.when(**kwargs)
    assert cond.name == expected_name


def test_condition_when_operators_combined():
    """Test multiple operators ANDed together."""
    cond = Condition.when(age__gte=18, status="active", score__lt=100)
    assert cond.run(State({"age": 20, "status": "active", "score": 50})) == {Condition.KEY: True}
    assert cond.run(State({"age": 17, "status": "active", "score": 50})) == {Condition.KEY: False}
    assert cond.run(State({"age": 20, "status": "inactive", "score": 50})) == {Condition.KEY: False}
    assert cond.run(State({"age": 20, "status": "active", "score": 100})) == {Condition.KEY: False}


def test_condition_when_operators_with_invert():
    """Ensure operator-based conditions work with ~ (invert)."""
    cond = ~Condition.when(age__gte=18)
    assert cond.run(State({"age": 17})) == {Condition.KEY: True}
    assert cond.run(State({"age": 18})) == {Condition.KEY: False}


def test_condition_when_operators_with_or():
    """Ensure operator-based conditions work with | (or)."""
    cond = Condition.when(age__lt=13) | Condition.when(age__gte=65)
    assert cond.run(State({"age": 10})) == {Condition.KEY: True}
    assert cond.run(State({"age": 70})) == {Condition.KEY: True}
    assert cond.run(State({"age": 30})) == {Condition.KEY: False}


def test_condition_when_operators_with_and():
    """Ensure operator-based conditions work with & (and)."""
    cond = Condition.when(age__gte=18) & Condition.when(age__lt=65)
    assert cond.run(State({"age": 30})) == {Condition.KEY: True}
    assert cond.run(State({"age": 17})) == {Condition.KEY: False}
    assert cond.run(State({"age": 65})) == {Condition.KEY: False}


def test_condition_when_invalid_key():
    """Empty state key before operator suffix should raise."""
    with pytest.raises(ValueError, match="no state key"):
        Condition.when(__gte=18)


def test_condition_default():
    cond = default
    assert cond.name == "default"
    assert cond.reads == []
    assert cond.run(State({"foo": "bar"})) == {Condition.KEY: True}


def test_condition_expr():
    cond = Condition.expr("foo == 'bar'")
    assert cond.name == "foo == 'bar'"
    assert cond.reads == ["foo"]
    assert cond.run(State({"foo": "bar"})) == {Condition.KEY: True}
    assert cond.run(State({"foo": "baz"})) == {Condition.KEY: False}


def test_condition_expr_complex():
    cond = Condition.expr("foo == 'bar' and len(baz) == 3")
    assert cond.name == "foo == 'bar' and len(baz) == 3"
    assert sorted(cond.reads) == ["baz", "foo"]
    assert cond.run(State({"foo": "bar", "baz": "qux"})) == {Condition.KEY: True}
    assert cond.run(State({"foo": "baz", "baz": "qux"})) == {Condition.KEY: False}
    assert cond.run(State({"foo": "bar", "baz": "corge"})) == {Condition.KEY: False}
    assert cond.run(State({"foo": "baz", "baz": "corge"})) == {Condition.KEY: False}


# ---------------------------------------------------------------------------
# Condition.safe_expr -- restricted-AST evaluator
# ---------------------------------------------------------------------------


# --- positive cases: every allowed grammar construct ------------------------


def test_safe_expr_basic_equality():
    cond = Condition.safe_expr("foo == 'bar'")
    assert cond.name == "foo == 'bar'"
    assert cond.reads == ["foo"]
    assert cond.run(State({"foo": "bar"})) == {Condition.KEY: True}
    assert cond.run(State({"foo": "baz"})) == {Condition.KEY: False}


def test_safe_expr_all_comparisons():
    cases = [
        ("x < 5", {"x": 4}, True),
        ("x <= 5", {"x": 5}, True),
        ("x > 5", {"x": 6}, True),
        ("x >= 5", {"x": 5}, True),
        ("x != 5", {"x": 4}, True),
        ("x in items", {"x": 2, "items": [1, 2, 3]}, True),
        ("x not in items", {"x": 9, "items": [1, 2, 3]}, True),
        ("x is None", {"x": None}, True),
        ("x is not None", {"x": 1}, True),
    ]
    for expr_str, state, expected in cases:
        cond = Condition.safe_expr(expr_str)
        assert cond.run(State(state)) == {Condition.KEY: expected}, expr_str


def test_safe_expr_chained_comparison():
    cond = Condition.safe_expr("0 < x < 10")
    assert cond.run(State({"x": 5})) == {Condition.KEY: True}
    assert cond.run(State({"x": 11})) == {Condition.KEY: False}


def test_safe_expr_boolean_ops_nested():
    cond = Condition.safe_expr("(a > 0 and b < 10) or c == 'ok'")
    assert sorted(cond.reads) == ["a", "b", "c"]
    assert cond.run(State({"a": 1, "b": 5, "c": "no"})) == {Condition.KEY: True}
    assert cond.run(State({"a": -1, "b": 5, "c": "ok"})) == {Condition.KEY: True}
    assert cond.run(State({"a": -1, "b": 5, "c": "no"})) == {Condition.KEY: False}


def test_safe_expr_arithmetic():
    cond = Condition.safe_expr("(a + b) * 2 - c / 2 == 9.0")
    assert cond.run(State({"a": 1, "b": 2, "c": 2})) == {Condition.KEY: False}
    # (1+2)*2 - 4/2 = 6 - 2 = 4
    cond2 = Condition.safe_expr("(a + b) * 2 - c // 2")
    assert _eval_value(cond2, {"a": 1, "b": 2, "c": 5}) == 6 - 2


def test_safe_expr_arithmetic_mod_pow():
    assert _eval_value(Condition.safe_expr("x % 3"), {"x": 10}) == 1
    assert _eval_value(Condition.safe_expr("x ** 3"), {"x": 2}) == 8


def test_safe_expr_unary_ops():
    assert _eval_value(Condition.safe_expr("-x"), {"x": 3}) == -3
    assert _eval_value(Condition.safe_expr("+x"), {"x": 3}) == 3
    assert Condition.safe_expr("not flag").run(State({"flag": False})) == {Condition.KEY: True}


def test_safe_expr_negative_literal():
    cond = Condition.safe_expr("x == -1")
    assert cond.run(State({"x": -1})) == {Condition.KEY: True}


def test_safe_expr_none_comparison():
    cond = Condition.safe_expr("x is None")
    assert cond.run(State({"x": None})) == {Condition.KEY: True}
    assert cond.run(State({"x": 0})) == {Condition.KEY: False}


def test_safe_expr_subscript_index_and_slice():
    cond = Condition.safe_expr("items[0] == 'a'")
    assert cond.run(State({"items": ["a", "b"]})) == {Condition.KEY: True}
    cond2 = Condition.safe_expr("mapping['k'] == 1")
    assert cond2.run(State({"mapping": {"k": 1}})) == {Condition.KEY: True}
    assert _eval_value(Condition.safe_expr("items[1:3]"), {"items": [0, 1, 2, 3]}) == [1, 2]


def test_safe_expr_attribute_access():
    class Obj:
        def __init__(self):
            self.val = 42

    cond = Condition.safe_expr("obj.val == 42")
    assert cond.run(State({"obj": Obj()})) == {Condition.KEY: True}


def test_safe_expr_literal_containers():
    assert _eval_value(Condition.safe_expr("[1, 2, 3]"), {}) == [1, 2, 3]
    assert _eval_value(Condition.safe_expr("(1, 2, 3)"), {}) == (1, 2, 3)
    assert _eval_value(Condition.safe_expr("{1, 2, 3}"), {}) == {1, 2, 3}
    assert _eval_value(Condition.safe_expr("{'a': 1, 'b': 2}"), {}) == {"a": 1, "b": 2}


def test_safe_expr_dict_with_none_key():
    cond = Condition.safe_expr("{None: 'fallback', 'allowed': True}[None] == 'fallback'")
    assert cond.run(State({})) == {Condition.KEY: True}


@pytest.mark.parametrize(
    "expr_str",
    [
        "{**mapping}",
        "{'allowed': True, **mapping}",
        "{**first, **second}",
        "[{**mapping}]",
        "False and {**mapping}",
    ],
)
def test_safe_expr_rejects_dict_unpacking_at_call_time(expr_str):
    with pytest.raises(ValueError, match="dictionary unpacking"):
        Condition.safe_expr(expr_str)


def test_safe_expr_all_allowed_builtins():
    pairs = [
        ("len(items)", {"items": [1, 2, 3]}, 3),
        ("abs(x)", {"x": -4}, 4),
        ("min(a, b)", {"a": 1, "b": 2}, 1),
        ("max(a, b)", {"a": 1, "b": 2}, 2),
        ("sum(items)", {"items": [1, 2, 3]}, 6),
        ("all(items)", {"items": [True, True]}, True),
        ("any(items)", {"items": [False, True]}, True),
        ("str(x)", {"x": 5}, "5"),
        ("int(x)", {"x": "5"}, 5),
        ("float(x)", {"x": "1.5"}, 1.5),
        ("bool(x)", {"x": 0}, False),
    ]
    for expr_str, state, expected in pairs:
        assert _eval_value(Condition.safe_expr(expr_str), state) == expected, expr_str


def test_safe_expr_state_key_shadows_builtin():
    state = State({"count": 3, "max": 5, "sum": 0, "any": False})
    for expr_str, reads in [
        ("count < max", ["count", "max"]),
        ("sum == 0", ["sum"]),
        ("any", ["any"]),
    ]:
        cond = Condition.safe_expr(expr_str)
        assert cond.run(state) == Condition.expr(expr_str).run(state), expr_str
        assert sorted(cond.reads) == reads, expr_str
    call = Condition.safe_expr("max(count, sum) == 3")
    assert call.run(state) == {Condition.KEY: True}
    assert sorted(call.reads) == ["count", "sum"]


def test_safe_expr_reads_collected_correctly():
    cond = Condition.safe_expr("foo == 'bar' and len(baz) == 3")
    assert sorted(cond.reads) == ["baz", "foo"]


def test_safe_expr_only_name_lookup_no_attributes():
    """Edge case: an expression that uses *only* Name lookups still works."""
    cond = Condition.safe_expr("a and b")
    assert cond.run(State({"a": True, "b": True})) == {Condition.KEY: True}
    assert cond.run(State({"a": True, "b": False})) == {Condition.KEY: False}


def test_safe_expr_validate_missing_state_key():
    cond = Condition.safe_expr("foo == 'bar'")
    with pytest.raises(ValueError, match="foo"):
        cond._validate(State({"baz": "bar"}))


# --- determinism ------------------------------------------------------------


def test_safe_expr_determinism_success():
    state = State({"x": 5, "y": 3})
    cond_a = Condition.safe_expr("x + y == 8")
    cond_b = Condition.safe_expr("x + y == 8")
    assert cond_a.run(state) == cond_b.run(state) == {Condition.KEY: True}
    # Same condition, called twice, identical state -> identical result.
    assert cond_a.run(state) == cond_a.run(state)


def test_safe_expr_determinism_rejection():
    # Same disallowed expression rejected the same way every time, at call time.
    for _ in range(3):
        with pytest.raises(ValueError):
            Condition.safe_expr("lambda: 1")


# --- negative cases: every rejected node category ---------------------------


@pytest.mark.parametrize(
    "expr_str",
    [
        # Attack patterns explicitly called out in the issue:
        '__import__("os").system("touch /tmp/pwn")',
        "(0).__class__.__bases__[0].__subclasses__()",
        'open("/etc/passwd").read()',
        "lambda: 1",
        "[x for x in range(10)]",
        # Other rejected categories:
        "{x for x in range(10)}",  # set comp
        "{x: x for x in range(10)}",  # dict comp
        "(x for x in range(10))",  # generator exp
        "1 if a else 2",  # IfExp
        "(x := 5) > 0",  # walrus / NamedExpr
        "foo()",  # Call to non-allowlisted name
        "foo.bar()",  # Call via Attribute (indirect)
        "obj.__class__",  # dunder attribute
        "obj.__dict__",  # dunder attribute
        "len(items, key=str)",  # keyword arg to builtin
        "min(*items)",  # starred arg
        "a & b",  # bitwise (not on allowlist)
        "a | b",  # bitwise (not on allowlist)
        "a << 1",  # bitshift
        "f'hello {name}'",  # f-string / JoinedStr
        "...",  # Ellipsis constant
        "b'bytes'",  # bytes constant
    ],
)
def test_safe_expr_rejects_at_call_time(expr_str):
    """Every disallowed construct must raise at safe_expr() call time, not at run time."""
    with pytest.raises((ValueError, SyntaxError)):
        Condition.safe_expr(expr_str)


def test_safe_expr_rejects_import_dunder_attack():
    # `__import__("os").system(...)` -- the disallowed thing here is the dunder
    # Name reference; we reject because `__import__` resolves nowhere (not a
    # safe builtin, not in state), but specifically Call to non-allowlisted name.
    with pytest.raises(ValueError, match="(?i)disallowed"):
        Condition.safe_expr('__import__("os").system("touch /tmp/pwn")')


def test_safe_expr_rejects_class_bases_sandbox_escape():
    # The expression is rejected -- could be on either the dunder attribute
    # access OR the call to a non-allowlisted name (the validator hits the
    # outer Call first). Either rejection closes the escape; we just confirm
    # the expression doesn't make it to a Condition.
    with pytest.raises(ValueError, match="(?i)disallowed"):
        Condition.safe_expr("(0).__class__.__bases__[0].__subclasses__()")
    # And the bare dunder attribute (no call) is rejected with the dunder reason.
    with pytest.raises(ValueError, match="(?i)dunder"):
        Condition.safe_expr("(0).__class__")


def test_safe_expr_rejects_open_call():
    with pytest.raises(ValueError, match="(?i)disallowed"):
        Condition.safe_expr('open("/etc/passwd").read()')


def test_safe_expr_rejects_lambda():
    with pytest.raises(ValueError):
        Condition.safe_expr("lambda x: x")


def test_safe_expr_rejects_list_comprehension():
    with pytest.raises(ValueError):
        Condition.safe_expr("[x for x in range(10)]")


def test_safe_expr_rejects_syntax_error():
    with pytest.raises(SyntaxError):
        Condition.safe_expr("foo == ")


def test_safe_expr_does_not_eval_during_validation():
    """If validation accidentally executed code, this would raise at call time.

    Build an expression that *would* error at run time but is syntactically
    allowed. Confirm safe_expr() returns a Condition without raising; the
    error only happens when .run() is called.
    """
    cond = Condition.safe_expr("1 / x")  # ZeroDivisionError at run time only
    with pytest.raises(ZeroDivisionError):
        cond.run(State({"x": 0}))


# --- resource bounds --------------------------------------------------------


def test_safe_expr_pow_small_works():
    assert _eval_value(Condition.safe_expr("2 ** 10"), {}) == 1024
    assert _eval_value(Condition.safe_expr("x ** y"), {"x": 2, "y": 10}) == 1024
    assert _eval_value(Condition.safe_expr("2 ** 0.5"), {}) == 2**0.5
    # At the ceiling: a 64-bit base raised to 64 gives a 4033-bit result, still allowed.
    assert _eval_value(Condition.safe_expr("x ** 64"), {"x": 2**63}) == (2**63) ** 64


def test_safe_expr_pow_literal_out_of_range_rejected_at_call_time():
    # int ** int is bounded on the estimated result width, bit_length(base) * exp.
    with pytest.raises(ValueError, match="wider than 4096 bits"):
        Condition.safe_expr("10 ** 10 ** 10")
    with pytest.raises(ValueError, match="wider than 4096 bits"):
        Condition.safe_expr("9 ** 9 ** 9")
    with pytest.raises(ValueError, match="wider than 4096 bits"):
        Condition.safe_expr("2 ** 4097")
    with pytest.raises(ValueError, match="wider than 4096 bits"):
        Condition.safe_expr("18446744073709551616 ** 64")  # 65 bits * 64 > 4096
    with pytest.raises(ValueError, match="exponent out of range"):
        Condition.safe_expr("2 ** -4097")
    # A literal subexpression nested under a state-dependent one is still caught here.
    with pytest.raises(ValueError, match="wider than 4096 bits"):
        Condition.safe_expr("x > 10 ** 10 ** 10")


def test_safe_expr_pow_wide_but_bounded_results_allowed():
    # The width estimate lets through anything that fits in 4096 bits, however
    # large the exponent; a fixed +/-64 exponent rule would have rejected these.
    assert Condition.safe_expr("2 ** 100 > 0").run(State({})) == {Condition.KEY: True}
    assert _eval_value(Condition.safe_expr("2 ** 100"), {}) == 2**100
    assert _eval_value(Condition.safe_expr("10 ** 100"), {}) == 10**100
    assert _eval_value(Condition.safe_expr("(10 ** 12) ** 2"), {}) == 10**24
    assert (
        _eval_value(Condition.safe_expr("2 ** 2048"), {}) == 2**2048
    )  # estimate exactly at the cap
    assert _eval_value(Condition.safe_expr("(-3) ** 7"), {}) == (-3) ** 7
    assert _eval_value(Condition.safe_expr("2 ** -100"), {}) == 2**-100


def test_safe_expr_pow_state_out_of_range_rejected_at_run_time():
    cond = Condition.safe_expr("x ** y")
    assert cond.run(State({"x": 2, "y": 10})) == {Condition.KEY: True}
    assert cond.run(State({"x": 2**64, "y": 2})) == {Condition.KEY: True}
    with pytest.raises(ValueError, match="wider than 4096 bits"):
        cond.run(State({"x": 10, "y": 10**10}))
    with pytest.raises(ValueError, match="wider than 4096 bits"):
        cond.run(State({"x": 2**64, "y": 64}))
    with pytest.raises(ValueError, match="exponent out of range"):
        cond.run(State({"x": 2, "y": -4097}))
    with pytest.raises(ValueError, match="int or float operands"):
        cond.run(State({"x": "a", "y": 2}))


def test_safe_expr_pow_float_path_left_to_python():
    # Floats cannot grow in memory, so float ** is not width-bounded: Python either
    # returns a float or raises OverflowError straight away.
    assert _eval_value(Condition.safe_expr("x ** y"), {"x": 2.0, "y": 100.0}) == 2.0**100
    assert _eval_value(Condition.safe_expr("x ** y"), {"x": 0.5, "y": 10**10}) == 0.0
    with pytest.raises(OverflowError):
        _eval_value(Condition.safe_expr("x ** y"), {"x": 1e308, "y": 2})


def test_safe_expr_sequence_repeat_small_works():
    assert _eval_value(Condition.safe_expr('"a" * 3'), {}) == "aaa"
    assert _eval_value(Condition.safe_expr("3 * [0]"), {}) == [0, 0, 0]
    assert _eval_value(Condition.safe_expr("s * n"), {"s": "ab", "n": 2}) == "abab"
    assert _eval_value(Condition.safe_expr("t * 2"), {"t": (1,)}) == (1, 1)


def test_safe_expr_sequence_repeat_out_of_range_rejected():
    with pytest.raises(ValueError, match="repeat count"):
        Condition.safe_expr('"a" * 10000000000')
    # A container display is not evaluated at safe_expr() time, so the same bound
    # on a list literal is applied when the condition runs.
    with pytest.raises(ValueError, match="repeat count"):
        Condition.safe_expr("10000000000 * [0]").run(State({}))
    # Each step within the repeat-count bound is still capped on the resulting length.
    with pytest.raises(ValueError, match="longer than"):
        Condition.safe_expr('("a" * 10000) * 10000')
    cond = Condition.safe_expr("s * n")
    assert cond.run(State({"s": "a", "n": 3})) == {Condition.KEY: True}
    with pytest.raises(ValueError, match="repeat count"):
        cond.run(State({"s": "a", "n": 10000000000}))
    with pytest.raises(ValueError, match="longer than"):
        cond.run(State({"s": "a" * 1000, "n": 10_000}))


def test_safe_expr_sequence_concat_bounded():
    assert _eval_value(Condition.safe_expr("s + t"), {"s": "a", "t": "b"}) == "ab"
    assert _eval_value(Condition.safe_expr("s + t"), {"s": [1], "t": [2]}) == [1, 2]
    cond = Condition.safe_expr("s + t")
    with pytest.raises(ValueError, match="longer than"):
        cond.run(State({"s": "a" * 600_000, "t": "b" * 600_000}))


def test_safe_expr_string_formatting_not_supported():
    assert _eval_value(Condition.safe_expr("x % 3"), {"x": 10}) == 1
    cond = Condition.safe_expr("s % n")
    with pytest.raises(ValueError, match="formatting"):
        cond.run(State({"s": "%0999d", "n": 1}))


def test_safe_expr_int_result_width_bounded():
    big = 2**4000
    assert _eval_value(Condition.safe_expr("x + 1"), {"x": big}) == big + 1
    cond = Condition.safe_expr("x * y")
    assert cond.run(State({"x": 7, "y": 6})) == {Condition.KEY: True}
    with pytest.raises(ValueError, match="wider than 4096 bits"):
        cond.run(State({"x": big, "y": big}))


def test_safe_expr_int_literal_width_bounded():
    Condition.safe_expr(str(2**4095))  # exactly 4096 bits: allowed
    with pytest.raises(ValueError, match="integer literal wider"):
        Condition.safe_expr(str(2**4096))


def test_safe_expr_node_count_bounded():
    # Wide and shallow.
    with pytest.raises(ValueError, match="more than 500 nodes"):
        Condition.safe_expr("[" + ", ".join(["1"] * 3000) + "]")
    # Deep chain that every supported parser accepts: rejected by the node count
    # before any recursive walk of the tree is attempted.
    with pytest.raises(ValueError, match="more than 500 nodes"):
        Condition.safe_expr("1" + " + 1" * 600)
    # A moderately long expression is still fine.
    cond = Condition.safe_expr(" + ".join(["x"] * 100) + " == 100")
    assert cond.run(State({"x": 1})) == {Condition.KEY: True}


def test_safe_expr_very_deep_chain_rejected():
    # Depending on the Python version the parser either builds this tree (and the
    # node count rejects it) or gives up on nesting depth first (and we surface
    # that as a ValueError too). Either way: ValueError, never RecursionError.
    with pytest.raises(ValueError):
        Condition.safe_expr("1" + " + 1" * 3000)


def test_safe_expr_source_length_bounded():
    # Rejected on raw length, before the parser ever sees it.
    with pytest.raises(ValueError, match="exceeds 10000 characters"):
        Condition.safe_expr("x" + " " * 20_000)
    # Just under the cap still parses (and is then judged on its own merits).
    cond = Condition.safe_expr("x" + " " * 9_000 + "== 1")
    assert cond.run(State({"x": 1})) == {Condition.KEY: True}


def test_safe_expr_literal_bounds_check_defers_other_errors():
    # Literal-only arithmetic is bounds-checked at call time, but any other error it
    # would raise (here, division by zero) is still deferred to run(), as before.
    cond = Condition.safe_expr("1 / 0")
    with pytest.raises(ZeroDivisionError):
        cond.run(State({}))
    # Same for a type error between literals of accepted types.
    cond = Condition.safe_expr('"a" - 1')
    with pytest.raises(TypeError):
        cond.run(State({}))


def test_safe_expr_literal_bounds_check_reports_exhaustion_as_too_large(monkeypatch):
    from burr.core.action import _SafeExprInterpreter  # type: ignore

    def exhausted(self, node):
        raise MemoryError()

    monkeypatch.setattr(_SafeExprInterpreter, "eval", exhausted)
    with pytest.raises(ValueError, match="too large"):
        Condition.safe_expr("1 + 1")


def test_safe_expr_literal_precheck_does_not_build_containers():
    import tracemalloc

    # Container displays are left to run(): building the condition must not
    # allocate the million-element list the literal subexpression describes.
    tracemalloc.start()
    try:
        start = time.perf_counter()
        cond = Condition.safe_expr("[1] * 10 ** 6 * 10 ** 6")
        elapsed = time.perf_counter() - start
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 1_000_000  # the list alone would be ~8 MB
    assert elapsed < 1.0
    start = time.perf_counter()
    with pytest.raises(ValueError, match="safe_expr"):
        cond.run(State({}))
    assert time.perf_counter() - start < 1.0


def test_safe_expr_nested_repeat_logical_size_bounded():
    # Each step is within the top-level length cap (1000 * 1000), but the result
    # has 10 ** 12 elements once the shared inner lists are counted every time they
    # are reached -- which is what == would visit. Rejected, and without building it.
    cond = Condition.safe_expr("[[[[0] * 1000] * 1000] * 1000] * 1000 == x")
    start = time.perf_counter()
    with pytest.raises(ValueError, match="longer than"):
        cond.run(State({"x": []}))
    assert time.perf_counter() - start < 1.0
    # Moderate nesting is fine, including the walk that == performs.
    cond = Condition.safe_expr("[[0] * 100] * 100 == [[0] * 100] * 100")
    assert cond.run(State({})) == {Condition.KEY: True}
    assert _eval_value(Condition.safe_expr("[[0] * 100] * 100"), {}) == [[0] * 100] * 100


def test_safe_expr_logical_size_bounded_for_concat_and_displays():
    # Concatenation sums the logical sizes (500 * 1001 each) ...
    cond = Condition.safe_expr("[[0] * 1000] * 500 + [[0] * 1000] * 500")
    with pytest.raises(ValueError, match="longer than"):
        cond.run(State({}))
    # ... and a display counts each element's logical size, not just its slot.
    cond = Condition.safe_expr("([[0] * 1000] * 600, [[0] * 1000] * 600)")
    with pytest.raises(ValueError, match="longer than"):
        cond.run(State({}))
    cond = Condition.safe_expr("{'a': [[0] * 1000] * 600, 'b': [[0] * 1000] * 600}")
    with pytest.raises(ValueError, match="longer than"):
        cond.run(State({}))
    assert _eval_value(Condition.safe_expr("[[0] * 10] * 10 + [[1] * 10] * 10"), {}) == (
        [[0] * 10] * 10 + [[1] * 10] * 10
    )


def test_safe_expr_state_values_measured_before_walks():
    # A state value is measured (once, with a bounded walk) before an operation
    # that would walk it, and its size is multiplied into anything built from it.
    nested = [[0] * 1000] * 1000  # logical size 1,001,000
    cond = Condition.safe_expr("x == y")
    with pytest.raises(ValueError, match="more than 1000000 elements"):
        cond.run(State({"x": nested, "y": [[0] * 1000] * 1000}))
    with pytest.raises(ValueError, match="more than 1000000 elements"):
        Condition.safe_expr("[] in x").run(State({"x": nested}))
    with pytest.raises(ValueError, match="more than 1000000 elements"):
        Condition.safe_expr("str(x)").run(State({"x": nested}))
    with pytest.raises(ValueError, match="longer than"):
        Condition.safe_expr("[x] * 1000").run(State({"x": [[0] * 100] * 100}))
    # Operations that do not walk the value are unaffected ...
    assert Condition.safe_expr("len(x) == 1000").run(State({"x": nested})) == {Condition.KEY: True}
    assert Condition.safe_expr("bool(x)").run(State({"x": nested})) == {Condition.KEY: True}
    assert Condition.safe_expr("x is x").run(State({"x": nested})) == {Condition.KEY: True}
    # ... and neither is equality against something of a different length, which
    # Python decides without looking inside.
    assert Condition.safe_expr("x == []").run(State({"x": nested})) == {Condition.KEY: False}
    assert Condition.safe_expr("x != []").run(State({"x": nested})) == {Condition.KEY: True}
    # Within the cap, state values are walked as before.
    small = [[0] * 100] * 100
    assert cond.run(State({"x": small, "y": [[0] * 100] * 100})) == {Condition.KEY: True}
    assert _eval_value(Condition.safe_expr("sum(x)"), {"x": list(range(10))}) == 45


def test_safe_expr_int_width_bounded_for_unary_and_builtin_results():
    # The width cap holds for every way of producing an int, not only arithmetic
    wide = 2**4095  # 4096 bits: allowed
    assert _eval_value(Condition.safe_expr("-x"), {"x": wide}) == -wide
    assert _eval_value(Condition.safe_expr("abs(x)"), {"x": -wide}) == wide
    with pytest.raises(ValueError, match="wider than 4096 bits"):
        Condition.safe_expr("-x").run(State({"x": 2**5000}))
    with pytest.raises(ValueError, match="wider than 4096 bits"):
        Condition.safe_expr("abs(x)").run(State({"x": -(2**5000)}))
    with pytest.raises(ValueError, match="wider than 4096 bits"):
        Condition.safe_expr("max(x, 1)").run(State({"x": 2**5000}))
    with pytest.raises(ValueError, match="wider than 4096 bits"):
        Condition.safe_expr("int('9' * 1234) > 0").run(State({}))
    # int() of a string too long for any 4096-bit value is rejected before converting
    with pytest.raises(ValueError, match="int\\(\\) argument too long"):
        Condition.safe_expr("int('9' * 4300) > 0").run(State({}))
    with pytest.raises(ValueError, match="int\\(\\) argument too long"):
        Condition.safe_expr("int(s) > 0").run(State({"s": b"1" * 5000}))
    # Ordinary conversions still work, including the widest allowed value in base 2
    assert _eval_value(Condition.safe_expr("int(s)"), {"s": "42"}) == 42
    assert _eval_value(Condition.safe_expr("int('1' * 4096, 2) > 0"), {}) is True
    assert _eval_value(Condition.safe_expr("sum(x)"), {"x": [wide, -wide]}) == 0


def test_safe_expr_str_of_wide_ints_bounded_by_printed_width():
    # An int counts as the digits str() prints, so a container of wide ints is
    # bounded by its printed size rather than its element count
    wide = 2**4095
    start = time.perf_counter()
    with pytest.raises(ValueError, match="longer than"):
        Condition.safe_expr(f"len(str([[{wide}] * 10000] * 99)) > 0").run(State({}))
    with pytest.raises(ValueError, match="more than 1000000 elements"):
        Condition.safe_expr("len(str(x)) > 0").run(State({"x": [wide] * 1000}))
    assert time.perf_counter() - start < 1.0
    # Small ints still count 0, so element-count limits for them are unchanged
    assert _eval_value(Condition.safe_expr("len([0] * 10000 * 100)"), {}) == 1_000_000
    assert _eval_value(Condition.safe_expr("str([1, 'a', 2.5])"), {}) == "[1, 'a', 2.5]"
    assert _eval_value(Condition.safe_expr("len(str(x)) > 0"), {"x": [wide] * 100}) is True


def test_safe_expr_total_work_bounded_per_run():
    # Each step is under the per-value cap, but repeating it up to the node cap
    # would multiply the cost: the whole run() is charged instead
    repeated = " and ".join(["len([0] * 10000 * 100) > 0"] * 31)
    start = time.perf_counter()
    with pytest.raises(ValueError, match="units of work"):
        Condition.safe_expr(repeated).run(State({}))
    walks = " and ".join(["x == y"] * 20)
    big = [[0] * 99] * 10000
    with pytest.raises(ValueError, match="units of work"):
        Condition.safe_expr(walks).run(State({"x": big, "y": [[0] * 99] * 10000}))
    assert time.perf_counter() - start < 1.0
    # A few steps of that size are fine
    assert _eval_value(Condition.safe_expr(" and ".join(["len([0] * 10000 * 100) > 0"] * 3)), {})


def test_safe_expr_sum_with_a_sequence_start_charged_its_quadratic_cost():
    start = time.perf_counter()
    with pytest.raises(ValueError, match="units of work"):
        Condition.safe_expr("len(sum([[0] * 99] * 10000, [])) > 0").run(State({}))
    repeated = " and ".join(["len(sum([[0] * 99] * 10000, [])) > 0"] * 22)
    with pytest.raises(ValueError, match="units of work"):
        Condition.safe_expr(repeated).run(State({}))
    assert time.perf_counter() - start < 1.0
    # Concatenating with sum() still works at reasonable sizes
    assert _eval_value(Condition.safe_expr("sum([[1], [2, 3]], [])"), {}) == [1, 2, 3]
    assert _eval_value(Condition.safe_expr("sum([(1,), (2,)], ())"), {}) == (1, 2)
    assert _eval_value(Condition.safe_expr("len(sum([[0] * 999] * 100, []))"), {}) == 99_900
    assert _eval_value(Condition.safe_expr("sum([1, 2.5], 0.5)"), {}) == 4.0


def test_safe_expr_membership_in_a_hashed_container_does_not_walk_it():
    # in / not in on a dict or set hashes the left operand and does one lookup, so
    # a large container on the right is fine, as on main
    docs = {f"k{i}": "x" * 200_000 for i in range(6)}
    assert _eval_value(Condition.safe_expr('"k1" in docs'), {"docs": docs}) is True
    seen = set(range(2_000_000))
    assert _eval_value(Condition.safe_expr("42 in seen"), {"seen": seen}) is True
    assert _eval_value(Condition.safe_expr("-1 not in seen"), {"seen": frozenset(seen)}) is True
    # A list, tuple or str on the right is scanned, so it is still checked
    with pytest.raises(ValueError, match="more than 1000000 elements"):
        Condition.safe_expr("'a' in big").run(State({"big": ["a"] * 2_000_000}))
    with pytest.raises(ValueError, match="more than 1000000 elements"):
        Condition.safe_expr("'needle' in text").run(State({"text": "x" * 1_500_000}))


def test_safe_expr_unsupported_operand_types_rejected():
    import array
    import collections
    import decimal

    cond = Condition.safe_expr("s * 3")
    with pytest.raises(ValueError, match=r"unsupported operand type deque for \*"):
        cond.run(State({"s": collections.deque([0])}))
    with pytest.raises(ValueError, match=r"unsupported operand type array for \*"):
        cond.run(State({"s": array.array("i", [0])}))
    with pytest.raises(ValueError, match=r"unsupported operand type bytearray for \*"):
        cond.run(State({"s": bytearray(b"a")}))
    with pytest.raises(ValueError, match=r"unsupported operand type Decimal for \*\*"):
        Condition.safe_expr("n ** 2").run(State({"n": decimal.Decimal(3)}))
    with pytest.raises(ValueError, match=r"unsupported operand type Decimal for \+"):
        Condition.safe_expr("n + 1").run(State({"n": decimal.Decimal(3)}))
    with pytest.raises(ValueError, match="unsupported operand type set for -"):
        Condition.safe_expr("{1, 2} - {1}").run(State({}))
    with pytest.raises(ValueError, match="unsupported operand type NoneType for %"):
        Condition.safe_expr("n % 2").run(State({"n": None}))
    # Division and comparison are not restricted, and accepted types that do not
    # combine still get Python's own TypeError.
    assert _eval_value(Condition.safe_expr("n / 2"), {"n": decimal.Decimal(3)}) == decimal.Decimal(
        "1.5"
    )
    assert Condition.safe_expr("n > 2").run(State({"n": decimal.Decimal(3)})) == {
        Condition.KEY: True
    }
    with pytest.raises(TypeError):
        Condition.safe_expr("s + 1").run(State({"s": "a"}))
    # bool is an int.
    assert _eval_value(Condition.safe_expr("s * flag"), {"s": "ab", "flag": True}) == "ab"


def test_safe_expr_numpy_integer_operands_coerced_and_bounded():
    np = pytest.importorskip("numpy")
    cond = Condition.safe_expr("s * n")
    assert _eval_value(cond, {"s": "ab", "n": np.int64(2)}) == "abab"
    assert _eval_value(cond, {"s": [0], "n": np.int32(3)}) == [0, 0, 0]
    with pytest.raises(ValueError, match="repeat count"):
        cond.run(State({"s": [0], "n": np.int64(10**9)}))
    with pytest.raises(ValueError, match="longer than"):
        cond.run(State({"s": [0] * 1000, "n": np.int64(10_000)}))
    assert _eval_value(Condition.safe_expr("n ** 2"), {"n": np.int64(3)}) == 9
    with pytest.raises(ValueError, match="wider than 4096 bits"):
        Condition.safe_expr("n ** m").run(State({"n": np.int64(10), "m": np.int64(10**6)}))
    assert _eval_value(Condition.safe_expr("x + 1.5"), {"x": np.float64(1.0)}) == 2.5
    # Arrays have __index__ but are not integer scalars: rejected, not multiplied.
    with pytest.raises(ValueError, match=r"unsupported operand type ndarray for \*"):
        Condition.safe_expr("a * 2").run(State({"a": np.array([1, 2])}))


def _eval_value(cond: Condition, state: dict):
    """Helper: get the raw (pre-bool-coerce) interpreter result for a safe_expr.

    ``Condition.safe_expr`` wraps the interpreter result in ``bool()`` because
    a Condition is fundamentally a predicate. For tests of arithmetic /
    container / builtin expressions we want the underlying value, so we
    re-parse-and-interpret using the same internal machinery. This mirrors
    what the Condition does at run time minus the ``bool()`` cast.
    """
    import ast as _ast

    from burr.core.action import _SafeExprInterpreter  # type: ignore

    tree = _ast.parse(cond.name, mode="eval")
    return _SafeExprInterpreter(state).eval(tree)


def test_condition__validate_success():
    cond = Condition.when(foo="bar")
    cond._validate(State({"foo": "bar"}))


def test_condition__validate_failure():
    cond = Condition.when(foo="bar")
    with pytest.raises(ValueError, match="foo"):
        cond._validate(State({"baz": "baz"}))


def test_condition_invert():
    cond = Condition(
        ["foo"],
        lambda state: state["foo"] == "bar",
        name="foo == 'bar'",
    )
    cond_inverted = ~cond
    assert cond_inverted.name == "~foo == 'bar'"
    assert cond_inverted.reads == ["foo"]
    assert cond_inverted.run(State({"foo": "bar"})) == {Condition.KEY: False}
    assert cond_inverted.run(State({"foo": "baz"})) == {Condition.KEY: True}


def test_condition_and():
    cond1 = Condition.when(foo="bar")
    cond2 = Condition.when(baz="qux")
    cond_and = cond1 & cond2
    assert cond_and.name == "foo=bar & baz=qux"
    assert sorted(cond_and.reads) == ["baz", "foo"]
    assert cond_and.run(State({"foo": "bar", "baz": "qux"})) == {Condition.KEY: True}
    assert cond_and.run(State({"foo": "baz", "baz": "qux"})) == {Condition.KEY: False}
    assert cond_and.run(State({"foo": "bar", "baz": "corge"})) == {Condition.KEY: False}
    assert cond_and.run(State({"foo": "baz", "baz": "corge"})) == {Condition.KEY: False}


def test_condition_or():
    cond1 = Condition.when(foo="bar")
    cond2 = Condition.when(baz="qux")
    cond_or = cond1 | cond2
    assert cond_or.name == "foo=bar | baz=qux"
    assert sorted(cond_or.reads) == ["baz", "foo"]
    assert cond_or.run(State({"foo": "bar", "baz": "qux"})) == {Condition.KEY: True}
    assert cond_or.run(State({"foo": "baz", "baz": "qux"})) == {Condition.KEY: True}
    assert cond_or.run(State({"foo": "bar", "baz": "corge"})) == {Condition.KEY: True}
    assert cond_or.run(State({"foo": "baz", "baz": "corge"})) == {Condition.KEY: False}


def test_condition_lmda():
    cond = Condition.lmda(lambda state: state["foo"] == "bar", ["foo"])
    assert cond.reads == ["foo"]
    assert cond.run(State({"foo": "bar"})) == {Condition.KEY: True}
    assert cond.run(State({"foo": "baz"})) == {Condition.KEY: False}


# TODO -- add this in once we decide what to do with optional keys...
# def test_condition_exists_single():
#     cond = Condition.exists("foo")
#     assert cond.name == "exists_foo"
#     assert cond.reads == ["foo"]
#     assert cond.run(State({"foo": "baz", "bar": "baz"})) == {Condition.KEY: True}
#     assert cond.run(State({})) == {Condition.KEY: False}
#
#
# def test_condition_exists_double():
#     cond = Condition.exists("foo", "bar")
#     assert cond.name == "exists_bar_and_foo"
#     assert cond.reads == ["foo"]
#     assert cond.run(State({"foo": "baz", "bar": "baz"})) == {Condition.KEY: True}
#     assert cond.run(State({"foo" : "bar"})) == {Condition.KEY: False}


def test_result():
    result = Result("foo", "bar")
    assert result.run(State({"foo": "baz", "bar": "qux", "baz": "quux"})) == {
        "foo": "baz",
        "bar": "qux",
    }
    assert result.writes == []  # doesn't write anything
    assert result.reads == ["foo", "bar"]
    # no results
    assert result.update(
        {"foo": "baz", "bar": "qux"}, State({"foo": "baz", "bar": "qux", "baz": "quux"})
    ) == State(
        {"foo": "baz", "bar": "qux", "baz": "quux"}
    )  # no impact


def test_input():
    input_action = Input("foo", "bar")
    assert input_action.reads == []
    assert input_action.writes == ["foo", "bar"]
    assert input_action.inputs == ["foo", "bar"]
    assert (result := input_action.run(State({}), foo="baz", bar="qux")) == {
        "foo": "baz",
        "bar": "qux",
    }
    assert input_action.update(result, State({})).get_all() == {"foo": "baz", "bar": "qux"}


def test_function_based_action():
    @action(reads=["input_variable"], writes=["output_variable"], tags=["tag1", "tag2"])
    def my_action(state: State) -> Tuple[dict, State]:
        return {"output_variable": state["input_variable"]}, state.update(
            output_variable=state["input_variable"]
        )

    fn_based_action = create_action(my_action, name="my_action")
    assert fn_based_action.single_step
    assert fn_based_action.name == "my_action"
    assert fn_based_action.reads == ["input_variable"]
    assert fn_based_action.writes == ["output_variable"]
    assert fn_based_action.tags == ["tag1", "tag2"]
    result, state = fn_based_action.run_and_update(State({"input_variable": "foo"}))
    assert result == {"output_variable": "foo"}
    assert state.get_all() == {"input_variable": "foo", "output_variable": "foo"}


def test_function_based_action_with_inputs():
    @action(reads=["input_variable"], writes=["output_variable"], tags=["tag1", "tag2"])
    def my_action(state: State, bound_input: int, unbound_input: int) -> Tuple[dict, State]:
        res = state["input_variable"] + bound_input + unbound_input
        return {"output_variable": res}, state.update(output_variable=res)

    fn_based_action = cast(
        SingleStepAction, create_action(my_action.bind(bound_input=10), name="my_action")
    )
    assert fn_based_action.inputs == (["unbound_input"], [])
    assert fn_based_action.tags == ["tag1", "tag2"]
    result, state = fn_based_action.run_and_update(State({"input_variable": 1}), unbound_input=100)
    assert state.get_all() == {"input_variable": 1, "output_variable": 111}
    assert result == {"output_variable": 111}


def test_function_based_action_multiple_binds():
    # This ensures that bind doesn't impact the original function
    @action(reads=["input_variable"], writes=["output_variable"])
    def my_action(state: State, bound_input: int, unbound_input: int) -> Tuple[dict, State]:
        res = state["input_variable"] + bound_input + unbound_input
        return {"output_variable": res}, state.update(output_variable=res)

    # The binding has to happen before the actions are created
    # Otherwise it'll get the right value
    # This simulates how the ApplicationBuilder creates them
    bound_1 = my_action.bind(bound_input=10)
    bound_2 = my_action.bind(bound_input=20)

    fn_based_action = cast(SingleStepAction, create_action(bound_1, name="my_action"))
    fn_based_action_2 = cast(SingleStepAction, create_action(bound_2, name="my_action"))
    assert fn_based_action.inputs == (["unbound_input"], [])
    result, state = fn_based_action.run_and_update(State({"input_variable": 1}), unbound_input=100)
    assert state.get_all() == {"input_variable": 1, "output_variable": 111}
    assert result == {"output_variable": 111}

    assert fn_based_action_2.inputs == (["unbound_input"], [])
    result, state = fn_based_action_2.run_and_update(
        State({"input_variable": 1}), unbound_input=100
    )
    assert state.get_all() == {"input_variable": 1, "output_variable": 121}
    assert result == {"output_variable": 121}


def test_function_based_action_with_defaults():
    @action(reads=["input_variable"], writes=["output_variable"])
    def my_action(
        state: State, bound_input: int, unbound_input: int, unbound_default_input: int = 1000
    ) -> Tuple[dict, State]:
        res = state["input_variable"] + bound_input + unbound_input + unbound_default_input
        return {"output_variable": res}, state.update(output_variable=res)

    fn_based_action: SingleStepAction = create_action(
        my_action.bind(bound_input=10), name="my_action"
    )
    assert fn_based_action.inputs == (["unbound_input"], ["unbound_default_input"])
    result, state = fn_based_action.run_and_update(State({"input_variable": 1}), unbound_input=100)
    assert state.get_all() == {"input_variable": 1, "output_variable": 1111}
    assert result == {"output_variable": 1111}


def test_function_based_action_with_defaults_unbound():
    # inputs can have defaults -- this tests that we treat them properly
    @action(reads=["input_variable"], writes=["output_variable"])
    def my_action(
        state: State, unbound_input_1: int, unbound_input_2: int, unbound_default_input: int = 1000
    ) -> Tuple[dict, State]:
        res = state["input_variable"] + unbound_input_1 + unbound_input_2 + unbound_default_input
        return {"output_variable": res}, state.update(output_variable=res)

    fn_based_action: SingleStepAction = create_action(my_action, name="my_action")
    assert fn_based_action.inputs == (
        ["unbound_input_1", "unbound_input_2"],
        ["unbound_default_input"],
    )
    result, state = fn_based_action.run_and_update(
        State({"input_variable": 1}), unbound_input_1=10, unbound_input_2=100
    )
    assert state.get_all() == {"input_variable": 1, "output_variable": 1111}
    assert result == {"output_variable": 1111}


async def test_function_based_action_async():
    @action(reads=["input_variable"], writes=["output_variable"], tags=["tag1", "tag2"])
    async def my_action(state: State) -> Tuple[dict, State]:
        await asyncio.sleep(0.01)
        return {"output_variable": state["input_variable"]}, state.update(
            output_variable=state["input_variable"]
        )

    fn_based_action = create_action(my_action, name="my_action")
    assert fn_based_action.is_async()
    assert fn_based_action.single_step is True
    assert fn_based_action.name == "my_action"
    assert fn_based_action.reads == ["input_variable"]
    assert fn_based_action.writes == ["output_variable"]
    assert fn_based_action.tags == ["tag1", "tag2"]
    result, state = await fn_based_action.run_and_update(State({"input_variable": "foo"}))
    assert result == {"output_variable": "foo"}
    assert state.get_all() == {"input_variable": "foo", "output_variable": "foo"}


async def test_function_based_action_with_inputs_async():
    @action(reads=["input_variable"], writes=["output_variable"])
    async def my_action(state: State, bound_input: int, unbound_input: int) -> Tuple[dict, State]:
        await asyncio.sleep(0.01)
        res = state["input_variable"] + bound_input + unbound_input
        return {"output_variable": res}, state.update(output_variable=res)

    fn_based_action: SingleStepAction = create_action(
        my_action.bind(bound_input=10), name="my_action"
    )
    assert fn_based_action.is_async()
    assert fn_based_action.inputs == (["unbound_input"], [])
    result, state = await fn_based_action.run_and_update(
        State({"input_variable": 1}), unbound_input=100
    )
    assert state.get_all() == {"input_variable": 1, "output_variable": 111}
    assert result == {"output_variable": 111}


async def test_function_based_action_with_defaults_async():
    @action(reads=["input_variable"], writes=["output_variable"])
    async def my_action(
        state: State, bound_input: int, unbound_input: int, unbound_default_input: int = 1000
    ) -> Tuple[dict, State]:
        await asyncio.sleep(0.01)
        res = state["input_variable"] + bound_input + unbound_input + unbound_default_input
        return {"output_variable": res}, state.update(output_variable=res)

    fn_based_action: SingleStepAction = create_action(
        my_action.bind(bound_input=10), name="my_action"
    )
    assert fn_based_action.inputs == (["unbound_input"], ["unbound_default_input"])
    result, state = await fn_based_action.run_and_update(
        State({"input_variable": 1}), unbound_input=100
    )
    assert state.get_all() == {"input_variable": 1, "output_variable": 1111}
    assert result == {"output_variable": 1111}


def test_create_action_class_api():
    raw_action = BasicAction()
    created_action = create_action(raw_action, name="my_action")
    assert created_action.name == "my_action"
    assert created_action.reads == raw_action.reads
    assert created_action.writes == raw_action.writes
    assert created_action.tags == raw_action.tags


def test_create_action_fn_api():
    @action(reads=["input_variable"], writes=["output_variable"], tags=["tag1", "tag2"])
    def test_action(state: State) -> Tuple[dict, State]:
        result = {"output_variable": state["input_variable"]}
        return result, state.update(output_variable=result["output_variable"])

    created_action = create_action(test_action, name="my_action")
    assert created_action.name == "my_action"
    assert created_action.reads == ["input_variable"]
    assert created_action.writes == ["output_variable"]
    assert created_action.single_step
    assert created_action.tags == ["tag1", "tag2"]
    result, state = created_action.run_and_update(State({"input_variable": "foo"}))
    assert result == {"output_variable": "foo"}
    assert state.get_all() == {"input_variable": "foo", "output_variable": "foo"}


def test_create_action_fn_api_with_bind():
    @action(reads=["input_variable_1"], writes=["output_variable_1", "output_variable_2"])
    def test_action(state: State, input_variable_2: int) -> Tuple[dict, State]:
        result = {
            "output_variable_1": state["input_variable_1"],
            "output_variable_2": input_variable_2,
        }
        return result, state.update(**result)

    bound = test_action.bind(input_variable_2=2)
    created_action = create_action(bound, name="my_action")

    assert created_action.name == "my_action"
    result, state = created_action.run_and_update(State({"input_variable_1": "foo"}))
    assert result == {
        "output_variable_1": "foo",
        "output_variable_2": 2,
    }
    assert state.get_all() == {
        "input_variable_1": "foo",
        "output_variable_1": "foo",
        "output_variable_2": 2,
    }


def test_create_action_streaming_fn_api_with_bind():
    @streaming_action(reads=["input_variable"], writes=["output_variable"], tags=["tag1", "tag2"])
    def test_action(
        state: State, prefix: str
    ) -> Generator[Tuple[dict, Optional[State]], None, None]:
        buffer = []
        for c in prefix + state["input_variable"]:
            buffer.append(c)
            yield {"output_variable": c}, None  # intermediate results
        result = {"output_variable": "".join(buffer)}
        yield result, state.update(output_variable=result["output_variable"])

    created_action = create_action(test_action.bind(prefix="prefix_"), name="my_action")
    assert created_action.streaming
    assert isinstance(created_action, SingleStepStreamingAction)
    assert created_action.name == "my_action"
    assert created_action.reads == ["input_variable"]
    assert created_action.writes == ["output_variable"]
    assert created_action.tags == ["tag1", "tag2"]
    assert created_action.single_step
    gen = created_action.stream_run_and_update(State({"input_variable": "foo"}))
    out = [item for item in gen]
    final_result, state = out[-1]
    intermediate_results = [item[0]["output_variable"] for item in out[:-1]]
    assert final_result == {"output_variable": "prefix_foo"}
    assert state.get_all() == {"input_variable": "foo", "output_variable": "prefix_foo"}
    assert intermediate_results == list("prefix_foo")


async def test_create_action_streaming_fn_api_with_bind_async():
    @streaming_action(reads=["input_variable"], writes=["output_variable"], tags=["tag1", "tag2"])
    async def test_action(
        state: State, prefix: str
    ) -> AsyncGenerator[Tuple[dict, Optional[State]], None]:
        buffer = []
        for c in prefix + state["input_variable"]:
            buffer.append(c)
            yield {"output_variable": c}, None  # intermediate results
            await asyncio.sleep(0.01)
        joined = "".join(buffer)
        yield {"output_variable": joined}, state.update(output_variable=joined)

    created_action = create_action(test_action.bind(prefix="prefix_"), name="my_action")
    assert created_action.streaming  # streaming
    assert created_action.is_async()  # async
    assert isinstance(created_action, SingleStepStreamingAction)
    assert created_action.name == "my_action"
    assert created_action.reads == ["input_variable"]
    assert created_action.writes == ["output_variable"]
    assert created_action.single_step
    assert created_action.tags == ["tag1", "tag2"]
    gen = created_action.stream_run_and_update(State({"input_variable": "foo"}))
    out = [item async for item in gen]
    final_result, state = out[-1]
    intermediate_results = [item[0]["output_variable"] for item in out[:-1]]
    assert final_result == {"output_variable": "prefix_foo"}
    assert state.get_all() == {"input_variable": "foo", "output_variable": "prefix_foo"}
    assert intermediate_results == list("prefix_foo")


def test_create_action_undecorated_function():
    def test_action(state: State) -> Tuple[dict, State]:
        result = {"output_variable": state["input_variable"]}
        return result, state.update(output_variable=result["output_variable"])

    with pytest.raises(ValueError, match="not a valid action"):
        create_action(test_action, name="my_action")


def test_streaming_action_stream_run():
    class SimpleStreamingAction(StreamingAction):
        def stream_run(
            self, state: State, **run_kwargs
        ) -> Generator[Tuple[dict, Optional[State]], None, None]:
            buffer = []
            for char in state["echo"]:
                yield {"response": char}, None
                buffer.append(char)
            yield {"response": "".join(buffer)}, state.update(response="".join(buffer))

        @property
        def reads(self) -> list[str]:
            return []

        @property
        def writes(self) -> list[str]:
            return ["response"]

        def update(self, result: dict, state: State) -> State:
            return state.update(**result)

    action = SimpleStreamingAction()
    STR = "test streaming action"
    result, state_update = action.run(State({"echo": STR}))
    assert result["response"] == STR
    assert state_update["response"] == STR


async def test_streaming_action_stream_run_async():
    class SimpleAsyncStreamingAction(AsyncStreamingAction):
        async def stream_run(self, state: State, **run_kwargs) -> AsyncGenerator[dict, None]:
            buffer = []
            for char in state["echo"]:
                yield {"response": char}, None
                await asyncio.sleep(0.01)
                buffer.append(char)
            yield {"response": "".join(buffer)}

        @property
        def reads(self) -> list[str]:
            return []

        @property
        def writes(self) -> list[str]:
            return ["response"]

        def update(self, result: dict, state: State) -> State:
            return state.update(**result)

    action = SimpleAsyncStreamingAction()
    STR = "test streaming action"
    result = await action.run(State({"echo": STR}))
    state_update = action.update(result, State({"echo": STR}))
    assert result["response"] == STR
    assert state_update["response"] == STR


def sample_generator(chars: str) -> Generator[Tuple[dict, Optional[State]], None, None]:
    buffer = []
    for c in chars:
        buffer.append(c)
        yield {"response": c}, None
    joined = "".join(buffer)
    yield {"response": joined}, State({"response": joined})


def test_streaming_result_container_iterate():
    string_value = "test streaming action"
    container = StreamingResultContainer(
        sample_generator(string_value),
        initial_state=State(),
        process_result=lambda r, s: (r, s),
        callback=lambda s, r, e: None,
    )
    assert [item["response"] for item in list(container)] == list(string_value)
    result, state = container.get()
    assert result["response"] == string_value


def test_streaming_result_get_runs_through():
    string_value = "test streaming action"
    container = StreamingResultContainer(
        sample_generator(string_value),
        initial_state=State(),
        process_result=lambda r, s: (r, s),
        callback=lambda s, r, e: None,
    )
    result, state = container.get()
    assert result["response"] == string_value


def test_streaming_result_callback_called():
    called = []
    string_value = "test streaming action"

    container = StreamingResultContainer(
        sample_generator(string_value),
        # initial state is here solely for returning debugging so we can return an
        # state to the user in the case of failure
        initial_state=State({"foo": "bar"}),
        process_result=lambda r, s: (r, s),
        callback=lambda s, r, e: called.append((s, r, e)),
    )
    container.get()
    assert len(called) == 1
    state, result, error = called[0]
    assert result["response"] == string_value
    assert state["response"] == string_value
    assert error is None


def test_streaming_result_callback_error():
    """This tests whether the callback is called when an error occurs in the generator. Note that try/except
    blocks -- this is required so we can end up delegating to the generators closing capability"""

    class SentinelError(Exception):
        pass

    try:
        called = []
        string_value = "test streaming action"
        container = StreamingResultContainer(
            sample_generator(string_value),
            initial_state=State({"foo": "bar"}),
            process_result=lambda r, s: (r, s),
            callback=lambda r, s, e: called.append((r, s, e)),
        )
        try:
            for _ in container:
                raise SentinelError("error")
        finally:
            assert len(called) == 1
            ((result, state, error),) = called
            assert state["foo"] == "bar"
            assert result is None
            # Exception is currently not exactly what we want, so won't assert on that.
            # See note in StreamingResultContainer
    except SentinelError:
        pass


async def sample_async_generator(chars: str) -> AsyncGenerator[Tuple[dict, Optional[State]], None]:
    buffer = []
    for c in chars:
        buffer.append(c)
        yield {"response": c}, None
        await asyncio.sleep(0.01)
    joined = "".join(buffer)
    yield {"response": joined}, State({"response": joined})


async def test_streaming_result_container_iterate_async():
    async def callback(r: dict, s: State, e: Exception):
        pass

    string_value = "test streaming action"
    container = AsyncStreamingResultContainer(
        sample_async_generator(string_value),
        initial_state=State(),
        process_result=lambda r, s: (r, s),
        callback=callback,
    )
    assert [item["response"] async for item in container] == list(string_value)
    result, state = await container.get()
    assert result["response"] == string_value


async def test_streaming_result_get_runs_through_async():
    async def callback(r: dict, s: State, e: Exception):
        pass

    string_value = "test streaming action"
    container = AsyncStreamingResultContainer(
        sample_async_generator(string_value),
        initial_state=State(),
        process_result=lambda r, s: (r, s),
        callback=callback,
    )
    result, state = await container.get()
    assert result["response"] == string_value


async def test_streaming_result_callback_called_async():
    called = []
    string_value = "test streaming action"

    async def callback(r: Optional[dict], s: State, e: Exception):
        called.append((s, r, e))

    container = AsyncStreamingResultContainer(
        sample_async_generator(string_value),
        # initial state is here solely for returning debugging so we can return an
        # state to the user in the case of failure
        initial_state=State({"foo": "bar"}),
        process_result=lambda r, s: (r, s),
        callback=callback,
    )
    await container.get()
    assert len(called) == 1
    result, state, error = called[0]
    assert result["response"] == string_value
    assert state["response"] == string_value
    assert error is None


def test_streaming_result_callback_error_async():
    """Oi. This can't use pytest-asyncio because pytest-asyncio doesn't shutdown async gens.
    I sure hope our customer's stuff shuts down async gens.

    See https://github.com/pytest-dev/pytest-asyncio/issues/759 for more details.

    """
    called = []

    class SentinelError(Exception):
        pass

    async def test_fn():
        try:

            async def callback(r: Optional[dict], s: State, e: Exception):
                called.append((r, s, e))

            string_value = "test streaming action"
            container = AsyncStreamingResultContainer(
                sample_async_generator(string_value),
                initial_state=State({"foo": "bar"}),
                process_result=lambda r, s: (r, s),
                callback=callback,
            )
            async for _ in container:
                raise SentinelError("error")
                # Exception is currently not exactly what we want, so won't assert on that.
                # See note in StreamingResultContainer
        except SentinelError:
            pass

    asyncio.run(test_fn())
    assert len(called) == 1
    ((result, state, error),) = called
    assert state["foo"] == "bar"
    assert result is None


def test_derive_inputs_from_fn_state_only():
    def fn(state):
        ...

    bound_params = {}
    required, optional = derive_inputs_from_fn(bound_params, fn)
    assert required == []
    assert optional == []


def test_derive_inputs_from_fn_state_and_required():
    def fn(state, a, b):
        ...

    bound_params = {"state": 1}
    required, optional = derive_inputs_from_fn(bound_params, fn)
    assert required == ["a", "b"]
    assert optional == []


def test_derive_inputs_from_fn_state_required_and_optional():
    def fn(state, a, b=2):
        ...

    bound_params = {"state": 1}
    required, optional = derive_inputs_from_fn(bound_params, fn)
    assert required == ["a"]
    assert optional == ["b"]


def test_derive_inputs_from_fnh_state_and_all_bound_except_state():
    def fn(state, a, b):
        ...

    bound_params = {"a": 1, "b": 2}
    required, optional = derive_inputs_from_fn(bound_params, fn)
    assert required == []
    assert optional == []


def test_non_existent_bound_parameters():
    def fn(state, a):
        ...

    bound_params = {"a": 1, "non_existent": 2}
    required, optional = derive_inputs_from_fn(bound_params, fn)
    assert required == []
    assert optional == []


def test_undeclared_state_read_raises_error():
    with pytest.raises(ValueError):

        @action(reads=["foo"], writes=[])
        def bad_action(state: State):
            _ = state["bar"]
            return {}, state


def test_declared_state_read_passes():
    @action(reads=["foo"], writes=[])
    def good_action(state: State):
        _ = state["foo"]
        return {}, state


def test_multiple_undeclared_reads_interleaved():
    with pytest.raises(ValueError) as exc:

        @action(reads=["foo"], writes=[])
        def bad_action(state: State):
            _ = state["foo"]
            _ = state["bar"]
            _ = state["baz"]
            return {}, state

    message = str(exc.value)
    assert "bar" in message
    assert "baz" in message


def test_pydantic_action_not_impacted():
    try:
        from pydantic import BaseModel
    except ImportError:
        pytest.skip("pydantic not installed")

    class MyState(BaseModel):
        foo: str

    @action.pydantic(
        reads=["foo"],
        writes=["foo"],
        state_input_type=MyState,
        state_output_type=MyState,
    )
    def good_action(state: MyState):
        return {"foo": state.foo}

    # ensure decoration didn't raise and action is creatable
    from burr.core.action import create_action

    create_action(good_action, name="test")


class TestTypeEraser:
    def test_sync_run(self):
        class MyAction(Action):
            @property
            def reads(self) -> list[str]:
                return ["counter"]

            @type_eraser
            def run(self, state: State, increment_by: int) -> dict:
                return {"counter": state["counter"] + increment_by}

            @property
            def writes(self) -> list[str]:
                return ["counter"]

            def update(self, result: dict, state: State) -> State:
                return state.update(**result)

            @property
            def inputs(self) -> list[str]:
                return ["increment_by"]

        a = MyAction()
        result = a.run(State({"counter": 0}), increment_by=5)
        assert result == {"counter": 5}
        assert a.is_async() is False

    def test_async_run(self):
        class MyAsyncAction(Action):
            @property
            def reads(self) -> list[str]:
                return ["counter"]

            @type_eraser
            async def run(self, state: State, increment_by: int) -> dict:
                return {"counter": state["counter"] + increment_by}

            @property
            def writes(self) -> list[str]:
                return ["counter"]

            def update(self, result: dict, state: State) -> State:
                return state.update(**result)

            @property
            def inputs(self) -> list[str]:
                return ["increment_by"]

        a = MyAsyncAction()
        assert a.is_async() is True
        result = asyncio.run(a.run(State({"counter": 0}), increment_by=5))
        assert result == {"counter": 5}

    def test_sync_stream_run(self):
        class MyStreamingAction(StreamingAction):
            @property
            def reads(self) -> list[str]:
                return ["items"]

            @type_eraser
            def stream_run(self, state: State, prefix: str) -> Generator[dict, None, None]:
                for item in state["items"]:
                    yield {"val": f"{prefix}_{item}"}

            @property
            def writes(self) -> list[str]:
                return ["result"]

            def update(self, result: dict, state: State) -> State:
                return state.update(**result)

            @property
            def inputs(self) -> list[str]:
                return ["prefix"]

        a = MyStreamingAction()
        results = list(a.stream_run(State({"items": ["a", "b"]}), prefix="x"))
        assert results == [{"val": "x_a"}, {"val": "x_b"}]

    def test_async_stream_run(self):
        class MyAsyncStreamingAction(AsyncStreamingAction):
            @property
            def reads(self) -> list[str]:
                return ["items"]

            @type_eraser
            async def stream_run(self, state: State, prefix: str) -> AsyncGenerator[dict, None]:
                for item in state["items"]:
                    yield {"val": f"{prefix}_{item}"}

            @property
            def writes(self) -> list[str]:
                return ["result"]

            def update(self, result: dict, state: State) -> State:
                return state.update(**result)

            @property
            def inputs(self) -> list[str]:
                return ["prefix"]

        a = MyAsyncStreamingAction()
        assert a.is_async() is True

        async def collect():
            return [item async for item in a.stream_run(State({"items": ["a", "b"]}), prefix="x")]

        results = asyncio.run(collect())
        assert results == [{"val": "x_a"}, {"val": "x_b"}]

    def test_preserves_wrapped_name(self):
        class MyAction(Action):
            @property
            def reads(self) -> list[str]:
                return []

            @type_eraser
            def run(self, state: State, custom_param: str) -> dict:
                return {}

            @property
            def writes(self) -> list[str]:
                return []

            def update(self, result: dict, state: State) -> State:
                return state

            @property
            def inputs(self) -> list[str]:
                return []

        assert MyAction().run.__name__ == "run"
        assert MyAction().run.__wrapped__.__name__ == "run"

    def test_exported_from_burr_core(self):
        from burr.core import type_eraser as te

        assert te is type_eraser

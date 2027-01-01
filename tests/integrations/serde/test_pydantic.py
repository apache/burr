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

import datetime
import decimal
import enum
import json
import pathlib
import re
import uuid
from collections import deque
from typing import Any, Dict, Iterable, List, Set, Tuple, Union

import pytest
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    SecretBytes,
    SecretStr,
    field_serializer,
    model_validator,
)

from burr.core import serde, state
from burr.integrations.serde.pydantic import (
    SecurityWarning,
    _is_module_allowed,
    deserialize_pydantic,
    set_allowlist,
)


class User(BaseModel):
    name: str
    email: str


class Address(BaseModel):
    city: str


def test_serde_of_pydantic_model():
    user = User(name="John Doe", email="john.doe@example.com")
    og = state.State({"user": user})
    serialized = og.serialize()
    assert serialized == {
        "user": {
            serde.KEY: "pydantic",
            "__pydantic_class": "test_pydantic.User",
            "email": "john.doe@example.com",
            "name": "John Doe",
        }
    }
    ng = state.State.deserialize(serialized)
    assert isinstance(ng["user"], User)
    assert ng["user"].name == "John Doe"
    assert ng["user"].email == "john.doe@example.com"


def test_deserialize_pydantic_without_allowlist_warns():
    """Deserializing without an allowlist should emit a SecurityWarning."""
    payload = {
        serde.KEY: "pydantic",
        "__pydantic_class": "test_pydantic.User",
        "name": "Jane",
        "email": "jane@example.com",
    }
    with pytest.warns(SecurityWarning):
        result = deserialize_pydantic(payload.copy())
    assert isinstance(result, User)


def test_deserialize_pydantic_with_allowlist_accepts_allowed_module():
    """Deserializing with an allowlist should succeed for allowed modules."""
    payload = {
        serde.KEY: "pydantic",
        "__pydantic_class": "test_pydantic.User",
        "name": "Jane",
        "email": "jane@example.com",
    }
    # Exact module match
    result = deserialize_pydantic(payload.copy(), allowlist=["test_pydantic"])
    assert isinstance(result, User)

    # Prefix match (submodule style)
    result = deserialize_pydantic(payload.copy(), allowlist=["test_pydantic"])
    assert isinstance(result, User)

    # Broader prefix that covers test_pydantic as a submodule-style match
    result = deserialize_pydantic(payload.copy(), allowlist=["test_pydantic"])
    assert isinstance(result, User)


def test_deserialize_pydantic_with_allowlist_rejects_disallowed_module():
    """Deserializing with an allowlist should reject disallowed modules."""
    payload = {
        serde.KEY: "pydantic",
        "__pydantic_class": "attacker_module.MaliciousModel",
        "field": 1,
    }
    with pytest.raises(ValueError, match="not in the allowlist"):
        deserialize_pydantic(payload.copy(), allowlist=["test_pydantic"])


def test_deserialize_pydantic_with_global_allowlist():
    """Global allowlist set via set_allowlist() should be respected."""
    payload = {
        serde.KEY: "pydantic",
        "__pydantic_class": "test_pydantic.User",
        "name": "Jane",
        "email": "jane@example.com",
    }
    set_allowlist(["test_pydantic"])
    try:
        result = deserialize_pydantic(payload.copy())
        assert isinstance(result, User)

        blocked_payload = {
            serde.KEY: "pydantic",
            "__pydantic_class": "other_module.SomeClass",
            "field": 1,
        }
        with pytest.raises(ValueError, match="not in the allowlist"):
            deserialize_pydantic(blocked_payload.copy())
    finally:
        set_allowlist(None)


def test_is_module_allowed_logic():
    assert _is_module_allowed("foo", ["foo"]) is True
    assert _is_module_allowed("foo.bar", ["foo"]) is True
    assert _is_module_allowed("foo.bar.baz", ["foo"]) is True
    assert _is_module_allowed("foobar", ["foo"]) is False
    assert _is_module_allowed("foo", ["foo.bar"]) is False
    assert _is_module_allowed("foo.bar", ["foo.bar"]) is True
    assert _is_module_allowed("foo.bar.baz", ["foo.bar"]) is True
    assert _is_module_allowed("foo.barbaz", ["foo.bar"]) is False
    assert _is_module_allowed("foo", None) is True


def test_state_deserialize_with_allowlist_kwarg():
    """State.deserialize should pass through the allowlist kwarg."""
    user = User(name="Alice", email="alice@example.com")
    og = state.State({"user": user})
    serialized = og.serialize()

    # Allowed
    result = state.State.deserialize(serialized, allowlist=["test_pydantic"])
    assert isinstance(result["user"], User)

    # Blocked
    malicious_serialized = {
        "user": {
            serde.KEY: "pydantic",
            "__pydantic_class": "evil_module.EvilModel",
            "field": 1,
        }
    }
    with pytest.raises(ValueError, match="not in the allowlist"):
        state.State.deserialize(malicious_serialized, allowlist=["test_pydantic"])


class Color(enum.Enum):
    RED = "red"


class Move(enum.Enum):
    UP = (0, 1)


class Level(enum.Enum):
    ONE = 1


class Message(BaseModel):
    sent_at: datetime.datetime


class Everything(BaseModel):
    """Values that ``json.dumps`` rejects, but that have to be saved and loaded."""

    at: datetime.datetime
    day: datetime.date
    wait: datetime.timedelta
    uid: uuid.UUID
    price: decimal.Decimal
    color: Color
    tags: Set[int]
    url: HttpUrl
    folder: pathlib.PurePosixPath
    by_day: Dict[datetime.date, int]
    by_id: Dict[uuid.UUID, Message]
    messages: List[Message]


class StrictMessage(BaseModel):
    model_config = ConfigDict(strict=True)

    sent_at: datetime.datetime
    uid: uuid.UUID
    color: Color
    pair: Tuple[int, str]


class Session(Message):
    token: str
    score: float

    @field_serializer("token", when_used="json")
    def mask_token(self, value):
        return "***"

    @field_serializer("score", when_used="json")
    def round_score(self, value):
        return round(value, 1)


class Reference(Message):
    ref: Union[uuid.UUID, datetime.date, str]


class StrictId(BaseModel):
    model_config = ConfigDict(strict=True)

    id: Union[int, str] = Field(union_mode="left_to_right")


class AcceptsText(BaseModel):
    anything: Any
    date_or_text: Union[datetime.datetime, str]


class HasAny(BaseModel):
    value: Any


class Reply(BaseModel):
    replies: List["Reply"] = []


class ToolCalls(BaseModel):
    calls: Iterable[Dict[str, str]]


class Renamed(StrictMessage):
    note: str = ""

    @model_validator(mode="before")
    @classmethod
    def read_old_name(cls, data):
        if "comment" in data:
            note = data.pop("comment")
            return {**data, "note": note}
        return data


class Handle:
    pass


UID = uuid.UUID("12345678-1234-5678-1234-567812345678")
SENT_AT = datetime.datetime(2026, 12, 31, 10, 0, 0, 123456, tzinfo=datetime.timezone.utc)
STRICT = StrictMessage(sent_at=SENT_AT, uid=UID, color=Color.RED, pair=(1, "a"))


def _save_and_load(model):
    """Does what a persister does: stores the state as JSON text and reads it back."""
    text = json.dumps(state.State({"model": model}).serialize())
    return state.State.deserialize(json.loads(text), allowlist=["test_pydantic"])["model"]


@pytest.mark.parametrize(
    "model",
    [
        Everything(
            at=SENT_AT,
            day=SENT_AT.date(),
            wait=datetime.timedelta(days=1, microseconds=5),
            uid=UID,
            price="1.10",
            color="red",
            tags=[1, 2],
            url="https://example.com/a",
            folder="/tmp/docs",
            by_day={SENT_AT.date(): 1},
            by_id={UID: Message(sent_at=SENT_AT)},
            messages=[Message(sent_at=SENT_AT)],
        ),
        STRICT,
    ],
    ids=["lax", "strict"],
)
def test_model_with_values_json_cannot_hold_round_trips(model):
    """The saved state has to be valid JSON, and loading it has to restore the same types."""
    assert _save_and_load(model) == model


@pytest.mark.parametrize(
    "model",
    [
        # Serializers for JSON output only are meant for API replies, not for saved state.
        Session(sent_at=SENT_AT, token="tok-1", score=0.123),
        # Text that looks like another member of the union stays text.
        Reference(sent_at=SENT_AT, ref=str(UID)),
        Reference(sent_at=SENT_AT, ref="2026-12-31"),
        # Without the first, normal validation this would load as the number 5.
        StrictId(id="5"),
    ],
    ids=["json-only serializers", "uuid text", "date text", "strict text"],
)
def test_values_json_can_hold_are_not_changed(model):
    restored = _save_and_load(model)
    assert restored == model
    assert [type(v) for _, v in restored] == [type(v) for _, v in model]


def test_date_in_a_field_that_accepts_text_is_loaded_as_text():
    """Known limit: the stored text doesn't say that it was a date."""
    restored = _save_and_load(AcceptsText(anything=SENT_AT, date_or_text=SENT_AT))
    text = "2026-12-31T10:00:00.123456Z"
    assert (restored.anything, restored.date_or_text) == (text, text)


def test_model_json_can_hold_is_stored_as_before():
    """``to_jsonable_python`` on the whole model would fail here, it stops at 127 levels."""
    reply = Reply()
    for _ in range(150):
        reply = Reply(replies=[reply])
    assert _save_and_load(reply) == reply


def test_saving_does_not_empty_an_iterator():
    """OpenAI types ``tool_calls`` as ``Iterable``, and the next action still has to read them."""
    model = ToolCalls(calls=[{"id": "call-1"}])
    state.State({"model": model}).serialize()
    assert list(model.calls) == [{"id": "call-1"}]


def test_second_try_uses_the_stored_values():
    """The first try fails for a strict model, after its validator has removed a key."""
    stored = json.loads(json.dumps(state.State({"m": Renamed(**dict(STRICT))}).serialize()))
    del stored["m"]["note"]
    stored["m"]["comment"] = "keep me"
    assert state.State.deserialize(stored, allowlist=["test_pydantic"])["m"].note == "keep me"


SECRET = SecretStr("hunter2")


@pytest.mark.parametrize(
    "value",
    [
        SECRET,
        SecretBytes(b"hunter2"),
        [SECRET],
        (SECRET,),
        {SECRET},
        frozenset([SECRET]),
        deque([SECRET]),
        {SECRET: 1},
        {(1, 2): 3},
        {frozenset([1]): 2},
        {Move.UP: 1},
        {UID: 1, str(UID): 2},
        {Level.ONE: 1, "1": 2},
        {1: SENT_AT, "1": SENT_AT},
        {None: SENT_AT, "null": SENT_AT},
        iter([1]),
        b"text",
        re.compile("stop", re.IGNORECASE),
        Handle(),
    ],
    ids=lambda value: type(value).__name__,
)
def test_value_that_cannot_be_restored_still_fails_to_save(value):
    """An error is better than a saved ``**********``, or text that can't be turned back."""
    serialized = state.State({"model": HasAny(value=value)}).serialize()
    with pytest.raises(TypeError):
        json.dumps(serialized)


def test_validation_error_names_only_the_wrong_field():
    """A strict model rejects dates stored as text at first, which must not be reported."""
    serialized = state.State({"m": STRICT}).serialize()
    del serialized["m"]["pair"]
    with pytest.raises(ValueError, match="1 validation error for StrictMessage\npair\n"):
        state.State.deserialize(serialized, allowlist=["test_pydantic"])

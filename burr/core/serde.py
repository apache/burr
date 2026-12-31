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

from functools import singledispatch
from typing import Any, Union

KEY = "__burr_serde__"
# Marker used to wrap an ordinary dictionary that itself contains KEY. Without
# it, such a dictionary is indistinguishable from a serde envelope and
# `deserialize` fails -- or dispatches to an unrelated deserializer -- when the
# value is read back.
ESCAPED_DICT = "burr.dict"
# Markers for the plain containers JSON cannot represent natively. They are
# wrapped in an envelope (like ESCAPED_DICT) so deserialize can restore the
# exact type instead of the str() the default serializer used to produce.
TUPLE = "burr.tuple"
SET = "burr.set"
FROZENSET = "burr.frozenset"
# Key an envelope stores its contents under.
PAYLOAD_KEY = "value"


class StringDispatch:
    """Class to capture how to deserialize something.

    We register a key with a deserializer function. It's like single dispatch
    but based on a string key value.

    Example usage:

    .. code-block:: python

        from burr.core import serde

        @serde.deserializer.register("pickle")
        def deserialize_pickle(value: dict, pickle_kwargs: dict = None, **kwargs) -> cls:
            if pickle_kwargs is None:
                pickle_kwargs = {}
            return pickle.loads(value["value"], **pickle_kwargs)

    What this does is register the function `deserialize_pickle` with the key "pickle".
    This should mirror the appropriate serialization function - which is what sets the key value
    to match the deserializer function against.

    Notice that this namespaces its kwargs. This is important because we don't want to have
    a collision with other kwargs that might be passed in.
    """

    def __init__(self):
        self.func_map = {}

    def register(self, key):
        def decorator(func):
            self.func_map[key] = func
            return func

        return decorator

    def call(self, key, *args, **kwargs):
        if key in self.func_map:
            return self.func_map[key](*args, **kwargs)
        else:
            raise ValueError(
                f"No deserializer registered for key: '{key}'. "
                f"Registered keys: {sorted(self.func_map)}. "
                f"Make sure the module registering the deserializer for '{key}' has been "
                f"imported (e.g. `import burr.integrations.serde.pandas` for 'pandas.DataFrame')."
            )


deserializer = StringDispatch()


def deserialize(value: Any, **kwargs) -> Any:
    """Main function to deserialize a value.

    Looks for a key in the value if it's a dictionary and calls the appropriate deserializer function.
    """
    if isinstance(value, dict):
        class_to_instantiate = value.get(KEY, None)
        if class_to_instantiate is not None:
            return deserializer.call(class_to_instantiate, value, **kwargs)
        else:
            return {k: deserialize(v, **kwargs) for k, v in value.items()}
    elif isinstance(value, list):
        return [deserialize(v, **kwargs) for v in value]
    else:
        return value


@singledispatch
def serialize(value, **kwargs) -> Any:
    """This is the default implementation for serializing a value.

    All other implementations should be registered with the `@serialize.register` decorator.

    Each function should output a dictionary, and include the `KEY` & value to use for deserialization.

    :param value: The value to serialize
    :param kwargs: Any additional keyword arguments. Each implementation should namespace their kwargs.
    :return: A dictionary representation of the value
    """
    if value is None:
        return None
    return str(value)


@serialize.register(str)
@serialize.register(int)
@serialize.register(float)
@serialize.register(bool)
def serialize_primitive(value, **kwargs) -> Union[str, int, float, bool]:
    return value


@serialize.register(dict)
def serialize_dict(value: dict, **kwargs) -> dict[str, Any]:
    serialized = {k: serialize(v, **kwargs) for k, v in value.items()}
    if KEY in value:
        return {KEY: ESCAPED_DICT, PAYLOAD_KEY: serialized}
    return serialized


@deserializer.register(ESCAPED_DICT)
def deserialize_escaped_dict(value: dict, **kwargs) -> dict[str, Any]:
    """Deserializes an ordinary dictionary that carries the serde marker key."""
    return {k: deserialize(v, **kwargs) for k, v in value[PAYLOAD_KEY].items()}


@serialize.register(list)
def serialize_list(value: list, **kwargs) -> list[Any]:
    return [serialize(v, **kwargs) for v in value]


@serialize.register(tuple)
def serialize_tuple(value: tuple, **kwargs) -> dict[str, Any]:
    return {KEY: TUPLE, PAYLOAD_KEY: [serialize(v, **kwargs) for v in value]}


@deserializer.register(TUPLE)
def deserialize_tuple(value: dict, **kwargs) -> tuple:
    return tuple(deserialize(v, **kwargs) for v in value[PAYLOAD_KEY])


def _serialize_set(value, marker: str, **kwargs) -> dict[str, Any]:
    # Sort by the serialized form so the output does not depend on the
    # set's iteration order (which varies between runs for strings).
    elements = sorted((serialize(v, **kwargs) for v in value), key=repr)
    return {KEY: marker, PAYLOAD_KEY: elements}


@serialize.register(set)
def serialize_set(value: set, **kwargs) -> dict[str, Any]:
    return _serialize_set(value, SET, **kwargs)


@deserializer.register(SET)
def deserialize_set(value: dict, **kwargs) -> set:
    return {deserialize(v, **kwargs) for v in value[PAYLOAD_KEY]}


@serialize.register(frozenset)
def serialize_frozenset(value: frozenset, **kwargs) -> dict[str, Any]:
    return _serialize_set(value, FROZENSET, **kwargs)


@deserializer.register(FROZENSET)
def deserialize_frozenset(value: dict, **kwargs) -> frozenset:
    return frozenset(deserialize(v, **kwargs) for v in value[PAYLOAD_KEY])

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

# try to import to serialize Pydantic Objects
import importlib
import json
import re
import uuid
import warnings
from collections import deque
from pathlib import PurePath
from typing import Any, Iterator, List, Optional

import pydantic

from burr.core import serde

# Global allowlist for pydantic deserialization.
# When set, only modules/classes whose fully-qualified module name
# matches an entry in this list (or starts with it, e.g. "mymodule.")
# will be imported during deserialization.
_global_allowlist: Optional[List[str]] = None


def set_allowlist(allowlist: Optional[List[str]]) -> None:
    """Set a global allowlist of permitted modules for pydantic deserialization.

    Each entry should be a fully-qualified module name (e.g. ``myapp.models``).
    Submodules are matched by prefix, so ``myapp`` allows ``myapp``, ``myapp.foo``,
    ``myapp.foo.bar``, etc.

    When an allowlist is set, ``deserialize_pydantic`` will reject any
    ``__pydantic_class`` whose module is not allowed, raising a ``ValueError``.

    :param allowlist: List of permitted module name prefixes, or ``None`` to clear.
    """
    global _global_allowlist
    _global_allowlist = allowlist


def _is_module_allowed(module_name: str, allowlist: Optional[List[str]]) -> bool:
    if allowlist is None:
        return True
    for prefix in allowlist:
        if module_name == prefix or module_name.startswith(prefix + "."):
            return True
    return False


def _to_json_types(value: Any) -> Any:
    """Converts the values that JSON can't hold, such as a ``datetime``, and keeps all others.

    Values that would be lost or changed also stay as they are, so that persisters reject them:
    secrets would become asterisks, patterns would lose their flags, tuples used as keys would
    become text, and reading an iterator would empty it for the running application. Bytes could
    load as other bytes, if the model reads text as base64.

    :param value: a dumped model, or a value inside it.
    :return: the value, converted if needed.
    """
    if value is None or isinstance(value, (str, int, float)):
        return value
    if isinstance(value, dict):
        result = {}
        for k, v in value.items():
            key = _to_json_types(k)
            # A list can't be a key, so a tuple or an Enum with a tuple as value stays as it is.
            result[k if isinstance(key, (list, dict)) else key] = _to_json_types(v)
        # JSON turns keys into text, so two keys such as 1 and "1" can become one. Then return the
        # dict unchanged, so that converting it doesn't hide the error that persisters raise.
        texts = {json.dumps(k) if k is None or isinstance(k, (int, float)) else k for k in result}
        return result if len(texts) == len(value) else value
    if isinstance(value, (list, tuple, set, frozenset, deque)):
        return [_to_json_types(item) for item in value]
    if hasattr(value, "get_secret_value"):
        return value
    if isinstance(value, (Iterator, re.Pattern, bytes, bytearray)):
        return value
    # Pydantic can't convert a PurePosixPath, and version 2.0 can't convert a UUID.
    if isinstance(value, (PurePath, uuid.UUID)):
        return str(value)
    # Not at the top of the file: with pydantic 1 that import fails, and Burr would then skip this
    # serializer and save models as plain text without an error.
    from pydantic_core import to_jsonable_python

    try:
        return to_jsonable_python(value)
    except Exception:  # not a type that pydantic knows
        return value


@serde.serialize.register(pydantic.BaseModel)
def serialize_pydantic(value: pydantic.BaseModel, **kwargs) -> dict:
    """Uses pydantic to dump the model to a dictionary and then adds the __pydantic_class to the dictionary.

    Values that JSON can't hold, such as a ``datetime`` or a ``UUID``, are converted so that
    persisters can store the result. If the field also accepts the stored form as another type,
    such as ``Any``, ``datetime | str`` or ``datetime | date``, the value can load as that type.
    Secrets are not converted.
    """
    # Not model_dump(mode="json"): it also runs serializers with when_used="json", which can mask
    # or round a value that has to come back unchanged.
    _dict = _to_json_types(value.model_dump())
    _dict[serde.KEY] = "pydantic"
    # get qualified name of pydantic class. The module name should be fully qualified.
    _dict["__pydantic_class"] = f"{value.__class__.__module__}.{value.__class__.__name__}"
    return _dict


@serde.deserializer.register("pydantic")
def deserialize_pydantic(
    value: dict, allowlist: Optional[List[str]] = None, **kwargs
) -> pydantic.BaseModel:
    """Deserializes a pydantic object from a dictionary.
    This will pop the __pydantic_class and then import the class.

    Security note: the module name is taken from the serialized payload.
    To mitigate arbitrary code execution from a compromised persistence
    backend, pass an ``allowlist`` of permitted modules, or call
    ``set_allowlist([...])`` globally.
    """
    value.pop(serde.KEY)
    pydantic_class_name = value.pop("__pydantic_class")
    module_name, class_name = pydantic_class_name.rsplit(".", 1)

    effective_allowlist = allowlist if allowlist is not None else _global_allowlist

    if effective_allowlist is not None:
        if not _is_module_allowed(module_name, effective_allowlist):
            raise ValueError(
                f"Pydantic deserialization blocked: module '{module_name}' "
                f"(class '{pydantic_class_name}') is not in the allowlist. "
                f"Add it to the allowlist or use set_allowlist() to permit it."
            )
    else:
        warnings.warn(
            f"Deserializing pydantic class '{pydantic_class_name}' without an allowlist. "
            "This is a security risk if the persistence backend is untrusted. "
            "Consider passing allowlist=... to State.deserialize() or calling "
            "burr.integrations.serde.pydantic.set_allowlist([...]).",
            SecurityWarning,
            stacklevel=2,
        )

    module = importlib.import_module(module_name)
    pydantic_class = getattr(module, class_name)
    # A "before" validator may change its input, so keep a copy for the second try.
    original = _to_json_types(value)
    try:
        return pydantic_class.model_validate(value)
    except pydantic.ValidationError:
        # Strict models don't accept a datetime or tuple in its stored form.
        return pydantic_class.model_validate(original, strict=False)


class SecurityWarning(Warning):
    """Warning issued when pydantic deserialization proceeds without an allowlist."""

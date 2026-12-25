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

"""Application tags as stored by the trackers and read by the tracking servers.

Trackers only ever append *assertions*: "this app has tag ``name`` with ``value``". An app's tags
are the distinct ``(name, value)`` pairs over all its assertions, so a name can have several values
(for example, after a resume with a different value). Readers aggregate them with
:func:`aggregate_tags`, and filter with :func:`parse_tag_filters`.

This module only uses the standard library so the trackers can use it without the server extras.
"""

import dataclasses
import datetime
import json
import logging
from typing import Any, Dict, Iterable, List, Literal, Mapping, Optional, Sequence, Tuple, Union

logger = logging.getLogger(__name__)

# An app's tags are returned with every listing, so cap how many one app can contribute. Storage
# keeps everything; this only bounds what readers return.
MAX_AGGREGATED_TAG_PAIRS = 256

WILDCARD = "*"

# The local tracker appends assertions to this file in each app's directory.
TAGS_FILENAME = "tags.jsonl"

TagSource = Literal["tracker", "user"]


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


@dataclasses.dataclass(frozen=True)
class TagAssertion:
    """One appended statement that an application has a tag.

    :param name: Tag name.
    :param value: Tag value.
    :param source: ``"tracker"`` for tags set in code with ``ApplicationBuilder.with_tags``, and
        ``"user"`` for tags added later (for example, from the UI).
    :param at: When this was written, as an ISO 8601 UTC timestamp. Older or hand-written records
        may not have one.
    """

    name: str
    value: str
    source: TagSource = "tracker"
    at: Optional[str] = dataclasses.field(default_factory=_now)

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)

    def to_json_line(self) -> str:
        """A single line of JSON, ending in a newline. ``json.dumps`` escapes newlines in values."""
        return json.dumps(self.to_dict()) + "\n"

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "TagAssertion":
        """Reads an assertion, ignoring unknown fields so newer writers stay readable.

        :raises ValueError: If ``name`` or ``value`` is missing or not a string.
        """
        name, value = raw.get("name"), raw.get("value")
        if not isinstance(name, str) or not isinstance(value, str):
            raise ValueError(f"A tag needs a string name and value, got {dict(raw)!r}.")
        return cls(name=name, value=value, source=raw.get("source", "tracker"), at=raw.get("at"))


def aggregate_tags(
    assertions: Iterable[Union[TagAssertion, Tuple[str, str]]],
    app_id: Optional[str] = None,
    max_pairs: Optional[int] = MAX_AGGREGATED_TAG_PAIRS,
) -> Dict[str, List[str]]:
    """Collapses assertions into an app's tags: names to their sorted, distinct values.

    Names are sorted too, so the result is deterministic. If there are more than ``max_pairs``
    distinct pairs, the first ones in sorted order are kept and a warning is logged.

    :param assertions: Assertions, or ``(name, value)`` pairs.
    :param app_id: Only used in the warning.
    :param max_pairs: How many pairs to keep. ``None`` keeps every pair: use that for tags that
        filters are matched against, so a filter sees all of them, and cap with
        :func:`cap_tags` only what is returned.
    """
    pairs = set()
    for assertion in assertions:
        if isinstance(assertion, TagAssertion):
            pairs.add((assertion.name, assertion.value))
        else:
            pairs.add(tuple(assertion))
    ordered = sorted(pairs)
    if max_pairs is not None and len(ordered) > max_pairs:
        logger.warning(
            "Application %s has %d distinct tags; returning the first %d.",
            app_id if app_id is not None else "<unknown>",
            len(ordered),
            max_pairs,
        )
        ordered = ordered[:max_pairs]
    out: Dict[str, List[str]] = {}
    for name, value in ordered:
        out.setdefault(name, []).append(value)
    return out


def cap_tags(
    tags: Mapping[str, Sequence[str]], app_id: Optional[str] = None
) -> Dict[str, List[str]]:
    """Caps an app's aggregated tags at ``MAX_AGGREGATED_TAG_PAIRS`` pairs, keeping the first
    ones in sorted order, as :func:`aggregate_tags` does.

    :param tags: Tag names to their values.
    :param app_id: Only used in the warning.
    """
    return aggregate_tags(
        ((name, value) for name, values in tags.items() for value in values), app_id=app_id
    )


def read_tag_lines(text: str, origin: str = "<tags>") -> List[TagAssertion]:
    """Reads assertions written one JSON object per line (``tags.jsonl``).

    Blank lines are skipped. Unreadable lines, such as a last line cut off when a process died
    mid-write, are skipped too, with a single warning for the whole text.

    :param text: The file's contents.
    :param origin: Where the text came from, for the warning.
    """
    out: List[TagAssertion] = []
    skipped = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            if not isinstance(raw, dict):
                raise ValueError(f"expected an object, got {raw!r}")
            out.append(TagAssertion.from_dict(raw))
        except ValueError:  # includes json.JSONDecodeError
            skipped += 1
    if skipped:
        logger.warning("Skipped %d unreadable tag line(s) in %s.", skipped, origin)
    return out


class TagFilterError(ValueError):
    """A tag filter is malformed. Servers report this to the caller as a bad request."""


@dataclasses.dataclass(frozen=True)
class TagFilter:
    """A filter on one tag name.

    - ``value is None``: the app has the name, with any value (``name:*``).
    - ``prefix``: some value starts with ``value`` (``name:value*``).
    - Otherwise, some value equals ``value`` (``name:value``).

    Matching is case-sensitive.
    """

    name: str
    value: Optional[str]
    prefix: bool = False

    def matches(self, tags: Mapping[str, Sequence[str]]) -> bool:
        values = tags.get(self.name)
        if values is None:
            return False
        if self.value is None:
            return True
        if self.prefix:
            return any(v.startswith(self.value) for v in values)
        return self.value in values

    def __str__(self) -> str:
        if self.value is None:
            return f"{self.name}:{WILDCARD}"
        return f"{self.name}:{self.value}{WILDCARD if self.prefix else ''}"


def parse_tag_filter(raw: str) -> TagFilter:
    """Parses one filter: ``name:value``, ``name:*`` or ``name:prefix*``.

    Tag names have no ``:``, so the value is everything after the first one. ``*`` is only
    allowed as the last character of the value: other wildcards can't use an index.

    :raises TagFilterError: If the filter is malformed.
    """
    name, separator, value = raw.partition(":")
    if not separator or not name:
        raise TagFilterError(f"A tag filter is written as name:value, got {raw!r}.")
    if WILDCARD in name:
        raise TagFilterError(f"Tag names can't contain {WILDCARD!r}, got {raw!r}.")
    if value == WILDCARD:
        return TagFilter(name=name, value=None)
    prefix = value.endswith(WILDCARD)
    if prefix:
        value = value[: -len(WILDCARD)]
    if WILDCARD in value:
        raise TagFilterError(
            f"{WILDCARD!r} is only allowed at the end of a tag filter's value "
            f"(name:*, name:prefix*), got {raw!r}."
        )
    return TagFilter(name=name, value=value, prefix=prefix)


def parse_tag_filters(raw: Iterable[str]) -> List[TagFilter]:
    """Parses filters that an app must all match.

    :raises TagFilterError: If a filter is malformed, or a name is filtered on more than once
        (reserved so repeating a name can mean "or" later).
    """
    out: List[TagFilter] = []
    seen = set()
    for item in raw:
        tag_filter = parse_tag_filter(item)
        if tag_filter.name in seen:
            raise TagFilterError(f"Tag {tag_filter.name!r} is filtered on more than once.")
        seen.add(tag_filter.name)
        out.append(tag_filter)
    return out

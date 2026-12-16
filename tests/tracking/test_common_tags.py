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

import json
import logging

import pytest

from burr.tracking.common.tags import (
    MAX_AGGREGATED_TAG_PAIRS,
    TagAssertion,
    TagFilter,
    TagFilterError,
    aggregate_tags,
    cap_tags,
    parse_tag_filter,
    parse_tag_filters,
    read_tag_lines,
)

# --- TagAssertion ---


def test_assertion_defaults_to_tracker_source_and_sets_time():
    assertion = TagAssertion(name="env", value="prod")
    assert assertion.source == "tracker"
    assert assertion.at.endswith("+00:00")


def test_assertion_json_line_round_trips():
    assertion = TagAssertion(
        name="env", value="prod", source="user", at="2026-12-14T00:00:00+00:00"
    )
    line = assertion.to_json_line()
    assert line.endswith("\n")
    assert "\n" not in line[:-1]
    assert json.loads(line) == {
        "name": "env",
        "value": "prod",
        "source": "user",
        "at": "2026-12-14T00:00:00+00:00",
    }
    assert TagAssertion.from_dict(json.loads(line)) == assertion


def test_assertion_json_line_escapes_newlines_in_values():
    line = TagAssertion(name="note", value="a\nb").to_json_line()
    assert line.count("\n") == 1
    assert TagAssertion.from_dict(json.loads(line)).value == "a\nb"


def test_assertion_from_dict_tolerates_missing_optional_fields():
    assertion = TagAssertion.from_dict({"name": "env", "value": "prod"})
    assert assertion.source == "tracker"
    assert assertion.at is None


def test_assertion_from_dict_ignores_unknown_fields():
    assertion = TagAssertion.from_dict({"name": "env", "value": "prod", "op": "add"})
    assert (assertion.name, assertion.value) == ("env", "prod")


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"name": "env"},
        {"value": "prod"},
        {"name": 1, "value": "x"},
        {"name": "x", "value": None},
    ],
)
def test_assertion_from_dict_rejects_malformed(raw):
    with pytest.raises(ValueError):
        TagAssertion.from_dict(raw)


# --- aggregate_tags ---


def test_aggregate_empty():
    assert aggregate_tags([]) == {}


def test_aggregate_dedupes_and_sorts_values_and_names():
    pairs = [("team", "search"), ("env", "prod"), ("env", "dev"), ("env", "prod")]
    result = aggregate_tags(pairs)
    assert result == {"env": ["dev", "prod"], "team": ["search"]}
    assert list(result) == ["env", "team"]


def test_aggregate_accepts_assertions():
    result = aggregate_tags(
        [
            TagAssertion(name="env", value="dev"),
            TagAssertion(name="env", value="dev", source="user"),
        ]
    )
    assert result == {"env": ["dev"]}


def test_aggregate_caps_pairs_and_warns(caplog):
    pairs = [(f"n{i:04d}", "v") for i in range(MAX_AGGREGATED_TAG_PAIRS + 10)]
    with caplog.at_level(logging.WARNING):
        result = aggregate_tags(pairs, app_id="my-app")
    assert sum(len(v) for v in result.values()) == MAX_AGGREGATED_TAG_PAIRS
    # the kept pairs are the first ones in sorted order, so the result is deterministic
    assert "n0000" in result and f"n{MAX_AGGREGATED_TAG_PAIRS - 1:04d}" in result
    assert f"n{MAX_AGGREGATED_TAG_PAIRS:04d}" not in result
    assert "my-app" in caplog.text


def test_aggregate_at_cap_does_not_warn(caplog):
    pairs = [(f"n{i:04d}", "v") for i in range(MAX_AGGREGATED_TAG_PAIRS)]
    with caplog.at_level(logging.WARNING):
        result = aggregate_tags(pairs)
    assert len(result) == MAX_AGGREGATED_TAG_PAIRS
    assert caplog.text == ""


def test_aggregate_without_a_cap_keeps_every_pair(caplog):
    pairs = [(f"n{i:04d}", "v") for i in range(MAX_AGGREGATED_TAG_PAIRS + 10)]
    with caplog.at_level(logging.WARNING):
        result = aggregate_tags(pairs, max_pairs=None)
    assert len(result) == MAX_AGGREGATED_TAG_PAIRS + 10
    assert caplog.text == ""


def test_cap_tags_keeps_the_first_pairs_in_sorted_order():
    tags = {"b": ["2", "1"], "a": [f"v{i:04d}" for i in range(MAX_AGGREGATED_TAG_PAIRS)]}
    result = cap_tags(tags, app_id="my-app")
    assert result == {"a": [f"v{i:04d}" for i in range(MAX_AGGREGATED_TAG_PAIRS)]}
    assert cap_tags({"b": ["2", "1"]}) == {"b": ["1", "2"]}


# --- read_tag_lines ---


def test_read_tag_lines_reads_each_line():
    text = (
        TagAssertion(name="env", value="dev").to_json_line()
        + TagAssertion(name="env", value="prod", source="user").to_json_line()
    )
    assert [(a.name, a.value, a.source) for a in read_tag_lines(text)] == [
        ("env", "dev", "tracker"),
        ("env", "prod", "user"),
    ]


def test_read_tag_lines_skips_blank_and_bad_lines_with_a_warning(caplog):
    text = "\n".join(
        [
            '{"name": "env", "value": "dev"}',
            "",
            "not json",
            '{"name": "env"}',
            "[1, 2]",
            '{"name": "team", "value": "search"}',
            '{"name": "cut", "va',  # a partly written last line
        ]
    )
    with caplog.at_level(logging.WARNING):
        assertions = read_tag_lines(text, origin="/x/tags.jsonl")
    assert [(a.name, a.value) for a in assertions] == [("env", "dev"), ("team", "search")]
    assert caplog.text.count("/x/tags.jsonl") == 1  # one warning per file, not per line
    assert "4" in caplog.text


def test_read_tag_lines_empty():
    assert read_tag_lines("") == []


def test_read_tag_lines_does_not_warn_about_blank_lines(caplog):
    # A trailing newline, or a blank line left by hand, is not an unreadable line
    text = '{"name": "env", "value": "dev"}\n\n   \n'
    with caplog.at_level(logging.WARNING):
        assert [(a.name, a.value) for a in read_tag_lines(text)] == [("env", "dev")]
    assert caplog.text == ""


# --- parse_tag_filter ---


def test_parse_exact():
    assert parse_tag_filter("env:prod") == TagFilter(name="env", value="prod", prefix=False)


def test_parse_value_keeps_everything_after_first_colon():
    assert parse_tag_filter("url:http://x:8080") == TagFilter(
        name="url", value="http://x:8080", prefix=False
    )


def test_parse_presence():
    assert parse_tag_filter("env:*") == TagFilter(name="env", value=None, prefix=False)


def test_parse_prefix():
    assert parse_tag_filter("prompt:v3*") == TagFilter(name="prompt", value="v3", prefix=True)


@pytest.mark.parametrize(
    "raw",
    [
        "env",  # no separator
        ":prod",  # empty name
        ":",
        "",
        "e*v:prod",  # wildcard in name
        "*:prod",
        "env:*prod",  # suffix wildcard
        "env:p*od",  # infix wildcard
        "env:p**",  # more than one wildcard
        "env:**",
    ],
)
def test_parse_rejects(raw):
    with pytest.raises(TagFilterError):
        parse_tag_filter(raw)


def test_tag_filter_error_is_a_value_error():
    assert issubclass(TagFilterError, ValueError)


def test_parse_filters_rejects_repeated_names():
    with pytest.raises(TagFilterError, match="env"):
        parse_tag_filters(["env:a", "env:b*"])


def test_parse_filters_parses_each():
    assert parse_tag_filters(["env:prod", "team:*"]) == [
        TagFilter(name="env", value="prod", prefix=False),
        TagFilter(name="team", value=None, prefix=False),
    ]


def test_parse_filters_empty():
    assert parse_tag_filters([]) == []


# --- TagFilter.matches ---

TAGS = {"env": ["dev", "prod"], "prompt": ["v3.1"], "Team": ["Search"]}


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("env:prod", True),
        ("env:dev", True),  # any value of a multi-valued name matches
        ("env:staging", False),
        ("env:*", True),
        ("missing:*", False),
        ("prompt:v3*", True),
        ("prompt:v3.1*", True),  # a prefix equal to the whole value matches
        ("prompt:v4*", False),
        ("prompt:3*", False),  # a prefix, not a substring
        ("missing:v*", False),
        ("team:Search", False),  # names are case-sensitive
        ("Team:search", False),  # values are case-sensitive
        ("Team:s*", False),  # prefixes are case-sensitive
        ("Team:S*", True),
    ],
)
def test_filter_matches(raw, expected):
    assert parse_tag_filter(raw).matches(TAGS) is expected


def test_filter_matches_empty_tags():
    assert parse_tag_filter("env:*").matches({}) is False


def test_parse_empty_value_is_an_exact_match_on_empty_string():
    # The builder allows an empty value, so it must be filterable.
    tag_filter = parse_tag_filter("env:")
    assert tag_filter == TagFilter(name="env", value="", prefix=False)
    assert tag_filter.matches({"env": [""]}) is True
    assert tag_filter.matches({"env": ["prod"]}) is False


def test_presence_matches_empty_string_value():
    # The builder allows an empty value; presence still finds it.
    assert parse_tag_filter("env:*").matches({"env": [""]}) is True


def test_filter_to_string_round_trips():
    for raw in ["env:prod", "env:*", "prompt:v3*", "url:http://x:8080"]:
        assert str(parse_tag_filter(raw)) == raw

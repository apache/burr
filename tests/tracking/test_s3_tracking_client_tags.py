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

"""The S3 tracker stores application tags in the body of each metadata.json it writes."""

import importlib
import json
import sys
import types
from unittest.mock import MagicMock

import pytest

from burr.core import State


@pytest.fixture
def s3_tracker(monkeypatch):
    """An S3TrackingClient that records what it would upload, without boto3 or a bucket."""
    # Stand in for boto3 only while this test runs, and import s3client fresh against it.
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=MagicMock()))
    monkeypatch.delitem(sys.modules, "burr.tracking.s3client", raising=False)
    s3client = importlib.import_module("burr.tracking.s3client")
    monkeypatch.setattr(s3client.S3TrackingClient, "init", lambda self: None)
    # The graph is beside the point here; don't build a real one
    monkeypatch.setattr(s3client.ApplicationModel, "from_application_graph", lambda g: MagicMock())
    tracker = s3client.S3TrackingClient(project="p", bucket="b")
    tracker.log_object = MagicMock()
    yield tracker
    # The next importer gets a s3client bound to the real boto3 (or the missing-plugin error)
    sys.modules.pop("burr.tracking.s3client", None)


def _create(tracker, **kwargs):
    tracker.post_application_create(
        app_id="app",
        partition_key=None,
        state=State({}),
        application_graph=MagicMock(actions=[], transitions=[], entrypoint=MagicMock()),
        parent_pointer=None,
        spawning_parent_pointer=None,
        **kwargs,
    )


def _metadata_upload(tracker):
    """The (path, model, S3 object metadata) of the last metadata.json uploaded."""
    for call in reversed(tracker.log_object.call_args_list):
        if call.args[-1] == "metadata.json":
            return call.args, call.kwargs["data"], call.kwargs.get("metadata", {})
    raise AssertionError("no metadata.json was uploaded")


def test_s3_tracker_puts_tags_in_the_metadata_body(s3_tracker):
    _create(s3_tracker, tags={"env": "prod", "prompt": "v3"})
    _, model, _ = _metadata_upload(s3_tracker)
    body = json.loads(model.model_dump_json())
    assert [(t["name"], t["value"], t["source"]) for t in body["tags"]] == [
        ("env", "prod", "tracker"),
        ("prompt", "v3", "tracker"),
    ]
    assert all(t["at"] for t in body["tags"])
    # the fields an older server reads are unchanged
    assert body["type"] == "application_metadata"
    assert body["partition_key"] is None


def test_s3_tracker_keeps_tags_out_of_the_object_metadata(s3_tracker):
    # S3 user metadata is capped at 2 KB, and tags can be far larger
    _create(s3_tracker, tags={f"k{i}": "v" * 512 for i in range(64)})
    _, _, object_metadata = _metadata_upload(s3_tracker)
    assert "tags" not in object_metadata
    assert len(json.dumps(object_metadata)) < 2048


@pytest.mark.parametrize("tags", [None, {}])
def test_s3_tracker_writes_an_empty_tag_list_without_tags(s3_tracker, tags):
    _create(s3_tracker, **({} if tags is None else {"tags": tags}))
    _, model, _ = _metadata_upload(s3_tracker)
    assert json.loads(model.model_dump_json())["tags"] == []


def test_s3_tracker_no_longer_warns_about_tags(s3_tracker, caplog):
    with caplog.at_level("WARNING", logger="burr.tracking.s3client"):
        _create(s3_tracker, tags={"env": "prod"})
    assert "does not store tags" not in caplog.text
    assert s3_tracker.log_object.call_count == 2  # graph.json + metadata.json


def test_s3_metadata_body_is_readable_as_plain_metadata(s3_tracker):
    # An older server, or anything parsing the body as ApplicationMetadataModel, ignores tags
    from burr.tracking.common.models import ApplicationMetadataModel

    _create(s3_tracker, tags={"env": "prod"})
    _, model, _ = _metadata_upload(s3_tracker)
    plain = ApplicationMetadataModel.model_validate_json(model.model_dump_json())
    assert plain.type == "application_metadata"

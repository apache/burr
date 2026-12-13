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

"""The S3 tracker doesn't store application tags yet, so it says so instead of dropping them."""

import importlib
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


def test_s3_tracker_warns_that_it_does_not_store_tags(s3_tracker, caplog):
    with caplog.at_level("WARNING", logger="burr.tracking.s3client"):
        _create(s3_tracker, tags={"env": "prod"})
        _create(s3_tracker, tags={"env": "dev"})
    warnings = [r for r in caplog.records if "does not store tags" in r.getMessage()]
    # Once per tracker, not once per app: a busy service would otherwise log it for every run
    assert len(warnings) == 1
    # The app is still tracked
    assert s3_tracker.log_object.call_count == 4  # graph.json + metadata.json, twice


def test_s3_tracker_without_tags_does_not_warn(s3_tracker, caplog):
    with caplog.at_level("WARNING", logger="burr.tracking.s3client"):
        _create(s3_tracker)
        _create(s3_tracker, tags={})
    assert "does not store tags" not in caplog.text

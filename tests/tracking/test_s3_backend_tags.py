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

"""Tests for application tags on the S3 tracking server: classifying the files the S3 tracker
writes, indexing tags from them, and filtering by tags."""

import datetime

import pytest

pytest.importorskip("aiobotocore")
pytest.importorskip("tortoise")

from burr.tracking.server.s3.backend import DataFile  # noqa: E402

NOW = datetime.datetime(2026, 12, 14, tzinfo=datetime.timezone.utc)
PREFIX = "data/my-project/2026/12/14/18/03:21.123456+00:00/__none__/my-app"


@pytest.mark.parametrize(
    "filename, file_type",
    [
        # what the S3 tracker writes (s3client.py)
        ("graph.json", "graph"),
        ("metadata.json", "metadata"),
        ("0f8fad5b-d9cb-469f-a165-70867728950e__log.jsonl", "log"),
        # an older name for metadata, still read as metadata
        ("abc_metadata.json", "metadata"),
    ],
)
def test_data_file_classifies_what_the_tracker_writes(filename, file_type):
    data_file = DataFile.from_path(f"{PREFIX}/{filename}", created_date=NOW)
    assert data_file.file_type == file_type
    assert (data_file.application_id, data_file.partition_key) == ("my-app", "__none__")


def test_data_file_marks_an_unknown_file_as_other():
    # Previously anything unrecognized was indexed as a log file. It must not raise either, or the
    # scan would stop at it every time.
    data_file = DataFile.from_path(f"{PREFIX}/notes.txt", created_date=NOW)
    assert data_file.file_type == "other"

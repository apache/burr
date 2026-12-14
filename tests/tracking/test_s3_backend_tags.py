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


# --- schema ---


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    from burr.tracking.server.s3 import settings

    path = str(tmp_path / "server" / "db.sqlite3")
    monkeypatch.setattr(settings, "DB_PATH", path)
    monkeypatch.setattr(
        settings,
        "TORTOISE_ORM",
        {
            "connections": {"default": f"sqlite:///{path}"},
            "apps": {
                "models": {
                    "models": ["burr.tracking.server.s3.models"],
                    "default_connection": "default",
                }
            },
        },
    )
    return path


def _tables(path: str) -> set:
    import sqlite3

    with sqlite3.connect(path) as conn:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'index')"
            )
        }


async def _run_lifespan(backend) -> None:
    from fastapi import FastAPI

    async for _ in backend.lifespan(FastAPI()):
        pass


def _backend():
    from burr.tracking.server.s3.backend import SQLiteS3Backend, TrackingMode

    return SQLiteS3Backend(
        s3_bucket="test-bucket",
        update_interval_milliseconds=60_000,
        aws_max_concurrency=10,
        snapshot_interval_milliseconds=3_600_000,
        load_snapshot_on_start=False,
        prior_snapshots_to_keep=1,
        tracking_mode=TrackingMode.POLLING,
        sqs_queue_url=None,
        sqs_region=None,
    )


@pytest.mark.asyncio
async def test_lifespan_creates_every_table_in_a_new_database(db_path):
    await _run_lifespan(_backend())
    assert {"project", "application", "logfile", "applicationtag"} <= _tables(db_path)


@pytest.mark.asyncio
async def test_lifespan_adds_the_tags_table_to_a_database_from_before_tags(db_path):
    import sqlite3

    await _run_lifespan(_backend())
    with sqlite3.connect(db_path) as conn:
        conn.execute("DROP TABLE applicationtag")
        conn.execute("INSERT INTO project (name, created_at, updated_at) VALUES ('p', 0, 0)")
    assert "applicationtag" not in _tables(db_path)

    await _run_lifespan(_backend())
    assert "applicationtag" in _tables(db_path)
    with sqlite3.connect(db_path) as conn:
        # existing data is untouched
        assert conn.execute("SELECT name FROM project").fetchall() == [("p",)]

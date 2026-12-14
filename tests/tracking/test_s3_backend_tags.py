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


# --- indexing ---


class _FakeBody:
    def __init__(self, data: bytes):
        self._data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def read(self, size: int = -1) -> bytes:
        data, self._data = (self._data, b"") if size < 0 else (self._data[:size], self._data[size:])
        return data


class FakeS3:
    """Just enough of an aiobotocore session and S3 client for the indexer: objects are
    ``key -> (body, object metadata)``."""

    def __init__(self):
        self.objects = {}

    def put(self, key: str, body, metadata: dict = None):
        if not isinstance(body, bytes):
            body = body.encode() if isinstance(body, str) else body.model_dump_json().encode()
        self.objects[key] = (body, {"tracker_id": "t", **(metadata or {})})

    def create_client(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def get_object(self, Bucket, Key):
        body, metadata = self.objects[Key]
        return {"Body": _FakeBody(body), "Metadata": metadata}

    async def head_object(self, Bucket, Key):
        return {"Metadata": self.objects[Key][1]}


@pytest.fixture
async def db():
    from tortoise import Tortoise

    await Tortoise.init(
        db_url="sqlite://:memory:", modules={"models": ["burr.tracking.server.s3.models"]}
    )
    await Tortoise.generate_schemas()
    yield
    await Tortoise.close_connections()


@pytest.fixture
async def project(db):
    from burr.tracking.server.s3.models import Project

    return await Project.create(name="my-project", created_at=NOW)


@pytest.fixture
def s3():
    return FakeS3()


@pytest.fixture
def indexer(s3):
    backend = _backend()
    backend._session = s3
    return backend


def _key(app_id: str, filename: str, minute: str = "03:21.000000+00:00", pk="__none__") -> str:
    return f"data/my-project/2026/12/14/18/{minute}/{pk}/{app_id}/{filename}"


def _metadata(tags: dict, **kwargs):
    from burr.tracking.common.models import S3ApplicationMetadataModel, TagAssertionModel

    return S3ApplicationMetadataModel(
        tags=[
            TagAssertionModel(name=n, value=v, at="2026-12-14T00:00:00+00:00")
            for n, v in tags.items()
        ],
        **kwargs,
    )


_POINTERS = {"parent_pointer": "None", "spawning_parent_pointer": "None"}


async def _index(indexer, project, *keys):
    files = [DataFile.from_path(k, created_date=NOW) for k in keys]
    apps = await indexer._ensure_applications_exist(files, project)
    await indexer._update_all_applications(apps, files)
    await indexer.update_log_files(files, apps)


async def _stored_tags(app_id: str) -> dict:
    from burr.tracking.common.tags import aggregate_tags
    from burr.tracking.server.s3.models import ApplicationTag

    rows = await ApplicationTag.filter(application__name=app_id).values_list("name", "value")
    return aggregate_tags(rows)


@pytest.mark.asyncio
async def test_indexing_stores_the_tags_in_a_metadata_body(indexer, project, s3):
    from burr.tracking.server.s3.models import Application, LogFile

    key = _key("app", "metadata.json")
    s3.put(key, _metadata({"env": "prod", "prompt": "v3"}), _POINTERS)
    await _index(indexer, project, key)
    assert await _stored_tags("app") == {"env": ["prod"], "prompt": ["v3"]}
    app = await Application.get(name="app")
    assert app.metadata_file_pointer == key
    # metadata.json is no longer mistaken for a log file
    assert await LogFile.all().count() == 0


@pytest.mark.asyncio
async def test_indexing_two_builds_of_an_app_unions_their_tags(indexer, project, s3):
    first = _key("app", "metadata.json", minute="03:21.000000+00:00")
    second = _key("app", "metadata.json", minute="09:00.000000+00:00")
    s3.put(first, _metadata({"env": "dev", "team": "search"}), _POINTERS)
    s3.put(second, _metadata({"env": "prod"}), _POINTERS)
    await _index(indexer, project, first)
    await _index(indexer, project, second)
    assert await _stored_tags("app") == {"env": ["dev", "prod"], "team": ["search"]}


@pytest.mark.asyncio
async def test_indexing_in_either_order_gives_the_same_tags(indexer, project, s3):
    first = _key("app", "metadata.json", minute="03:21.000000+00:00")
    second = _key("app", "metadata.json", minute="09:00.000000+00:00")
    s3.put(first, _metadata({"env": "dev"}), _POINTERS)
    s3.put(second, _metadata({"env": "prod"}), _POINTERS)
    await _index(indexer, project, second)
    await _index(indexer, project, first)
    assert await _stored_tags("app") == {"env": ["dev", "prod"]}


@pytest.mark.asyncio
async def test_indexing_both_builds_in_one_batch(indexer, project, s3):
    first = _key("app", "metadata.json", minute="03:21.000000+00:00")
    second = _key("app", "metadata.json", minute="09:00.000000+00:00")
    s3.put(first, _metadata({"env": "dev"}), _POINTERS)
    s3.put(second, _metadata({"env": "dev", "x": "1"}), _POINTERS)
    await _index(indexer, project, first, second)
    assert await _stored_tags("app") == {"env": ["dev"], "x": ["1"]}


@pytest.mark.asyncio
async def test_indexing_the_same_file_again_adds_nothing(indexer, project, s3):
    from burr.tracking.server.s3.models import ApplicationTag

    key = _key("app", "metadata.json")
    s3.put(key, _metadata({"env": "prod"}), _POINTERS)
    await _index(indexer, project, key)
    await _index(indexer, project, key)
    assert await ApplicationTag.all().count() == 1


@pytest.mark.asyncio
async def test_metadata_from_a_tracker_without_tags_indexes_without_tags(indexer, project, s3):
    from burr.tracking.common.models import ApplicationMetadataModel
    from burr.tracking.server.s3.models import Application

    key = _key("app", "metadata.json")
    s3.put(key, ApplicationMetadataModel(), _POINTERS)  # what released S3 trackers write
    await _index(indexer, project, key)
    assert await _stored_tags("app") == {}
    assert (await Application.get(name="app")).metadata_file_pointer == key


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        b'{"type": "application_metadata", "tags": [{"name": "env"',  # cut off
        b'{"type": "application_metadata", "tags": [{"name": "env", "value": 1}]}',
        b'{"type": "application_metadata", "tags": "env:prod"}',
    ],
)
async def test_a_bad_metadata_body_warns_and_the_rest_of_the_batch_is_indexed(
    indexer, project, s3, body, caplog
):
    bad, good = _key("bad", "metadata.json"), _key("good", "metadata.json")
    s3.put(bad, body, _POINTERS)
    s3.put(good, _metadata({"env": "prod"}), _POINTERS)
    with caplog.at_level("WARNING"):
        await _index(indexer, project, bad, good)
    assert "bad" in caplog.text and "tags" in caplog.text
    assert await _stored_tags("bad") == {}
    assert await _stored_tags("good") == {"env": ["prod"]}


@pytest.mark.asyncio
async def test_tags_are_kept_per_partition_key(indexer, project, s3):
    a, b = _key("app", "metadata.json", pk="a"), _key("app", "metadata.json", pk="b")
    s3.put(a, _metadata({"env": "a"}), _POINTERS)
    s3.put(b, _metadata({"env": "b"}), _POINTERS)
    await _index(indexer, project, a, b)
    from burr.tracking.server.s3.models import ApplicationTag

    rows = await ApplicationTag.all().values_list("application__partition_key", "value")
    assert sorted(rows) == [("a", "a"), ("b", "b")]


@pytest.mark.asyncio
async def test_event_driven_indexing_stores_tags(indexer, project, s3):
    key = _key("app", "metadata.json")
    s3.put(key, _metadata({"env": "prod"}), _POINTERS)
    await indexer._handle_s3_event(key, NOW)
    assert await _stored_tags("app") == {"env": ["prod"]}

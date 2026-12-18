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
import os

import pytest

pytest.importorskip("aiobotocore")
pytest.importorskip("tortoise")

from burr.tracking.server.s3.backend import DataFile  # noqa: E402

# The module-level app in run.py serves the built UI, which a source checkout does not have
os.environ.setdefault("BURR_SERVE_STATIC", "false")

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


# --- listing and filtering ---

LOCAL_DATA = {
    "prod-v3": {"env": "prod", "prompt": "v3"},
    "prod-v2": {"env": "prod", "prompt": "v2"},
    "dev-v3": {"env": "dev", "prompt": "v3", "url": "http://localhost:8000"},
    "Team": {"Team": "Search"},
    "untagged": {},
}


@pytest.fixture
async def indexed(indexer, project, s3):
    keys = []
    for i, (app_id, tags) in enumerate(LOCAL_DATA.items()):
        key = _key(app_id, "metadata.json", minute=f"0{i}:00.000000+00:00")
        s3.put(key, _metadata(tags), _POINTERS)
        keys.append(key)
    await _index(indexer, project, *keys)
    return indexer


async def _s3_list(backend, *filters, partition_key=None, limit=100, offset=0):
    from burr.tracking.common.tags import parse_tag_filters

    apps, total = await backend.list_apps_by_tags(
        None, "my-project", partition_key, parse_tag_filters(filters), limit=limit, offset=offset
    )
    return {a.app_id for a in apps}, total


def test_s3_backend_supports_tags():
    from burr.tracking.server.backend import TagsBackendMixin
    from burr.tracking.server.s3.backend import SQLiteS3Backend

    assert issubclass(SQLiteS3Backend, TagsBackendMixin)


@pytest.mark.asyncio
async def test_s3_list_apps_returns_aggregated_tags(indexed, project, s3):
    key = _key("prod-v2", "metadata.json", minute="59:00.000000+00:00")
    s3.put(key, _metadata({"prompt": "v2.1"}), _POINTERS)
    await _index(indexed, project, key)
    apps, total = await indexed.list_apps(None, "my-project", None)
    assert total == len(LOCAL_DATA)
    tags = {a.app_id: a.tags for a in apps}
    assert tags["prod-v2"] == {"env": ["prod"], "prompt": ["v2", "v2.1"]}
    assert tags["untagged"] == {}


FILTER_CASES = [
    (["env:prod"], {"prod-v3", "prod-v2"}),
    (["env:prod", "prompt:v3"], {"prod-v3"}),
    (["env:*"], {"prod-v3", "prod-v2", "dev-v3"}),
    (["url:http://*"], {"dev-v3"}),
    (["prompt:v*"], {"prod-v3", "prod-v2", "dev-v3"}),
    (["prompt:v3*", "env:d*"], {"dev-v3"}),
    (["env:Prod"], set()),
    (["env:P*"], set()),
    (["Team:s*"], set()),  # prefixes are case-sensitive, as locally
    (["Team:S*"], {"Team"}),
    (["team:*"], set()),
    (["missing:*"], set()),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("filters, expected", FILTER_CASES)
async def test_s3_tag_filters(indexed, filters, expected):
    app_ids, total = await _s3_list(indexed, *filters)
    assert app_ids == expected
    assert total == len(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("filters, expected", FILTER_CASES)
async def test_s3_and_local_backends_agree_on_tag_filters(indexed, tmp_path, filters, expected):
    from burr.tracking.common.tags import TAGS_FILENAME, TagAssertion
    from burr.tracking.server.backend import LocalBackend

    for app_id, tags in LOCAL_DATA.items():
        app_dir = tmp_path / "my-project" / app_id
        app_dir.mkdir(parents=True)
        (app_dir / "log.jsonl").write_text("")  # the tracker always writes one
        (app_dir / TAGS_FILENAME).write_text(
            "".join(TagAssertion(name=n, value=v).to_json_line() for n, v in tags.items())
        )
    local = await _s3_list(LocalBackend(path=str(tmp_path)), *filters)
    assert await _s3_list(indexed, *filters) == local


@pytest.mark.asyncio
@pytest.mark.parametrize("filters", [["zz:hit"], ["zz:h*"], ["zz:*"]])
async def test_s3_and_local_backends_agree_past_the_tag_cap(
    indexer, project, s3, tmp_path, filters
):
    # "many" has more pairs than are returned, and the matching tag sorts after the cut-off. Both
    # backends must still find it, and both must return the same capped tags.
    from burr.tracking.common.tags import (
        MAX_AGGREGATED_TAG_PAIRS,
        TAGS_FILENAME,
        TagAssertion,
        parse_tag_filters,
    )
    from burr.tracking.server.backend import LocalBackend

    data = {
        "many": {**{f"n{i:04d}": "v" for i in range(MAX_AGGREGATED_TAG_PAIRS + 64)}, "zz": "hit"},
        "few": {"zz": "hit"},
    }
    keys = []
    for i, (app_id, tags) in enumerate(data.items()):
        key = _key(app_id, "metadata.json", minute=f"0{i}:00.000000+00:00")
        s3.put(key, _metadata(tags), _POINTERS)
        keys.append(key)
        app_dir = tmp_path / "my-project" / app_id
        app_dir.mkdir(parents=True)
        (app_dir / "log.jsonl").write_text("")
        (app_dir / TAGS_FILENAME).write_text(
            "".join(TagAssertion(name=n, value=v).to_json_line() for n, v in tags.items())
        )
    await _index(indexer, project, *keys)

    returned = {}
    for backend in (indexer, LocalBackend(path=str(tmp_path))):
        apps, total = await backend.list_apps_by_tags(
            None, "my-project", None, parse_tag_filters(filters)
        )
        assert {a.app_id for a in apps} == {"many", "few"}
        assert total == 2
        returned[type(backend).__name__] = {a.app_id: a.tags for a in apps}
    many = returned["LocalBackend"]["many"]
    assert sum(len(v) for v in many.values()) == MAX_AGGREGATED_TAG_PAIRS
    assert "zz" not in many
    assert returned["LocalBackend"] == returned["SQLiteS3Backend"]


@pytest.mark.asyncio
async def test_s3_prefix_filter_does_not_treat_like_wildcards_specially(indexer, project, s3):
    for app_id, value in [("pct", "50%_off"), ("other", "50xyoff")]:
        key = _key(app_id, "metadata.json")
        s3.put(key, _metadata({"promo": value}), _POINTERS)
        await _index(indexer, project, key)
    assert (await _s3_list(indexer, "promo:50%*"))[0] == {"pct"}
    assert (await _s3_list(indexer, "promo:50%_*"))[0] == {"pct"}


@pytest.mark.asyncio
async def test_s3_filter_matches_any_value_of_a_multi_valued_tag(indexed, project, s3):
    key = _key("prod-v2", "metadata.json", minute="59:00.000000+00:00")
    s3.put(key, _metadata({"prompt": "v3"}), _POINTERS)
    await _index(indexed, project, key)
    assert (await _s3_list(indexed, "prompt:v2"))[0] == {"prod-v2"}
    # both filters match, through different values
    assert (await _s3_list(indexed, "prompt:v2", "env:prod"))[0] == {"prod-v2"}


@pytest.mark.asyncio
async def test_s3_tag_filter_applies_before_paging(indexed):
    seen = set()
    for offset in range(3):
        app_ids, total = await _s3_list(indexed, "env:*", limit=1, offset=offset)
        assert total == 3
        seen |= app_ids
    assert seen == {"prod-v3", "prod-v2", "dev-v3"}


@pytest.mark.asyncio
async def test_s3_tag_filter_respects_the_partition_key(indexer, project, s3):
    a, b = _key("a-app", "metadata.json", pk="a"), _key("b-app", "metadata.json", pk="b")
    s3.put(a, _metadata({"env": "prod"}), _POINTERS)
    s3.put(b, _metadata({"env": "prod"}), _POINTERS)
    await _index(indexer, project, a, b)
    assert await _s3_list(indexer, "env:prod", partition_key="a") == ({"a-app"}, 1)


@pytest.mark.asyncio
async def test_s3_listing_with_a_partition_key_pages_in_a_stable_order(indexer, project, s3):
    keys = [
        _key(f"app{i}", "metadata.json", pk="a", minute=f"0{i}:00.000000+00:00") for i in range(5)
    ]
    for key in keys:
        s3.put(key, _metadata({}), _POINTERS)
    await _index(indexer, project, *keys)
    pages = []
    for offset in range(5):
        apps, _ = await indexer.list_apps(None, "my-project", "a", limit=1, offset=offset)
        pages.extend(a.app_id for a in apps)
    # every app exactly once: no page repeats or skips one
    assert sorted(pages) == [f"app{i}" for i in range(5)]
    assert len(pages) == 5


@pytest.mark.asyncio
async def test_apps_route_filters_by_tags_on_the_s3_backend(indexed, monkeypatch):
    import httpx

    from burr.tracking.server import run

    monkeypatch.setattr(run, "backend", indexed)
    app = run.create_burr_ui_app(serve_static=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/api/v0/my-project/__none__/apps", params={"tag": ["env:prod", "prompt:v3*"]}
        )
    assert response.status_code == 200, response.text
    apps = response.json()["applications"]
    assert [(a["app_id"], a["tags"]) for a in apps] == [
        ("prod-v3", {"env": ["prod"], "prompt": ["v3"]})
    ]


@pytest.mark.parametrize(
    "prefix, upper",
    [
        ("ab", "ac"),
        ("a\U0010ffff", "b"),
        ("a\U0010ffff\U0010ffff", "b"),
        ("\U0010ffff", None),
        ("", None),
    ],
)
def test_prefix_upper_bound(prefix, upper):
    from burr.tracking.server.s3.backend import _prefix_upper_bound

    assert _prefix_upper_bound(prefix) == upper


@pytest.mark.asyncio
async def test_s3_prefix_filter_matches_values_with_the_highest_code_point(indexer, project, s3):
    # Every value starting with the prefix matches, as with str.startswith locally
    top = "\U0010ffff"
    values = {
        "in": "ab",
        "top": "ab" + top,
        "toptop": "ab" + top + top,
        "next": "ac",
        "lower": "aa",
    }
    for app_id, value in values.items():
        key = _key(app_id, "metadata.json")
        s3.put(key, _metadata({"v": value}), _POINTERS)
        await _index(indexer, project, key)
    assert (await _s3_list(indexer, "v:ab*"))[0] == {"in", "top", "toptop"}
    assert (await _s3_list(indexer, f"v:ab{top}*"))[0] == {"top", "toptop"}
    assert (await _s3_list(indexer, f"v:{top}*"))[0] == set()
    # a prefix of only the highest code point has no upper bound, and still matches
    key = _key("all-top", "metadata.json")
    s3.put(key, _metadata({"v": top + "x"}), _POINTERS)
    await _index(indexer, project, key)
    assert (await _s3_list(indexer, f"v:{top}*"))[0] == {"all-top"}


@pytest.mark.asyncio
async def test_s3_listing_orders_apps_written_at_the_same_time_newest_created_first(
    indexer, project, s3
):
    from burr.tracking.server.s3.models import Application

    keys = [_key(f"app{i}", "metadata.json", minute=f"0{i}:00.000000+00:00") for i in range(4)]
    for key in keys:
        s3.put(key, _metadata({}), _POINTERS)
    await _index(indexer, project, *keys)
    await Application.all().update(updated_at=NOW)  # a tie on the time
    apps, _ = await indexer.list_apps(None, "my-project", None)
    ids = {a.name: a.id for a in await Application.all()}
    assert [a.app_id for a in apps] == sorted(ids, key=ids.get, reverse=True)

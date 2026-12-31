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

import datetime
import os
import pickle

import pytest

from burr.core import state
from burr.integrations.persisters.b_asyncpg import AsyncPostgreSQLPersister
from burr.integrations.persisters.b_psycopg2 import PostgreSQLPersister

if not os.environ.get("BURR_CI_INTEGRATION_TESTS") == "true":
    pytest.skip("Skipping integration tests", allow_module_level=True)


@pytest.fixture
def postgresql_persister():
    persister = PostgreSQLPersister.from_values(
        db_name="postgres",
        user="postgres",
        password="postgres",
        host="localhost",
        port=5432,
        table_name="testtable",
    )
    persister.initialize()
    yield persister
    # save() rejects a step that already exists, so leftover rows would fail the next run
    persister.connection.rollback()
    with persister.connection.cursor() as cursor:
        cursor.execute("DELETE FROM testtable")
    persister.connection.commit()
    persister.cleanup()


def test_save_and_load_state(postgresql_persister):
    postgresql_persister.save("pk", "app_id", 1, "pos", state.State({"a": 1, "b": 2}), "completed")
    data = postgresql_persister.load("pk", "app_id", 1)
    assert data["state"].get_all() == {"a": 1, "b": 2}


def test_save_and_load_with_default_partition_key(postgresql_persister):
    """An application without a partition key saves and loads with partition_key=None."""
    postgresql_persister.save(None, "no_pk_app", 1, "pos", state.State({"a": 1}), "completed")
    data = postgresql_persister.load(None, "no_pk_app")
    assert data["state"].get_all() == {"a": 1}


def test_list_app_ids(postgresql_persister):
    postgresql_persister.save("pk", "app_id1", 1, "pos1", state.State({"a": 1}), "completed")
    postgresql_persister.save("pk", "app_id2", 2, "pos2", state.State({"b": 2}), "completed")
    app_ids = postgresql_persister.list_app_ids("pk")
    assert "app_id1" in app_ids
    assert "app_id2" in app_ids


def test_list_app_ids_is_unique_and_newest_first(postgresql_persister):
    saves = [
        ("a-app", 0, "2026-01-01 00:00:01"),
        ("z-app", 0, "2026-01-01 00:00:02"),
        ("a-app", 1, "2026-01-01 00:00:03"),
    ]
    cursor = postgresql_persister.connection.cursor()
    for app_id, sequence_id, created_at in saves:
        postgresql_persister.save(
            "list-order", app_id, sequence_id, "pos", state.State({}), "completed"
        )
        cursor.execute(
            "UPDATE testtable SET created_at = %s "
            "WHERE partition_key = %s AND app_id = %s AND sequence_id = %s",
            (created_at, "list-order", app_id, sequence_id),
        )
    postgresql_persister.connection.commit()
    assert postgresql_persister.list_app_ids("list-order") == ["a-app", "z-app"]


@pytest.mark.parametrize("sequence_id", [None, 7])
def test_load_latest_position_within_sequence(postgresql_persister, sequence_id):
    """Resume from the newest checkpoint even when positions share a sequence ID."""
    store = postgresql_persister
    for position in ("draft", "final", "review"):
        store.save("pk", "app", 7, position, state.State({"step": position}), "completed")
    store.save("pk", "app", 6, "other", state.State({}), "completed")
    # draft and final tie on created_at; updating draft first leaves final with
    # the later ctid, standing in for insertion order. review is backdated, and
    # the lower sequence gets the newest timestamp of all, so sequence_id must
    # take precedence over created_at when sequence_id is None.
    cursor = store.connection.cursor()
    for position, created_at in (
        ("draft", "2026-01-01"),
        ("final", "2026-01-01"),
        ("review", "2025-01-01"),
        ("other", "2027-01-01"),
    ):
        cursor.execute(
            "UPDATE testtable SET created_at = %s WHERE partition_key = %s AND position = %s",
            (created_at, "pk", position),
        )
    store.connection.commit()

    checkpoint = store.load("pk", "app", sequence_id)
    assert checkpoint["position"] == "final"
    assert checkpoint["state"] == state.State({"step": "final"})


def test_load_latest_across_apps_breaks_created_at_ties(postgresql_persister):
    """With app_id=None, equal created_at values resolve to the later-written row."""
    store = postgresql_persister
    for app_id in ("app-a", "app-b", "app-c"):
        store.save("latest-tie", app_id, 0, "pos", state.State({"app": app_id}), "completed")
    # app-a and app-b tie on created_at (app-b updated last, so it has the later
    # ctid); app-c was written last but is backdated.
    cursor = store.connection.cursor()
    for app_id, created_at in (
        ("app-a", "2026-01-01"),
        ("app-b", "2026-01-01"),
        ("app-c", "2025-01-01"),
    ):
        cursor.execute(
            "UPDATE testtable SET created_at = %s WHERE partition_key = %s AND app_id = %s",
            (created_at, "latest-tie", app_id),
        )
    store.connection.commit()

    checkpoint = store.load("latest-tie", None)
    assert checkpoint["app_id"] == "app-b"
    assert checkpoint["state"] == state.State({"app": "app-b"})


def test_load_nonexistent_key(postgresql_persister):
    state_data = postgresql_persister.load("pk", "nonexistent_key")
    assert state_data is None


def test_is_initialized(postgresql_persister):
    """Tests that a new connection also returns True for is_initialized."""
    assert postgresql_persister.is_initialized()
    persister2 = PostgreSQLPersister.from_values(
        db_name="postgres",
        user="postgres",
        password="postgres",
        host="localhost",
        port=5432,
        table_name="testtable",
    )
    assert persister2.is_initialized()


def test_is_initialized_false():
    persister = PostgreSQLPersister.from_values(
        db_name="postgres",
        user="postgres",
        password="postgres",
        host="localhost",
        port=5432,
        table_name="testtable2",
    )
    assert not persister.is_initialized()


def test_serialization_with_pickle(postgresql_persister):
    # Save some state
    postgresql_persister.save(
        "pk", "app_id_serde", 1, "pos", state.State({"a": 1, "b": 2}), "completed"
    )

    # Serialize the persister
    serialized_persister = pickle.dumps(postgresql_persister)

    # Deserialize the persister
    deserialized_persister = pickle.loads(serialized_persister)

    # Load the state from the deserialized persister
    data = deserialized_persister.load("pk", "app_id_serde", 1)

    assert data["state"].get_all() == {"a": 1, "b": 2}


@pytest.fixture
async def asyncpostgresql_persister():
    persister = await AsyncPostgreSQLPersister.from_values(
        db_name="postgres",
        user="postgres",
        password="postgres",
        host="localhost",
        port=5432,
        table_name="testtable_async",
    )
    await persister.initialize()
    yield persister
    # save() rejects a step that already exists, so leftover rows would fail the next run
    await persister.connection.execute("DELETE FROM testtable_async")
    await persister.cleanup()


async def test_async_pg_fixture(asyncpostgresql_persister):
    assert await asyncpostgresql_persister.is_initialized()


async def test_async_is_initialized_false():
    persister = await AsyncPostgreSQLPersister.from_values(
        db_name="postgres",
        user="postgres",
        password="postgres",
        host="localhost",
        port=5432,
        table_name="testtable_async2",
    )
    assert not await persister.is_initialized()


async def test_async_save_and_load_state(asyncpostgresql_persister):
    await asyncpostgresql_persister.save(
        "pk", "app_id", 1, "pos", state.State({"a": 1, "b": 2}), "completed"
    )
    data = await asyncpostgresql_persister.load("pk", "app_id", 1)
    print(data)
    assert data["state"].get_all() == {"a": 1, "b": 2}


async def test_async_save_and_load_with_default_partition_key(asyncpostgresql_persister):
    """An application without a partition key saves and loads with partition_key=None."""
    await asyncpostgresql_persister.save(
        None, "no_pk_app", 1, "pos", state.State({"a": 1}), "completed"
    )
    data = await asyncpostgresql_persister.load(None, "no_pk_app")
    assert data["state"].get_all() == {"a": 1}


async def test_async_list_app_ids(asyncpostgresql_persister):
    await asyncpostgresql_persister.save(
        "pk", "app_id1", 1, "pos1", state.State({"a": 1}), "completed"
    )
    await asyncpostgresql_persister.save(
        "pk", "app_id2", 2, "pos2", state.State({"b": 2}), "completed"
    )
    app_ids = await asyncpostgresql_persister.list_app_ids("pk")
    assert "app_id1" in app_ids
    assert "app_id2" in app_ids


async def test_async_list_app_ids_is_unique_and_newest_first(asyncpostgresql_persister):
    saves = [
        ("a-app", 0, "2026-01-01 00:00:01"),
        ("z-app", 0, "2026-01-01 00:00:02"),
        ("a-app", 1, "2026-01-01 00:00:03"),
    ]
    for app_id, sequence_id, created_at in saves:
        await asyncpostgresql_persister.save(
            "list-order", app_id, sequence_id, "pos", state.State({}), "completed"
        )
        await asyncpostgresql_persister.connection.execute(
            "UPDATE testtable_async SET created_at = $1 "
            "WHERE partition_key = $2 AND app_id = $3 AND sequence_id = $4",
            datetime.datetime.fromisoformat(created_at),
            "list-order",
            app_id,
            sequence_id,
        )
    assert await asyncpostgresql_persister.list_app_ids("list-order") == ["a-app", "z-app"]


async def test_async_load_nonexistent_key(asyncpostgresql_persister):
    state_data = await asyncpostgresql_persister.load("pk", "nonexistent_key")
    assert state_data is None


@pytest.mark.parametrize("sequence_id", [None, 7])
async def test_async_load_latest_position_within_sequence(asyncpostgresql_persister, sequence_id):
    """Resume from the newest checkpoint even when positions share a sequence ID."""
    store = asyncpostgresql_persister
    for position in ("draft", "final", "review"):
        await store.save("pk", "app", 7, position, state.State({"step": position}), "completed")
    await store.save("pk", "app", 6, "other", state.State({}), "completed")
    # draft and final tie on created_at; updating draft first leaves final with
    # the later ctid, standing in for insertion order. review is backdated, and
    # the lower sequence gets the newest timestamp of all, so sequence_id must
    # take precedence over created_at when sequence_id is None.
    for position, created_at in (
        ("draft", "2026-01-01"),
        ("final", "2026-01-01"),
        ("review", "2025-01-01"),
        ("other", "2027-01-01"),
    ):
        await store.connection.execute(
            "UPDATE testtable_async SET created_at = $1 "
            "WHERE partition_key = $2 AND position = $3",
            datetime.datetime.fromisoformat(created_at),
            "pk",
            position,
        )

    checkpoint = await store.load("pk", "app", sequence_id)
    assert checkpoint["position"] == "final"
    assert checkpoint["state"] == state.State({"step": "final"})


async def test_async_load_latest_across_apps_breaks_created_at_ties(asyncpostgresql_persister):
    """With app_id=None, equal created_at values resolve to the later-written row."""
    store = asyncpostgresql_persister
    for app_id in ("app-a", "app-b", "app-c"):
        await store.save("latest-tie", app_id, 0, "pos", state.State({"app": app_id}), "completed")
    # app-a and app-b tie on created_at (app-b updated last, so it has the later
    # ctid); app-c was written last but is backdated.
    for app_id, created_at in (
        ("app-a", "2026-01-01"),
        ("app-b", "2026-01-01"),
        ("app-c", "2025-01-01"),
    ):
        await store.connection.execute(
            "UPDATE testtable_async SET created_at = $1 "
            "WHERE partition_key = $2 AND app_id = $3",
            datetime.datetime.fromisoformat(created_at),
            "latest-tie",
            app_id,
        )

    checkpoint = await store.load("latest-tie", None)
    assert checkpoint["app_id"] == "app-b"
    assert checkpoint["state"] == state.State({"app": "app-b"})

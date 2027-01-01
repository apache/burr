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

import pickle
from concurrent.futures import ThreadPoolExecutor

import pytest

from burr.core import State, persistence as persistence_mod
from burr.core.persistence import InMemoryPersister, SQLLitePersister


@pytest.fixture(
    params=[
        {"which": "sqlite"},
        {"which": "memory"},
    ]
)
def persistence(request):
    which = request.param["which"]
    if which == "sqlite":
        persister = SQLLitePersister(db_path=":memory:", table_name="test_table")
        yield persister
        persister.cleanup()
    elif which == "memory":
        yield InMemoryPersister()
    # return SQLLitePersister(db_path=":memory:", table_name="test_table")


@pytest.fixture()
def initializing_persistence():
    persister = SQLLitePersister(db_path=":memory:", table_name="test_table")
    yield persister
    persister.cleanup()


def test_persistence_initialization_creates_table(initializing_persistence):
    initializing_persistence.initialize()
    assert initializing_persistence.list_app_ids("partition_key") == []


def test_persistence_saves_and_loads_state(persistence):
    if hasattr(persistence, "initialize"):
        persistence.initialize()
    persistence.save("partition_key", "app_id", 1, "position", State({"key": "value"}), "status")
    loaded_state = persistence.load("partition_key", "app_id")
    assert loaded_state["state"] == State({"key": "value"})


@pytest.mark.parametrize("sequence_id", [None, 7])
def test_load_latest_position_within_sequence(initializing_persistence, sequence_id):
    """Resume from the newest checkpoint even when positions share a sequence ID."""
    store = initializing_persistence
    store.initialize()
    for position in ("draft", "final", "review"):
        store.save("pk", "app", 7, position, State({"step": position}), "completed")
    store.save("pk", "app", 6, "other", State({}), "completed")
    # The last insertion for sequence 7 is backdated. Only draft and final tie.
    store.connection.execute(
        "UPDATE test_table SET created_at = CASE position "
        "WHEN 'review' THEN '2025-01-01' ELSE '2026-01-01' END"
    )

    checkpoint = store.load("pk", "app", sequence_id)
    assert checkpoint["position"] == "final"
    assert checkpoint["state"] == State({"step": "final"})


def test_persistence_returns_none_when_no_state(persistence):
    if hasattr(persistence, "initialize"):
        persistence.initialize()
    loaded_state = persistence.load("partition_key", "app_id")
    assert loaded_state is None


def test_persistence_lists_app_ids(persistence):
    if hasattr(persistence, "initialize"):
        persistence.initialize()
    persistence.save("partition_key", "app_id1", 1, "position", State({"key": "value"}), "status")
    persistence.save("partition_key", "app_id2", 1, "position", State({"key": "value"}), "status")
    app_ids = persistence.list_app_ids("partition_key")
    assert set(app_ids) == set(["app_id1", "app_id2"])


def test_sqlite_persister_list_app_ids_is_unique_and_newest_first():
    """Each app appears once, ordered by its most recent save."""
    persister = SQLLitePersister(db_path=":memory:", table_name="test_table")
    persister.initialize()
    saves = [
        ("a-app", 0, "2026-01-01 00:00:01"),
        ("z-app", 0, "2026-01-01 00:00:02"),
        ("a-app", 1, "2026-01-01 00:00:03"),
    ]
    for app_id, sequence_id, created_at in saves:
        persister.save("pk", app_id, sequence_id, "position", State({}), "completed")
        persister.connection.execute(
            "UPDATE test_table SET created_at = ? WHERE app_id = ? AND sequence_id = ?",
            (created_at, app_id, sequence_id),
        )
    persister.connection.commit()
    assert persister.list_app_ids("pk") == ["a-app", "z-app"]


@pytest.mark.parametrize("partition_key", [None, "", "tenant", " "])
@pytest.mark.parametrize("latest_app", ["a-app", "z-app"])
def test_sqlite_list_app_ids_breaks_timestamp_ties(tmp_path, partition_key, latest_app):
    db_path = str(tmp_path / "app-order.db")
    first_app = "z-app" if latest_app == "a-app" else "a-app"
    read_keys = (None, "") if partition_key in (None, "") else (partition_key,)
    with SQLLitePersister(db_path=db_path, table_name="test_table") as persister:
        persister.initialize()
        assert persister.list_app_ids(partition_key) == []
        for app_id, sequence_id in [(latest_app, 0), (first_app, 0), (latest_app, 1)]:
            persister.save(
                partition_key, app_id, sequence_id, "step", State({"app": app_id}), "completed"
            )
        # A later row for the same app in another partition must not affect the order.
        persister.save("other-partition", first_app, 2, "step", State({}), "completed")
        # Avoid wall-clock races: all saves have exactly the same timestamp.
        persister.connection.execute("UPDATE test_table SET created_at = '2026-01-01 00:00:00'")
        persister.connection.commit()
        for read_key in read_keys:
            assert persister.list_app_ids(read_key) == [latest_app, first_app]

    with SQLLitePersister(db_path=db_path, table_name="test_table") as persister:
        for read_key in read_keys:
            app_ids = persister.list_app_ids(read_key)
            assert app_ids == [latest_app, first_app]
            assert (persister.load(read_key, None))["app_id"] == app_ids[0]
            assert (persister.load(read_key, app_ids[0]))["state"] == State({"app": latest_app})
        assert persister.list_app_ids("missing-partition") == []


@pytest.mark.parametrize(
    "timestamps,expected",
    [
        (
            ["2026-01-02 00:00:00", "2026-01-01 00:00:00", "2026-01-01 00:00:00"],
            ["a-app", "z-app"],
        ),
        (
            ["2026-01-02 00:00:00", "2026-01-02 00:00:00", "2026-01-01 00:00:00"],
            ["z-app", "a-app"],
        ),
        ([None, None, None], ["a-app", "z-app"]),
        ([None, "2026-01-02 00:00:00", None], ["z-app", "a-app"]),
        (["2026-01-02 00:00:00", "2026-01-02 00:00:00", None], ["z-app", "a-app"]),
    ],
    ids=[
        "timestamp-before-insertion-order",
        "tie-break-uses-latest-timestamp-row",
        "all-timestamps-null",
        "null-only-app-sorts-last",
        "null-row-does-not-break-timestamp-tie",
    ],
)
def test_sqlite_list_app_ids_prioritizes_latest_timestamp_rows(timestamps, expected):
    with SQLLitePersister(db_path=":memory:", table_name="test_table") as persister:
        persister.initialize()
        saves = [("a-app", 0), ("z-app", 0), ("a-app", 1)]
        for (app_id, sequence_id), created_at in zip(saves, timestamps):
            persister.save("pk", app_id, sequence_id, "step", State({}), "completed")
            persister.connection.execute(
                "UPDATE test_table SET created_at = ? WHERE app_id = ? AND sequence_id = ?",
                (created_at, app_id, sequence_id),
            )
        persister.connection.commit()
        assert persister.list_app_ids("pk") == expected
        assert (persister.load("pk", None))["app_id"] == expected[0]


@pytest.mark.parametrize("partition_key", [None, "partition_key"])
@pytest.mark.parametrize("has_saved_app", [False, True])
def test_memory_persistence_missing_load_preserves_app_ids(partition_key, has_saved_app):
    persistence = InMemoryPersister()
    if has_saved_app:
        for sequence_id in (1, 2):
            persistence.save(
                partition_key,
                "saved",
                sequence_id,
                "position",
                State({"step": sequence_id}),
                "status",
            )
    expected_app_ids = ["saved"] if has_saved_app else []

    assert persistence.load(partition_key, None) is None
    for sequence_id in (None, 99):
        assert persistence.load(partition_key, "missing", sequence_id) is None
        assert persistence.list_app_ids(partition_key) == expected_app_ids

    if has_saved_app:
        assert persistence.load(partition_key, "saved", 99) is None
        assert persistence.load(partition_key, "saved")["state"] == State({"step": 2})
        assert persistence.load(partition_key, "saved", 1)["state"] == State({"step": 1})
        assert persistence.list_app_ids(partition_key) == expected_app_ids

    persistence.save(partition_key, "missing", 1, "position", State({"step": 3}), "status")
    assert set(persistence.list_app_ids(partition_key)) == set(expected_app_ids + ["missing"])
    assert persistence.load(partition_key, "missing")["state"] == State({"step": 3})


def test_persistence_is_initialized_false(initializing_persistence):
    assert not initializing_persistence.is_initialized()


def test_persistence_is_initialized_true(initializing_persistence):
    initializing_persistence.initialize()
    assert initializing_persistence.is_initialized()


def test_sqlite_persistence_is_initialized_true_new_connection(tmp_path):
    db_path = tmp_path / "test.db"
    p = SQLLitePersister(db_path=db_path, table_name="test_table")
    p.initialize()
    assert p.is_initialized()
    p2 = SQLLitePersister(db_path=db_path, table_name="test_table")
    assert p2.is_initialized()
    p.cleanup()
    p2.cleanup()


@pytest.mark.parametrize("factory", ["from_values", "from_config"])
@pytest.mark.parametrize("recreate", ["copy", "pickle"])
def test_sqlite_factory_preserves_connection_options(tmp_path, factory, recreate):
    config = {
        "db_path": str(tmp_path / "state.db"),
        "table_name": "checkpoints",
        "connect_kwargs": {"timeout": 0.123, "check_same_thread": False},
    }
    persister = (
        SQLLitePersister.from_values(**config)
        if factory == "from_values"
        else SQLLitePersister.from_config(config)
    )
    with persister:
        persister.initialize()
        persister.save("tenant", "agent", 1, "checkpoint", State({"count": 1}), "completed")
        restored = persister.copy() if recreate == "copy" else pickle.loads(pickle.dumps(persister))
        with restored:
            assert restored.connection is not persister.connection
            assert restored.connection.execute("PRAGMA busy_timeout").fetchone()[0] == 123
            with ThreadPoolExecutor(max_workers=1) as executor:
                loaded = executor.submit(restored.load, "tenant", "agent").result(timeout=5)
            assert loaded["state"] == State({"count": 1})


def test_sqlite_persister_load_without_initialize_raises_runtime_error():
    """Test that calling load() without initialize() raises a clear RuntimeError."""
    persister = SQLLitePersister(db_path=":memory:", table_name="test_table")
    try:
        with pytest.raises(RuntimeError, match="Uninitialized persister"):
            persister.load("partition_key", "app_id")
    finally:
        persister.cleanup()


def test_sqlite_persister_save_without_initialize_raises_runtime_error():
    """Test that calling save() without initialize() raises a clear RuntimeError."""
    persister = SQLLitePersister(db_path=":memory:", table_name="test_table")
    try:
        with pytest.raises(RuntimeError, match="Uninitialized persister"):
            persister.save(
                "partition_key",
                "app_id",
                1,
                "position",
                State({"key": "value"}),
                "completed",
            )
    finally:
        persister.cleanup()


def test_sqlite_persister_list_app_ids_without_initialize_raises_runtime_error():
    """Test that calling list_app_ids() without initialize() raises a clear RuntimeError."""
    persister = SQLLitePersister(db_path=":memory:", table_name="test_table")
    try:
        with pytest.raises(RuntimeError, match="Uninitialized persister"):
            persister.list_app_ids("partition_key")
    finally:
        persister.cleanup()


@pytest.mark.parametrize("partition_key", [None, "partition"])
@pytest.mark.parametrize("latest_app,latest_sequence", [("a-app", 12), ("z-app", 0)])
def test_sqlite_load_latest_breaks_timestamp_ties(
    tmp_path, partition_key, latest_app, latest_sequence
):
    db_path = str(tmp_path / "checkpoints.db")
    with SQLLitePersister(db_path=db_path, table_name="test_table") as persister:
        persister.initialize()
        persister.save(partition_key, "a-app", 11, "first", State({"step": 1}), "completed")
        persister.save(
            partition_key, latest_app, latest_sequence, "second", State({"step": 2}), "completed"
        )
        persister.save("other-partition", "other-app", 999, "other", State({}), "completed")
        # Model saves within the same second without depending on wall-clock timing.
        persister.connection.execute("UPDATE test_table SET created_at = '2026-01-01 00:00:00'")
        persister.connection.commit()

    with SQLLitePersister(db_path=db_path, table_name="test_table") as persister:
        loaded = persister.load(partition_key, None)
        assert loaded["app_id"] == latest_app
        assert loaded["sequence_id"] == latest_sequence
        assert loaded["position"] == "second"
        assert loaded["state"] == State({"step": 2})
        assert loaded["status"] == "completed"
        assert persister.load(partition_key, "a-app", 11)["state"] == State({"step": 1})


def test_sqlite_load_latest_prioritizes_timestamp(initializing_persistence):
    persister = initializing_persistence
    persister.initialize()
    persister.save("partition", "a-app", 1, "first", State({"step": 1}), "completed")
    persister.save("partition", "z-app", 0, "second", State({"step": 2}), "completed")
    persister.connection.execute(
        "UPDATE test_table SET created_at = CASE app_id "
        "WHEN 'a-app' THEN '2026-01-02 00:00:00' ELSE '2026-01-01 00:00:00' END"
    )
    persister.connection.commit()
    assert persister.load("partition", None)["state"] == State({"step": 1})


@pytest.mark.parametrize(
    "method_name,kwargs",
    [
        ("list_app_ids", {"partition_key": None}),
        ("load", {"partition_key": None, "app_id": "foo"}),
        (
            "save",
            {
                "partition_key": None,
                "app_id": "foo",
                "sequence_id": 1,
                "position": "position",
                "state": State({"key": "value"}),
                "status": "status",
            },
        ),
    ],
)
def test_persister_methods_none_partition_key(persistence, method_name: str, kwargs: dict):
    if hasattr(persistence, "initialize"):
        persistence.initialize()
    method = getattr(persistence, method_name)
    # method can be executed with `partition_key=None`
    method(**kwargs)
    # this doesn't guarantee that the results of `partition_key=None` and
    # `partition_key=persistence.PARTITION_KEY_DEFAULT`. This is hard to test because
    # these operations are stateful (i.e., read/write to a db)


import asyncio
from typing import Tuple

import aiosqlite
import pytest

from burr.core import ApplicationBuilder, State, action
from burr.core.persistence import AsyncInMemoryPersister
from burr.integrations.persisters.b_aiosqlite import AsyncSQLitePersister

"""Asyncio integration for sqlite persister + """


@pytest.fixture()
async def async_persistence(request):
    yield AsyncInMemoryPersister()


async def test_async_persistence_saves_and_loads_state(async_persistence):
    await asyncio.sleep(0.00001)
    if hasattr(async_persistence, "initialize"):
        await async_persistence.initialize()
    await async_persistence.save(
        "partition_key", "app_id", 1, "position", State({"key": "value"}), "status"
    )
    loaded_state = await async_persistence.load("partition_key", "app_id")
    assert loaded_state["state"] == State({"key": "value"})


async def test_async_persistence_returns_none_when_no_state(async_persistence):
    await asyncio.sleep(0.00001)
    if hasattr(async_persistence, "initialize"):
        await async_persistence.initialize()
    loaded_state = await async_persistence.load("partition_key", "app_id")
    assert loaded_state is None


async def test_async_persistence_lists_app_ids(async_persistence):
    await asyncio.sleep(0.00001)
    if hasattr(async_persistence, "initialize"):
        await async_persistence.initialize()
    await async_persistence.save(
        "partition_key", "app_id1", 1, "position", State({"key": "value"}), "status"
    )
    await async_persistence.save(
        "partition_key", "app_id2", 1, "position", State({"key": "value"}), "status"
    )
    app_ids = await async_persistence.list_app_ids("partition_key")
    assert set(app_ids) == set(["app_id1", "app_id2"])


@pytest.mark.parametrize("partition_key", [None, "partition_key"])
@pytest.mark.parametrize("has_saved_app", [False, True])
async def test_async_persistence_missing_load_preserves_app_ids(
    async_persistence, partition_key, has_saved_app
):
    if has_saved_app:
        for sequence_id in (1, 2):
            await async_persistence.save(
                partition_key,
                "saved",
                sequence_id,
                "position",
                State({"step": sequence_id}),
                "status",
            )
    expected_app_ids = ["saved"] if has_saved_app else []

    assert await async_persistence.load(partition_key, None) is None
    for sequence_id in (None, 99):
        assert await async_persistence.load(partition_key, "missing", sequence_id) is None
        assert await async_persistence.list_app_ids(partition_key) == expected_app_ids

    if has_saved_app:
        assert await async_persistence.load(partition_key, "saved", 99) is None
        assert (await async_persistence.load(partition_key, "saved"))["state"] == State({"step": 2})
        assert (await async_persistence.load(partition_key, "saved", 1))["state"] == State(
            {"step": 1}
        )
        assert await async_persistence.list_app_ids(partition_key) == expected_app_ids

    await async_persistence.save(
        partition_key, "missing", 1, "position", State({"step": 3}), "status"
    )
    assert set(await async_persistence.list_app_ids(partition_key)) == set(
        expected_app_ids + ["missing"]
    )
    assert (await async_persistence.load(partition_key, "missing"))["state"] == State({"step": 3})


@pytest.mark.parametrize(
    "method_name,kwargs",
    [
        ("list_app_ids", {"partition_key": None}),
        ("load", {"partition_key": None, "app_id": "foo"}),
        (
            "save",
            {
                "partition_key": None,
                "app_id": "foo",
                "sequence_id": 1,
                "position": "position",
                "state": State({"key": "value"}),
                "status": "status",
            },
        ),
    ],
)
async def test_async_persister_methods_none_partition_key(
    async_persistence, method_name: str, kwargs: dict
):
    await asyncio.sleep(0.00001)
    if hasattr(async_persistence, "initialize"):
        await async_persistence.initialize()
    method = getattr(async_persistence, method_name)
    # method can be executed with `partition_key=None`
    await method(**kwargs)
    # this doesn't guarantee that the results of `partition_key=None` and
    # `partition_key=persistence.PARTITION_KEY_DEFAULT`. This is hard to test because
    # these operations are stateful (i.e., read/write to a db)


async def test_AsyncSQLitePersister_from_values():
    await asyncio.sleep(0.00001)
    connection = await aiosqlite.connect(":memory:")
    sqlite_persister_init = AsyncSQLitePersister(connection=connection, table_name="test_table")
    sqlite_persister_from_values = await AsyncSQLitePersister.from_values(
        db_path=":memory:", table_name="test_table"
    )

    try:
        sqlite_persister_init.connection == sqlite_persister_from_values.connection
    except Exception as e:
        raise e
    finally:
        await sqlite_persister_init.close()
        await sqlite_persister_from_values.close()


async def test_AsyncSQLitePersister_connection_shutdown():
    await asyncio.sleep(0.00001)
    sqlite_persister = await AsyncSQLitePersister.from_values(
        db_path=":memory:", table_name="test_table"
    )
    await sqlite_persister.close()


@pytest.fixture()
async def initializing_async_persistence():
    async with AsyncSQLitePersister.from_values(
        db_path=":memory:", table_name="test_table"
    ) as client:
        yield client


async def test_async_persistence_initialization_creates_table(
    initializing_async_persistence,
):
    await asyncio.sleep(0.00001)
    await initializing_async_persistence.initialize()
    assert await initializing_async_persistence.list_app_ids("partition_key") == []


async def test_async_persistence_is_initialized_false(initializing_async_persistence):
    await asyncio.sleep(0.00001)
    assert not await initializing_async_persistence.is_initialized()


async def test_async_persistence_is_initialized_true(initializing_async_persistence):
    await asyncio.sleep(0.00001)
    await initializing_async_persistence.initialize()
    assert await initializing_async_persistence.is_initialized()


async def test_asyncsqlite_persistence_is_initialized_true_new_connection(tmp_path):
    await asyncio.sleep(0.00001)
    db_path = tmp_path / "test.db"
    p = await AsyncSQLitePersister.from_values(db_path=db_path, table_name="test_table")
    await p.initialize()
    p2 = await AsyncSQLitePersister.from_values(db_path=db_path, table_name="test_table")
    try:
        assert await p.is_initialized()
        assert await p2.is_initialized()
    except Exception as e:
        raise e
    finally:
        await p.close()
        await p2.close()


async def test_async_save_and_load_from_sqlite_persister_end_to_end(tmp_path):
    await asyncio.sleep(0.00001)

    @action(reads=[], writes=["prompt", "chat_history"])
    async def dummy_input(state: State) -> Tuple[dict, State]:
        await asyncio.sleep(0.0001)
        if state["chat_history"]:
            new = state["chat_history"][-1] + 1
        else:
            new = 1
        return (
            {"prompt": "PROMPT"},
            state.update(prompt="PROMPT").append(chat_history=new),
        )

    @action(reads=["chat_history"], writes=["response", "chat_history"])
    async def dummy_response(state: State) -> Tuple[dict, State]:
        await asyncio.sleep(0.0001)
        if state["chat_history"]:
            new = state["chat_history"][-1] + 1
        else:
            new = 1
        return (
            {"response": "RESPONSE"},
            state.update(response="RESPONSE").append(chat_history=new),
        )

    db_path = tmp_path / "test.db"
    sqlite_persister = await AsyncSQLitePersister.from_values(
        db_path=db_path, table_name="test_table"
    )
    await sqlite_persister.initialize()
    app = await (
        ApplicationBuilder()
        .with_actions(dummy_input, dummy_response)
        .with_transitions(("dummy_input", "dummy_response"), ("dummy_response", "dummy_input"))
        .initialize_from(
            initializer=sqlite_persister,
            resume_at_next_action=True,
            default_state={"chat_history": []},
            default_entrypoint="dummy_input",
        )
        .with_state_persister(sqlite_persister)
        .with_identifiers(app_id="test_1", partition_key="sqlite")
        .abuild()
    )

    try:
        *_, state = await app.arun(halt_after=["dummy_response"])
        assert state["chat_history"][0] == 1
        assert state["chat_history"][1] == 2
        del app
    except Exception as e:
        raise e
    finally:
        await sqlite_persister.close()
        del sqlite_persister

    sqlite_persister_2 = await AsyncSQLitePersister.from_values(
        db_path=db_path, table_name="test_table"
    )
    await sqlite_persister_2.initialize()
    new_app = await (
        ApplicationBuilder()
        .with_actions(dummy_input, dummy_response)
        .with_transitions(("dummy_input", "dummy_response"), ("dummy_response", "dummy_input"))
        .initialize_from(
            initializer=sqlite_persister_2,
            resume_at_next_action=True,
            default_state={"chat_history": []},
            default_entrypoint="dummy_input",
        )
        .with_state_persister(sqlite_persister_2)
        .with_identifiers(app_id="test_1", partition_key="sqlite")
        .abuild()
    )

    try:
        assert new_app.state["chat_history"][0] == 1
        assert new_app.state["chat_history"][1] == 2

        *_, state = await new_app.arun(halt_after=["dummy_response"])
        assert state["chat_history"][2] == 3
        assert state["chat_history"][3] == 4
    except Exception as e:
        raise e
    finally:
        await sqlite_persister_2.close()


def test_base_state_saver_delete_raises_not_implemented():
    class MinimalSaver(persistence_mod.BaseStateSaver):
        def save(self, partition_key, app_id, sequence_id, position, state, status, **kwargs):
            return

    saver = MinimalSaver()
    with pytest.raises(NotImplementedError):
        saver.delete("pk", "app_1")


@pytest.mark.asyncio
async def test_async_base_state_saver_delete_raises_not_implemented():
    class MinimalAsyncSaver(persistence_mod.AsyncBaseStateSaver):
        async def save(self, partition_key, app_id, sequence_id, position, state, status, **kwargs):
            return

    saver = MinimalAsyncSaver()
    with pytest.raises(NotImplementedError):
        await saver.delete("pk", "app_1")


def test_dev_null_persister_delete_is_noop():
    persister = persistence_mod.DevNullPersister()
    assert persister.delete("pk", "missing") is None


@pytest.mark.asyncio
async def test_async_dev_null_persister_delete_is_noop():
    persister = persistence_mod.AsyncDevNullPersister()
    assert await persister.delete("pk", "missing") is None


def test_in_memory_persister_delete_removes_all_sequences_and_prunes_empty_partition():
    persister = persistence_mod.InMemoryPersister()
    persister.save("pk1", "app1", 1, "pos1", State({"v": 1}), "completed")
    persister.save("pk1", "app1", 2, "pos2", State({"v": 2}), "completed")
    persister.save("pk1", "app2", 1, "pos1", State({"v": 10}), "completed")
    persister.save("pk2", "app1", 1, "pos1", State({"v": 20}), "completed")

    # Deleting missing partition/app is a safe no-op without creating empty entries
    persister.delete("missing_pk", "app1")
    assert "missing_pk" not in persister._storage
    persister.delete("pk1", "missing_app")

    persister.delete("pk1", "app1")
    assert persister.load("pk1", "app1") is None
    assert persister.load("pk1", "app1", sequence_id=1) is None
    assert persister.list_app_ids("pk1") == ["app2"]
    assert persister.load("pk1", "app2")["state"]["v"] == 10
    assert persister.load("pk2", "app1")["state"]["v"] == 20

    # Deleting last app in partition removes the empty partition dict
    persister.delete("pk1", "app2")
    assert "pk1" not in persister._storage


@pytest.mark.asyncio
async def test_async_in_memory_persister_delete_removes_all_sequences_and_prunes_empty_partition():
    persister = persistence_mod.AsyncInMemoryPersister()
    await persister.save("pk1", "app1", 1, "pos1", State({"v": 1}), "completed")
    await persister.save("pk1", "app1", 2, "pos2", State({"v": 2}), "completed")
    await persister.save("pk1", "app2", 1, "pos1", State({"v": 10}), "completed")

    await persister.delete("missing_pk", "app1")
    assert "missing_pk" not in persister._storage

    await persister.delete("pk1", "app1")
    assert await persister.load("pk1", "app1") is None
    assert await persister.list_app_ids("pk1") == ["app2"]

    await persister.delete("pk1", "app2")
    assert "pk1" not in persister._storage


def test_sqlite_persister_delete(tmp_path):
    db_path = str(tmp_path / "test_delete.db")
    with persistence_mod.SQLitePersister(db_path=db_path, table_name="test_table") as persister:
        persister.initialize()
        persister.save("pk1", "app1", 1, "pos1", State({"v": 1}), "completed")
        persister.save("pk1", "app1", 2, "pos2", State({"v": 2}), "completed")
        persister.save("pk1", "app2", 1, "pos1", State({"v": 10}), "completed")
        persister.save("pk2", "app1", 1, "pos1", State({"v": 20}), "completed")
        persister.save(None, "app_default", 1, "pos1", State({"v": 30}), "completed")

        # Idempotent delete of non-existent app
        assert persister.delete("pk1", "missing_app") is None

        # Delete removes all sequence_ids for (pk1, app1) only
        assert persister.delete("pk1", "app1") is None
        assert persister.load("pk1", "app1") is None
        assert persister.load("pk1", "app1", sequence_id=1) is None
        assert persister.list_app_ids("pk1") == ["app2"]
        assert persister.load("pk1", "app2")["state"]["v"] == 10
        assert persister.load("pk2", "app1")["state"]["v"] == 20

        # Repeating delete is a safe no-op
        persister.delete("pk1", "app1")

        # None partition_key maps to PARTITION_KEY_DEFAULT
        persister.delete(None, "app_default")
        assert persister.load(None, "app_default") is None
        assert persister.list_app_ids(None) == []


def test_sqlite_persister_delete_uninitialized_raises(tmp_path):
    db_path = str(tmp_path / "uninit_delete.db")
    with persistence_mod.SQLitePersister(db_path=db_path, table_name="missing_table") as persister:
        with pytest.raises(RuntimeError, match="Uninitialized persister"):
            persister.delete("pk1", "app1")

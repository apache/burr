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

import asyncio
from typing import Tuple

import aiosqlite
import pytest

from burr.core import ApplicationBuilder, State, action
from burr.integrations.persisters.b_aiosqlite import AsyncSQLitePersister


async def test_copy_persister(async_persistence: AsyncSQLitePersister):
    copy = async_persistence.copy()
    assert copy.table_name == async_persistence.table_name
    assert copy.serde_kwargs == async_persistence.serde_kwargs
    assert copy.connection is not None


@pytest.fixture()
async def async_persistence(request):
    async with AsyncSQLitePersister.from_values(
        db_path=":memory:", table_name="test_table"
    ) as client:
        yield client


async def test_async_persistence_saves_and_loads_state(async_persistence):
    await asyncio.sleep(0.00001)
    if hasattr(async_persistence, "initialize"):
        await async_persistence.initialize()
    await async_persistence.save(
        "partition_key", "app_id", 1, "position", State({"key": "value"}), "status"
    )
    loaded_state = await async_persistence.load("partition_key", "app_id")
    assert loaded_state["state"] == State({"key": "value"})


@pytest.mark.parametrize("sequence_id", [None, 7])
async def test_load_latest_position_within_sequence(async_persistence, sequence_id):
    """Resume from the newest checkpoint even when positions share a sequence ID."""
    store = async_persistence
    await store.initialize()
    for position in ("draft", "final", "review"):
        await store.save("pk", "app", 7, position, State({"step": position}), "completed")
    await store.save("pk", "app", 6, "other", State({}), "completed")
    # The last insertion for sequence 7 is backdated. Only draft and final tie.
    await store.connection.execute(
        "UPDATE test_table SET created_at = CASE position "
        "WHEN 'review' THEN '2025-01-01' ELSE '2026-01-01' END"
    )

    checkpoint = await store.load("pk", "app", sequence_id)
    assert checkpoint["position"] == "final"
    assert checkpoint["state"] == State({"step": "final"})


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


async def test_async_persistence_list_app_ids_is_unique_and_newest_first(async_persistence):
    """Each app appears once, ordered by its most recent save."""
    await async_persistence.initialize()
    saves = [
        ("a-app", 0, "2026-01-01 00:00:01"),
        ("z-app", 0, "2026-01-01 00:00:02"),
        ("a-app", 1, "2026-01-01 00:00:03"),
    ]
    for app_id, sequence_id, created_at in saves:
        await async_persistence.save("pk", app_id, sequence_id, "position", State({}), "completed")
        await async_persistence.connection.execute(
            "UPDATE test_table SET created_at = ? WHERE app_id = ? AND sequence_id = ?",
            (created_at, app_id, sequence_id),
        )
    await async_persistence.connection.commit()
    assert await async_persistence.list_app_ids("pk") == ["a-app", "z-app"]


@pytest.mark.parametrize("partition_key", [None, "", "tenant", " "])
@pytest.mark.parametrize("latest_app", ["a-app", "z-app"])
async def test_async_sqlite_list_app_ids_breaks_timestamp_ties(tmp_path, partition_key, latest_app):
    db_path = str(tmp_path / "app-order.db")
    first_app = "z-app" if latest_app == "a-app" else "a-app"
    read_keys = (None, "") if partition_key in (None, "") else (partition_key,)
    async with AsyncSQLitePersister.from_values(
        db_path=db_path, table_name="test_table"
    ) as persister:
        await persister.initialize()
        assert await persister.list_app_ids(partition_key) == []
        for app_id, sequence_id in [(latest_app, 0), (first_app, 0), (latest_app, 1)]:
            await persister.save(
                partition_key, app_id, sequence_id, "step", State({"app": app_id}), "completed"
            )
        # A later row for the same app in another partition must not affect the order.
        await persister.save("other-partition", first_app, 2, "step", State({}), "completed")
        # Avoid wall-clock races: all saves have exactly the same timestamp.
        await persister.connection.execute(
            "UPDATE test_table SET created_at = '2026-01-01 00:00:00'"
        )
        await persister.connection.commit()
        for read_key in read_keys:
            assert await persister.list_app_ids(read_key) == [latest_app, first_app]

    async with AsyncSQLitePersister.from_values(
        db_path=db_path, table_name="test_table"
    ) as persister:
        for read_key in read_keys:
            app_ids = await persister.list_app_ids(read_key)
            assert app_ids == [latest_app, first_app]
            assert (await persister.load(read_key, None))["app_id"] == app_ids[0]
            assert (await persister.load(read_key, app_ids[0]))["state"] == State(
                {"app": latest_app}
            )
        assert await persister.list_app_ids("missing-partition") == []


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
async def test_async_sqlite_list_app_ids_prioritizes_latest_timestamp_rows(timestamps, expected):
    async with AsyncSQLitePersister.from_values(
        db_path=":memory:", table_name="test_table"
    ) as persister:
        await persister.initialize()
        saves = [("a-app", 0), ("z-app", 0), ("a-app", 1)]
        for (app_id, sequence_id), created_at in zip(saves, timestamps):
            await persister.save("pk", app_id, sequence_id, "step", State({}), "completed")
            await persister.connection.execute(
                "UPDATE test_table SET created_at = ? WHERE app_id = ? AND sequence_id = ?",
                (created_at, app_id, sequence_id),
            )
        await persister.connection.commit()
        assert await persister.list_app_ids("pk") == expected
        assert (await persister.load("pk", None))["app_id"] == expected[0]


@pytest.mark.parametrize("partition_key", [None, "partition"])
@pytest.mark.parametrize("latest_app,latest_sequence", [("a-app", 12), ("z-app", 0)])
async def test_async_sqlite_load_latest_breaks_timestamp_ties(
    tmp_path, partition_key, latest_app, latest_sequence
):
    db_path = str(tmp_path / "checkpoints.db")
    async with AsyncSQLitePersister.from_values(
        db_path=db_path, table_name="test_table"
    ) as persister:
        await persister.initialize()
        await persister.save(partition_key, "a-app", 11, "first", State({"step": 1}), "completed")
        await persister.save(
            partition_key, latest_app, latest_sequence, "second", State({"step": 2}), "completed"
        )
        await persister.save("other-partition", "other-app", 999, "other", State({}), "completed")
        # Model saves within the same second without depending on wall-clock timing.
        await persister.connection.execute(
            "UPDATE test_table SET created_at = '2026-01-01 00:00:00'"
        )
        await persister.connection.commit()

    async with AsyncSQLitePersister.from_values(
        db_path=db_path, table_name="test_table"
    ) as persister:
        loaded = await persister.load(partition_key, None)
        assert loaded["app_id"] == latest_app
        assert loaded["sequence_id"] == latest_sequence
        assert loaded["position"] == "second"
        assert loaded["state"] == State({"step": 2})
        assert loaded["status"] == "completed"
        assert (await persister.load(partition_key, "a-app", 11))["state"] == State({"step": 1})


async def test_async_sqlite_load_latest_prioritizes_timestamp(async_persistence):
    persister = async_persistence
    await persister.initialize()
    await persister.save("partition", "a-app", 1, "first", State({"step": 1}), "completed")
    await persister.save("partition", "z-app", 0, "second", State({"step": 2}), "completed")
    await persister.connection.execute(
        "UPDATE test_table SET created_at = CASE app_id "
        "WHEN 'a-app' THEN '2026-01-02 00:00:00' ELSE '2026-01-01 00:00:00' END"
    )
    await persister.connection.commit()
    assert (await persister.load("partition", None))["state"] == State({"step": 1})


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


async def test_async_sqlite_from_values_as_context_manager(tmp_path):
    """Test that from_values works directly with async with (issue #546)."""
    db_path = str(tmp_path / "test.db")
    async with AsyncSQLitePersister.from_values(db_path=db_path) as persister:
        await persister.initialize()
        await persister.save("pk", "app1", 1, "pos", State({"k": "v"}), "completed")
        loaded = await persister.load("pk", "app1")
        assert loaded is not None
        assert loaded["state"] == State({"k": "v"})


async def test_async_sqlite_from_config_as_context_manager(tmp_path):
    """Test that from_config works directly with async with (issue #546)."""
    db_path = str(tmp_path / "test.db")
    config = {"db_path": db_path, "table_name": "burr_state"}
    async with AsyncSQLitePersister.from_config(config) as persister:
        await persister.initialize()
        await persister.save("pk", "app1", 1, "pos", State({"k": "v"}), "completed")
        loaded = await persister.load("pk", "app1")
        assert loaded is not None


async def test_async_sqlite_from_values_cannot_be_consumed_twice():
    """Test that the factory wrapper raises on double consumption."""
    wrapper = AsyncSQLitePersister.from_values(db_path=":memory:")
    persister = await wrapper
    with pytest.raises(RuntimeError, match="already been consumed"):
        await wrapper
    await persister.cleanup()


async def test_async_sqlite_context_manager_aexit_safe_on_failed_aenter(tmp_path):
    """Test that __aexit__ doesn't crash if __aenter__ never completed."""
    from burr.common.async_utils import _AsyncPersisterContextManager

    async def _failing_create():
        raise ConnectionError("simulated connection failure")

    mgr = _AsyncPersisterContextManager(_failing_create())
    with pytest.raises(ConnectionError, match="simulated connection failure"):
        async with mgr:
            pass  # should never reach here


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


async def test_async_persistence_initialization_creates_table(initializing_async_persistence):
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


@pytest.mark.asyncio
async def test_async_sqlite_persister_delete(tmp_path):
    db_path = str(tmp_path / "test_async_delete.db")
    async with AsyncSQLitePersister.from_values(
        db_path=db_path, table_name="test_table"
    ) as persister:
        await persister.initialize()
        await persister.save("pk1", "app1", 1, "pos1", State({"v": 1}), "completed")
        await persister.save("pk1", "app1", 2, "pos2", State({"v": 2}), "completed")
        await persister.save("pk1", "app2", 1, "pos1", State({"v": 10}), "completed")
        await persister.save("pk2", "app1", 1, "pos1", State({"v": 20}), "completed")
        await persister.save(None, "app_default", 1, "pos1", State({"v": 30}), "completed")

        # Idempotent delete of non-existent app
        assert await persister.delete("pk1", "missing_app") is None

        # Delete removes all sequence_ids for (pk1, app1) only
        assert await persister.delete("pk1", "app1") is None
        assert await persister.load("pk1", "app1") is None
        assert await persister.load("pk1", "app1", sequence_id=1) is None
        assert await persister.list_app_ids("pk1") == ["app2"]
        assert (await persister.load("pk1", "app2"))["state"]["v"] == 10
        assert (await persister.load("pk2", "app1"))["state"]["v"] == 20

        # Repeating delete is a safe no-op
        await persister.delete("pk1", "app1")

        # None partition_key maps to PARTITION_KEY_DEFAULT
        await persister.delete(None, "app_default")
        assert await persister.load(None, "app_default") is None
        assert await persister.list_app_ids(None) == []

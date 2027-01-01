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
import contextlib
import os
import pickle
import threading

import pytest
import redis
import redis.asyncio as aredis

from burr.core import state
from burr.integrations.persisters.b_redis import (
    AsyncRedisBasePersister,
    RedisBasePersister,
    RedisPersister,
)

if not os.environ.get("BURR_CI_INTEGRATION_TESTS") == "true":
    pytest.skip("Skipping integration tests", allow_module_level=True)


@pytest.fixture(autouse=True)
def delete_keys_written_by_test():
    """save() rejects a key that already exists, so leftover keys would fail the next run.
    Only keys the test created are deleted -- db 0 is Redis' default, so it may hold other data."""
    clients = [redis.Redis(host="localhost", port=6379, db=db) for db in (0, 1)]
    keys_before = [set(client.scan_iter()) for client in clients]
    yield
    for client, before in zip(clients, keys_before):
        created = set(client.scan_iter()) - before
        if created:
            client.delete(*created)
        client.close()


@pytest.fixture
def redis_persister():
    persister = RedisBasePersister.from_values(host="localhost", port=6379, db=0)
    yield persister
    persister.cleanup()


@pytest.fixture
def redis_persister_with_ns():
    persister = RedisBasePersister.from_values(host="localhost", port=6379, db=0, namespace="test")
    yield persister
    persister.cleanup()


def test_save_and_load_state(redis_persister):
    redis_persister.save("pk", "app_id", 1, "pos", state.State({"a": 1, "b": 2}), "completed")
    data = redis_persister.load("pk", "app_id", 1)
    assert data["state"].get_all() == {"a": 1, "b": 2}


def test_save_and_load_with_default_partition_key(redis_persister):
    """An application without a partition key saves and loads with partition_key=None."""
    redis_persister.save(None, "no_pk_app", 1, "pos", state.State({"a": 1}), "completed")
    data = redis_persister.load(None, "no_pk_app")
    assert data["state"].get_all() == {"a": 1}
    # None is stored under the default partition key, so it reads back as "" as well
    assert data["partition_key"] == ""
    assert redis_persister.load("", "no_pk_app")["sequence_id"] == 1
    assert "no_pk_app" in redis_persister.list_app_ids(None)


def test_save_and_load_with_default_partition_key_with_ns(redis_persister_with_ns):
    """An application without a partition key saves and loads with partition_key=None."""
    redis_persister_with_ns.save(None, "no_pk_app", 1, "pos", state.State({"a": 1}), "completed")
    data = redis_persister_with_ns.load(None, "no_pk_app")
    assert data["state"].get_all() == {"a": 1}
    assert "no_pk_app" in redis_persister_with_ns.list_app_ids(None)


class ProcessKilled(BaseException):
    """Not an Exception, so nothing on the way out handles or retries it."""


class CutOffAfterCheckpoint(redis.Connection):
    """The connection of a process that is killed right after it sent a checkpoint."""

    checkpoint_sent = False

    def send_packed_command(self, command, check_health=True):
        if self.checkpoint_sent:
            raise ProcessKilled
        super().send_packed_command(command, check_health)
        self.checkpoint_sent = b"HSET" in b"".join(command)


def test_app_can_be_resumed_after_a_save_was_cut_off(redis_persister):
    """The step after the latest checkpoint can always be saved, wherever the last save stopped."""
    redis_persister.save("pk", "app_id", 0, "pos", state.State({"a": 0}), "completed")
    pool = redis.ConnectionPool(connection_class=CutOffAfterCheckpoint, host="localhost", db=0)
    killed = RedisBasePersister(redis.Redis(connection_pool=pool))
    with contextlib.suppress(ProcessKilled):
        killed.save("pk", "app_id", 1, "pos", state.State({"a": 1}), "completed")

    next_step = redis_persister.load("pk", "app_id")["sequence_id"] + 1
    redis_persister.save("pk", "app_id", next_step, "pos", state.State({"a": 2}), "completed")
    assert redis_persister.load("pk", "app_id")["state"].get_all() == {"a": 2}


def test_list_app_ids(redis_persister):
    redis_persister.save("pk", "app_id1", 1, "pos1", state.State({"a": 1}), "completed")
    redis_persister.save("pk", "app_id2", 2, "pos2", state.State({"b": 2}), "completed")
    app_ids = redis_persister.list_app_ids("pk")
    assert "app_id1" in app_ids
    assert "app_id2" in app_ids


def test_load_nonexistent_key(redis_persister):
    state_data = redis_persister.load("pk", "nonexistent_key")
    assert state_data is None


def test_save_and_load_state_ns(redis_persister_with_ns):
    redis_persister_with_ns.save(
        "pk", "app_id", 1, "pos", state.State({"a": 1, "b": 2}), "completed"
    )
    data = redis_persister_with_ns.load("pk", "app_id", 1)
    assert data["state"].get_all() == {"a": 1, "b": 2}


def test_list_app_ids_with_ns(redis_persister_with_ns):
    redis_persister_with_ns.save("pk", "app_id1", 1, "pos1", state.State({"a": 1}), "completed")
    redis_persister_with_ns.save("pk", "app_id2", 2, "pos2", state.State({"b": 2}), "completed")
    app_ids = redis_persister_with_ns.list_app_ids("pk")
    assert "app_id1" in app_ids
    assert "app_id2" in app_ids


def test_load_nonexistent_key_with_ns(redis_persister_with_ns):
    state_data = redis_persister_with_ns.load("pk", "nonexistent_key")
    assert state_data is None


def test_redis_persister_class_backwards_compatible():
    """Tests that the RedisPersister class is still backwards compatible."""
    persister = RedisPersister(host="localhost", port=6379, db=0, namespace="backwardscompatible")
    persister.save("pk", "app_id", 2, "pos", state.State({"a": 4, "b": 5}), "completed")
    data = persister.load("pk", "app_id", 2)
    assert data["state"].get_all() == {"a": 4, "b": 5}
    persister.connection.close()


def test_serialization_with_pickle(redis_persister_with_ns):
    # Save some state
    redis_persister_with_ns.save(
        "pk", "app_id_serde", 1, "pos", state.State({"a": 1, "b": 2}), "completed"
    )

    # Serialize the persister
    serialized_persister = pickle.dumps(redis_persister_with_ns)

    # Deserialize the persister
    deserialized_persister = pickle.loads(serialized_persister)

    # Load the state from the deserialized persister
    data = deserialized_persister.load("pk", "app_id_serde", 1)

    assert data["state"].get_all() == {"a": 1, "b": 2}


@pytest.fixture
async def async_redis_persister():
    persister = AsyncRedisBasePersister.from_values(host="localhost", port=6379, db=1)
    yield persister
    await persister.cleanup()


@pytest.fixture
async def async_redis_persister_with_ns():
    persister = AsyncRedisBasePersister.from_values(
        host="localhost", port=6379, db=1, namespace="test_async"
    )
    yield persister
    await persister.cleanup()


async def test_async_save_and_load_state(async_redis_persister):
    await async_redis_persister.save(
        "pk", "app_id", 1, "pos", state.State({"a": 1, "b": 2}), "completed"
    )
    data = await async_redis_persister.load("pk", "app_id", 1)
    assert data["state"].get_all() == {"a": 1, "b": 2}


async def test_async_save_and_load_with_default_partition_key(async_redis_persister):
    """An application without a partition key saves and loads with partition_key=None."""
    await async_redis_persister.save(
        None, "no_pk_app", 1, "pos", state.State({"a": 1}), "completed"
    )
    data = await async_redis_persister.load(None, "no_pk_app")
    assert data["state"].get_all() == {"a": 1}
    assert "no_pk_app" in await async_redis_persister.list_app_ids(None)


class AsyncCutOffAfterCheckpoint(aredis.Connection):
    """The connection of a request that is cancelled right after it sent a checkpoint."""

    checkpoint_sent = False

    async def send_packed_command(self, command, check_health=True):
        if self.checkpoint_sent:
            raise asyncio.CancelledError
        await super().send_packed_command(command, check_health)
        self.checkpoint_sent = b"HSET" in b"".join(command)


async def test_async_app_can_be_resumed_after_a_save_was_cut_off(async_redis_persister):
    """The step after the latest checkpoint can always be saved, wherever the last save stopped."""
    persister = async_redis_persister
    await persister.save("pk", "app_id", 0, "pos", state.State({"a": 0}), "completed")
    pool = aredis.ConnectionPool(
        connection_class=AsyncCutOffAfterCheckpoint, host="localhost", db=1
    )
    cancelled = AsyncRedisBasePersister(aredis.Redis(connection_pool=pool))
    with contextlib.suppress(asyncio.CancelledError):
        await cancelled.save("pk", "app_id", 1, "pos", state.State({"a": 1}), "completed")
    await pool.disconnect()

    next_step = (await persister.load("pk", "app_id"))["sequence_id"] + 1
    await persister.save("pk", "app_id", next_step, "pos", state.State({"a": 2}), "completed")
    assert (await persister.load("pk", "app_id"))["state"].get_all() == {"a": 2}


async def test_async_list_app_ids(async_redis_persister):
    await async_redis_persister.save("pk", "app_id1", 1, "pos1", state.State({"a": 1}), "completed")
    await async_redis_persister.save("pk", "app_id2", 2, "pos2", state.State({"b": 2}), "completed")
    app_ids = await async_redis_persister.list_app_ids("pk")
    assert "app_id1" in app_ids
    assert "app_id2" in app_ids


async def test_async_load_nonexistent_key(async_redis_persister):
    state_data = await async_redis_persister.load("pk", "nonexistent_key")
    assert state_data is None


async def test_async_save_and_load_state_ns(async_redis_persister_with_ns):
    await async_redis_persister_with_ns.save(
        "pk", "app_id", 1, "pos", state.State({"a": 1, "b": 2}), "completed"
    )
    data = await async_redis_persister_with_ns.load("pk", "app_id", 1)
    assert data["state"].get_all() == {"a": 1, "b": 2}


async def test_async_list_app_ids_with_ns(async_redis_persister_with_ns):
    await async_redis_persister_with_ns.save(
        "pk", "app_id1", 1, "pos1", state.State({"a": 1}), "completed"
    )
    await async_redis_persister_with_ns.save(
        "pk", "app_id2", 2, "pos2", state.State({"b": 2}), "completed"
    )
    app_ids = await async_redis_persister_with_ns.list_app_ids("pk")
    assert "app_id1" in app_ids
    assert "app_id2" in app_ids


async def test_async_load_nonexistent_key_with_ns(async_redis_persister_with_ns):
    state_data = await async_redis_persister_with_ns.load("pk", "nonexistent_key")
    assert state_data is None


def test_save_same_sequence_id_twice_raises_and_keeps_first(redis_persister):
    redis_persister.save("pk", "app_id", 1, "pos", state.State({"a": 1}), "completed")
    with pytest.raises(ValueError, match="already exists"):
        redis_persister.save("pk", "app_id", 1, "pos", state.State({"a": 2}), "completed")
    assert redis_persister.load("pk", "app_id", 1)["state"].get_all() == {"a": 1}


def test_concurrent_save_same_sequence_id_only_one_wins(redis_persister):
    results = []
    barrier = threading.Barrier(2)

    def save(value):
        persister = RedisBasePersister.from_values(host="localhost", port=6379, db=0)
        try:
            barrier.wait()  # release both threads into save() together
            persister.save("pk", "app_id", 1, "pos", state.State({"a": value}), "completed")
            results.append(("saved", value))
        except ValueError:
            results.append(("exists", value))
        finally:
            persister.cleanup()

    threads = [threading.Thread(target=save, args=(value,)) for value in (1, 2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(outcome for outcome, _ in results) == ["exists", "saved"]
    winner = next(value for outcome, value in results if outcome == "saved")
    assert redis_persister.load("pk", "app_id", 1)["state"].get_all() == {"a": winner}


def test_saving_older_sequence_id_does_not_move_pointer_backwards(redis_persister):
    redis_persister.save("pk", "app_id", 2, "pos", state.State({"a": 2}), "completed")
    redis_persister.save("pk", "app_id", 1, "pos", state.State({"a": 1}), "completed")
    latest = redis_persister.load("pk", "app_id")
    assert latest["sequence_id"] == 2
    assert latest["state"].get_all() == {"a": 2}
    # the older checkpoint itself is still there when asked for explicitly
    assert redis_persister.load("pk", "app_id", 1)["state"].get_all() == {"a": 1}


async def test_async_save_same_sequence_id_twice_raises(async_redis_persister):
    await async_redis_persister.save("pk", "app_id", 1, "pos", state.State({"a": 1}), "completed")
    with pytest.raises(ValueError, match="already exists"):
        await async_redis_persister.save(
            "pk", "app_id", 1, "pos", state.State({"a": 2}), "completed"
        )
    data = await async_redis_persister.load("pk", "app_id", 1)
    assert data["state"].get_all() == {"a": 1}


async def test_async_saving_older_sequence_id_does_not_move_pointer_backwards(
    async_redis_persister,
):
    await async_redis_persister.save("pk", "app_id", 2, "pos", state.State({"a": 2}), "completed")
    await async_redis_persister.save("pk", "app_id", 1, "pos", state.State({"a": 1}), "completed")
    latest = await async_redis_persister.load("pk", "app_id")
    assert latest["sequence_id"] == 2
    assert latest["state"].get_all() == {"a": 2}


def test_save_lost_reply_after_execute_is_not_reported_as_already_exists(
    redis_persister, monkeypatch
):
    """If the connection drops after EXEC ran but before its reply arrives, the
    save went through, so it must not raise "already exists"."""
    original_pipeline = redis_persister.connection.pipeline

    class LostReplyPipeline:
        def __init__(self, pipe):
            self._pipe = pipe

        def __enter__(self):
            self._pipe.__enter__()
            return self

        def __exit__(self, *exc):
            return self._pipe.__exit__(*exc)

        def __getattr__(self, name):
            return getattr(self._pipe, name)

        def execute(self):
            self._pipe.execute()
            raise redis.WatchError

    monkeypatch.setattr(
        redis_persister.connection, "pipeline", lambda: LostReplyPipeline(original_pipeline())
    )
    redis_persister.save("pk", "app_id", 1, "pos", state.State({"a": 1}), "completed")
    assert redis_persister.load("pk", "app_id", 1)["state"].get_all() == {"a": 1}


async def test_async_save_lost_reply_after_execute_is_not_reported_as_already_exists(
    async_redis_persister, monkeypatch
):
    original_pipeline = async_redis_persister.connection.pipeline

    class LostReplyPipeline:
        def __init__(self, pipe):
            self._pipe = pipe

        async def __aenter__(self):
            await self._pipe.__aenter__()
            return self

        async def __aexit__(self, *exc):
            return await self._pipe.__aexit__(*exc)

        def __getattr__(self, name):
            return getattr(self._pipe, name)

        async def execute(self):
            await self._pipe.execute()
            raise redis.WatchError

    monkeypatch.setattr(
        async_redis_persister.connection,
        "pipeline",
        lambda: LostReplyPipeline(original_pipeline()),
    )
    await async_redis_persister.save("pk", "app_id", 1, "pos", state.State({"a": 1}), "completed")
    data = await async_redis_persister.load("pk", "app_id", 1)
    assert data["state"].get_all() == {"a": 1}


async def test_async_concurrent_save_same_sequence_id_only_one_wins(async_redis_persister):
    async def save(value):
        persister = AsyncRedisBasePersister.from_values(host="localhost", port=6379, db=1)
        try:
            await persister.save("pk", "app_id", 1, "pos", state.State({"a": value}), "completed")
            return ("saved", value)
        except ValueError:
            return ("exists", value)
        finally:
            await persister.cleanup()

    results = await asyncio.gather(save(1), save(2))
    assert sorted(outcome for outcome, _ in results) == ["exists", "saved"]
    winner = next(value for outcome, value in results if outcome == "saved")
    data = await async_redis_persister.load("pk", "app_id", 1)
    assert data["state"].get_all() == {"a": winner}


def test_save_retry_limit_reraises_watch_error(redis_persister, monkeypatch):
    """A WatchError that never resolves (nothing stored, EXEC never lands) must
    give up after a bounded number of attempts instead of spinning forever."""
    from burr.integrations.persisters.b_redis import _SAVE_MAX_ATTEMPTS

    original_pipeline = redis_persister.connection.pipeline
    attempts = []

    class AlwaysWatchErrorPipeline:
        def __init__(self, pipe):
            self._pipe = pipe

        def __enter__(self):
            self._pipe.__enter__()
            return self

        def __exit__(self, *exc):
            return self._pipe.__exit__(*exc)

        def __getattr__(self, name):
            return getattr(self._pipe, name)

        def execute(self):
            attempts.append(1)
            raise redis.WatchError

    monkeypatch.setattr(
        redis_persister.connection,
        "pipeline",
        lambda: AlwaysWatchErrorPipeline(original_pipeline()),
    )
    with pytest.raises(redis.WatchError):
        redis_persister.save("pk", "app_id", 1, "pos", state.State({"a": 1}), "completed")
    assert len(attempts) == _SAVE_MAX_ATTEMPTS


async def test_async_save_retry_limit_reraises_watch_error(async_redis_persister, monkeypatch):
    from burr.integrations.persisters.b_redis import _SAVE_MAX_ATTEMPTS

    original_pipeline = async_redis_persister.connection.pipeline
    attempts = []

    class AlwaysWatchErrorPipeline:
        def __init__(self, pipe):
            self._pipe = pipe

        async def __aenter__(self):
            await self._pipe.__aenter__()
            return self

        async def __aexit__(self, *exc):
            return await self._pipe.__aexit__(*exc)

        def __getattr__(self, name):
            return getattr(self._pipe, name)

        async def execute(self):
            attempts.append(1)
            raise redis.WatchError

    monkeypatch.setattr(
        async_redis_persister.connection,
        "pipeline",
        lambda: AlwaysWatchErrorPipeline(original_pipeline()),
    )
    with pytest.raises(redis.WatchError):
        await async_redis_persister.save(
            "pk", "app_id", 1, "pos", state.State({"a": 1}), "completed"
        )
    assert len(attempts) == _SAVE_MAX_ATTEMPTS


def _reject_zadd_gt(original_zadd):
    """Simulate Redis < 6.2, which rejects ZADD GT with a syntax error."""

    def zadd(name, mapping, **kwargs):
        if kwargs.get("gt"):
            raise redis.ResponseError("syntax error")
        return original_zadd(name, mapping, **kwargs)

    return zadd


def test_save_without_zadd_gt_support_fails_before_writing(redis_persister, monkeypatch):
    """On Redis < 6.2 the GT syntax error must surface before anything is
    stored, not inside EXEC after the HSET has landed -- otherwise load()
    returns None and re-saving the step raises "already exists"."""
    monkeypatch.setattr(
        redis_persister.connection, "zadd", _reject_zadd_gt(redis_persister.connection.zadd)
    )
    for _ in range(2):  # the retry fails the same clean way, never "already exists"
        with pytest.raises(redis.ResponseError):
            redis_persister.save("pk", "app_id", 1, "pos", state.State({"a": 1}), "completed")
    assert not redis_persister.connection.exists("pk:app_id:1")
    assert not redis_persister.connection.exists("pk")
    assert redis_persister.load("pk", "app_id") is None


def test_zadd_gt_probe_creates_no_member_and_runs_once_per_partition(redis_persister, monkeypatch):
    """The probe (XX + -inf + GT) must not create the member or move an
    existing pointer, and a successful probe is cached per partition key."""
    probes = []
    original_zadd = redis_persister.connection.zadd

    def counting_zadd(name, mapping, **kwargs):
        probes.append(name)
        return original_zadd(name, mapping, **kwargs)

    monkeypatch.setattr(redis_persister.connection, "zadd", counting_zadd)
    redis_persister.save("pk", "app_id", 5, "pos", state.State({"a": 5}), "completed")
    redis_persister.save("pk", "app_id", 6, "pos", state.State({"a": 6}), "completed")
    assert probes == ["pk"]  # second save to the same partition skips the probe
    assert redis_persister.connection.zscore("pk", "app_id") == 6
    assert redis_persister.connection.zcard("pk") == 1

    # A different partition (another cluster node, say) probes again, and the
    # probe alone leaves no member behind for a fresh app.
    redis_persister._check_zadd_gt_supported("other_pk", "other_app")
    assert probes == ["pk", "other_pk"]
    assert not redis_persister.connection.exists("other_pk")


async def test_async_save_without_zadd_gt_support_fails_before_writing(
    async_redis_persister, monkeypatch
):
    """Async version of test_save_without_zadd_gt_support_fails_before_writing."""
    original_zadd = async_redis_persister.connection.zadd

    async def zadd(name, mapping, **kwargs):
        if kwargs.get("gt"):
            raise redis.ResponseError("syntax error")
        return await original_zadd(name, mapping, **kwargs)

    monkeypatch.setattr(async_redis_persister.connection, "zadd", zadd)
    for _ in range(2):
        with pytest.raises(redis.ResponseError):
            await async_redis_persister.save(
                "pk", "app_id", 1, "pos", state.State({"a": 1}), "completed"
            )
    assert not await async_redis_persister.connection.exists("pk:app_id:1")
    assert not await async_redis_persister.connection.exists("pk")
    assert await async_redis_persister.load("pk", "app_id") is None


async def test_async_zadd_gt_probe_creates_no_member(async_redis_persister):
    await async_redis_persister._check_zadd_gt_supported("pk", "app_id")
    assert not await async_redis_persister.connection.exists("pk")
    await async_redis_persister.save("pk", "app_id", 1, "pos", state.State({"a": 1}), "completed")
    assert await async_redis_persister.connection.zscore("pk", "app_id") == 1
    assert await async_redis_persister.connection.zcard("pk") == 1

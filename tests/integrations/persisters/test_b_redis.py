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
import uuid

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


@pytest.fixture(
    params=[
        {},
        {"decode_responses": True},
        {"encoding": "latin-1"},
        {"encoding": "latin-1", "decode_responses": True},
    ],
    ids=["default-bytes", "decoded-utf8", "bytes-latin1", "decoded-latin1"],
)
def redis_response_options(request):
    return request.param


@pytest.mark.parametrize(
    "partition_key,read_partition", [(None, ""), ("", None), ("tenant", "tenant")]
)
@pytest.mark.parametrize("namespace", [None, "response_modes"])
def test_response_modes(redis_response_options, partition_key, read_partition, namespace):
    app_id = f"caf\u00e9-{uuid.uuid4().hex}"
    with RedisBasePersister.from_values(
        host="localhost",
        port=6379,
        db=0,
        redis_client_kwargs=redis_response_options,
        namespace=namespace,
    ) as persister:
        try:
            persister.save(
                partition_key, app_id, 0, "", state.State({"text": "caf\u00e9"}), "completed"
            )
            persister.save(
                partition_key, app_id, 1, "\u00e9tape", state.State({"text": "next"}), "failed"
            )
            first = persister.load(read_partition, app_id, 0)
            assert first["partition_key"] == (partition_key or "")
            assert first["app_id"] == app_id
            assert first["sequence_id"] == 0
            assert first["position"] == ""
            assert first["state"].get_all() == {"text": "caf\u00e9"}
            assert first["status"] == "completed"
            assert isinstance(first["created_at"], str)
            latest = persister.load(read_partition, app_id)
            assert latest["sequence_id"] == 1
            assert latest["position"] == "\u00e9tape"
            assert latest["state"].get_all() == {"text": "next"}
            assert latest["status"] == "failed"
            assert app_id in persister.list_app_ids(read_partition)
            assert persister.load(read_partition, app_id, 2) is None
            assert persister.load(read_partition, f"{app_id}-missing") is None
            raw = persister.connection.hgetall(persister.create_key(app_id, partition_key or "", 0))
            response_type = str if redis_response_options.get("decode_responses") else bytes
            assert all(isinstance(key, response_type) for key in raw)
        finally:
            index = f"{namespace}:{partition_key or ''}" if namespace else (partition_key or "")
            persister.connection.zrem(index, app_id)
            for sequence_id in (0, 1):
                persister.connection.delete(
                    persister.create_key(app_id, partition_key or "", sequence_id)
                )


@pytest.mark.parametrize(
    "partition_key,read_partition", [(None, ""), ("", None), ("tenant", "tenant")]
)
@pytest.mark.parametrize("namespace", [None, "response_modes_async"])
async def test_async_response_modes(
    redis_response_options, partition_key, read_partition, namespace
):
    app_id = f"caf\u00e9-{uuid.uuid4().hex}"
    async with AsyncRedisBasePersister.from_values(
        host="localhost",
        port=6379,
        db=1,
        redis_client_kwargs=redis_response_options,
        namespace=namespace,
    ) as persister:
        try:
            await persister.save(
                partition_key, app_id, 0, "", state.State({"text": "caf\u00e9"}), "completed"
            )
            await persister.save(
                partition_key, app_id, 1, "\u00e9tape", state.State({"text": "next"}), "failed"
            )
            first = await persister.load(read_partition, app_id, 0)
            assert first["partition_key"] == (partition_key or "")
            assert first["app_id"] == app_id
            assert first["sequence_id"] == 0
            assert first["position"] == ""
            assert first["state"].get_all() == {"text": "caf\u00e9"}
            assert first["status"] == "completed"
            assert isinstance(first["created_at"], str)
            latest = await persister.load(read_partition, app_id)
            assert latest["sequence_id"] == 1
            assert latest["position"] == "\u00e9tape"
            assert latest["state"].get_all() == {"text": "next"}
            assert latest["status"] == "failed"
            assert app_id in await persister.list_app_ids(read_partition)
            assert await persister.load(read_partition, app_id, 2) is None
            assert await persister.load(read_partition, f"{app_id}-missing") is None
            raw = await persister.connection.hgetall(
                persister.create_key(app_id, partition_key or "", 0)
            )
            response_type = str if redis_response_options.get("decode_responses") else bytes
            assert all(isinstance(key, response_type) for key in raw)
        finally:
            index = f"{namespace}:{partition_key or ''}" if namespace else (partition_key or "")
            await persister.connection.zrem(index, app_id)
            for sequence_id in (0, 1):
                await persister.connection.delete(
                    persister.create_key(app_id, partition_key or "", sequence_id)
                )

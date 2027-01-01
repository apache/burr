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

from burr.integrations import base

try:
    import redis  # can't name module redis because this import wouldn't work.
    import redis.asyncio as aredis

except ImportError as e:
    base.require_plugin(e, "redis")

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Literal, Optional

from burr.core import persistence, state

logger = logging.getLogger(__name__)

# Upper bound on WATCH/EXEC retries in save(): a WatchError with nothing stored
# (flapping connection, concurrent eviction) must not spin forever.
_SAVE_MAX_ATTEMPTS = 10


def add_namespace_to_partition_key(partition_key: str, namespace: Optional[str] = None) -> str:
    """Helper function to add namespace to partition key."""

    if namespace:
        return f"{namespace}:{partition_key}"
    return partition_key


class RedisBasePersister(persistence.BaseStatePersister):
    """Main class for Redis persister.

    Use this class if you want to directly control injecting the Redis client.

    This class is responsible for persisting state data to a Redis database.
    It inherits from the BaseStatePersister class.

    Note: We didn't create the right constructor for the initial implementation of the RedisPersister class,
    so this is an attempt to fix that in a backwards compatible way.

    Requires Redis >= 6.2: save() keeps the latest-checkpoint pointer monotonic
    with ``ZADD GT``, which older servers reject with a syntax error. save()
    probes for GT support before writing anything, so on an older server it
    fails cleanly instead of storing a checkpoint hash the pointer never
    reaches.

    Because the pointer only moves forward, evicting or expiring checkpoint
    hashes while leaving the sorted set behind is not self-healing: load()
    finds no checkpoint, and re-saving lower sequence ids stores the hashes
    but does not move the pointer back, so the next resume still finds
    nothing. Expire/evict the sorted set together with the hashes, or remove
    the app's member from the sorted set (``ZREM <partition key> <app id>``)
    to restart it from scratch.
    """

    PARTITION_KEY_DEFAULT = ""

    @classmethod
    def from_config(cls, config: dict) -> "RedisBasePersister":
        """Creates a new instance of the RedisBasePersister from a configuration dictionary."""
        return cls.from_values(**config)

    @classmethod
    def from_values(
        cls,
        host: str,
        port: int,
        db: int,
        password: str = None,
        serde_kwargs: dict = None,
        redis_client_kwargs: dict = None,
        namespace: str = None,
    ) -> "RedisBasePersister":
        """Creates a new instance of the RedisBasePersister from passed in values."""
        if redis_client_kwargs is None:
            redis_client_kwargs = {}
        connection = redis.Redis(
            host=host, port=port, db=db, password=password, **redis_client_kwargs
        )
        return cls(connection, serde_kwargs, namespace)

    def __init__(
        self,
        connection,
        serde_kwargs: dict = None,
        namespace: str = None,
    ):
        """Initializes the RedisPersister class.

        :param connection: the redis connection object.
        :param serde_kwargs: serialization and deserialization keyword arguments to pass to state SERDE.
        :param namespace: The name of the project to optionally use in the key prefix.
        """
        self.connection = connection
        self.serde_kwargs = serde_kwargs or {}
        self.namespace = namespace if namespace else ""
        self._init_zadd_gt_probe_cache()

    def _init_zadd_gt_probe_cache(self):
        # Partition keys whose ZADD GT probe already succeeded on the current
        # connection object; see _check_zadd_gt_supported().
        self._zadd_gt_probed_connection = None
        self._zadd_gt_probed_keys = set()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.connection.close()
        return False

    def set_serde_kwargs(self, serde_kwargs: dict):
        """Sets the serde_kwargs for the persister."""
        self.serde_kwargs = serde_kwargs

    def list_app_ids(self, partition_key: Optional[str], **kwargs) -> list[str]:
        """List the app ids for a given partition key."""
        if partition_key is None:
            partition_key = self.PARTITION_KEY_DEFAULT
        namespaced_partition_key = add_namespace_to_partition_key(partition_key, self.namespace)
        app_ids = self.connection.zrevrange(namespaced_partition_key, 0, -1)
        return [app_id.decode() for app_id in app_ids]

    def load(
        self, partition_key: Optional[str], app_id: str, sequence_id: int = None, **kwargs
    ) -> Optional[persistence.PersistedStateData]:
        """Load the state data for a given partition key, app id, and sequence id.

        If the sequence id is not given, it will be looked up in the Redis database. If it is not found, None will be returned.

        :param partition_key:
        :param app_id:
        :param sequence_id:
        :param kwargs:
        :return: Value or None.
        """
        if partition_key is None:
            partition_key = self.PARTITION_KEY_DEFAULT
        namespaced_partition_key = add_namespace_to_partition_key(partition_key, self.namespace)
        if sequence_id is None:
            sequence_id = self.connection.zscore(namespaced_partition_key, app_id)
            if sequence_id is None:
                return None
            sequence_id = int(sequence_id)
        key = self.create_key(app_id, partition_key, sequence_id)
        data = self.connection.hgetall(key)
        if not data:
            return None
        _state = state.State.deserialize(json.loads(data[b"state"].decode()), **self.serde_kwargs)
        return {
            "partition_key": partition_key,
            "app_id": app_id,
            "sequence_id": sequence_id,
            "position": data[b"position"].decode(),
            "state": _state,
            "created_at": data[b"created_at"].decode(),
            "status": data[b"status"].decode(),
        }

    def create_key(self, app_id, partition_key, sequence_id):
        """Create a key for the Redis database."""
        return add_namespace_to_partition_key(
            f"{partition_key}:{app_id}:{sequence_id}", self.namespace
        )

    def _check_zadd_gt_supported(self, namespaced_partition_key: str, app_id: str):
        """Fail before any write if the server doesn't support ``ZADD GT``.

        Redis < 6.2 only rejects GT while EXEC is running, after the HSET in
        the same transaction has already landed: the first save() raises a
        syntax error, load() returns None, and saving that step again raises
        "already exists". A ZADD that can't change anything (XX: never create
        the member; -inf with GT: never raise an existing member's score),
        sent before the transaction, surfaces the syntax error with nothing
        stored instead.

        A successful probe is cached per partition key on this connection
        object, so repeat saves to the same partition skip the round trip.
        Keying on the connection object means swapping in a different client
        re-probes, and keying on the partition key means cluster saves to a
        partition on another node (possibly still on an older version during
        a rolling upgrade) probe that node too. Failures are not cached: an
        upgraded server is picked up on the next save.
        """
        if getattr(self, "_zadd_gt_probed_connection", None) is not self.connection:
            self._init_zadd_gt_probe_cache()
            self._zadd_gt_probed_connection = self.connection
        if namespaced_partition_key in self._zadd_gt_probed_keys:
            return
        self.connection.zadd(namespaced_partition_key, {app_id: float("-inf")}, xx=True, gt=True)
        self._zadd_gt_probed_keys.add(namespaced_partition_key)

    def save(
        self,
        partition_key: Optional[str],
        app_id: str,
        sequence_id: int,
        position: str,
        state: state.State,
        status: Literal["completed", "failed"],
        **kwargs,
    ):
        """Save the state data to the Redis database.

        :param partition_key:
        :param app_id:
        :param sequence_id:
        :param position:
        :param state:
        :param status:
        :param kwargs:
        :return:
        """
        if partition_key is None:
            partition_key = self.PARTITION_KEY_DEFAULT
        key = self.create_key(app_id, partition_key, sequence_id)
        json_state = json.dumps(state.serialize(**self.serde_kwargs))
        namespaced_partition_key = add_namespace_to_partition_key(partition_key, self.namespace)
        mapping = {
            "partition_key": partition_key,
            "app_id": app_id,
            "sequence_id": sequence_id,
            "position": position,
            "state": json_state,
            "status": status,
            "created_at": datetime.now(timezone.utc).isoformat(),
            # Unique per save() call, unlike the wall-clock created_at: lets the
            # WatchError handler tell "our transaction went through but its reply
            # was lost" apart from a concurrent save of the same sequence_id.
            "write_token": uuid.uuid4().hex,
        }
        self._check_zadd_gt_supported(namespaced_partition_key, app_id)
        if isinstance(self.connection, redis.cluster.RedisCluster):
            # A cluster pipeline can't watch(), and a transaction only takes keys of one
            # slot, so keep the plain check-then-write here. GT still keeps the pointer
            # from moving backwards (Redis >= 6.2).
            if self.connection.exists(key):
                raise ValueError(f"partition_key:app_id:sequence_id[{key}] already exists.")
            with self.connection.pipeline() as pipe:
                pipe.hset(key, mapping=mapping)
                pipe.zadd(namespaced_partition_key, {app_id: sequence_id}, gt=True)
                pipe.execute()
            return
        # Watch the checkpoint key so the exists check and the writes are atomic with
        # respect to a concurrent save of the same sequence_id: without it, both saves
        # pass the check and the second silently overwrites the first. One transaction
        # for the writes themselves: load() finds the latest checkpoint through the
        # sorted set, so a save cut off between the two writes would leave a resumed
        # app repeating a step that can't be saved again. GT keeps the pointer
        # monotonic when an older sequence_id is saved after a newer one.
        for attempt in range(_SAVE_MAX_ATTEMPTS):
            try:
                with self.connection.pipeline() as pipe:
                    pipe.watch(key)
                    if pipe.exists(key):
                        raise ValueError(f"partition_key:app_id:sequence_id[{key}] already exists.")
                    pipe.multi()
                    pipe.hset(key, mapping=mapping)
                    pipe.zadd(namespaced_partition_key, {app_id: sequence_id}, gt=True)
                    pipe.execute()
                return
            except redis.WatchError:
                # WatchError also fires when the connection drops while watching, so
                # only report "already exists" if someone else's checkpoint is really
                # there; otherwise retry the save. If the stored write_token is ours,
                # the transaction went through and only its reply was lost, so the
                # save succeeded.
                stored = self.connection.hget(key, "write_token")
                if stored in (mapping["write_token"], mapping["write_token"].encode()):
                    return
                if stored is not None:
                    raise ValueError(f"partition_key:app_id:sequence_id[{key}] already exists.")
                if attempt == _SAVE_MAX_ATTEMPTS - 1:
                    raise

    def cleanup(self):
        """Closes the connection to the database."""
        self.connection.close()

    def __del__(self):
        # This should be deprecated -- using __del__ is unreliable for closing connections to db's;
        # the preferred way should be for the user to use a context manager or use the `.cleanup()`
        # method within a REST API framework.

        self.connection.close()

    def __getstate__(self) -> dict:
        state = self.__dict__.copy()
        state["connection_params"] = {
            "host": self.connection.connection_pool.connection_kwargs["host"],
            "port": self.connection.connection_pool.connection_kwargs["port"],
            "db": self.connection.connection_pool.connection_kwargs["db"],
            "password": self.connection.connection_pool.connection_kwargs["password"],
        }
        del state["connection"]
        state.pop("_zadd_gt_probed_connection", None)
        state.pop("_zadd_gt_probed_keys", None)
        return state

    def __setstate__(self, state: dict):
        connection_params = state.pop("connection_params")
        # we assume normal redis client.
        self.connection = redis.Redis(**connection_params)
        self.__dict__.update(state)
        self._init_zadd_gt_probe_cache()


class AsyncRedisBasePersister(persistence.AsyncBaseStatePersister):
    """Main class for async Redis persister.

    .. warning::
        The synchronous persister closes the connection on deletion of the class using the ``__del__`` method.
        In an async context that is not reliable (the event loop may already be closed by the time ``__del__``
        gets invoked). Therefore, you are responsible for closing the connection yourself (i.e. manual cleanup).
        We suggest to use the persister either as a context manager through the ``async with`` clause or
        using the method ``.cleanup()``.


    This class is responsible for async persisting state data to a Redis database.
    It inherits from the AsyncBaseStatePersister class.

    Requires Redis >= 6.2: save() keeps the latest-checkpoint pointer monotonic
    with ``ZADD GT``, which older servers reject with a syntax error. save()
    probes for GT support before writing anything, so on an older server it
    fails cleanly instead of storing a checkpoint hash the pointer never
    reaches.

    Because the pointer only moves forward, evicting or expiring checkpoint
    hashes while leaving the sorted set behind is not self-healing: load()
    finds no checkpoint, and re-saving lower sequence ids stores the hashes
    but does not move the pointer back, so the next resume still finds
    nothing. Expire/evict the sorted set together with the hashes, or remove
    the app's member from the sorted set (``ZREM <partition key> <app id>``)
    to restart it from scratch.
    """

    PARTITION_KEY_DEFAULT = ""

    @classmethod
    def from_config(cls, config: dict) -> "AsyncRedisBasePersister":
        """Creates a new instance of the RedisBasePersister from a configuration dictionary."""
        return cls.from_values(**config)

    @classmethod
    def from_values(
        cls,
        host: str,
        port: int,
        db: int,
        password: str = None,
        serde_kwargs: dict = None,
        redis_client_kwargs: dict = None,
        namespace: str = None,
    ) -> "AsyncRedisBasePersister":
        """Creates a new instance of the AsyncRedisBasePersister from passed in values."""
        if redis_client_kwargs is None:
            redis_client_kwargs = {}
        connection = aredis.Redis(
            host=host, port=port, db=db, password=password, **redis_client_kwargs
        )
        return cls(connection, serde_kwargs, namespace)

    def __init__(
        self,
        connection,
        serde_kwargs: dict = None,
        namespace: str = None,
    ):
        """Initializes the AsyncRedisPersister class.

        :param connection: the redis connection object.
        :param serde_kwargs: serialization and deserialization keyword arguments to pass to state SERDE.
        :param namespace: The name of the project to optionally use in the key prefix.
        """
        self.connection = connection
        self.serde_kwargs = serde_kwargs or {}
        self.namespace = namespace if namespace else ""
        self._init_zadd_gt_probe_cache()

    def _init_zadd_gt_probe_cache(self):
        # See RedisBasePersister._init_zadd_gt_probe_cache().
        self._zadd_gt_probed_connection = None
        self._zadd_gt_probed_keys = set()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        await self.connection.aclose()
        return False

    def set_serde_kwargs(self, serde_kwargs: dict):
        """Sets the serde_kwargs for the persister."""
        self.serde_kwargs = serde_kwargs

    async def list_app_ids(self, partition_key: Optional[str], **kwargs) -> list[str]:
        """List the app ids for a given partition key."""
        if partition_key is None:
            partition_key = self.PARTITION_KEY_DEFAULT
        namespaced_partition_key = add_namespace_to_partition_key(partition_key, self.namespace)
        app_ids = await self.connection.zrevrange(namespaced_partition_key, 0, -1)
        return [app_id.decode() for app_id in app_ids]

    async def load(
        self, partition_key: Optional[str], app_id: str, sequence_id: int = None, **kwargs
    ) -> Optional[persistence.PersistedStateData]:
        """Load the state data for a given partition key, app id, and sequence id.

        If the sequence id is not given, it will be looked up in the Redis database. If it is not found, None will be returned.

        :param partition_key:
        :param app_id:
        :param sequence_id:
        :param kwargs:
        :return: Value or None.
        """
        if partition_key is None:
            partition_key = self.PARTITION_KEY_DEFAULT
        namespaced_partition_key = add_namespace_to_partition_key(partition_key, self.namespace)
        if sequence_id is None:
            sequence_id = await self.connection.zscore(namespaced_partition_key, app_id)
            if sequence_id is None:
                return None
            sequence_id = int(sequence_id)
        key = self.create_key(app_id, partition_key, sequence_id)
        data = await self.connection.hgetall(key)
        if not data:
            return None
        _state = state.State.deserialize(json.loads(data[b"state"].decode()), **self.serde_kwargs)
        return {
            "partition_key": partition_key,
            "app_id": app_id,
            "sequence_id": sequence_id,
            "position": data[b"position"].decode(),
            "state": _state,
            "created_at": data[b"created_at"].decode(),
            "status": data[b"status"].decode(),
        }

    def create_key(self, app_id, partition_key, sequence_id):
        """Create a key for the Redis database."""
        return add_namespace_to_partition_key(
            f"{partition_key}:{app_id}:{sequence_id}", self.namespace
        )

    async def _check_zadd_gt_supported(self, namespaced_partition_key: str, app_id: str):
        """Async version of RedisBasePersister._check_zadd_gt_supported()."""
        if getattr(self, "_zadd_gt_probed_connection", None) is not self.connection:
            self._init_zadd_gt_probe_cache()
            self._zadd_gt_probed_connection = self.connection
        if namespaced_partition_key in self._zadd_gt_probed_keys:
            return
        await self.connection.zadd(
            namespaced_partition_key, {app_id: float("-inf")}, xx=True, gt=True
        )
        self._zadd_gt_probed_keys.add(namespaced_partition_key)

    async def save(
        self,
        partition_key: Optional[str],
        app_id: str,
        sequence_id: int,
        position: str,
        state: state.State,
        status: Literal["completed", "failed"],
        **kwargs,
    ):
        """Save the state data to the Redis database.

        :param partition_key:
        :param app_id:
        :param sequence_id:
        :param position:
        :param state:
        :param status:
        :param kwargs:
        :return:
        """
        if partition_key is None:
            partition_key = self.PARTITION_KEY_DEFAULT
        key = self.create_key(app_id, partition_key, sequence_id)
        json_state = json.dumps(state.serialize(**self.serde_kwargs))
        namespaced_partition_key = add_namespace_to_partition_key(partition_key, self.namespace)
        mapping = {
            "partition_key": partition_key,
            "app_id": app_id,
            "sequence_id": sequence_id,
            "position": position,
            "state": json_state,
            "status": status,
            "created_at": datetime.now(timezone.utc).isoformat(),
            # Unique per save() call, unlike the wall-clock created_at: lets the
            # WatchError handler tell "our transaction went through but its reply
            # was lost" apart from a concurrent save of the same sequence_id.
            "write_token": uuid.uuid4().hex,
        }
        await self._check_zadd_gt_supported(namespaced_partition_key, app_id)
        if isinstance(self.connection, aredis.cluster.RedisCluster):
            # Cluster path, see RedisBasePersister.save().
            if await self.connection.exists(key):
                raise ValueError(f"partition_key:app_id:sequence_id[{key}] already exists.")
            async with self.connection.pipeline() as pipe:
                pipe.hset(key, mapping=mapping)
                pipe.zadd(namespaced_partition_key, {app_id: sequence_id}, gt=True)
                await pipe.execute()
            return
        # Watch + one transaction, see RedisBasePersister.save().
        for attempt in range(_SAVE_MAX_ATTEMPTS):
            try:
                async with self.connection.pipeline() as pipe:
                    await pipe.watch(key)
                    if await pipe.exists(key):
                        raise ValueError(f"partition_key:app_id:sequence_id[{key}] already exists.")
                    pipe.multi()
                    pipe.hset(key, mapping=mapping)
                    pipe.zadd(namespaced_partition_key, {app_id: sequence_id}, gt=True)
                    await pipe.execute()
                return
            except redis.WatchError:
                # See RedisBasePersister.save(): a stored write_token matching ours
                # means the transaction went through and only its reply was lost.
                stored = await self.connection.hget(key, "write_token")
                if stored in (mapping["write_token"], mapping["write_token"].encode()):
                    return
                if stored is not None:
                    raise ValueError(f"partition_key:app_id:sequence_id[{key}] already exists.")
                if attempt == _SAVE_MAX_ATTEMPTS - 1:
                    raise

    async def cleanup(self):
        """Closes the connection to the database."""
        await self.connection.aclose()


class RedisPersister(RedisBasePersister):
    """A class used to represent a Redis Persister.

    This class is deprecated. Use RedisBasePersister.from_values() instead.
    """

    def __init__(
        self,
        host: str,
        port: int,
        db: int,
        password: str = None,
        serde_kwargs: dict = None,
        redis_client_kwargs: dict = None,
        namespace: str = None,
    ):
        """Initializes the RedisPersister class.

        This is deprecated. Use RedisBasePersister.from_values() instead.

        :param host:
        :param port:
        :param db:
        :param password:
        :param serde_kwargs:
        :param redis_client_kwargs: Additional keyword arguments to pass to the redis.Redis client.
        :param namespace: The name of the project to optionally use in the key prefix.
        """
        if redis_client_kwargs is None:
            redis_client_kwargs = {}
        connection = redis.Redis(
            host=host, port=port, db=db, password=password, **redis_client_kwargs
        )
        super(RedisPersister, self).__init__(connection, serde_kwargs, namespace)


if __name__ == "__main__":
    # test the RedisBasePersister class
    persister = RedisBasePersister.from_values("localhost", 6379, 0)

    persister.initialize()
    persister.save("pk", "app_id", 2, "pos", state.State({"a": 1, "b": 2}), "completed")
    print(persister.list_app_ids("pk"))
    print(persister.load("pk", "app_id"))

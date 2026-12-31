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

"""Asynchronous Aerospike state persister built on ``aerospike-sdk``.

This module requires Python 3.11+, Aerospike Server 8.2.0+, and the
``aerospike-sdk`` package. Install it with ``apache-burr[aerospike-sdk]``;
that extra intentionally installs only the asyncio-first SDK, not the legacy
``aerospike`` client.

The persister shares the synchronous Aerospike persister's on-disk wire format,
so either implementation can read records written by the other when configured
with the same namespace, sets, and key prefix. Its exception classes are
nevertheless independent and carry ``Async``-prefixed names: catching the
synchronous module's exception classes will not catch errors raised here.

A live SDK cluster is bound to the event loop that connected it. An owned
persister binds at connection time; for an injected cluster, construct and
first use the persister on the loop that connected the cluster. The persister
rejects later use on another loop. One multiplexed cluster per process is the
recommended shape; inject that cluster into persisters that share the loop.
Construction through ``from_values()`` or ``from_config()`` creates an owned
cluster that is closed by ``cleanup()`` or ``async with`` exit. An injected
cluster remains caller-owned and is never closed by this class. ``cleanup()``
is idempotent, but async resources cannot reliably be released by garbage
collection, so applications should explicitly await ``cleanup()`` or use
``async with``.

Cancellation propagates as ``asyncio.CancelledError``. The save stages are not
shielded. If a save is interrupted after writing the checkpoint but before
advancing the head, a latest load can recover it by following contiguous
history. A load does not repair the head or membership. If a save is interrupted
before registering membership, the application can remain absent from
``list_app_ids`` until a later save of the same application.
"""

import asyncio
import hashlib
import json
import random
import sys
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from burr.common.async_utils import _AsyncPersisterContextManager
from burr.core import persistence, state
from burr.integrations import base

if sys.version_info < (3, 11):
    raise ImportError(
        "The async Aerospike persister requires Python 3.11 or newer. "
        "Install Burr with the 'aerospike-sdk' extra on a supported Python version."
    )

try:
    import aerospike_sdk
    from aerospike_native import CommitLevel, ReadModeAP, Replica
    from aerospike_sdk import Behavior, ClusterDefinition, DataSet, Exp, Host, ResultCode
    from aerospike_sdk.policy import Mode, OpKind, OpShape, Scope, Settings
except ImportError as e:
    base.require_plugin(e, "aerospike-sdk")

_CODE_VERSION = 1
_SYSTEM = "burr-as"

# Aerospike bin names are capped at 15 characters.
_PART_BIN = "partition"
_PREFIX_BIN = "key_prefix"
_APP_BIN = "app_id"
_APPS_BIN = "app_ids"
_TAIL_BIN = "tail_page"
_MEMBERSHIP_BIN = "member_confirm"
_SEQ_BIN = "sequence_id"
_POS_BIN = "position"
_STATE_BIN = "state"
_STATUS_BIN = "status"
_CREATED_BIN = "created_at"

_MAX_SEQUENCE_ID = 2**63 - 1
_MAX_WRITE_ATTEMPTS = 3
_MAX_TAIL_HINTS = 128
_MEMBERSHIP_BATCH_SIZE = 1000
_MEMBERSHIP_WRITE_PERMITS = 8

_UNOBSERVED = object()
_BEHAVIOR = None
_BEHAVIOR_NAME = "burr-aerospike-async-persister"
_ALLOWED_CLIENT_CONFIG_KEYS = {"username", "password", "tls", "cluster_name"}

_SDK_AEROSPIKE_ERROR = aerospike_sdk.AerospikeError
_SDK_TIMEOUT_ERROR = aerospike_sdk.TimeoutError
_SDK_CONNECTION_ERROR = aerospike_sdk.ConnectionError
_SDK_CAPACITY_ERROR = aerospike_sdk.CapacityError
_SDK_BACKOFF_ERROR = aerospike_sdk.BackoffError
_SDK_FILTERED_OUT_ERROR = aerospike_sdk.FilteredOutError
_SDK_RECORD_EXISTS_ERROR = aerospike_sdk.RecordExistsError
_SDK_RECORD_NOT_FOUND_ERROR = aerospike_sdk.RecordNotFoundError
_SDK_RECORD_TOO_BIG_ERROR = aerospike_sdk.RecordTooBigError


class AsyncAerospikePersistenceError(Exception):
    """Base class for async Aerospike persister errors."""


class AsyncAerospikePersistenceConsistencyError(AsyncAerospikePersistenceError):
    """Raised when stored data violates the persister's invariants."""


class AsyncAerospikePersistenceSerializationError(AsyncAerospikePersistenceError, ValueError):
    """Raised when state cannot be serialized to strict JSON."""


class AsyncAerospikePersistenceUncertainOutcomeError(AsyncAerospikePersistenceError):
    """Raised when a write retry budget is exhausted without a definitive result."""


class _AsyncRetryableReconciliationError(AsyncAerospikePersistenceError):
    """Internal signal that a reconciliation read failed with a retryable error."""

    def __init__(self, cause: aerospike_sdk.AerospikeError):
        super().__init__(f"Reconciliation read failed transiently: {cause}")
        self.cause = cause


def _build_persister_behavior() -> Behavior:
    """Build the explicit root behavior used by every default persister."""
    return Behavior(
        _BEHAVIOR_NAME,
        {
            Scope.ALL: Settings(
                total_timeout=timedelta(seconds=2),
                socket_timeout=timedelta(seconds=1),
                max_retries=0,
                retry_delay=timedelta(0),
                send_key=False,
                replica=Replica.MASTER,
                read_mode_ap=ReadModeAP.ONE,
                durable_delete=False,
                max_concurrent_nodes=1,
                read_touch_ttl_percent=0,
            ),
            Scope.READS: Settings(max_retries=2),
            Scope.WRITES_AP: Settings(commit_level=CommitLevel.COMMIT_ALL),
        },
    )


def _default_behavior() -> Behavior:
    """Return the lazily-created module-level root behavior object."""
    global _BEHAVIOR
    if _BEHAVIOR is None:
        _BEHAVIOR = _build_persister_behavior()
    return _BEHAVIOR


def _validate_behavior(behavior: Behavior) -> None:
    """Reject an injected behavior that weakens correctness-critical policy."""
    for mode in (Mode.AP, Mode.SC):
        for shape in (OpShape.POINT, OpShape.BATCH):
            # Absolute puts and modify operations use different SDK policies.
            for kind in (OpKind.WRITE_RETRYABLE, OpKind.WRITE_NON_RETRYABLE):
                write_settings = behavior.get_settings(kind, shape, mode)
                if write_settings.max_retries != 0:
                    raise AsyncAerospikePersistenceError(
                        "AsyncAerospikeBasePersister requires write max_retries=0"
                    )
                if write_settings.send_key is not False:
                    raise AsyncAerospikePersistenceError(
                        "AsyncAerospikeBasePersister requires write send_key=False"
                    )
                # SC leaves commit_level unset by default (native COMMIT_ALL).
                commit_level = write_settings.commit_level
                if commit_level is not CommitLevel.COMMIT_ALL and not (
                    mode is Mode.SC and commit_level is None
                ):
                    raise AsyncAerospikePersistenceError(
                        "AsyncAerospikeBasePersister requires COMMIT_ALL writes"
                    )
            read_settings = behavior.get_settings(OpKind.READ, shape, mode)
            if read_settings.replica is not Replica.MASTER:
                raise AsyncAerospikePersistenceError(
                    "AsyncAerospikeBasePersister requires MASTER reads"
                )


class AsyncAerospikeBasePersister(persistence.AsyncBaseStatePersister):
    """Asynchronous Aerospike-backed implementation of Burr's state persister.

    Instances are intended to be shared by parallel tasks on one event loop.
    The class deliberately defines no ``copy()`` implementation, and pickling
    is rejected because a live asyncio cluster cannot be reconstructed by
    pickling it.
    """

    @classmethod
    def from_config(cls, config: dict) -> "_AsyncPersisterContextManager":
        """Create a persister from a configuration dictionary.

        The result can be consumed once with either ``await`` or ``async with``.
        """
        return cls.from_values(**config)

    @classmethod
    def from_values(
        cls,
        hosts: Optional[list] = None,
        client_config: Optional[dict] = None,
        namespace: str = "test",
        history_set: str = "burr_state",
        head_set: str = "burr_head",
        membership_set: str = "burr_apps",
        key_prefix: Optional[str] = "",
        serde_kwargs: Optional[dict] = None,
        system_settings=None,
        behavior: Optional[Behavior] = None,
        services_alternate: Optional[bool] = None,
    ) -> "_AsyncPersisterContextManager":
        """Create a persister from seed hosts and SDK configuration.

        :param hosts: Aerospike seed hosts as ``[(host, port), ...]``.
        :param client_config: SDK-specific configuration. Allowed keys are
            ``username``, ``password``, ``tls``, and ``cluster_name``; legacy
            client configuration dictionaries are not portable.
        :param namespace: Aerospike namespace.
        :param history_set: Set for immutable checkpoint records.
        :param head_set: Set for mutable latest-sequence heads.
        :param membership_set: Set for per-partition application membership.
        :param key_prefix: Optional logical prefix for key isolation.
        :param serde_kwargs: Kwargs for Burr ``State`` serialization.
        :param system_settings: Optional SDK ``SystemSettings`` for pool/tend sizing.
        :param behavior: Optional SDK ``Behavior``, validated before use.
        :param services_alternate: Optional services-alternate override; ``None``
            leaves the SDK/environment default untouched.
        """
        if hosts is None:
            hosts = [("127.0.0.1", 3000)]
        client_config = client_config or {}
        unknown_keys = sorted(set(client_config) - _ALLOWED_CLIENT_CONFIG_KEYS)
        if unknown_keys:
            raise ValueError(
                "Unknown aerospike-sdk client_config keys: "
                + ", ".join(unknown_keys)
                + ". Allowed keys are: cluster_name, password, tls, username"
            )
        if ("username" in client_config) != ("password" in client_config):
            raise ValueError("client_config username and password must be supplied together")
        tls = client_config.get("tls")
        if tls is not None and not isinstance(tls, dict):
            raise ValueError("client_config['tls'] must be a dict of TLS keyword arguments")

        async def _create():
            definition = ClusterDefinition(
                hosts=[Host(str(host), int(port)) for host, port in hosts]
            )
            if "username" in client_config:
                definition.with_native_credentials(
                    client_config["username"], client_config["password"]
                )
            if tls is not None:
                definition.with_tls_config(**tls)
            if client_config.get("cluster_name") is not None:
                definition.cluster_name(client_config["cluster_name"])
            if system_settings is not None:
                definition.with_system_settings(system_settings)
            if services_alternate is not None:
                definition.using_services_alternate(services_alternate)

            cluster = await definition.connect()
            try:
                return cls(
                    cluster,
                    namespace=namespace,
                    history_set=history_set,
                    head_set=head_set,
                    membership_set=membership_set,
                    key_prefix=key_prefix if key_prefix is not None else "",
                    serde_kwargs=serde_kwargs,
                    behavior=behavior,
                    _owned=True,
                )
            except Exception:
                await cluster.close()
                raise

        return _AsyncPersisterContextManager(_create())

    def __init__(
        self,
        cluster,
        *,
        namespace: str = "test",
        history_set: str = "burr_state",
        head_set: str = "burr_head",
        membership_set: str = "burr_apps",
        key_prefix: Optional[str] = "",
        serde_kwargs: Optional[dict] = None,
        behavior: Optional[Behavior] = None,
        _owned: bool = False,
    ):
        """Initialize the persister with an already connected SDK cluster.

        Direct construction treats the cluster as caller-owned. Construct and
        use the persister on the loop that connected the cluster. Use
        :meth:`from_values` or :meth:`from_config` for persister-owned clusters.
        """
        self._cluster = cluster
        self._owned = _owned
        self.namespace = namespace
        self.history_set = history_set
        self.head_set = head_set
        self.membership_set = membership_set
        self.key_prefix = key_prefix if key_prefix is not None else ""
        self.serde_kwargs = serde_kwargs or {}
        self._behavior = behavior if behavior is not None else _default_behavior()
        _validate_behavior(self._behavior)
        self._session = cluster.create_session(self._behavior)
        self._initialized = False
        self._closed = False
        self._loop = asyncio.get_running_loop() if _owned else None
        self._tail_hints = OrderedDict()
        self._membership_semaphores = OrderedDict()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        await self.cleanup()
        return False

    def __getstate__(self) -> dict:
        raise TypeError(
            "AsyncAerospikeBasePersister cannot be pickled because it holds a live "
            "asyncio Aerospike cluster. Construct one persister in the event-loop "
            "process and share that instance across parallel tasks instead."
        )

    def is_async(self) -> bool:
        return True

    async def cleanup(self):
        """Close the persister-owned cluster, if any; repeated calls are safe."""
        if not self._owned or self._closed:
            return
        self._check_event_loop()
        await self._cluster.close()
        self._closed = True

    def set_serde_kwargs(self, serde_kwargs: dict):
        self.serde_kwargs = serde_kwargs

    async def initialize(self):
        """Mark the persister ready for Burr; no Aerospike schema setup is required."""
        self._check_event_loop()
        self._initialized = True

    async def is_initialized(self) -> bool:
        if self._closed or not self._initialized:
            return False
        self._check_event_loop()
        return self._cluster.is_connected

    def _check_event_loop(self) -> None:
        if self._closed:
            raise AsyncAerospikePersistenceError(
                "AsyncAerospikeBasePersister is closed; create a new persister"
            )
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise AsyncAerospikePersistenceError(
                "AsyncAerospikeBasePersister is bound to the event loop on which it "
                "connected or was first used; create and use the persister on one event loop"
            )

    async def save(
        self,
        partition_key: Optional[str],
        app_id: str,
        sequence_id: int,
        position: str,
        state: state.State,
        status: str,
        **kwargs,
    ):
        self._check_event_loop()
        partition_key = self._normalize_partition_key(partition_key)
        self._validate_sequence_id(sequence_id)

        try:
            state_json = self._canonical_json(state.serialize(**self.serde_kwargs))
        except (TypeError, ValueError) as e:
            raise AsyncAerospikePersistenceSerializationError(
                f"State is not JSON-serializable: {e}"
            ) from e
        created_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")

        key_prefix = self.key_prefix
        partition_canonical = self._canonical_partition(partition_key)
        key_prefix_canonical = self._canonical_key_prefix()
        membership_cache_key = self._derive_membership_key(key_prefix, partition_key)
        membership_key = self._key(self.membership_set, membership_cache_key)

        history_key = self._key(
            self.history_set,
            self._derive_history_key(key_prefix, partition_key, app_id, sequence_id),
        )
        head_key = self._key(
            self.head_set,
            self._derive_head_key(key_prefix, partition_key, app_id),
        )

        history_bins = {
            _PART_BIN: partition_canonical,
            _PREFIX_BIN: key_prefix_canonical,
            _APP_BIN: app_id,
            _SEQ_BIN: sequence_id,
            _POS_BIN: position,
            _STATE_BIN: state_json,
            _STATUS_BIN: status,
            _CREATED_BIN: created_at,
        }

        # History must exist before the head can be advanced.
        await self._write_history(history_key, history_bins)

        head_bins = {
            _PART_BIN: partition_canonical,
            _PREFIX_BIN: key_prefix_canonical,
            _APP_BIN: app_id,
            _SEQ_BIN: sequence_id,
        }
        _, membership_registered = await self._advance_head(head_key, head_bins)
        if membership_registered is not True:
            await self._register_membership(
                membership_key, partition_key, app_id, membership_cache_key
            )
            await self._confirm_membership(
                head_key,
                partition_canonical,
                key_prefix_canonical,
                app_id,
            )

    async def load(
        self,
        partition_key: Optional[str],
        app_id: Optional[str],
        sequence_id: Optional[int] = None,
        **kwargs,
    ) -> Optional[persistence.PersistedStateData]:
        """Load the latest or a specific checkpoint for an application."""
        self._check_event_loop()
        partition_key = self._normalize_partition_key(partition_key)
        if app_id is None:
            raise ValueError("app_id is required for load")
        if sequence_id is None:
            return await self._load_latest(partition_key, app_id)
        self._validate_sequence_id(sequence_id)
        return await self._load_checkpoint(partition_key, app_id, sequence_id)

    async def _load_checkpoint(
        self,
        partition_key: str,
        app_id: str,
        sequence_id: int,
    ) -> Optional[persistence.PersistedStateData]:
        key_prefix = self.key_prefix
        partition_canonical = self._canonical_partition(partition_key)
        key_prefix_canonical = self._canonical_key_prefix()
        history_key = self._key(
            self.history_set,
            self._derive_history_key(key_prefix, partition_key, app_id, sequence_id),
        )
        history_record = await self._read_history(history_key)
        if history_record is None:
            return None
        self._validate_history_identity(
            history_record, partition_canonical, key_prefix_canonical, app_id, sequence_id
        )
        return self._build_persisted_data(history_record, partition_key, app_id, sequence_id)

    async def _load_latest(
        self,
        partition_key: str,
        app_id: str,
    ) -> Optional[persistence.PersistedStateData]:
        key_prefix = self.key_prefix
        partition_canonical = self._canonical_partition(partition_key)
        key_prefix_canonical = self._canonical_key_prefix()
        head_key = self._key(
            self.head_set,
            self._derive_head_key(key_prefix, partition_key, app_id),
        )
        head_record = await self._read_head(head_key)
        sequence_id = -1  # Burr starts a new application's history at sequence 0.
        latest = None
        if head_record is not None:
            sequence_id, _ = self._validate_head_identity(
                head_record,
                partition_canonical,
                key_prefix_canonical,
                app_id,
            )
            latest = await self._load_checkpoint(partition_key, app_id, sequence_id)
            if latest is None:
                raise AsyncAerospikePersistenceConsistencyError(
                    f"Head for app_id={app_id} references missing history sequence {sequence_id}"
                )

        # A save can write history without advancing the head. Stop at the first gap.
        while sequence_id < _MAX_SEQUENCE_ID:
            checkpoint = await self._load_checkpoint(partition_key, app_id, sequence_id + 1)
            if checkpoint is None:
                break
            latest = checkpoint
            sequence_id += 1
        return latest

    async def _read_membership_batch(self, keys):
        try:
            stream = await (
                self._session.query(keys).bins([_APPS_BIN]).include_missing_keys().execute()
            )
            return await stream.collect()
        except _SDK_AEROSPIKE_ERROR as e:
            raise AsyncAerospikePersistenceError(f"Membership batch read failed: {e}") from e

    async def list_app_ids(self, partition_key: Optional[str], **kwargs) -> list[str]:
        self._check_event_loop()
        partition_key = self._normalize_partition_key(partition_key)
        membership_key = self._membership_page_key(partition_key, 0)
        root = await self._read_membership_root(membership_key)
        if root is None:
            return []
        app_ids, tail_page = root
        if tail_page == 0:
            return list(app_ids)
        combined = set(app_ids)
        for first_page in range(1, tail_page + 1, _MEMBERSHIP_BATCH_SIZE):
            keys = [
                self._membership_page_key(partition_key, page)
                for page in range(
                    first_page,
                    min(first_page + _MEMBERSHIP_BATCH_SIZE, tail_page + 1),
                )
            ]
            rows = await self._read_membership_batch(keys)
            if len(rows) != len(keys):
                raise AsyncAerospikePersistenceConsistencyError(
                    "Membership batch read was incomplete"
                )
            for offset, membership_page in enumerate(rows):
                page = first_page + (
                    membership_page.index if membership_page.index >= 0 else offset
                )
                if not membership_page.is_ok:
                    raise AsyncAerospikePersistenceConsistencyError(
                        f"Membership page {page} is advertised by the root tail_page "
                        f"but failed with result code {membership_page.result_code}"
                    )
                if membership_page.record is None:
                    raise AsyncAerospikePersistenceConsistencyError(
                        "Successful membership batch entry lacks a record"
                    )
                combined.update(
                    self._validate_stored_membership_map(
                        membership_page.record.bins, "Membership overflow page"
                    )
                )
        return list(combined)

    def _canonical_json(self, value: Any) -> str:
        """Deterministic JSON encoding used for canonical identities and state snapshots."""
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )

    def _identity_history(
        self, key_prefix: Optional[str], partition_key: str, app_id: str, sequence_id: int
    ) -> list:
        return [
            _SYSTEM,
            _CODE_VERSION,
            "history",
            key_prefix,
            partition_key,
            app_id,
            sequence_id,
        ]

    def _identity_head(self, key_prefix: Optional[str], partition_key: str, app_id: str) -> list:
        return [
            _SYSTEM,
            _CODE_VERSION,
            "head",
            key_prefix,
            partition_key,
            app_id,
        ]

    def _identity_membership(self, key_prefix: Optional[str], partition_key: str) -> list:
        return [
            _SYSTEM,
            _CODE_VERSION,
            "membership",
            key_prefix,
            partition_key,
        ]

    def _identity_membership_page(
        self, key_prefix: Optional[str], partition_key: str, page: int
    ) -> list:
        return [
            _SYSTEM,
            _CODE_VERSION,
            "membership-page",
            key_prefix,
            partition_key,
            page,
        ]

    def _sha256_hex(self, data: str) -> str:
        return hashlib.sha256(data.encode("utf-8")).hexdigest()

    def _derive_history_key(
        self, key_prefix: Optional[str], partition_key: str, app_id: str, sequence_id: int
    ) -> str:
        return self._sha256_hex(
            self._canonical_json(
                self._identity_history(key_prefix, partition_key, app_id, sequence_id)
            )
        )

    def _derive_head_key(self, key_prefix: Optional[str], partition_key: str, app_id: str) -> str:
        return self._sha256_hex(
            self._canonical_json(self._identity_head(key_prefix, partition_key, app_id))
        )

    def _derive_membership_key(self, key_prefix: Optional[str], partition_key: str) -> str:
        return self._sha256_hex(
            self._canonical_json(self._identity_membership(key_prefix, partition_key))
        )

    def _derive_membership_page_key(
        self, key_prefix: Optional[str], partition_key: str, page: int
    ) -> str:
        if type(page) is not int or isinstance(page, bool) or page <= 0:
            raise ValueError("membership overflow page must be a positive integer")
        return self._sha256_hex(
            self._canonical_json(self._identity_membership_page(key_prefix, partition_key, page))
        )

    def _membership_page_key(self, partition_key: str, page: int):
        user_key = (
            self._derive_membership_key(self.key_prefix, partition_key)
            if page == 0
            else self._derive_membership_page_key(self.key_prefix, partition_key, page)
        )
        return self._key(self.membership_set, user_key)

    def _validate_sequence_id(self, sequence_id: Any) -> None:
        if type(sequence_id) is not int or isinstance(sequence_id, bool):
            raise ValueError(
                f"sequence_id must be a 64-bit signed integer, got {sequence_id!r} (type {type(sequence_id).__name__})"
            )
        if sequence_id < -(2**63) or sequence_id > _MAX_SEQUENCE_ID:
            raise ValueError(
                f"sequence_id {sequence_id} is outside the signed 64-bit integer range"
            )

    def _key(self, set_name: str, user_key: str):
        return DataSet.of(self.namespace, set_name).id(user_key)

    def _canonical_partition(self, partition_key: str) -> str:
        return self._canonical_json(partition_key)

    def _canonical_key_prefix(self) -> str:
        return self._canonical_json(self.key_prefix)

    def _normalize_partition_key(self, partition_key: Optional[str]) -> str:
        return partition_key if partition_key is not None else ""

    def _is_retryable(self, exc: aerospike_sdk.AerospikeError) -> bool:
        if isinstance(
            exc,
            (
                _SDK_TIMEOUT_ERROR,
                _SDK_CONNECTION_ERROR,
                _SDK_CAPACITY_ERROR,
                _SDK_BACKOFF_ERROR,
            ),
        ):
            return True
        return (
            isinstance(exc, _SDK_AEROSPIKE_ERROR)
            and getattr(exc, "result_code", None) == ResultCode.CLUSTER_KEY_MISMATCH
        )

    async def _backoff(self, attempt: int) -> None:
        # Bounded exponential backoff with jitter (seconds).
        delay = min(0.05 * (2**attempt), 1.0)
        await asyncio.sleep(delay * (0.5 + random.random()))

    async def _read_record(self, key, bins: Optional[list[str]] = None):
        try:
            record = await self._session.get(key, bins)
            return record.bins
        except _SDK_RECORD_NOT_FOUND_ERROR:
            return None
        except _SDK_AEROSPIKE_ERROR as e:
            if self._is_retryable(e):
                raise _AsyncRetryableReconciliationError(e) from e
            raise AsyncAerospikePersistenceError(f"Record read failed: {e}") from e

    async def _reconcile(self, read_callable):
        """Run a reconciliation read; retryable failures return ``_UNOBSERVED``."""
        try:
            return await read_callable()
        except _AsyncRetryableReconciliationError:
            return _UNOBSERVED

    async def _read_history(self, key):
        return await self._read_record(key)

    async def _read_head(self, key):
        return await self._read_record(key)

    def _validate_membership_map(self, bins: dict) -> dict:
        app_ids = bins.get(_APPS_BIN)
        if not isinstance(app_ids, dict):
            raise AsyncAerospikePersistenceConsistencyError(
                "Membership page lacks a usable application-ID map"
            )
        return app_ids

    def _validate_tail_page(self, value: Any) -> int:
        if type(value) is not int or isinstance(value, bool) or value < 0 or value > 2**63 - 1:
            raise AsyncAerospikePersistenceConsistencyError(
                "Membership root tail_page must be a non-negative signed integer"
            )
        return value

    async def _read_membership_page(self, key) -> Optional[dict]:
        bins = await self._read_record(key, [_APPS_BIN])
        if bins is None:
            return None
        return self._validate_stored_membership_map(bins, "Membership page")

    async def _read_membership_root(self, key) -> Optional[tuple[dict, int]]:
        bins = await self._read_record(key, [_APPS_BIN, _TAIL_BIN])
        if bins is None:
            return None
        return self._validate_membership_map(bins), self._validate_tail_page(bins.get(_TAIL_BIN))

    async def _execute_first(self, builder):
        stream = await builder.execute()
        return await stream.first_or_raise()

    async def _advance_membership_tail(self, root_key, expected: int) -> int:
        filter_expression = Exp.eq(Exp.int_bin(_TAIL_BIN), Exp.val(expected))
        for attempt in range(1, _MAX_WRITE_ATTEMPTS + 1):
            try:
                builder = (
                    self._session.upsert(root_key)
                    .where(filter_expression)
                    .fail_on_filtered_out()
                    .never_expire()
                    .bin(_TAIL_BIN)
                    .set_to(expected + 1)
                    .bin(_TAIL_BIN)
                    .get()
                )
                row = await self._execute_first(builder)
                return self._validate_stored_tail_page(row.operation_result(1), "Membership root")
            except _SDK_FILTERED_OUT_ERROR as e:
                root = await self._reconcile(lambda: self._read_membership_root(root_key))
                if root is not None and root is not _UNOBSERVED and root[1] > expected:
                    return root[1]
                if attempt == _MAX_WRITE_ATTEMPTS:
                    raise AsyncAerospikePersistenceUncertainOutcomeError(
                        "Membership tail allocation failed with an uncertain outcome"
                    ) from e
                await self._backoff(attempt)
            except _SDK_AEROSPIKE_ERROR as e:
                if not self._is_retryable(e):
                    raise AsyncAerospikePersistenceError(
                        f"Membership tail allocation failed: {e}"
                    ) from e
                if getattr(e, "in_doubt", False):
                    root = await self._reconcile(lambda: self._read_membership_root(root_key))
                    if root is not None and root is not _UNOBSERVED and root[1] > expected:
                        return root[1]
                if attempt == _MAX_WRITE_ATTEMPTS:
                    raise AsyncAerospikePersistenceUncertainOutcomeError(
                        "Membership tail allocation failed with an uncertain outcome"
                    ) from e
                await self._backoff(attempt)

    async def _put_membership_page(self, key, app_id: str, root: bool = False) -> None:
        builder = self._session.upsert(key).never_expire()
        if root:
            filter_expression = Exp.or_(
                [
                    Exp.not_(Exp.bin_exists(_TAIL_BIN)),
                    Exp.eq(Exp.int_bin(_TAIL_BIN), Exp.val(0)),
                ]
            )
            builder = (
                builder.where(filter_expression).fail_on_filtered_out().bin(_TAIL_BIN).set_to(0)
            )
        builder = builder.bin(_APPS_BIN).map_upsert_items({app_id: 1})
        await self._execute_first(builder)

    async def _populate_membership_candidate(self, key, app_id: str) -> bool:
        """Ensure the candidate is populated; return whether it contains this app."""
        for attempt in range(1, _MAX_WRITE_ATTEMPTS + 1):
            try:
                await self._put_membership_page(key, app_id)
                return True
            except _SDK_AEROSPIKE_ERROR as e:
                if isinstance(e, _SDK_RECORD_TOO_BIG_ERROR):
                    app_ids = await self._reconcile(lambda: self._read_membership_page(key))
                    if app_ids is not _UNOBSERVED:
                        if not app_ids:
                            raise AsyncAerospikePersistenceConsistencyError(
                                "membership root too large: application id cannot fit in a membership page"
                            ) from e
                        # Another writer populated the candidate before publishing it.
                        # It is safe to publish even when there is no room for this app.
                        return app_id in app_ids
                elif not self._is_retryable(e):
                    raise AsyncAerospikePersistenceError(
                        f"Membership page population failed: {e}"
                    ) from e
                elif getattr(e, "in_doubt", False):
                    app_ids = await self._reconcile(lambda: self._read_membership_page(key))
                    if app_ids is not _UNOBSERVED and app_ids is not None and app_id in app_ids:
                        return True
                if attempt == _MAX_WRITE_ATTEMPTS:
                    raise AsyncAerospikePersistenceUncertainOutcomeError(
                        "Membership page population failed with an uncertain outcome"
                    ) from e
                await self._backoff(attempt)

    def _trim_membership_caches(self) -> None:
        while len(self._tail_hints) > _MAX_TAIL_HINTS:
            cache_key, _ = self._tail_hints.popitem(last=False)
            self._membership_semaphores.pop(cache_key, None)
        while len(self._membership_semaphores) > _MAX_TAIL_HINTS:
            cache_key, _ = self._membership_semaphores.popitem(last=False)
            self._tail_hints.pop(cache_key, None)

    def _get_tail_hint(self, membership_cache_key: str) -> Optional[int]:
        tail_page = self._tail_hints.get(membership_cache_key)
        if tail_page is not None:
            self._tail_hints.move_to_end(membership_cache_key)
        return tail_page

    def _set_tail_hint(
        self, membership_cache_key: str, tail_page: int, *, authoritative: bool = False
    ) -> None:
        if authoritative:
            if tail_page <= 0:
                self._tail_hints.pop(membership_cache_key, None)
                self._trim_membership_caches()
                return
            self._tail_hints[membership_cache_key] = tail_page
        else:
            if tail_page <= 0:
                return
            existing = self._tail_hints.get(membership_cache_key, 0)
            self._tail_hints[membership_cache_key] = max(existing, tail_page)
        self._tail_hints.move_to_end(membership_cache_key)
        self._trim_membership_caches()

    def _get_membership_semaphore(self, membership_cache_key: str) -> asyncio.Semaphore:
        semaphore = self._membership_semaphores.get(membership_cache_key)
        if semaphore is None:
            semaphore = asyncio.Semaphore(_MEMBERSHIP_WRITE_PERMITS)
            self._membership_semaphores[membership_cache_key] = semaphore
        self._membership_semaphores.move_to_end(membership_cache_key)
        self._trim_membership_caches()
        return semaphore

    async def _register_membership(
        self, membership_key, partition_key: str, app_id: str, membership_cache_key: str
    ) -> None:
        semaphore = self._get_membership_semaphore(membership_cache_key)
        async with semaphore:
            await self._register_membership_serialized(
                membership_key, partition_key, app_id, membership_cache_key
            )

    async def _register_membership_serialized(
        self, membership_key, partition_key: str, app_id: str, membership_cache_key: str
    ) -> None:
        current_page = 0
        if self._get_tail_hint(membership_cache_key):
            root = await self._reconcile(lambda: self._read_membership_root(membership_key))
            # Without an authoritative observation, keep the hint but use the
            # guarded root write rather than risk writing an unpublished page.
            if root is not _UNOBSERVED:
                current_page = root[1] if root is not None else 0
                self._set_tail_hint(membership_cache_key, current_page, authoritative=True)
        current_key = self._membership_page_key(partition_key, current_page)
        uncertain_attempt = 1
        rollovers = 0
        while True:
            try:
                await self._put_membership_page(current_key, app_id, root=current_page == 0)
                self._set_tail_hint(membership_cache_key, current_page)
                return
            except _SDK_FILTERED_OUT_ERROR:
                root = await self._reconcile(lambda: self._read_membership_root(membership_key))
                if root is _UNOBSERVED:
                    if uncertain_attempt == _MAX_WRITE_ATTEMPTS:
                        raise AsyncAerospikePersistenceUncertainOutcomeError(
                            "Membership root could not be reconciled within the retry budget"
                        )
                    await self._backoff(uncertain_attempt)
                    uncertain_attempt += 1
                    continue
                if root is None:
                    raise AsyncAerospikePersistenceConsistencyError(
                        "Membership root disappeared after filtering"
                    )
                current_page = root[1]
                self._set_tail_hint(membership_cache_key, current_page, authoritative=True)
                current_key = self._membership_page_key(partition_key, current_page)
                uncertain_attempt = 1
            except _SDK_RECORD_TOO_BIG_ERROR as e:
                root = await self._reconcile(lambda: self._read_membership_root(membership_key))
                if root is _UNOBSERVED:
                    if uncertain_attempt == _MAX_WRITE_ATTEMPTS:
                        raise AsyncAerospikePersistenceUncertainOutcomeError(
                            "Membership root could not be reconciled within the retry budget"
                        )
                    await self._backoff(uncertain_attempt)
                    uncertain_attempt += 1
                    continue
                if root is None:
                    raise AsyncAerospikePersistenceConsistencyError(
                        "Membership root disappeared during rollover"
                    )
                authoritative_tail = root[1]
                self._set_tail_hint(membership_cache_key, authoritative_tail, authoritative=True)
                if current_page < authoritative_tail:
                    current_page = authoritative_tail
                    current_key = self._membership_page_key(partition_key, current_page)
                    uncertain_attempt = 1
                    continue
                rollovers += 1
                if rollovers > _MAX_WRITE_ATTEMPTS:
                    raise AsyncAerospikePersistenceUncertainOutcomeError(
                        "Membership rollover retry budget exhausted"
                    ) from e
                candidate_key = self._membership_page_key(partition_key, authoritative_tail + 1)
                registered = await self._populate_membership_candidate(candidate_key, app_id)
                current_page = await self._advance_membership_tail(
                    membership_key, authoritative_tail
                )
                self._set_tail_hint(membership_cache_key, current_page)
                if registered:
                    return
                current_key = self._membership_page_key(partition_key, current_page)
                uncertain_attempt = 1
            except _SDK_AEROSPIKE_ERROR as e:
                if not self._is_retryable(e):
                    raise AsyncAerospikePersistenceError(
                        f"Membership registration failed: {e}"
                    ) from e
                if getattr(e, "in_doubt", False):
                    app_ids = await self._reconcile(lambda: self._read_membership_page(current_key))
                    if app_ids is not _UNOBSERVED and app_ids is not None and app_id in app_ids:
                        self._set_tail_hint(membership_cache_key, current_page)
                        return
                if uncertain_attempt == _MAX_WRITE_ATTEMPTS:
                    raise AsyncAerospikePersistenceUncertainOutcomeError(
                        "Membership registration failed with an uncertain outcome"
                    ) from e
                await self._backoff(uncertain_attempt)
                uncertain_attempt += 1

    async def _write_history_once(self, history_key, bins):
        """Attempt one create-only history write."""
        try:
            builder = self._session.insert(history_key).never_expire().put(bins)
            await self._execute_first(builder)
        except _SDK_RECORD_TOO_BIG_ERROR as e:
            raise AsyncAerospikePersistenceSerializationError(
                "Checkpoint record exceeds the namespace max-record-size"
            ) from e

    def _ensure_history_content_matches(
        self, existing_bins: Optional[dict], requested_bins: dict
    ) -> None:
        """Verify that an existing history record matches the requested checkpoint content."""
        if existing_bins is None:
            raise AsyncAerospikePersistenceUncertainOutcomeError(
                "History record exists but could not be read to verify duplicate content"
            )
        for field in (_POS_BIN, _STATE_BIN, _STATUS_BIN):
            if existing_bins.get(field) != requested_bins.get(field):
                raise AsyncAerospikePersistenceConsistencyError(
                    f"Checkpoint content mismatch for app_id={requested_bins[_APP_BIN]} "
                    f"sequence_id={requested_bins[_SEQ_BIN]}: {field} differs"
                )

    async def _write_history(self, history_key, bins):
        """Create-only history write with bounded retries."""
        for attempt in range(1, _MAX_WRITE_ATTEMPTS + 1):
            try:
                await self._write_history_once(history_key, bins)
                return None
            except _SDK_RECORD_EXISTS_ERROR:
                existing = await self._reconcile(lambda: self._read_history(history_key))
                if existing is _UNOBSERVED:
                    if attempt == _MAX_WRITE_ATTEMPTS:
                        raise AsyncAerospikePersistenceUncertainOutcomeError(
                            "History record exists but could not be reconciled within the retry budget"
                        )
                    await self._backoff(attempt)
                    continue
                self._ensure_history_content_matches(existing, bins)
                return existing
            except _SDK_AEROSPIKE_ERROR as e:
                if self._is_retryable(e):
                    if getattr(e, "in_doubt", False):
                        # Reconcile: if the record is now present, the write succeeded.
                        existing = await self._reconcile(lambda: self._read_history(history_key))
                        if existing is not None and existing is not _UNOBSERVED:
                            self._ensure_history_content_matches(existing, bins)
                            return existing
                    if attempt == _MAX_WRITE_ATTEMPTS:
                        raise AsyncAerospikePersistenceUncertainOutcomeError(
                            "History write timed out or failed with an uncertain outcome"
                        ) from e
                    await self._backoff(attempt)
                    continue
                raise AsyncAerospikePersistenceError(f"History write failed: {e}") from e

        raise AsyncAerospikePersistenceUncertainOutcomeError("History write retry budget exhausted")

    def _head_filter_expression(
        self,
        partition_canonical: str,
        key_prefix_canonical: str,
        app_id: str,
        sequence_id: int,
    ):
        """Build a conditional expression for the head write.

        The operation is allowed when the record does not exist, or when the
        existing record has the same identity and a lower stored sequence.
        """
        return Exp.or_(
            [
                Exp.not_(Exp.bin_exists(_SEQ_BIN)),
                Exp.and_(
                    [
                        Exp.eq(Exp.string_bin(_PART_BIN), Exp.val(partition_canonical)),
                        Exp.eq(Exp.string_bin(_PREFIX_BIN), Exp.val(key_prefix_canonical)),
                        Exp.eq(Exp.string_bin(_APP_BIN), Exp.val(app_id)),
                        Exp.lt(Exp.int_bin(_SEQ_BIN), Exp.val(sequence_id)),
                    ]
                ),
            ]
        )

    def _required_bin(self, bins: dict, name: str, record_kind: str):
        if name not in bins:
            raise AsyncAerospikePersistenceConsistencyError(
                f"{record_kind} record is missing required bin {name!r}"
            )
        return bins[name]

    def _validate_stored_sequence(self, value, record_kind: str) -> int:
        try:
            self._validate_sequence_id(value)
            return value
        except ValueError as e:
            raise AsyncAerospikePersistenceConsistencyError(
                f"{record_kind} record has invalid sequence_id: {e}"
            ) from e

    def _validate_stored_tail_page(self, value, record_kind: str) -> int:
        try:
            return self._validate_tail_page(value)
        except ValueError as e:
            raise AsyncAerospikePersistenceConsistencyError(
                f"{record_kind} record has invalid tail_page: {e}"
            ) from e

    def _validate_stored_membership_map(self, bins: dict, record_kind: str) -> dict:
        try:
            return self._validate_membership_map(bins)
        except ValueError as e:
            raise AsyncAerospikePersistenceConsistencyError(
                f"{record_kind} record has invalid membership map: {e}"
            ) from e

    def _validate_head_identity(
        self,
        bins: dict,
        partition_canonical: str,
        key_prefix_canonical: str,
        app_id: str,
    ) -> tuple[int, Optional[bool]]:
        """Validate head identity and return its sequence and optional membership confirmation."""
        if bins.get(_PART_BIN) != partition_canonical:
            raise AsyncAerospikePersistenceConsistencyError(
                "Head record partition identity does not match the requested identity"
            )
        if bins.get(_PREFIX_BIN) != key_prefix_canonical:
            raise AsyncAerospikePersistenceConsistencyError(
                "Head record key_prefix does not match the requested key_prefix"
            )
        if bins.get(_APP_BIN) != app_id:
            raise AsyncAerospikePersistenceConsistencyError(
                "Head record app_id does not match the requested app_id"
            )
        stored_seq = self._validate_stored_sequence(
            self._required_bin(bins, _SEQ_BIN, "Head"), "Head"
        )
        membership_registered = bins.get(_MEMBERSHIP_BIN)
        if membership_registered is not None and membership_registered is not True:
            raise AsyncAerospikePersistenceConsistencyError(
                "Head membership confirmation must be true when present"
            )
        return stored_seq, membership_registered

    async def _advance_head(
        self,
        head_key,
        head_bins: dict,
    ):
        """Atomically create or advance the application head."""
        sequence_id = head_bins[_SEQ_BIN]
        partition_canonical = head_bins[_PART_BIN]
        key_prefix_canonical = head_bins[_PREFIX_BIN]
        app_id = head_bins[_APP_BIN]
        filter_expression = self._head_filter_expression(
            partition_canonical, key_prefix_canonical, app_id, sequence_id
        )

        for attempt in range(1, _MAX_WRITE_ATTEMPTS + 1):
            try:
                builder = (
                    self._session.upsert(head_key)
                    .where(filter_expression)
                    .fail_on_filtered_out()
                    .never_expire()
                    .bin(_PART_BIN)
                    .set_to(partition_canonical)
                    .bin(_PREFIX_BIN)
                    .set_to(key_prefix_canonical)
                    .bin(_APP_BIN)
                    .set_to(app_id)
                    .bin(_SEQ_BIN)
                    .set_to(sequence_id)
                    .bin(_SEQ_BIN)
                    .get()
                    .bin(_MEMBERSHIP_BIN)
                    .get()
                )
                row = await self._execute_first(builder)
            except _SDK_FILTERED_OUT_ERROR:
                # The record exists and the condition was false. Read and classify.
                existing = await self._reconcile(lambda: self._read_head(head_key))
                if existing is None or existing is _UNOBSERVED:
                    if attempt == _MAX_WRITE_ATTEMPTS:
                        raise AsyncAerospikePersistenceUncertainOutcomeError(
                            "Head update was filtered out but the record could not be reconciled"
                        )
                    await self._backoff(attempt)
                    continue
                stored_seq, membership_registered = self._validate_head_identity(
                    existing, partition_canonical, key_prefix_canonical, app_id
                )
                if stored_seq >= sequence_id:
                    return stored_seq, membership_registered
                if attempt == _MAX_WRITE_ATTEMPTS:
                    raise AsyncAerospikePersistenceUncertainOutcomeError(
                        "Head update could not be reconciled within the retry budget"
                    )
                await self._backoff(attempt)
                continue
            except _SDK_AEROSPIKE_ERROR as e:
                if self._is_retryable(e):
                    if getattr(e, "in_doubt", False):
                        existing = await self._reconcile(lambda: self._read_head(head_key))
                        if existing is not None and existing is not _UNOBSERVED:
                            stored_seq, membership_registered = self._validate_head_identity(
                                existing,
                                partition_canonical,
                                key_prefix_canonical,
                                app_id,
                            )
                            if stored_seq >= sequence_id:
                                return stored_seq, membership_registered
                    if attempt == _MAX_WRITE_ATTEMPTS:
                        raise AsyncAerospikePersistenceUncertainOutcomeError(
                            "Head update failed with an uncertain outcome"
                        ) from e
                    await self._backoff(attempt)
                    continue
                raise AsyncAerospikePersistenceError(f"Head update failed: {e}") from e

            stored_seq = self._validate_stored_sequence(row.operation_result(4), "Head")
            if stored_seq < sequence_id:
                raise AsyncAerospikePersistenceConsistencyError(
                    "Head operate returned a sequence lower than the requested sequence"
                )
            membership_registered = row.operation_result(5)
            if membership_registered is not None and membership_registered is not True:
                raise AsyncAerospikePersistenceConsistencyError(
                    "Head membership confirmation must be true when present"
                )
            return stored_seq, membership_registered

        raise AsyncAerospikePersistenceUncertainOutcomeError("Head update retry budget exhausted")

    async def _confirm_membership(
        self,
        head_key,
        partition_canonical: str,
        key_prefix_canonical: str,
        app_id: str,
    ) -> None:
        """Monotonically mark an application head's membership as confirmed."""
        filter_expression = Exp.and_(
            [
                Exp.eq(Exp.string_bin(_PART_BIN), Exp.val(partition_canonical)),
                Exp.eq(Exp.string_bin(_PREFIX_BIN), Exp.val(key_prefix_canonical)),
                Exp.eq(Exp.string_bin(_APP_BIN), Exp.val(app_id)),
                Exp.not_(Exp.bin_exists(_MEMBERSHIP_BIN)),
            ]
        )

        for attempt in range(1, _MAX_WRITE_ATTEMPTS + 1):
            try:
                builder = (
                    self._session.upsert(head_key)
                    .where(filter_expression)
                    .fail_on_filtered_out()
                    .never_expire()
                    .bin(_MEMBERSHIP_BIN)
                    .set_to(True)
                    .bin(_SEQ_BIN)
                    .get()
                    .bin(_MEMBERSHIP_BIN)
                    .get()
                )
                row = await self._execute_first(builder)
                self._validate_stored_sequence(row.operation_result(1), "Head")
                if row.operation_result(2) is not True:
                    raise AsyncAerospikePersistenceConsistencyError(
                        "Head confirmation operation did not return true"
                    )
                return
            except _SDK_FILTERED_OUT_ERROR as e:
                existing = await self._reconcile(lambda: self._read_head(head_key))
                if existing is not None and existing is not _UNOBSERVED:
                    _, membership_registered = self._validate_head_identity(
                        existing, partition_canonical, key_prefix_canonical, app_id
                    )
                    if membership_registered is True:
                        return
                if attempt == _MAX_WRITE_ATTEMPTS:
                    raise AsyncAerospikePersistenceUncertainOutcomeError(
                        "Head membership confirmation failed with an uncertain outcome"
                    ) from e
                await self._backoff(attempt)
            except _SDK_AEROSPIKE_ERROR as e:
                if not self._is_retryable(e):
                    raise AsyncAerospikePersistenceError(
                        f"Head membership confirmation failed: {e}"
                    ) from e
                if getattr(e, "in_doubt", False):
                    existing = await self._reconcile(lambda: self._read_head(head_key))
                    if existing is not None and existing is not _UNOBSERVED:
                        _, membership_registered = self._validate_head_identity(
                            existing, partition_canonical, key_prefix_canonical, app_id
                        )
                        if membership_registered is True:
                            return
                if attempt == _MAX_WRITE_ATTEMPTS:
                    raise AsyncAerospikePersistenceUncertainOutcomeError(
                        "Head membership confirmation failed with an uncertain outcome"
                    ) from e
                await self._backoff(attempt)

    def _validate_history_identity(
        self,
        bins: dict,
        partition_canonical: str,
        key_prefix_canonical: str,
        app_id: str,
        sequence_id: int,
    ):
        stored_seq = self._validate_stored_sequence(
            self._required_bin(bins, _SEQ_BIN, "History"), "History"
        )

        if self._required_bin(bins, _PREFIX_BIN, "History") != key_prefix_canonical:
            raise AsyncAerospikePersistenceConsistencyError(
                "History record key_prefix does not match the requested key_prefix"
            )
        if self._required_bin(bins, _PART_BIN, "History") != partition_canonical:
            raise AsyncAerospikePersistenceConsistencyError(
                "History record partition identity does not match the requested identity"
            )
        if self._required_bin(bins, _APP_BIN, "History") != app_id:
            raise AsyncAerospikePersistenceConsistencyError(
                "History record app_id does not match the requested app_id"
            )
        if stored_seq != sequence_id:
            raise AsyncAerospikePersistenceConsistencyError(
                "History record sequence_id does not match the requested sequence_id"
            )

    def _build_persisted_data(
        self,
        history_bins: dict,
        partition_key: str,
        app_id: str,
        sequence_id: int,
    ) -> persistence.PersistedStateData:
        try:
            position = self._required_bin(history_bins, _POS_BIN, "History")
            stored_state = self._required_bin(history_bins, _STATE_BIN, "History")
            created_at = self._required_bin(history_bins, _CREATED_BIN, "History")
            status = self._required_bin(history_bins, _STATUS_BIN, "History")
            deserialized_state = state.State.deserialize(
                json.loads(stored_state), **self.serde_kwargs
            )
        except AsyncAerospikePersistenceConsistencyError:
            raise
        except (TypeError, ValueError, json.JSONDecodeError) as e:
            raise AsyncAerospikePersistenceConsistencyError(
                f"History record contains invalid state JSON or checkpoint metadata: {e}"
            ) from e
        return {
            "partition_key": partition_key,
            "app_id": app_id,
            "sequence_id": sequence_id,
            "position": position,
            "state": deserialized_state,
            "created_at": created_at,
            "status": status,
        }

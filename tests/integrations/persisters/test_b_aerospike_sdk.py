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
import os
import runpy
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

if sys.version_info < (3, 11):
    pytest.skip("The async Aerospike persister requires Python 3.11+", allow_module_level=True)
if os.environ.get("BURR_CI_INTEGRATION_TESTS") != "true":
    pytest.skip(
        "Skipping Aerospike integration tests. Set BURR_CI_INTEGRATION_TESTS=true to run them.",
        allow_module_level=True,
    )

from aerospike_native import CommitLevel, Replica
from aerospike_sdk import ClusterDefinition, DataSet, Exp, FilteredOutError, Host, RecordTooBigError
from aerospike_sdk import TimeoutError as SDKTimeoutError
from aerospike_sdk.policy import OpKind, OpShape, Settings, SystemSettings

from burr.core import ApplicationBuilder, action, state
from burr.integrations.persisters.b_aerospike import AerospikeBasePersister
from burr.integrations.persisters.b_aerospike_sdk import (
    AsyncAerospikeBasePersister,
    AsyncAerospikePersistenceConsistencyError,
    AsyncAerospikePersistenceError,
    AsyncAerospikePersistenceSerializationError,
    AsyncAerospikePersistenceUncertainOutcomeError,
    _AsyncRetryableReconciliationError,
    _default_behavior,
)

HOSTS = [("127.0.0.1", int(os.environ.get("BURR_AEROSPIKE_PORT", "3000")))]


def unique_prefix(test_name):
    return f"{test_name}-{uuid.uuid4().hex}"


async def make_persister(prefix, **kwargs):
    values = {"hosts": HOSTS, "key_prefix": prefix}
    values.update(kwargs)
    return await AsyncAerospikeBasePersister.from_values(**values)


@pytest.fixture
async def persister():
    instance = await make_persister(unique_prefix("async-it"))
    yield instance
    await instance.cleanup()


async def test_async_interface_roundtrip_and_exact_lookup(persister):
    assert not await persister.is_initialized()
    assert await persister.initialize() is None
    assert await persister.is_initialized()
    assert persister.is_async()

    await persister.save("pk", "app", 1, "position-1", state.State({"x": 1}), "completed")
    exact = await persister.load("pk", "app", 1)
    assert exact["partition_key"] == "pk"
    assert exact["app_id"] == "app"
    assert exact["sequence_id"] == 1
    assert exact["position"] == "position-1"
    assert exact["status"] == "completed"
    assert exact["state"].get_all() == {"x": 1}
    assert isinstance(exact["created_at"], str)
    parsed_created_at = datetime.fromisoformat(exact["created_at"])
    assert parsed_created_at.tzinfo is not None

    await persister.save("pk", "app", 2, "position-2", state.State({"x": 2}), "working")
    latest = await persister.load("pk", "app")
    assert latest["sequence_id"] == 2
    assert latest["state"].get_all() == {"x": 2}
    assert latest["status"] == "working"
    assert (await persister.load("pk", "app", 1))["state"].get_all() == {"x": 1}
    assert await persister.load("pk", "app", 99) is None
    assert await persister.load("pk", "missing") is None
    assert await persister.list_app_ids("pk") == ["app"]
    assert await persister.list_app_ids("empty-pk") == []

    with pytest.raises(ValueError, match="app_id is required"):
        await persister.load("pk", None)


async def test_non_serializable_state_raises_before_write(persister):
    with pytest.raises(AsyncAerospikePersistenceSerializationError):
        await persister.save("pk", "bad", 1, "pos", state.State({"bad": float("nan")}), "completed")
    assert await persister.load("pk", "bad", 1) is None


async def test_duplicate_same_content_is_idempotent_and_different_content_fails(persister):
    first = state.State({"x": 1})
    await persister.save("pk", "app", 1, "pos", first, "completed")
    await persister.save("pk", "app", 1, "pos", state.State({"x": 1}), "completed")
    with pytest.raises(AsyncAerospikePersistenceConsistencyError):
        await persister.save("pk", "app", 1, "other", state.State({"x": 1}), "completed")
    assert (await persister.load("pk", "app"))["position"] == "pos"


async def test_partition_and_key_prefix_isolation_and_custom_sets():
    shared_prefix = unique_prefix("shared")
    first = await make_persister(
        shared_prefix, history_set="it_history", head_set="it_head", membership_set="it_membership"
    )
    second = await make_persister(
        shared_prefix + "-other",
        history_set="it_history",
        head_set="it_head",
        membership_set="it_membership",
    )
    try:
        await first.save(
            "partition-a", "same-app", 1, "pos", state.State({"owner": "first"}), "completed"
        )
        await first.save(
            "partition-b", "same-app", 1, "pos", state.State({"owner": "partition-b"}), "completed"
        )
        await second.save(
            "partition-a", "same-app", 1, "pos", state.State({"owner": "second"}), "completed"
        )

        assert (await first.load("partition-a", "same-app"))["state"].get_all()["owner"] == "first"
        assert (await first.load("partition-b", "same-app"))["state"].get_all()[
            "owner"
        ] == "partition-b"
        assert (await second.load("partition-a", "same-app"))["state"].get_all()[
            "owner"
        ] == "second"
        assert await first.list_app_ids("partition-a") == ["same-app"]
        assert await first.list_app_ids("partition-c") == []
    finally:
        await first.cleanup()
        await second.cleanup()


async def test_no_stored_user_key_for_any_logical_record(persister):
    await persister.save("pk", "app", 1, "pos", state.State({"x": 1}), "completed")
    keys = [
        (
            persister.history_set,
            persister._derive_history_key(persister.key_prefix, "pk", "app", 1),
        ),
        (persister.head_set, persister._derive_head_key(persister.key_prefix, "pk", "app")),
        (persister.membership_set, persister._derive_membership_key(persister.key_prefix, "pk")),
    ]
    for set_name, digest in keys:
        with pytest.raises(FilteredOutError):
            await (
                await persister._session.query(DataSet.of(persister.namespace, set_name).id(digest))
                .where(Exp.key_exists())
                .fail_on_filtered_out()
                .execute()
            ).first_or_raise()


async def test_membership_rollover_and_bounded_page_listing(monkeypatch):
    instance = await make_persister(unique_prefix("rollover"))
    try:
        # Fill the root close to the namespace max-record-size. The setup uses
        # direct chunked map upserts; the public save below must perform the
        # rollover through the persister's own membership protocol.
        root_key = instance._membership_page_key("pk", 0)
        expected = []
        for chunk_number in range(12):
            chunk = {f"{chunk_number:02}-{i:03}-" + ("x" * 850): 1 for i in range(100)}
            expected.extend(chunk)
            await instance._session.upsert(root_key).never_expire().bin("tail_page").set_to(0).bin(
                "app_ids"
            ).map_upsert_items(chunk).execute()

        newapp = "newapp" + ("y" * 20_000)
        await instance.save("pk", newapp, 1, "pos", state.State({"x": 1}), "completed")
        root = await instance._read_membership_root(root_key)
        assert root[1] == 1
        expected.append(newapp)

        # Add a second overflow page, then force one-page batches so the listing
        # loop has to stitch multiple chunked batch reads together correctly.
        page2_key = instance._membership_page_key("pk", 2)
        await instance._put_membership_page(page2_key, "page2app")
        assert await instance._advance_membership_tail(root_key, 1) == 2
        expected.append("page2app")
        monkeypatch.setattr(
            "burr.integrations.persisters.b_aerospike_sdk._MEMBERSHIP_BATCH_SIZE", 1
        )
        app_ids = await instance.list_app_ids("pk")
        assert len(app_ids) == len(expected)
        assert set(app_ids) == set(expected)
    finally:
        await instance.cleanup()


async def test_membership_rollover_publishes_full_unadvertised_candidate(persister, monkeypatch):
    root_key = persister._membership_page_key("pk", 0)
    candidate_key = persister._membership_page_key("pk", 1)
    expected = set()
    # Simulate an interruption between populating page 1 and publishing it.
    # Fill both records until the next 20k ID cannot fit in either.
    for page, key in enumerate((root_key, candidate_key)):
        for chunk_number in range(12):
            chunk = {f"{page}-{chunk_number:02}-{i:03}-" + ("x" * 850): 1 for i in range(100)}
            expected.update(chunk)
            write = persister._session.upsert(key).never_expire()
            if page == 0:
                write = write.bin("tail_page").set_to(0)
            await (await write.bin("app_ids").map_upsert_items(chunk).execute()).first_or_raise()
    assert (await persister._read_membership_root(root_key))[1] == 0
    new_app = "new" + ("y" * 20_000)
    with pytest.raises(RecordTooBigError):
        await persister._put_membership_page(candidate_key, new_app)

    original_read = persister._read_membership_page
    candidate_reads = 0

    async def read_candidate(key):
        nonlocal candidate_reads
        if key == candidate_key:
            candidate_reads += 1
            if candidate_reads == 1:
                raise _AsyncRetryableReconciliationError(SDKTimeoutError("injected read timeout"))
        return await original_read(key)

    monkeypatch.setattr(persister, "_read_membership_page", read_candidate)
    await persister.save("pk", new_app, 1, "pos", state.State({"x": 1}), "completed")
    assert candidate_reads == 2
    assert (await persister._read_membership_root(root_key))[1] == 2
    assert await original_read(persister._membership_page_key("pk", 2)) == {new_app: 1}
    assert set(await persister.list_app_ids("pk")) == expected | {new_app}


async def test_membership_rollover_publishes_candidate_that_already_contains_app(
    persister, monkeypatch
):
    root_key = persister._membership_page_key("pk", 0)
    candidate_key = persister._membership_page_key("pk", 1)
    await persister._put_membership_page(root_key, "first", root=True)
    await persister._put_membership_page(candidate_key, "recovering")

    async def record_too_big(key, app_id, root=False):
        assert key in (root_key, candidate_key)
        raise RecordTooBigError("injected capacity error")

    monkeypatch.setattr(persister, "_put_membership_page", record_too_big)
    await persister.save("pk", "recovering", 1, "pos", state.State(), "completed")
    assert (await persister._read_membership_root(root_key))[1] == 1
    assert set(await persister.list_app_ids("pk")) == {"first", "recovering"}


async def test_concurrent_idempotent_hot_key_writes_and_distinct_membership_writes(persister):
    payload = state.State({"same": True})
    await asyncio.gather(
        *[persister.save("hot", "app", 1, "same-position", payload, "completed") for _ in range(24)]
    )
    assert (await persister.load("hot", "app"))["sequence_id"] == 1

    await asyncio.gather(
        *[
            persister.save("many", f"app-{i}", 1, "pos", state.State({"i": i}), "completed")
            for i in range(24)
        ]
    )
    app_ids = await persister.list_app_ids("many")
    assert app_ids == sorted(f"app-{i}" for i in range(24))


async def test_tail_hint_corruption_is_corrected_from_authoritative_root(persister):
    await persister.save("pk", "app", 1, "pos", state.State({"x": 1}), "completed")
    cache_key = persister._derive_membership_key(persister.key_prefix, "pk")
    persister._tail_hints[cache_key] = 99
    await persister.save("pk", "app-2", 1, "pos", state.State({"x": 2}), "completed")
    assert await persister.list_app_ids("pk") == ["app", "app-2"]
    assert cache_key not in persister._tail_hints


async def test_unobserved_root_preserves_hint_without_writing_unpublished_page(
    persister, monkeypatch
):
    root_key = persister._membership_page_key("pk", 0)
    await persister._put_membership_page(root_key, "first", root=True)
    await persister._put_membership_page(persister._membership_page_key("pk", 1), "second")
    await persister._advance_membership_tail(root_key, 0)
    cache_key = persister._derive_membership_key(persister.key_prefix, "pk")
    persister._tail_hints[cache_key] = 99

    async def root_unavailable(key):
        raise _AsyncRetryableReconciliationError(SDKTimeoutError("injected read timeout"))

    async def no_backoff(attempt):
        pass

    monkeypatch.setattr(persister, "_backoff", no_backoff)
    with monkeypatch.context() as patch:
        patch.setattr(persister, "_read_membership_root", root_unavailable)
        with pytest.raises(AsyncAerospikePersistenceUncertainOutcomeError, match="Membership root"):
            await persister.save("pk", "retrying", 1, "pos", state.State(), "completed")

    assert persister._tail_hints[cache_key] == 99
    assert await persister._read_membership_page(persister._membership_page_key("pk", 99)) is None
    await persister.save("pk", "retrying", 1, "pos", state.State(), "completed")
    assert persister._tail_hints[cache_key] == 1
    assert set(await persister.list_app_ids("pk")) == {"first", "second", "retrying"}


async def test_oversize_checkpoint_record_is_a_named_serialization_error():
    instance = await make_persister(unique_prefix("too-large"))
    try:
        enormous = "x" * 2_000_000
        with pytest.raises(AsyncAerospikePersistenceSerializationError, match="max-record-size"):
            await instance.save("pk", enormous, 1, "pos", state.State({"x": 1}), "completed")
    finally:
        await instance.cleanup()


async def test_membership_page_too_large_is_a_named_consistency_error(monkeypatch):
    instance = await make_persister(unique_prefix("membership-too-large"))
    try:
        await instance.save("pk", "small", 1, "pos", state.State({"x": 1}), "completed")

        async def too_big(*args, **kwargs):
            raise RecordTooBigError("injected record too big")

        monkeypatch.setattr(instance, "_put_membership_page", too_big)
        membership_digest = instance._derive_membership_key(instance.key_prefix, "pk")
        membership_key = instance._key(instance.membership_set, membership_digest)
        with pytest.raises(
            AsyncAerospikePersistenceConsistencyError, match="membership root too large"
        ):
            await instance._register_membership(membership_key, "pk", "new-app", membership_digest)
        assert (await instance._read_membership_root(membership_key))[1] == 0
        assert await instance.list_app_ids("pk") == ["small"]
    finally:
        await instance.cleanup()


async def test_malformed_stored_bins_are_consistency_errors(persister):
    # Missing sequence_id in a head makes latest-load validation fail rather than
    # surfacing a low-level KeyError/TypeError.
    partition = persister._canonical_partition("pk")
    prefix = persister._canonical_key_prefix()
    head_digest = persister._derive_head_key(persister.key_prefix, "pk", "bad-head")
    await persister._session.upsert(
        DataSet.of(persister.namespace, persister.head_set).id(head_digest)
    ).put({"partition": partition, "key_prefix": prefix, "app_id": "bad-head"}).execute()
    with pytest.raises(AsyncAerospikePersistenceConsistencyError):
        await persister.load("pk", "bad-head")

    history_digest = persister._derive_history_key(persister.key_prefix, "pk", "bad-history", 1)
    await persister._session.upsert(
        DataSet.of(persister.namespace, persister.history_set).id(history_digest)
    ).put(
        {
            "partition": partition,
            "key_prefix": prefix,
            "app_id": "bad-history",
            "sequence_id": 1,
            "position": "pos",
            "state": "not-json",
            "status": "completed",
            "created_at": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
        }
    ).execute()
    with pytest.raises(AsyncAerospikePersistenceConsistencyError, match="invalid state JSON"):
        await persister.load("pk", "bad-history", 1)


async def test_sync_and_async_cross_compatibility():
    import aerospike

    prefix = unique_prefix("xcompat")
    sync_instance = AerospikeBasePersister(aerospike.client({"hosts": HOSTS}), key_prefix=prefix)
    async_instance = await make_persister(prefix)
    try:
        sync_instance.save(
            "pk", "sync-app", 1, "sync-pos", state.State({"writer": "sync"}), "completed"
        )
        sync_written = await async_instance.load("pk", "sync-app", 1)
        assert sync_written["state"].get_all() == {"writer": "sync"}

        await async_instance.save(
            "pk", "async-app", 1, "async-pos", state.State({"writer": "async"}), "completed"
        )
        async_written = sync_instance.load("pk", "async-app", 1)
        assert async_written["state"].get_all() == {"writer": "async"}

        sync_instance.save("pk", "both", 1, "one", state.State({"n": 1}), "completed")
        await async_instance.save("pk", "both", 2, "two", state.State({"n": 2}), "completed")
        sync_instance.save("pk", "both", 3, "three", state.State({"n": 3}), "completed")
        assert sync_instance.load("pk", "both")["sequence_id"] == 3
        assert (await async_instance.load("pk", "both"))["sequence_id"] == 3
        assert set(await async_instance.list_app_ids("pk")) == {"sync-app", "async-app", "both"}
        assert set(sync_instance.list_app_ids("pk")) == {"sync-app", "async-app", "both"}

        # Force membership rollover with direct protocol-format entries, then use
        # the legacy client for the rollover write and both clients for listing.
        root_key = async_instance._membership_page_key("pk", 0)
        for chunk_number in range(12):
            chunk = {f"x-{chunk_number:02}-{i:03}-" + ("x" * 850): 1 for i in range(100)}
            await async_instance._session.upsert(root_key).never_expire().bin("tail_page").set_to(
                0
            ).bin("app_ids").map_upsert_items(chunk).execute()
        rollover_app = "rollover-app" + ("y" * 20_000)
        sync_instance.save("pk", rollover_app, 1, "pos", state.State({"x": 1}), "completed")
        async_ids = set(await async_instance.list_app_ids("pk"))
        sync_ids = set(sync_instance.list_app_ids("pk"))
        assert rollover_app in async_ids
        assert rollover_app in sync_ids
        assert async_ids == sync_ids
    finally:
        sync_instance.cleanup()
        await async_instance.cleanup()


async def test_client_ownership_and_lifecycle():
    cluster = await ClusterDefinition(hosts=[Host("127.0.0.1", HOSTS[0][1])]).connect()
    try:
        borrowed = AsyncAerospikeBasePersister(cluster, key_prefix=unique_prefix("borrowed"))
        await borrowed.initialize()
        await asyncio.to_thread(asyncio.run, borrowed.cleanup())  # no SDK call, even off-loop
        assert cluster.is_connected
        assert await borrowed.is_initialized()

        async def wrong_loop():
            with pytest.raises(AsyncAerospikePersistenceError, match="bound to the event loop"):
                await borrowed.list_app_ids("pk")
            with pytest.raises(AsyncAerospikePersistenceError, match="bound to the event loop"):
                await borrowed.is_initialized()

        await asyncio.to_thread(asyncio.run, wrong_loop())
        assert await borrowed.list_app_ids("pk") == []
    finally:
        await cluster.close()
    assert not await borrowed.is_initialized()

    owned = await make_persister(unique_prefix("owned"))
    try:
        await owned.initialize()
        assert await owned.is_initialized()
    finally:
        await owned.cleanup()
    await owned.cleanup()
    assert not await owned.is_initialized()
    assert not owned._cluster.is_connected
    with pytest.raises(AsyncAerospikePersistenceError, match="closed"):
        await owned.list_app_ids("pk")


async def test_event_loop_binding_is_enforced(persister):
    async def wrong_loop():
        for method in (persister.initialize, persister.cleanup):
            with pytest.raises(AsyncAerospikePersistenceError, match="bound to the event loop"):
                await method()
        with pytest.raises(AsyncAerospikePersistenceError, match="bound to the event loop"):
            await persister.list_app_ids("pk")

    # The owned client is already bound even before initialize() or any DB calls.
    await asyncio.to_thread(asyncio.run, wrong_loop())
    assert await persister.list_app_ids("pk") == []


async def test_application_builder_requires_initialization_and_resumes():
    @action(reads=[], writes=["value"])
    async def enter(state: state.State, value: int) -> state.State:
        return state.update(value=value)

    @action(reads=["value"], writes=["value"])
    async def double(state: state.State) -> state.State:
        return state.update(value=state["value"] * 2)

    def builder(persister):
        return (
            ApplicationBuilder()
            .with_actions(enter, double)
            .with_transitions(("enter", "double"), ("double", "enter"))
            .initialize_from(
                persister, resume_at_next_action=True, default_state={}, default_entrypoint="enter"
            )
            .with_state_persister(persister)
            .with_identifiers(app_id="counter", partition_key="pk")
        )

    prefix = unique_prefix("burr-app")
    async with AsyncAerospikeBasePersister.from_values(hosts=HOSTS, key_prefix=prefix) as first:
        with pytest.raises(RuntimeError, match="Uninitialized persister"):
            await builder(first).abuild()
        await first.initialize()
        app = await builder(first).abuild()
        await app.arun(halt_after=["enter"], inputs={"value": 21})
        initial_checkpoint = await first.load("pk", "counter")
        assert initial_checkpoint["position"] == "enter"

    async with AsyncAerospikeBasePersister.from_values(hosts=HOSTS, key_prefix=prefix) as second:
        await second.initialize()
        resumed = await builder(second).abuild()
        assert resumed.get_next_action().name == "double"
        _, _, resumed_state = await resumed.arun(halt_after=["double"])
        assert resumed_state["value"] == 42
        checkpoint = await second.load("pk", "counter")
        assert checkpoint["position"] == "double"
        assert checkpoint["sequence_id"] == initial_checkpoint["sequence_id"] + 1


@pytest.mark.parametrize("has_head", [False, True], ids=["missing-head", "stale-head"])
async def test_application_resumes_after_cancellation_before_head_advance(
    persister, monkeypatch, has_head
):
    @action(reads=[], writes=["value"])
    async def record(state: state.State, value: int) -> state.State:
        return state.update(value=value)

    def builder():
        return (
            ApplicationBuilder()
            .with_actions(record)
            .with_transitions(("record", "record"))
            .initialize_from(
                persister, resume_at_next_action=True, default_state={}, default_entrypoint="record"
            )
            .with_state_persister(persister)
            .with_identifiers(app_id="app", partition_key="pk")
        )

    await persister.initialize()
    app = await builder().abuild()
    if has_head:
        await app.astep(inputs={"value": 1})

    before_head = asyncio.Event()

    async def pause_before_head(*args, **kwargs):
        before_head.set()
        await asyncio.Future()

    with monkeypatch.context() as patch:
        patch.setattr(persister, "_advance_head", pause_before_head)
        save = asyncio.create_task(app.astep(inputs={"value": 2}))
        try:
            await asyncio.wait_for(before_head.wait(), timeout=5)
        finally:
            save.cancel()
            with pytest.raises(asyncio.CancelledError):
                await save

    resumed = await builder().abuild()
    assert resumed.sequence_id == int(has_head)
    assert resumed.state["value"] == 2
    await resumed.astep(inputs={"value": 3})
    latest = await persister.load("pk", "app")
    assert latest["sequence_id"] == int(has_head) + 1
    assert latest["state"]["value"] == 3
    assert await persister.list_app_ids("pk") == ["app"]


async def test_latest_load_follows_contiguous_history_until_first_gap(persister, monkeypatch):
    await persister.save("pk", "app", 0, "pos", state.State({"x": 0}), "completed")

    async def cancel_before_head(*args, **kwargs):
        raise asyncio.CancelledError()

    with monkeypatch.context() as patch:
        patch.setattr(persister, "_advance_head", cancel_before_head)
        for seq in (1, 2, 4):
            with pytest.raises(asyncio.CancelledError):
                await persister.save("pk", "app", seq, "pos", state.State({"x": seq}), "completed")

    latest = await persister.load("pk", "app")
    assert latest["sequence_id"] == 2
    assert latest["state"]["x"] == 2
    assert (await persister.load("pk", "app", 4))["state"]["x"] == 4


async def test_latest_load_handles_maximum_sequence_id(persister):
    sequence_id = 2**63 - 1
    await persister.save("pk", "app", sequence_id, "pos", state.State({"x": 1}), "completed")
    assert (await persister.load("pk", "app"))["sequence_id"] == sequence_id


@pytest.mark.parametrize("cli", [True, False], ids=["cli", "interactive"])
async def test_async_chatbot_reports_pending_response_before_new_prompt(
    persister, monkeypatch, capsys, cli
):
    prompts = []

    async def create(*, model, messages):
        prompts.append(messages[-1]["content"])
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=f"reply to {prompts[-1]}"))]
        )

    # Load the actual example without an OpenAI dependency, credentials, or network calls.
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(AsyncClient=lambda: client))
    example_path = (
        Path(__file__).resolve().parents[3]
        / "examples/integrations/aerospike/aerospike_async_local.py"
    )
    example = runpy.run_path(str(example_path))
    await persister.initialize()
    app = await example["build_application"](persister, "chat", "pk")
    await app.astep(inputs={"prompt": "old prompt"})
    resumed = await example["build_application"](persister, "chat", "pk")

    if cli:
        await example["run_chat"](resumed, "new prompt")
        assert capsys.readouterr().out.splitlines() == [
            "assistant: reply to old prompt",
            "reply to new prompt",
        ]
    else:
        responses = iter([("reply to old prompt", "new prompt"), ("reply to new prompt", "exit")])

        def read_prompt(_):
            printed, prompt = next(responses)
            assert capsys.readouterr().out == f"assistant: {printed}\n"
            return prompt

        monkeypatch.setattr("builtins.input", read_prompt)
        await example["run_chat"](resumed)

    assert prompts == ["old prompt", "new prompt"]
    assert (await persister.load("pk", "chat"))["state"]["prompt"] == "new prompt"


async def test_cancellation_does_not_poison_shared_instance(persister):
    async def write_once(i):
        await persister.save("cancel", f"app-{i}", 1, "pos", state.State({"i": i}), "completed")

    task = asyncio.create_task(write_once(0))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await write_once(1)
    assert await persister.list_app_ids("cancel") == ["app-1"]


async def test_partition_none_and_literal_none_are_distinct(persister):
    await persister.save(None, "app", 1, "pos", state.State({"kind": "none"}), "completed")
    await persister.save("None", "app", 1, "pos", state.State({"kind": "literal"}), "completed")
    assert (await persister.load(None, "app"))["state"].get_all()["kind"] == "none"
    assert (await persister.load("None", "app"))["state"].get_all()["kind"] == "literal"
    assert await persister.list_app_ids(None) == ["app"]
    assert await persister.list_app_ids("None") == ["app"]


async def test_positional_operation_result_and_raw_stored_types(persister):
    await persister.save("pk", "app", 1, "pos", state.State({"x": 1}), "completed")
    head_key = persister._key(
        persister.head_set, persister._derive_head_key(persister.key_prefix, "pk", "app")
    )
    partition = persister._canonical_partition("pk")
    prefix = persister._canonical_key_prefix()
    expression = persister._head_filter_expression(partition, prefix, "app", 2)
    builder = (
        persister._session.upsert(head_key)
        .where(expression)
        .fail_on_filtered_out()
        .never_expire()
        .bin("partition")
        .set_to(partition)
        .bin("key_prefix")
        .set_to(prefix)
        .bin("app_id")
        .set_to("app")
        .bin("sequence_id")
        .set_to(2)
        .bin("sequence_id")
        .get()
        .bin("member_confirm")
        .get()
    )
    row = await (await builder.execute()).first_or_raise()
    assert row.operation_result(4) == 2
    assert type(row.operation_result(4)) is int
    assert row.operation_result(5) is True
    assert type(row.operation_result(5)) is bool
    # The raw same-bin write+read chain shape is positional and contains None
    # for non-reading operations; record.bins must not be used as the result.
    assert row.record.bins["sequence_id"] != 1

    head = await persister._read_record(head_key)
    assert type(head["sequence_id"]) is int
    assert type(head["member_confirm"]) is bool
    assert type(head["partition"]) is str
    membership_key = persister._membership_page_key("pk", 0)
    membership = await persister._read_record(membership_key)
    assert isinstance(membership["app_ids"], dict)
    assert membership["app_ids"] == {"app": 1}
    assert type(membership["tail_page"]) is int


async def test_missing_advertised_membership_page_is_consistency_error(persister):
    await persister.save("pk", "app", 1, "pos", state.State({"x": 1}), "completed")
    root_key = persister._membership_page_key("pk", 0)
    await persister._session.upsert(root_key).bin("tail_page").set_to(3).execute()
    with pytest.raises(AsyncAerospikePersistenceConsistencyError, match="advertised"):
        await persister.list_app_ids("pk")


async def test_filtered_out_conditions_are_distinct_for_conditional_write_kinds(persister):
    await persister.save("pk", "app", 2, "pos", state.State({"x": 2}), "completed")
    # Head advance: a stale sequence filters out and is treated as already advanced.
    assert (await persister.load("pk", "app"))["sequence_id"] == 2
    # Confirmation: already-confirmed heads filter out and are accepted idempotently.
    await persister.save("pk", "app", 2, "pos", state.State({"x": 2}), "completed")

    root_key = persister._membership_page_key("pk", 0)
    # Root membership put: once the tail has moved away from zero the root write filters.
    await persister._session.upsert(root_key).bin("tail_page").set_to(1).execute()
    with pytest.raises(FilteredOutError):
        await persister._put_membership_page(root_key, "another", root=True)
    # Tail advance: a stale expectation filters out.
    # A stale expectation filters out internally; reconciliation then returns
    # the authoritative current tail rather than regressing it.
    assert await persister._advance_membership_tail(root_key, 0) == 1


async def test_uncertain_history_write_reconciles_and_false_in_doubt_retries_without_reconcile(
    monkeypatch,
):
    instance = await make_persister(unique_prefix("reconcile"))
    try:
        original = instance._write_history_once
        calls = 0

        async def applied_then_timeout(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                await original(*args, **kwargs)
                raise SDKTimeoutError("injected uncertain timeout", in_doubt=True)
            return await original(*args, **kwargs)

        monkeypatch.setattr(instance, "_write_history_once", applied_then_timeout)
        await instance.save("pk", "app", 1, "pos", state.State({"x": 1}), "completed")
        assert (await instance.load("pk", "app", 1))["state"].get_all() == {"x": 1}
    finally:
        await instance.cleanup()

    instance = await make_persister(unique_prefix("known-unapplied"))
    try:
        original = instance._write_history_once
        calls = 0
        reconcile_reads = 0
        original_read = instance._read_history

        async def fail_once(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise SDKTimeoutError("injected known-unapplied timeout", in_doubt=False)
            return await original(*args, **kwargs)

        async def count_read(*args, **kwargs):
            nonlocal reconcile_reads
            reconcile_reads += 1
            return await original_read(*args, **kwargs)

        monkeypatch.setattr(instance, "_write_history_once", fail_once)
        monkeypatch.setattr(instance, "_read_history", count_read)
        await instance.save("pk", "app", 1, "pos", state.State({"x": 1}), "completed")
        assert calls == 2
        assert reconcile_reads == 0
    finally:
        await instance.cleanup()


async def test_uncertain_history_write_exhausts_retry_budget(monkeypatch):
    instance = await make_persister(unique_prefix("uncertain"))
    try:

        async def always_timeout(*args, **kwargs):
            raise SDKTimeoutError("injected uncertain timeout", in_doubt=True)

        monkeypatch.setattr(instance, "_write_history_once", always_timeout)
        with pytest.raises(Exception, match="uncertain outcome|retry budget"):
            await instance.save("pk", "app", 1, "pos", state.State({"x": 1}), "completed")
    finally:
        await instance.cleanup()


async def test_pool_saturation_cap_8_eventually_makes_progress_without_corruption():
    instance = await make_persister(
        unique_prefix("pool"),
        system_settings=SystemSettings(max_connections_per_node=8),
    )
    try:

        async def write(i):
            await instance.save("pool", f"app-{i}", 1, "pos", state.State({"i": i}), "completed")

        results = await asyncio.gather(*[write(i) for i in range(64)], return_exceptions=True)
        for result in results:
            assert result is None or isinstance(result, AsyncAerospikePersistenceError)
        app_ids = set(await instance.list_app_ids("pool"))
        assert app_ids == {f"app-{i}" for i in range(64)}
    finally:
        await instance.cleanup()


async def test_cancellation_after_head_leaves_unlisted_window_and_next_save_repairs(monkeypatch):
    instance = await make_persister(unique_prefix("cancel-mid"))
    try:
        original = instance._register_membership

        async def cancel_before_registration(*args, **kwargs):
            raise asyncio.CancelledError()

        monkeypatch.setattr(instance, "_register_membership", cancel_before_registration)
        with pytest.raises(asyncio.CancelledError):
            await instance.save("pk", "app", 1, "pos", state.State({"x": 1}), "completed")
        # The history/head stages were already applied, but the final-save
        # membership window documented by the implementation leaves it unlisted.
        assert await instance.list_app_ids("pk") == []
        assert (await instance.load("pk", "app"))["sequence_id"] == 1

        monkeypatch.setattr(instance, "_register_membership", original)
        await instance.save("pk", "app", 2, "pos2", state.State({"x": 2}), "completed")
        assert await instance.list_app_ids("pk") == ["app"]
        # Probe the pool/shared instance after cancellation with additional work.
        await asyncio.gather(
            *[
                instance.save("probe", f"app-{i}", 1, "pos", state.State({"i": i}), "completed")
                for i in range(16)
            ]
        )
        assert len(await instance.list_app_ids("probe")) == 16
    finally:
        await instance.cleanup()


async def test_focused_call_counts_for_membership_access(monkeypatch):
    instance = await make_persister(unique_prefix("call-counts"))
    try:
        root_reads = 0
        page_writes = 0
        original_root_read = instance._read_membership_root
        original_page_write = instance._put_membership_page

        async def count_root_read(*args, **kwargs):
            nonlocal root_reads
            root_reads += 1
            return await original_root_read(*args, **kwargs)

        async def count_page_write(*args, **kwargs):
            nonlocal page_writes
            page_writes += 1
            return await original_page_write(*args, **kwargs)

        monkeypatch.setattr(instance, "_read_membership_root", count_root_read)
        monkeypatch.setattr(instance, "_put_membership_page", count_page_write)
        await instance.save("pk", "app", 1, "pos", state.State({"x": 1}), "completed")
        # First registration writes the root directly; no pre-read is needed.
        assert root_reads == 0
        assert page_writes == 1

        # Once the positional head read says membership is confirmed, repeated
        # saves do not touch membership at all.
        await instance.save("pk", "app", 2, "pos", state.State({"x": 2}), "completed")
        assert root_reads == 0
        assert page_writes == 1
    finally:
        await instance.cleanup()


async def test_listing_reads_only_allocated_page_range(monkeypatch):
    instance = await make_persister(unique_prefix("page-range"))
    try:
        await instance.save("pk", "app", 1, "pos", state.State({"x": 1}), "completed")
        root_key = instance._membership_page_key("pk", 0)
        await instance._put_membership_page(instance._membership_page_key("pk", 1), "page1")
        assert await instance._advance_membership_tail(root_key, 0) == 1
        # Create an unallocated future page; listing must not read it.
        await instance._put_membership_page(instance._membership_page_key("pk", 2), "unallocated")

        read_batches = []
        original_collect = instance._read_membership_batch

        async def record_collect(keys):
            read_batches.append(list(keys))
            return await original_collect(keys)

        monkeypatch.setattr(instance, "_read_membership_batch", record_collect)
        assert set(await instance.list_app_ids("pk")) == {"app", "page1"}
        assert read_batches == [[instance._membership_page_key("pk", 1)]]
    finally:
        await instance.cleanup()


@pytest.mark.parametrize(
    "settings,error",
    [
        (Settings(max_retries=1), "max_retries=0"),
        (Settings(send_key=True), "send_key=False"),
        (Settings(commit_level=CommitLevel.COMMIT_MASTER), "COMMIT_ALL"),
    ],
)
async def test_injected_behavior_cannot_weaken_only_retryable_writes(settings, error):
    cluster = await ClusterDefinition(hosts=[Host("127.0.0.1", HOSTS[0][1])]).connect()
    try:
        name = unique_prefix("behavior")
        compatible = _default_behavior().derive_with_changes(name)
        previous = AsyncAerospikeBasePersister(cluster, behavior=compatible)
        incompatible = compatible.derive_with_changes(name, writes_retryable=settings)
        # An SDK session uses the passed behavior, not a fresh lookup by name.
        assert cluster.create_session(compatible).behavior is compatible
        assert previous._session.behavior is compatible
        with pytest.raises(AsyncAerospikePersistenceError, match=error):
            AsyncAerospikeBasePersister(cluster, behavior=incompatible)
    finally:
        await cluster.close()


async def test_root_behavior_is_explicit_under_config_default_override_and_hot_reload(
    tmp_path, monkeypatch
):
    config = tmp_path / "sdk-config.yaml"
    config.write_text(
        'version: "1.0.0"\n'
        "behaviors:\n"
        "  DEFAULT:\n"
        "    all_operations:\n"
        "      maximum_number_of_call_attempts: 9\n"
        "      delay_between_retries: 25ms\n"
    )
    monkeypatch.setenv("AEROSPIKE_SDK_CONFIG_URL", str(config))
    instance = await make_persister(unique_prefix("behavior-config"))
    try:
        write = instance._behavior.get_settings(OpKind.WRITE_NON_RETRYABLE, OpShape.POINT)
        read = instance._behavior.get_settings(OpKind.READ, OpShape.POINT)
        assert write.max_retries == 0
        assert write.send_key is False
        assert write.commit_level is CommitLevel.COMMIT_ALL
        assert read.max_retries == 2
        assert read.replica is Replica.MASTER

        config.write_text(
            'version: "1.0.0"\n'
            "behaviors:\n"
            "  DEFAULT:\n"
            "    all_operations:\n"
            "      maximum_number_of_call_attempts: 12\n"
            "      delay_between_retries: 50ms\n"
        )
        await asyncio.sleep(1.2)
        write = instance._behavior.get_settings(OpKind.WRITE_NON_RETRYABLE, OpShape.POINT)
        read = instance._behavior.get_settings(OpKind.READ, OpShape.POINT)
        assert write.max_retries == 0
        assert write.send_key is False
        assert write.commit_level is CommitLevel.COMMIT_ALL
        assert read.max_retries == 2
        assert read.replica is Replica.MASTER
    finally:
        await instance.cleanup()


async def test_fault_injection_blackholed_history_insert_reconciles():
    from tests.integrations.persisters.aerospike_tcp_gate import AerospikeTcpGate

    async with await AerospikeTcpGate.open("127.0.0.1", HOSTS[0][1]) as gate:
        instance = await make_persister(
            unique_prefix("fault-history"), hosts=[("127.0.0.1", gate.port)]
        )
        try:
            gate.set_mode("blackhole_responses")
            before = gate.client_data_messages

            async def restore_pass():
                await asyncio.sleep(0.05)
                gate.set_mode("pass")

            restorer = asyncio.create_task(restore_pass())
            await instance.save("pk", "app", 1, "pos", state.State({"x": 1}), "completed")
            await restorer
            assert gate.client_data_messages > before
            assert (await instance.load("pk", "app", 1))["state"].get_all() == {"x": 1}
        finally:
            await instance.cleanup()


async def test_fault_injection_blackholed_head_advance_reconciles(monkeypatch):
    from tests.integrations.persisters.aerospike_tcp_gate import AerospikeTcpGate

    async with await AerospikeTcpGate.open("127.0.0.1", HOSTS[0][1]) as gate:
        instance = await make_persister(
            unique_prefix("fault-head"), hosts=[("127.0.0.1", gate.port)]
        )
        try:
            original = instance._write_history

            async def blackhole_after_history(*args, **kwargs):
                result = await original(*args, **kwargs)
                gate.set_mode("blackhole_responses")
                return result

            monkeypatch.setattr(instance, "_write_history", blackhole_after_history)

            async def restore_pass():
                await asyncio.sleep(0.05)
                gate.set_mode("pass")

            restorer = asyncio.create_task(restore_pass())
            await instance.save("pk", "app", 1, "pos", state.State({"x": 1}), "completed")
            await restorer
            assert (await instance.load("pk", "app"))["sequence_id"] == 1
        finally:
            await instance.cleanup()


async def test_fault_injection_blackholed_membership_put_reconciles(monkeypatch):
    from tests.integrations.persisters.aerospike_tcp_gate import AerospikeTcpGate

    async with await AerospikeTcpGate.open("127.0.0.1", HOSTS[0][1]) as gate:
        instance = await make_persister(
            unique_prefix("fault-membership"), hosts=[("127.0.0.1", gate.port)]
        )
        try:
            original = instance._advance_head

            async def blackhole_after_head(*args, **kwargs):
                result = await original(*args, **kwargs)
                gate.set_mode("blackhole_responses")
                return result

            monkeypatch.setattr(instance, "_advance_head", blackhole_after_head)

            async def restore_pass():
                await asyncio.sleep(0.05)
                gate.set_mode("pass")

            restorer = asyncio.create_task(restore_pass())
            await instance.save("pk", "app", 1, "pos", state.State({"x": 1}), "completed")
            await restorer
            assert await instance.list_app_ids("pk") == ["app"]
        finally:
            await instance.cleanup()

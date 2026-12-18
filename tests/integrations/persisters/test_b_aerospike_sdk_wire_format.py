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

import json
import pickle
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

if sys.version_info < (3, 11):
    pytest.skip("The async Aerospike persister requires Python 3.11+", allow_module_level=True)

import aerospike_sdk
from aerospike_native import CommitLevel, Replica
from aerospike_sdk import Behavior
from aerospike_sdk.policy import OpKind, OpShape
from hypothesis import given
from hypothesis import strategies as st

from burr.integrations.persisters import b_aerospike as sync_persister
from burr.integrations.persisters import b_aerospike_sdk as async_persister
from burr.integrations.persisters.b_aerospike_sdk import (
    AsyncAerospikeBasePersister,
    AsyncAerospikePersistenceConsistencyError,
    AsyncAerospikePersistenceError,
    AsyncAerospikePersistenceSerializationError,
    AsyncAerospikePersistenceUncertainOutcomeError,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "aerospike_wire_format_v1.json"


class FakeCluster:
    def __init__(self):
        self.session = Mock()
        self.close_calls = 0

    def create_session(self, behavior):
        self.session.behavior = behavior
        return self.session

    async def close(self):
        self.close_calls += 1


def wire_persister(module, key_prefix="fixture-prefix"):
    cls = (
        module.AsyncAerospikeBasePersister
        if module is async_persister
        else module.AerospikeBasePersister
    )
    return (
        cls(client=None, key_prefix=key_prefix)
        if module is sync_persister
        else cls(FakeCluster(), key_prefix=key_prefix)
    )


@pytest.fixture(scope="module")
def fixture():
    return json.loads(FIXTURE_PATH.read_text())


@pytest.fixture
def async_wire():
    return wire_persister(async_persister)


def test_golden_canonical_json_vectors(async_wire, fixture):
    for vector in fixture["canonical_json"].values():
        assert async_wire._canonical_json(vector["input"]) == vector["expected"]


def test_golden_identity_and_key_vectors(async_wire, fixture):
    inputs = fixture["inputs"]
    prefix = inputs["key_prefix"]
    partition = inputs["partition_key"]
    app_id = inputs["app_id"]
    sequence_id = inputs["sequence_id"]
    page = inputs["overflow_page"]

    assert (
        async_wire._identity_history(prefix, partition, app_id, sequence_id)
        == fixture["identities"]["history"]
    )
    assert async_wire._identity_head(prefix, partition, app_id) == fixture["identities"]["head"]
    assert async_wire._identity_membership(prefix, partition) == fixture["identities"]["membership"]
    assert (
        async_wire._identity_membership_page(prefix, partition, page)
        == fixture["identities"]["membership_page"]
    )
    assert (
        async_wire._derive_history_key(prefix, partition, app_id, sequence_id)
        == fixture["keys"]["history"]
    )
    assert async_wire._derive_head_key(prefix, partition, app_id) == fixture["keys"]["head"]
    assert (
        async_wire._derive_membership_key(prefix, partition) == fixture["keys"]["membership_root"]
    )
    assert (
        async_wire._derive_membership_page_key(prefix, partition, page)
        == fixture["keys"]["membership_overflow_page"]
    )


def normalized_exception(name):
    return name.removeprefix("Async")


def assert_same_vector_outcome(sync_fn, async_fn, expected):
    def outcome(fn):
        try:
            return {"outcome": "ok", "value": fn()}
        except Exception as e:
            return {"outcome": "error", "exception": type(e).__name__, "message": str(e)}

    sync_outcome = outcome(sync_fn)
    async_outcome = outcome(async_fn)
    assert sync_outcome["outcome"] == expected["outcome"] == async_outcome["outcome"]
    if expected["outcome"] == "ok":
        async_value = (
            list(async_outcome["value"])
            if isinstance(async_outcome["value"], tuple)
            else async_outcome["value"]
        )
        sync_value = (
            list(sync_outcome["value"])
            if isinstance(sync_outcome["value"], tuple)
            else sync_outcome["value"]
        )
        assert async_value == expected["value"]
        assert sync_value == expected["value"]
    else:
        assert normalized_exception(async_outcome["exception"]) == expected["exception"]
        assert sync_outcome["exception"] == expected["exception"]
        assert async_outcome["message"] == expected["message"] == sync_outcome["message"]


def test_golden_validation_vectors(fixture):
    sp = wire_persister(sync_persister)
    ap = wire_persister(async_persister)
    validation = fixture["validation"]

    for vector in validation["sequence_ids"]:
        value = vector["input"]
        assert_same_vector_outcome(
            lambda: sp._validate_sequence_id(value),
            lambda: ap._validate_sequence_id(value),
            vector,
        )
    for vector in validation["tail_pages"]:
        value = vector["input"]
        assert_same_vector_outcome(
            lambda: sp._validate_tail_page(value),
            lambda: ap._validate_tail_page(value),
            vector,
        )
    for vector in validation["membership_maps"]:
        value = vector["input"]
        assert_same_vector_outcome(
            lambda: sp._validate_membership_map(value),
            lambda: ap._validate_membership_map(value),
            vector,
        )

    inputs = fixture["inputs"]
    partition = json.dumps(inputs["partition_key"], ensure_ascii=False)
    prefix = json.dumps(inputs["key_prefix"], ensure_ascii=False)
    app_id = inputs["app_id"]
    sequence_id = inputs["sequence_id"]
    for vector in validation["head_identities"]:
        value = vector["input"]
        assert_same_vector_outcome(
            lambda: sp._validate_head_identity(value, partition, prefix, app_id),
            lambda: ap._validate_head_identity(value, partition, prefix, app_id),
            vector,
        )
    for vector in validation["history_identities"]:
        value = vector["input"]
        assert_same_vector_outcome(
            lambda: sp._validate_history_identity(value, partition, prefix, app_id, sequence_id),
            lambda: ap._validate_history_identity(value, partition, prefix, app_id, sequence_id),
            vector,
        )
    for vector in validation["duplicate_content"]:
        assert_same_vector_outcome(
            lambda: sp._ensure_history_content_matches(vector["existing"], vector["requested"]),
            lambda: ap._ensure_history_content_matches(vector["existing"], vector["requested"]),
            vector,
        )


@given(
    key_prefix=st.one_of(st.none(), st.text(max_size=24)),
    partition=st.text(max_size=24),
    app_id=st.text(min_size=1, max_size=24),
    sequence_id=st.integers(min_value=-(2**63), max_value=2**63 - 1),
)
def test_differential_key_derivation(key_prefix, partition, app_id, sequence_id):
    sp = wire_persister(sync_persister, key_prefix)
    ap = wire_persister(async_persister, key_prefix)
    assert sp._canonical_json({"partition": partition, "app": app_id}) == ap._canonical_json(
        {"partition": partition, "app": app_id}
    )
    assert sp._derive_history_key(
        key_prefix, partition, app_id, sequence_id
    ) == ap._derive_history_key(key_prefix, partition, app_id, sequence_id)
    assert sp._derive_head_key(key_prefix, partition, app_id) == ap._derive_head_key(
        key_prefix, partition, app_id
    )
    assert sp._derive_membership_key(key_prefix, partition) == ap._derive_membership_key(
        key_prefix, partition
    )


@given(
    value=st.one_of(st.integers(), st.booleans(), st.floats(allow_nan=False), st.text(max_size=8))
)
def test_differential_sequence_validator_outcomes(value):
    sp = wire_persister(sync_persister)
    ap = wire_persister(async_persister)

    def outcome(p):
        try:
            p._validate_sequence_id(value)
            return "ok"
        except ValueError:
            return "error"

    assert outcome(sp) == outcome(ap)


def test_async_exception_taxonomy_is_independent_and_mirrored():
    assert issubclass(AsyncAerospikePersistenceConsistencyError, AsyncAerospikePersistenceError)
    assert issubclass(AsyncAerospikePersistenceSerializationError, AsyncAerospikePersistenceError)
    assert issubclass(AsyncAerospikePersistenceSerializationError, ValueError)
    assert issubclass(
        AsyncAerospikePersistenceUncertainOutcomeError, AsyncAerospikePersistenceError
    )
    assert AsyncAerospikePersistenceError is not sync_persister.AerospikePersistenceError
    assert not issubclass(AsyncAerospikePersistenceError, sync_persister.AerospikePersistenceError)
    assert not issubclass(sync_persister.AerospikePersistenceError, AsyncAerospikePersistenceError)
    assert (
        AsyncAerospikePersistenceError.__name__ != sync_persister.AerospikePersistenceError.__name__
    )


def test_default_behavior_is_explicit_and_does_not_grow_default_children():
    before = len(Behavior.DEFAULT.children)
    clusters = [FakeCluster() for _ in range(100)]
    persisters = [AsyncAerospikeBasePersister(cluster) for cluster in clusters]
    assert len(Behavior.DEFAULT.children) == before
    assert all(p._behavior is persisters[0]._behavior for p in persisters)

    behavior = persisters[0]._behavior
    write = behavior.get_settings(OpKind.WRITE_NON_RETRYABLE, OpShape.POINT)
    read = behavior.get_settings(OpKind.READ, OpShape.POINT)
    assert write.max_retries == 0
    assert write.send_key is False
    assert write.commit_level is CommitLevel.COMMIT_ALL
    assert read.max_retries == 2
    assert read.replica is Replica.MASTER


def test_injected_behavior_is_validated():
    bad = Behavior.DEFAULT.derive_with_changes(
        "burr-test-bad", reads=aerospike_sdk.policy.Settings(max_retries=0)
    )
    with pytest.raises(AsyncAerospikePersistenceError):
        AsyncAerospikeBasePersister(FakeCluster(), behavior=bad)


def test_pickling_is_rejected_with_actionable_error():
    with pytest.raises(TypeError, match="live asyncio Aerospike cluster"):
        pickle.dumps(AsyncAerospikeBasePersister(FakeCluster()))
    assert not hasattr(AsyncAerospikeBasePersister, "copy")


def test_client_config_keys_are_validated_before_connection():
    with pytest.raises(ValueError, match="Unknown aerospike-sdk client_config keys"):
        AsyncAerospikeBasePersister.from_values(client_config={"use_services_alternate": True})
    with pytest.raises(ValueError, match="username and password"):
        AsyncAerospikeBasePersister.from_values(client_config={"username": "u"})
    with pytest.raises(ValueError, match="TLS"):
        AsyncAerospikeBasePersister.from_values(client_config={"tls": "not-a-dict"})


def test_async_import_does_not_import_sync_module_or_legacy_client():
    code = (
        "import sys\n"
        "class Blocker:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'aerospike' or name.startswith('aerospike.'):\n"
        "            raise ImportError('blocked legacy aerospike')\n"
        "sys.meta_path.insert(0, Blocker()); "
        "import burr.integrations.persisters.b_aerospike_sdk; "
        "assert 'burr.integrations.persisters.b_aerospike' not in sys.modules; "
        "assert 'aerospike' not in sys.modules; print('ok')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=Path(__file__).parents[3], text=True, capture_output=True
    )
    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout


def test_sync_import_does_not_import_sdk():
    code = (
        "import sys\n"
        "class Blocker:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'aerospike_sdk' or name.startswith('aerospike_sdk.') or name == 'aerospike_native' or name.startswith('aerospike_native.'):\n"
        "            raise ImportError('blocked aerospike sdk')\n"
        "sys.meta_path.insert(0, Blocker()); "
        "import burr.integrations.persisters.b_aerospike; "
        "assert 'aerospike_sdk' not in sys.modules; "
        "assert 'aerospike_native' not in sys.modules; print('ok')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=Path(__file__).parents[3], text=True, capture_output=True
    )
    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout


def test_missing_sdk_raises_documented_plugin_import_error():
    code = (
        "import sys\n"
        "class Blocker:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'aerospike_sdk' or name.startswith('aerospike_sdk.') or name == 'aerospike_native' or name.startswith('aerospike_native.'):\n"
        "            raise ImportError('blocked aerospike sdk')\n"
        "sys.meta_path.insert(0, Blocker())\n"
        "try:\n"
        "    import burr.integrations.persisters.b_aerospike_sdk\n"
        "except ImportError as e:\n"
        "    print(e)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=Path(__file__).parents[3], text=True, capture_output=True
    )
    assert result.returncode == 0, result.stderr
    assert "Missing plugin aerospike-sdk" in result.stdout


def test_old_python_raises_documented_import_error_before_sdk_import():
    code = (
        "import sys\n"
        "try:\n"
        "    import pydantic\n"
        "except ImportError:\n"
        "    pass\n"
        "sys.version_info = (3, 10, 99)\n"
        "try:\n"
        "    import burr.integrations.persisters.b_aerospike_sdk\n"
        "except ImportError as e:\n"
        "    print(e)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=Path(__file__).parents[3], text=True, capture_output=True
    )
    assert result.returncode == 0, result.stderr
    assert "requires Python 3.11 or newer" in result.stdout

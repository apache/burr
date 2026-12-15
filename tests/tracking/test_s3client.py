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

import threading

import pytest

pytest.importorskip("boto3")

from burr.tracking.s3client import fire_and_forget


class TestFireAndForget:
    def test_non_blocking_does_not_wait_for_background_method(self):
        calls = []
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        class Dummy:
            non_blocking = True

            @fire_and_forget
            def upload(self, value):
                calls.append(value)
                entered.set()
                release.wait(timeout=2)
                finished.set()

        assert Dummy().upload("step_1") is None
        assert entered.wait(timeout=1)
        assert not finished.is_set()
        assert calls == ["step_1"]
        release.set()
        assert finished.wait(timeout=1)
        assert calls == ["step_1"]

    def test_blocking_runs_method_once_and_returns_result(self):
        calls = []
        caller = threading.get_ident()
        execution_threads = []

        class Dummy:
            non_blocking = False

            @fire_and_forget
            def upload(self, value):
                calls.append(value)
                execution_threads.append(threading.get_ident())
                return value.upper()

        assert Dummy().upload("step_1") == "STEP_1"
        assert calls == ["step_1"]
        assert execution_threads == [caller]

    def test_non_blocking_logs_and_swallows_exception(self, monkeypatch):
        done = threading.Event()
        logged = threading.Event()

        def record_exception(*args, **kwargs):
            logged.set()

        class Dummy:
            non_blocking = True

            @fire_and_forget
            def upload(self):
                done.set()
                raise RuntimeError("boom")

        monkeypatch.setattr("burr.tracking.s3client.logger.exception", record_exception)
        assert Dummy().upload() is None
        assert done.wait(timeout=1)
        assert logged.wait(timeout=1)


if __name__ == "__main__":
    pytest.main([__file__])

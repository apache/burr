#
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

"""End to end: an app tracked to S3 (moto) is indexed and served by the S3 tracking server."""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

pytest.importorskip("aiobotocore")
pytest.importorskip("tortoise")
moto_server = pytest.importorskip("moto.server")

import boto3  # noqa: E402

from burr.core import ApplicationBuilder, State, action  # noqa: E402
from burr.tracking.s3client import S3TrackingClient  # noqa: E402

BUCKET = "burr-e2e"
PROJECT = "e2e"

# Creates the server's tables, as ``aerich init-db`` does in a deployment
_INIT_SCHEMA = """
from tortoise import Tortoise, run_async
from burr.tracking.server.s3 import settings

async def init():
    await Tortoise.init(config=settings.TORTOISE_ORM)
    await Tortoise.generate_schemas()
    await Tortoise.close_connections()

run_async(init())
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@action(reads=["count"], writes=["count"])
def counter(state: State) -> State:
    return state.update(count=state["count"] + 1)


def _track_app(app_id: str, steps: int, endpoint_url: str) -> None:
    tracker = S3TrackingClient(project=PROJECT, bucket=BUCKET, endpoint_url=endpoint_url)
    app = (
        ApplicationBuilder()
        .with_actions(counter)
        .with_transitions(("counter", "counter"))
        .with_state(count=0)
        .with_entrypoint("counter")
        .with_tracker(tracker)
        .with_identifiers(app_id=app_id, partition_key="user")
        .build()
    )
    for _ in range(steps):
        app.step()
    tracker.log_queue.put(None)  # flushes the batch and ends the flush thread
    deadline = time.time() + 30
    while tracker.running and time.time() < deadline:
        time.sleep(0.05)
    assert not tracker.running, "the S3 tracker did not flush"


def _get(url: str):
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as e:
        return e.code, None


@pytest.fixture
def s3_endpoint(monkeypatch):
    server = moto_server.ThreadedMotoServer(ip_address="127.0.0.1", port=_free_port())
    server.start()
    endpoint = f"http://127.0.0.1:{server._port}"
    for name, value in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_ENDPOINT_URL": endpoint,
    }.items():
        monkeypatch.setenv(name, value)
    boto3.client("s3").create_bucket(Bucket=BUCKET)
    yield endpoint
    server.stop()


@pytest.fixture
def tracked_apps(s3_endpoint):
    _track_app("app-1", steps=3, endpoint_url=s3_endpoint)
    _track_app("app-2", steps=1, endpoint_url=s3_endpoint)


@pytest.fixture
def s3_server(tracked_apps, tmp_path):
    env = {
        **os.environ,
        "BURR_BACKEND_IMPL": "burr.tracking.server.s3.backend.SQLiteS3Backend",
        "BURR_S3_BUCKET": BUCKET,
        "BURR_LOAD_SNAPSHOT_ON_START": "false",
        "BURR_SERVER_ROOT": str(tmp_path),
        "BURR_SERVE_STATIC": "false",
    }
    subprocess.run([sys.executable, "-c", _INIT_SCHEMA], env=env, check=True, timeout=60)
    port = _free_port()
    log_path = tmp_path / "server.log"
    with open(log_path, "w") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "burr.tracking.server.run:app", "--port", str(port)],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            yield f"http://127.0.0.1:{port}", log_path
        finally:
            process.terminate()
            process.wait(timeout=30)


def _wait_for_apps(base_url: str, count: int):
    # The server indexes the bucket at startup, then requests are served
    status, body = None, None
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            status, body = _get(f"{base_url}/api/v0/{PROJECT}/__none__/apps")
        except (urllib.error.URLError, ConnectionError):
            time.sleep(0.5)
            continue
        if status != 200 or len(body["applications"]) >= count:
            break
        time.sleep(0.5)
    return status, body


def _steps(base_url: str, app_id: str):
    status, logs = _get(f"{base_url}/api/v0/{PROJECT}/{app_id}/user/apps")
    assert status == 200
    return [
        (step["step_start_log"]["action"], step["step_end_log"]["state"]["count"])
        for step in logs["steps"]
    ]


def test_s3_server_serves_apps_tracked_to_s3(s3_server):
    base_url, log_path = s3_server
    status, body = _wait_for_apps(base_url, 2)
    assert status == 200, log_path.read_text()
    assert sorted(a["app_id"] for a in body["applications"]) == ["app-1", "app-2"]

    status, projects = _get(f"{base_url}/api/v0/projects")
    assert status == 200
    assert [p["name"] for p in projects] == [PROJECT]

    assert sorted(_steps(base_url, "app-1"), key=lambda s: s[1]) == [
        ("counter", 1),
        ("counter", 2),
        ("counter", 3),
    ]
    assert _steps(base_url, "app-2") == [("counter", 1)]
    assert "Traceback" not in log_path.read_text()

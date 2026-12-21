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

from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "docs.yml"
FORK_GUARD = "head.repo.full_name == github.repository"


def _load():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    return workflow, workflow["jobs"]["docs"]["steps"]


def _uses(steps):
    return [s["uses"] for s in steps if "uses" in s]


def test_no_hasura_action():
    # hasura/comment-progress is not on the ASF allowlist; it made the workflow startup_failure.
    assert not [u for u in _uses(_load()[1]) if u.startswith("hasura/")]


def test_only_allowed_actions():
    # actions/* is always allowed; peaceiris/actions-gh-pages is on the ASF list.
    bad = [
        u
        for u in _uses(_load()[1])
        if not u.startswith(("actions/", "peaceiris/actions-gh-pages@"))
    ]
    assert not bad


def test_permissions_allow_preview_and_comment():
    perms = _load()[0]["permissions"]
    assert perms["pull-requests"] == "write"
    assert perms["contents"] == "write"
    # Needed by the preview step's Pages API lookup; without it the comment has no preview URL.
    assert perms["pages"] == "read"


def test_no_cname_written():
    # Writing CNAME to the gh-pages root would break the Pages custom domain.
    assert not [s for s in _load()[1] if "CNAME" in s.get("run", "")]


def test_deploy_and_comment_steps_only_on_same_repo_prs():
    steps = [
        s
        for s in _load()[1]
        if s.get("uses", "").startswith(("peaceiris/actions-gh-pages", "actions/github-script"))
    ]
    assert len(steps) == 2
    for step in steps:
        assert "pull_request" in step["if"] and FORK_GUARD in step["if"]


def test_comment_step_uses_deploy_preview_marker():
    scripts = [
        s["with"]["script"]
        for s in _load()[1]
        if s.get("uses", "").startswith("actions/github-script")
    ]
    assert len(scripts) == 1
    assert "<!-- deploy-preview: do not delete/edit this line -->" in scripts[0]

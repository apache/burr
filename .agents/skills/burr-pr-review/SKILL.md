---
name: burr-pr-review
description: Review an Apache Burr pull request end-to-end - fetch the PR, check it out locally, run lint and tests, evaluate vendor neutrality, code style, placement, test coverage, and documentation, then produce a mergeability verdict with ready-to-post GitHub review comments. Use when asked to review a Burr PR.
---
<!--
     Licensed to the Apache Software Foundation (ASF) under one
     or more contributor license agreements.  See the NOTICE file
     distributed with this work for additional information
     regarding copyright ownership.  The ASF licenses this file
     to you under the Apache License, Version 2.0 (the
     "License"); you may not use this file except in compliance
     with the License.  You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

     Unless required by applicable law or agreed to in writing,
     software distributed under the License is distributed on an
     "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
     KIND, either express or implied.  See the License for the
     specific language governing permissions and limitations
     under the License.
-->

# Burr PR Review

Review a Burr PR from the apache/burr repository.

The PR number is provided in the request. Ask for a positive PR number if
missing or invalid.

## Instructions

1. **Fetch the PR details** using `gh pr view <PR> --repo apache/burr --json title,body,author,files,additions,deletions,baseRefName,headRefName` and `gh pr diff <PR> --repo apache/burr` to get the full diff. Also fetch PR comments with `gh api repos/apache/burr/pulls/<PR>/comments` and review comments with `gh api repos/apache/burr/pulls/<PR>/reviews`.

2. **Fetch and test the PR locally.**
   - Record the current branch so you can return to it later.
   - Fetch the PR branch: `gh pr checkout <PR> --repo apache/burr`
   - Install the project in dev mode if not already: `pip install -e ".[tests]"` (or use the existing venv)
   - Run linting/formatting checks on changed files:
     - `black --check --line-length 100 <changed_files>`
     - `isort --check <changed_files>`
     - `flake8 <changed_files>`
   - Identify and run the relevant tests:
     - If the PR modifies files in `burr/`, find corresponding tests in `tests/` (the test directory mirrors source structure, e.g., `burr/core/action.py` -> `tests/core/test_action.py`)
     - If the PR adds new test files, run those directly
     - Run with: `pytest <test_files> -v --tb=short`
     - Note: the project uses `asyncio_mode=auto` for async test support
   - If tests fail, note the failures in the review. If tests pass, confirm that.
   - If the PR touches integration-specific code (`burr/integrations/`), check if extra dependencies are needed and note that.

3. **Understand the change context.** For each file changed, read the full current file in the repo to understand the surrounding code style, patterns, and conventions. Do not review the diff in isolation — understand where it lives.

4. **Perform the review across these dimensions:**

### (1) Vendor Neutrality
- Burr is an Apache-licensed project. Check that the PR does not introduce vendor-specific lock-in, branding, or dependencies that favor one company/cloud/tool over others.
- **Critical**: `burr/core/` must have ZERO direct dependencies. Any new import of an external package in core is a red flag.
- Integrations must go in `burr/integrations/` and must be optional (guarded imports, listed in optional dependencies in `pyproject.toml`).
- Flag any references to specific commercial products that should be abstracted or made pluggable.
- Check that no telemetry or phone-home code is introduced (per ASF policy).

### (2) Code Style Consistency
- Compare the PR's code style against the existing codebase: naming conventions, docstring style, type annotations, import ordering, module organization.
- Burr uses: **black** (100-char line limit), **isort**, **flake8** via pre-commit hooks.
- Check for consistency with Burr's patterns (e.g., action decorators, state management, graph building, lifecycle hooks).
- All new files must include the Apache License 2.0 header.
- New functions must have docstrings with description, inputs, and expected output.
- Python 3.10+ compatibility is required — flag any usage of syntax or stdlib APIs only available in newer versions.

### (3) Right Place for the Change
- Is this change in the correct module/package? Burr's structure:
  - `burr/core/` — core framework (action, application, graph, state, persistence)
  - `burr/integrations/` — third-party integrations (pydantic, hamilton, haystack, ray, opentelemetry, etc.)
  - `burr/lifecycle/` — lifecycle management hooks
  - `burr/tracking/` — telemetry and UI server
  - `burr/cli/` — command-line interface
  - `burr/common/` — shared utilities
  - `burr/visibility/` — tracing and visibility
  - `burr/testing/` — testing utilities
- Does it duplicate functionality that already exists elsewhere?
- Does it follow Burr's architecture (e.g., separation of state machine definition from execution)?
- Is the scope limited to a single goal (no scope creep)?

### (4) Test Coverage
- Are there tests for the new/changed functionality?
- Do the tests cover edge cases, error paths, and the happy path?
- Are integration points tested?
- Flag any untested code paths.
- Tests should be in `tests/` mirroring the source structure.

### (5) Test Conciseness
- Are the tests focused and minimal? No unnecessary setup, no over-mocking, no redundant assertions?
- Do test names clearly describe what they test?
- Could any tests be simplified or combined without losing coverage?
- Good use of pytest fixtures and `@pytest.mark.parametrize`?

### (6) Documentation & Examples
- If the PR adds new functionality, is there corresponding documentation in `docs/`?
- Should any existing docs be updated to reflect this change?
- Are there examples (in `examples/`) that should be added or updated?
- Check if docstrings are present and accurate for public APIs.
- Verify the PR checklist from `.github/PULL_REQUEST_TEMPLATE.md`:
  - PR has an informative and human-readable title
  - Changes are limited to a single goal
  - Code passed pre-commit checks
  - Any change in functionality is tested
  - New functions are documented
  - Project documentation has been updated if adding/changing functionality

5. **Produce the final assessment:**

### (7) Mergeability Verdict
Classify the PR into one of three categories:
- **Ready to merge**: No blocking issues, at most minor nits.
- **Needs a few items**: Small number of concrete, actionable items before merge.
- **Needs significant work**: Fundamental issues with approach, coverage, or design.

Explain the reasoning clearly.

### (8) Draft Review Responses
Draft GitHub review comments I can post. Format them as:

**Overall Review Comment:**
> [A summary comment for the PR review]

**Inline Comments** (if applicable):
For each specific issue, provide:
- File and line reference
- The comment text
- Whether it's a blocking issue, suggestion, or nit

Keep the tone constructive, respectful, and specific. Provide concrete suggestions for fixes rather than vague criticism. Acknowledge what the PR does well.

### (9) Local Test Results
Include a summary of:
- Which tests were run and their pass/fail status
- Any black/isort/flake8 linting or formatting issues found
- Any import or dependency issues encountered

6. **Write the review to a file.** Save the complete review to `/tmp/burr-pr-reviews/pr-<PR>.md`. The file should contain:
   - Repository: `apache/burr`
   - PR number
   - PR title, author, and link
   - Each review dimension with findings
   - The mergeability verdict
   - Local test results summary
   - The draft review comments (overall + inline), clearly formatted so they can be copy/pasted directly into GitHub

   Tell the user the file path so they can open and review it. Also print a brief summary to the conversation (verdict + top 3 issues), but keep the detailed review in the file.

   Remind the user they can run the `burr-publish-pr-review` skill on the saved review file to refine and publish it to GitHub.

7. **Clean up.** After the review is complete, switch back to the branch recorded in step 2 (e.g., `git checkout main`). Do NOT leave the repo on the PR branch.

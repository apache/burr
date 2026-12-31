---
name: burr-publish-pr-review
description: Publish a previously generated PR review to GitHub - refine the verdict, overall comment, and inline comments with the user, then post the review via the GitHub API. Use after running burr-pr-review when the user wants to post the review.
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

# Publish PR Review

Publish a PR review from a previously generated review file.

The request supplies either:
- A path to a review file (e.g., `/tmp/burr-pr-reviews/pr-123.md`)
- A PR number, in which case look for the file at `/tmp/burr-pr-reviews/pr-<number>.md`

## Instructions

1. **Load the review.** Read the review file. If the file doesn't exist, tell the user and stop.

2. **Identify the repo and PR.** Extract the repository (org/repo) and PR number from the review file content. If not found, ask the user.

3. **Present the review for refinement.** Show the user:
   - The **mergeability verdict**
   - The **overall review comment** (the summary that would be posted)
   - A numbered list of all **inline comments** with file, line, and text

   Then ask: "Which items would you like to edit, remove, or add? You can refer to inline comments by number. Type 'publish' when ready."

4. **Iterate on feedback.** Based on user input:
   - **Edit**: User says e.g. "change #3 to say X" or "soften #2" — update that comment accordingly
   - **Remove**: User says e.g. "drop #4" — remove it from the list
   - **Add**: User says e.g. "add a comment on file.py line 42 about X" — add it to the list
   - **Change verdict**: User says e.g. "change verdict to needs a few items" — update it
   - **Rewrite overall**: User says e.g. "rewrite the summary to focus on X" — update the overall comment

   After each round of changes, show the updated review and ask again. Keep iterating until the user says "publish" or equivalent.

5. **Publish the review to GitHub.** When the user confirms:
   - Determine the review action based on the verdict:
     - "Ready to merge" -> APPROVE
     - "Needs a few items" -> COMMENT
     - "Needs significant work" -> REQUEST_CHANGES
   - Confirm the action with the user: "This will post as [APPROVE/COMMENT/REQUEST_CHANGES] on <org/repo>#<number>. Proceed?"
   - Post the overall review using:
     ```
     gh api repos/<org>/<repo>/pulls/<number>/reviews \
       -f body="<overall comment>" \
       -f event="<APPROVE|COMMENT|REQUEST_CHANGES>"
     ```
   - For inline comments, post each as a PR review comment:
     ```
     gh api repos/<org>/<repo>/pulls/<number>/comments \
       -f body="<comment text>" \
       -f path="<file path>" \
       -F line=<line number> \
       -f commit_id="$(gh pr view <number> --repo <org>/<repo> --json headRefOid -q .headRefOid)"
     ```
   - If any comment fails to post (e.g., line number out of range), report the failure and continue with the rest.

6. **Save the final version.** Overwrite the review file with the published version, adding a "Published: <timestamp>" line at the top.

7. **Report.** Show the user what was posted: how many comments, the review type, and the PR URL.

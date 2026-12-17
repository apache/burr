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

import os
import subprocess
import sys
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, List

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DOCS_DIR = REPOSITORY_ROOT / "docs"
RECIPES_DIR = DOCS_DIR / "recipes"


@dataclass(frozen=True)
class LiteralInclude:
    rst_file: Path
    line: int
    target: str
    options: dict

    @property
    def label(self) -> str:
        relative = self.rst_file.relative_to(DOCS_DIR).as_posix()
        return f"{relative}:{self.line}"

    @property
    def resolved_target(self) -> Path:
        return (self.rst_file.parent / self.target).resolve()


# Minimal parser for the RST literalinclude subset used by the docs: a
# single-line directive followed by indented ":option: value" lines.
def _iter_literal_includes(rst_file: Path) -> Iterator[LiteralInclude]:
    lines = rst_file.read_text(encoding="utf-8").splitlines()
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if not stripped.startswith(".. literalinclude::"):
            index += 1
            continue
        target = stripped.split("::", 1)[1].strip()
        options = {}
        option_index = index + 1
        while option_index < len(lines):
            option_line = lines[option_index].strip()
            if not option_line.startswith(":"):
                break
            key, _, value = option_line[1:].partition(":")
            options[key.strip()] = value.strip()
            option_index += 1
        yield LiteralInclude(rst_file=rst_file, line=index + 1, target=target, options=options)
        index = option_index


def _references_recipes(include: LiteralInclude) -> bool:
    try:
        include.resolved_target.relative_to(RECIPES_DIR.resolve())
        return True
    except ValueError:
        return "recipes" in include.target.replace("\\", "/")


def _discover_recipes() -> List[Path]:
    if not RECIPES_DIR.is_dir():
        return []
    return sorted(path for path in RECIPES_DIR.glob("*.py") if not path.name.startswith("_"))


def _discover_literal_includes() -> List[LiteralInclude]:
    includes: List[LiteralInclude] = []
    if DOCS_DIR.is_dir():
        for rst_file in sorted(DOCS_DIR.rglob("*.rst")):
            includes.extend(_iter_literal_includes(rst_file))
    return includes


RECIPES = _discover_recipes()
RECIPE_INCLUDES = [
    include for include in _discover_literal_includes() if _references_recipes(include)
]
EXPECTED_RECIPE_INCLUDES = {
    (
        "concepts/state.rst",
        "recipes/state.py",
        "# docs:start:manipulate-state",
        "# docs:end:manipulate-state",
    ),
    (
        "concepts/state.rst",
        "recipes/state.py",
        "# docs:start:read-state",
        "# docs:end:read-state",
    ),
}
SUBPROCESS_TIMEOUT_SECONDS = 60


def _include_id(include: LiteralInclude) -> str:
    return include.label.replace(":", "-L")


def _run_script(script: Path, cwd: Path) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    python_path = env.get("PYTHONPATH")
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(REPOSITORY_ROOT), python_path) if part
    )
    return subprocess.run(
        [sys.executable, str(script)],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
    )


def _include_signature(include: LiteralInclude) -> tuple:
    return (
        include.rst_file.relative_to(DOCS_DIR).as_posix(),
        include.resolved_target.relative_to(DOCS_DIR.resolve()).as_posix(),
        include.options.get("start-after"),
        include.options.get("end-before"),
    )


def _extract_marked_block(source: str, start_marker: str, end_marker: str) -> str:
    lines = source.splitlines()
    start_lines = [i for i, line in enumerate(lines) if line.strip() == start_marker]
    end_lines = [i for i, line in enumerate(lines) if line.strip() == end_marker]
    assert len(start_lines) == 1, (
        f"expected exactly one line matching start marker {start_marker!r}, "
        f"found {len(start_lines)}"
    )
    assert len(end_lines) == 1, (
        f"expected exactly one line matching end marker {end_marker!r}, " f"found {len(end_lines)}"
    )
    start_index = start_lines[0]
    end_index = end_lines[0]
    assert (
        start_index < end_index
    ), f"start marker {start_marker!r} must appear before end marker {end_marker!r}"
    block = "\n".join(lines[start_index + 1 : end_index]).strip()
    assert block, f"no content between {start_marker!r} and {end_marker!r}"
    return textwrap.dedent(block) + "\n"


def test_recipes_directory_contains_examples() -> None:
    assert RECIPES_DIR.is_dir(), f"recipe directory {RECIPES_DIR} does not exist"
    assert RECIPES, f"no executable recipes found in {RECIPES_DIR}"


def test_docs_include_recipe_blocks() -> None:
    assert RECIPE_INCLUDES, (
        "no literalinclude directives referencing docs/recipes were found; "
        "the docs should include at least one executable recipe block"
    )


def test_expected_recipe_blocks_are_documented() -> None:
    signatures = [_include_signature(include) for include in RECIPE_INCLUDES]
    for expected in sorted(EXPECTED_RECIPE_INCLUDES):
        matches = signatures.count(expected)
        assert matches == 1, f"expected literalinclude {expected} exactly once, found {matches}"


@pytest.mark.parametrize("recipe", RECIPES, ids=lambda path: path.stem)
def test_recipe_runs_in_isolation(recipe: Path, tmp_path: Path) -> None:
    result = _run_script(recipe, tmp_path)
    assert result.returncode == 0, f"{recipe} failed:\n{result.stdout}{result.stderr}"


@pytest.mark.parametrize("include", RECIPE_INCLUDES, ids=_include_id)
def test_literalinclude_target_exists(include: LiteralInclude) -> None:
    target = include.resolved_target
    assert target.is_file(), (
        f"{include.label} references missing file {include.target!r} " f"(resolved to {target})"
    )


@pytest.mark.parametrize("include", RECIPE_INCLUDES, ids=_include_id)
def test_displayed_block_runs_in_isolation(include: LiteralInclude, tmp_path: Path) -> None:
    target = include.resolved_target
    assert target.is_file(), (
        f"{include.label} references missing file {include.target!r} " f"(resolved to {target})"
    )
    recipes_dir = RECIPES_DIR.resolve()
    assert target.is_relative_to(
        recipes_dir
    ), f"{include.label} must reference a recipe under {recipes_dir}, got {target}"
    start_marker = include.options.get("start-after")
    end_marker = include.options.get("end-before")
    assert (
        start_marker and end_marker
    ), f"{include.label} must set :start-after: and :end-before: markers"
    source = target.read_text(encoding="utf-8")
    script = tmp_path / f"{target.stem}_displayed_block.py"
    script.write_text(_extract_marked_block(source, start_marker, end_marker), encoding="utf-8")
    result = _run_script(script, tmp_path)
    assert result.returncode == 0, (
        f"displayed block from {include.label} failed when run on its own:\n"
        f"{result.stdout}{result.stderr}"
    )

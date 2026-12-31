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

import logging
import pathlib

import graphviz
import pytest

from burr.core import ApplicationBuilder
from burr.core.graph import GraphBuilder

from tests.core.test_graph import PassedInAction


@pytest.fixture
def base_counter_action():
    yield PassedInAction(
        reads=["count"],
        writes=["count"],
        fn=lambda state: {"count": state.get("count", 0) + 1},
        update_fn=lambda result, state: state.update(**result),
        inputs=[],
    )


@pytest.fixture
def graph(base_counter_action):
    yield (
        GraphBuilder()
        .with_actions(counter=base_counter_action)
        .with_transitions(("counter", "counter"))
        .build()
    )


@pytest.mark.parametrize(
    "filename, write_dot", [("app", False), ("app.png", False), ("app", True), ("app.png", True)]
)
def test_visualize_dot_output(graph, tmp_path: pathlib.Path, filename: str, write_dot: bool):
    """Handle file generation with `graph.Digraph` `.render()` and `.pipe()`"""
    output_file_path = f"{tmp_path}/{filename}"

    graph.visualize(
        output_file_path=output_file_path,
        write_dot=write_dot,
    )

    # assert pathlib.Path(tmp_path, "app.png").exists()
    assert pathlib.Path(tmp_path, "app").exists() == write_dot


def test_visualize_no_dot_output(graph, tmp_path: pathlib.Path):
    """Check that no dot file is generated when output_file_path=None"""
    dot_file_path = tmp_path / "dag"

    graph.visualize(output_file_path=None)

    assert not dot_file_path.exists()


@pytest.mark.parametrize(
    "filename, write_dot, expected_format",
    [("app", False, "svg"), ("app", True, "svg"), ("app.png", False, "png")],
)
def test_visualize_format_kwarg_sets_output_format(
    graph,
    tmp_path: pathlib.Path,
    monkeypatch,
    filename: str,
    write_dot: bool,
    expected_format: str,
):
    """With no suffix on the path, the `format` engine kwarg picks the output format.
    A suffix on the path still wins."""
    formats = []

    def fake_pipe(self, format=None, **kwargs):
        formats.append(format)
        return b""

    def fake_render(self, filename=None, format=None, **kwargs):
        formats.append(format)

    # Stand in for the `dot` binary; only the format Burr asks for matters here.
    monkeypatch.setattr(graphviz.Digraph, "pipe", fake_pipe)
    monkeypatch.setattr(graphviz.Digraph, "render", fake_render)
    app = ApplicationBuilder().with_graph(graph).with_entrypoint("counter").build()

    app.visualize(output_file_path=tmp_path / filename, format="svg", write_dot=write_dot)

    assert formats == [expected_format]


@pytest.mark.parametrize(
    "reads, writes, expected_label",
    [
        ([], [], "label=counter"),
        (["count"], [], r"counter\lreads:\l  count\l"),
        ([], ["count"], r"counter\lwrites:\l  count\l"),
        (
            ["count", "user_input"],
            ["count"],
            r"counter\lreads:\l  count\l  user_input\lwrites:\l  count\l",
        ),
    ],
)
def test_visualize_include_state_multiline_label(reads: list, writes: list, expected_label: str):
    """Reads and writes should each be displayed on their own line (issue #402)"""
    action = PassedInAction(
        reads=reads,
        writes=writes,
        fn=lambda state: {"count": state.get("count", 0) + 1},
        update_fn=lambda result, state: state.update(**result),
        inputs=[],
    )
    graph = (
        GraphBuilder().with_actions(counter=action).with_transitions(("counter", "counter")).build()
    )

    digraph = graph.visualize(include_state=True)

    assert expected_label in digraph.source


def test_visualize_engine_kwargs_attr_dicts(graph):
    """Attribute dicts passed through ``engine_kwargs`` reach the graphviz.Digraph,
    including ones (like ``edge_attr``) that have no Burr default to merge into."""
    digraph = graph.visualize(
        graph_attr={"rankdir": "LR"},
        node_attr={"fontname": "Courier"},
        edge_attr={"color": "red"},
    )

    assert digraph.graph_attr["rankdir"] == "LR"
    assert digraph.graph_attr["ranksep"] == "0.4"  # Burr default is kept
    assert digraph.node_attr["fontname"] == "Courier"
    assert digraph.node_attr["fillcolor"] == "#b4d8e4"  # Burr default is kept
    assert digraph.edge_attr == {"color": "red"}


def test_application_visualize_edge_attr(graph):
    """``Application.visualize`` is the path users call; it forwards ``edge_attr``."""
    app = ApplicationBuilder().with_graph(graph).with_entrypoint("counter").build()

    digraph = app.visualize(edge_attr={"color": "red"})

    assert digraph.edge_attr == {"color": "red"}
    assert digraph.graph_attr["rankdir"] == "TB"  # Burr default is kept


def test_visualize_none_attr_keeps_defaults(graph):
    """Passing ``graph_attr=None`` behaves like not passing it."""
    digraph = graph.visualize(graph_attr=None, node_attr=None, edge_attr=None)

    assert digraph.graph_attr["rankdir"] == "TB"
    assert digraph.node_attr["fillcolor"] == "#b4d8e4"
    assert digraph.edge_attr == {}


def test_visualize_format_suffix_mismatch_warns_and_syncs(graph, tmp_path, caplog, monkeypatch):
    """Suffix wins over a conflicting `format`, with a warning, and the
    returned Digraph matches the file that was written."""
    monkeypatch.setattr("graphviz.Digraph.pipe", lambda self, format=None: b"")
    with caplog.at_level(logging.WARNING, logger="burr.core.graph"):
        digraph = graph.visualize(
            output_file_path=f"{tmp_path}/app.png",
            format="svg",
        )

    assert "suffix takes priority" in caplog.text
    assert digraph.format == "png"
    assert pathlib.Path(tmp_path, "app.png").exists()


def test_visualize_format_matching_suffix_no_warning(graph, tmp_path, caplog, monkeypatch):
    monkeypatch.setattr("graphviz.Digraph.pipe", lambda self, format=None: b"")
    with caplog.at_level(logging.WARNING, logger="burr.core.graph"):
        digraph = graph.visualize(
            output_file_path=f"{tmp_path}/app.png",
            format="png",
        )

    assert "suffix takes priority" not in caplog.text
    assert digraph.format == "png"


def test_visualize_format_without_output_path_kept(graph, caplog):
    with caplog.at_level(logging.WARNING, logger="burr.core.graph"):
        digraph = graph.visualize(format="svg")

    assert "suffix takes priority" not in caplog.text
    assert digraph.format == "svg"


def test_visualize_uppercase_suffix(graph, tmp_path, monkeypatch):
    """An uppercase suffix like `.PNG` renders as lowercase `png`;
    graphviz only recognizes the lowercase format name."""
    seen = {}

    def fake_pipe(self, format=None):
        seen["format"] = format
        return b""

    monkeypatch.setattr("graphviz.Digraph.pipe", fake_pipe)
    graph.visualize(output_file_path=f"{tmp_path}/app.PNG")

    assert seen["format"] == "png"
    assert pathlib.Path(tmp_path, "app.png").exists()


def test_visualize_uppercase_format_suffixless_path(graph, tmp_path, monkeypatch):
    """An uppercase `format=` on a suffix-less path renders lowercase,
    like an uppercase suffix does."""
    seen = {}

    def fake_pipe(self, format=None):
        seen["format"] = format
        return b""

    monkeypatch.setattr("graphviz.Digraph.pipe", fake_pipe)
    digraph = graph.visualize(output_file_path=f"{tmp_path}/app", format="SVG")

    assert seen["format"] == "svg"
    assert digraph.format == "svg"
    assert pathlib.Path(tmp_path, "app.svg").exists()

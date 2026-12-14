..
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


.. _tracking:

=============
Tracking Burr
=============

.. note::

    Burr's telemetry system is built in and easy to integrate. It allows you to understand
    the flow of your application, and watch it make decisions in real time. You can run it
    with sample projects by running ``burr`` in the terminal after ``pip install "apache-burr[start]"``.

Burr comes with a telemetry system that allows tracking a variety of information for debugging,
both in development and production.

The data model for tracking is simple:

1. **Projects** are the top-level grouping of data (the first page). This is specified in the constructor for the
   :py:meth:`with_tracker <burr.core.application.ApplicationBuilder.with_tracker>`, as the only required argument.
2. **Applications** get logged to projects. An application would be considered similar to a "trace" in distributed
   tracing systems. This is (optionally) specified as the ``app_id`` argument for the :py:meth:`with_tracker <burr.core.application.ApplicationBuilder.with_tracker>`
   method. A single ``application`` has shared state path across all its steps.
3. **Steps** are the individual steps that are executed in the state machine. The Burr UI will show the state of the
   state machine at the time of the step execution, as well as the input to and results of the step.

.. _trackingclientref:

---------------
Tracking Client
---------------

When you use :py:meth:`with_tracker <burr.core.application.ApplicationBuilder.with_tracker>`, you add a tracker to Burr.
This is a lifecycle hook that does the following:

#. Logs the static representation of the state machine
#. Logs any information before/after step execution, including
    - The step name
    - The step input
    - The state at time of execution
    - The timestamps

This currently defaults to (and only supports) the :py:class:`LocalTrackingClient <burr.tracking.LocalTrackingClient>` class, which
writes to a local file system, although we will be making it pluggable in the future. It will, by default, write to the directory
``~/.burr``.

Debugging via Reloading Prior State
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
Because the tracking client writes to the file system, you can reload the state of the state machine at any time. This is
useful for debugging, because you can quickly recreate the issue by running the state machine with the same point in time.

To do so, you'd use the classmethod _load()_ on the :py:class:`LocalTrackingClient <burr.tracking.LocalTrackingClient>`.

For example, to debug your Burr Application, you'd have some control flow like this using the `.initialize_from(...)` and `fork_from_*` functionality:

.. code-block:: python

    from burr.tracking import LocalTrackingClient

    prior_app_id = ... # some value
    sequence_id = ... # None or some prior step
    partition_key = "SOME_VALUE" # use None if not using a partition key

    project_name = "PROJECT_NAME"
    tracker = LocalTrackingClient(project=project_name)
    app = (
        ApplicationBuilder()
        .with_graph(base_graph) # your graph
        .initialize_from(
            tracker, # local tracker above
            resume_at_next_action=True,
            default_state={}, # your default state
            default_entrypoint="SOME_DEFAULT", # your default entry point
            fork_from_app_id=prior_app_id,
            fork_from_sequence_id=sequence_id,
            fork_from_partition_key=partition_key
        )
        .with_tracker(tracker)  # tracking + checkpointing in one line.
        .build()
    )

.. _tracking-tags:

Tagging applications
^^^^^^^^^^^^^^^^^^^^

Tag an application so you can find it later, for example by environment or prompt version:

.. code-block:: python

    app = (
        ApplicationBuilder()
        .with_graph(base_graph) # your graph
        .with_entrypoint("SOME_ENTRYPOINT")
        .with_tags({"env": "prod", "prompt": "v3"})
        .with_tracker("local", project="support-bot")
        .build()
    )

Tag names and values are strings. A name has no ``:`` or ``*``, and a value has no ``*``. These tag
the whole application, unlike :ref:`action tags <actions>` (``@action(..., tags=[...])``), which
group actions within its graph. An application has at most 64 tags per build, with names of at most
128 characters and values of at most 512.

Stored tags are only ever added to. When you build an application again with the same ``app_id``
(for example, to resume it), its new tags are added to the stored ones. If a tag gets a new value,
the application then has both values, so a name maps to a list of values: ``{"env": ["dev",
"prod"]}``. Building the application without a tag, or without any tags, keeps the stored ones.

Sub-applications that :ref:`parallelism <parallelism>` launches (``MapStates``, ``MapActions``,
``MapActionsAndStates`` and ``map_reduce_action``) inherit their parent's tags, like the tracker.
Override ``sub_application_tags()`` on the action to return ``None`` (no tags) or other tags
instead. With the task-level API, pass ``tags=context.tags`` to a ``SubGraphTask`` to inherit
them. Applications forked from another one, or built by hand inside a step, don't inherit tags,
and an action can read its application's tags from ``__context.tags``.

The Burr UI shows each tag value in the app list, and clicking one lists only the apps with it. The
REST API (``?tag=...``, repeatable) and the MCP endpoint's ``list_apps`` (``tags=[...]``) take
filters, and an app is listed if it matches all of them:

- ``env:prod``: the app has the value ``prod`` for ``env``.
- ``env:*``: the app has some value for ``env``.
- ``prompt:v3*``: the app has a value for ``prompt`` that starts with ``v3``.

Matching is case-sensitive. A ``*`` anywhere else is an error, and so is filtering on the same name
twice. If a tag has several values, a filter matches if any of them does.

The local tracker appends the tags to ``tags.jsonl`` in the application's directory, one line per
tag and build.

The S3 tracker writes each build's tags into the ``metadata.json`` it uploads, and the S3 tracking
server indexes them, so tags and tag filters work the same with either. Tags written by an S3
tracker are visible once the server has indexed that file.

---------------
Tracking Server
---------------

The tracking server (now) is meant for visualizing the state machine and the steps that have been executed. You can
run it with the following command:

.. code-block:: bash

    burr

This will start a server on port 7241, and open up a browser window with the UI for you to explore.


Launch Burr UI from a notebook
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

You can launch the Burr UI from a notebook or Google Colab using the ``%burr_ui`` "IPython magic".
This will show the Burr UI web app in an iframe below the cell. Pass ``--no-iframe`` to print its URL
instead (see :ref:`ui-notebook` for all options).

.. code-block:: python

    # in one cell - show the UI inline:
    %load_ext burr.integrations.notebook
    %burr_ui

    # or print the URL instead of embedding the UI:
    %burr_ui --no-iframe
    # → "Burr UI: http://127.0.0.1:7241"

.. code-block:: python

    # But you need to expose the port to the browser:
    from google.colab import output
    output.serve_kernel_port_as_window(7241) # this will open a new window
    output.serve_kernel_port_as_iframe(7241) # this will inline in an iframe

---------------------------------------------
Mount Burr UI inside an existing FastAPI app
---------------------------------------------

You can embed the Burr UI inside an existing FastAPI application using the
``mount_burr_ui`` helper.

Example:

.. code-block:: python

    from fastapi import FastAPI
    from burr.tracking.server.run import mount_burr_ui

    app = FastAPI()

    # Mount Burr UI under /burr
    mount_burr_ui(app, path="/burr")

This allows you to run the Burr tracking UI alongside your own FastAPI
application in the same server process.

.. _tracking-mcp:

------------
MCP endpoint
------------

The tracking server can also serve its data to coding assistants (Claude Code, Cursor, ...) and
scripts over the `Model Context Protocol <https://modelcontextprotocol.io>`_. The endpoint is off
by default. Install the ``mcp`` extra and turn it on when you start the server:

.. code-block:: bash

    pip install "apache-burr[mcp]"
    BURR_MCP_ENABLED=true burr   # UI at http://localhost:7241, MCP at http://localhost:7241/mcp
    claude mcp add --transport http burr http://localhost:7241/mcp

For Cursor, add ``{"mcpServers": {"burr": {"url": "http://localhost:7241/mcp"}}}`` to its MCP
settings. To serve only the API and MCP, without the browser UI, run
``BURR_MCP_ENABLED=true BURR_SERVE_STATIC=false burr --no-open``.

The tools read from the same backend as the UI:

.. list-table::
   :header-rows: 1

   * - Group
     - Tool
     - What it returns
   * - ``inspect`` (default)
     - ``list_projects``, ``list_apps``
     - Projects and apps (runs), most recently written first. ``list_apps`` can filter by
       :ref:`tags <tracking-tags>`.
   * -
     - ``get_app``
     - The graph and one line per step (the last 50 by default), no state
   * -
     - ``get_step``
     - A step's inputs, result, exception and the state after it
   * -
     - ``diff_state``, ``key_history``
     - What changed between two steps, and the steps where one state key changed
   * -
     - ``export_test_case``
     - A ``burr-test-case`` fixture for a step, which ``burr.testing`` loads
   * - ``annotate`` (opt-in)
     - ``annotate_step``, ``list_annotations``
     - Notes on steps, shown in the UI. Needs a backend with annotations (the local one).

By default the tools return small results, so a large app does not flood the assistant's
context. Nothing is out of reach: step lists and key histories take ``start``/``limit``, and
values longer than 2,000 characters come back as a preview plus their size unless the caller
passes ``max_chars=None``.

The endpoint is configured with environment variables:

.. list-table::
   :header-rows: 1

   * - Variable
     - Effect
   * - ``BURR_MCP_ENABLED``
     - ``true`` serves ``/mcp`` and fails at startup if ``mcp>=2`` is not installed. ``false``
       (default) does not serve it.
   * - ``BURR_MCP_GROUPS``
     - Comma-separated tool groups, ``inspect`` (default) and/or ``annotate``.
   * - ``BURR_MCP_MAX_CHARS``
     - The most characters of any one value a tool returns. Callers cannot raise it. Unset
       (default) means no limit.

Things to know before turning it on:

- Tracked state often holds end-user text, which can contain prompt injection. The server tells
  the assistant to treat state, inputs and results as data, but an assistant can still be misled
  by what it reads. Write tools (``annotate``) are off unless you enable them.
- ``/mcp`` is reachable exactly like the REST API next to it: no authentication, and no ``Host``
  check, so it also works behind a hostname or a reverse proxy. ``burr`` binds to ``127.0.0.1``;
  before exposing the server, protect it the way you would the UI (see :doc:`../security`).

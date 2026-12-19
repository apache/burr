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

.. _agnostintegrationref:

---------
Agnost AI
---------

`Agnost AI <https://agnost.ai>`_ is a conversation analytics and evals platform for AI agents
in production. It groups traces into users and conversations, and shows where an agent fails:
failed tool calls, frustrated users, slow responses.

Agnost AI accepts OpenTelemetry traces, so Burr integrates with it through the
:ref:`opentelemetry integration <opentelintegrationref>`. Burr's ``OpenTelemetryBridge`` turns
each step into a span, an LLM instrumentation library records the model calls inside it, and an
OTLP exporter sends the spans to Agnost AI.

Install the dependencies:

.. code-block:: bash

    pip install "apache-burr[opentelemetry]" opentelemetry-exporter-otlp-proto-http \
        openinference-instrumentation-openai

Point an OTLP exporter at Agnost AI. The project ID is under **Settings > General** in the
`Agnost AI dashboard <https://app.agnost.ai>`_:

.. code-block:: python

    import os

    from openinference.instrumentation.openai import OpenAIInstrumentor
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider()
    provider.add_span_processor(
        BatchSpanProcessor(
            OTLPSpanExporter(
                endpoint="https://otel.agnost.ai/v1/traces",
                headers={"X-Agnost-Project-ID": os.environ["AGNOST_PROJECT_ID"]},
            )
        )
    )
    trace.set_tracer_provider(provider)
    OpenAIInstrumentor().instrument()

Then add the bridge as a hook, and set the conversation and user for each run. Using the
application ID as the conversation ID puts every turn of one Burr application in the same
Agnost AI conversation:

.. code-block:: python

    from burr.core import ApplicationBuilder
    from burr.integrations.opentelemetry import OpenTelemetryBridge
    from openinference.instrumentation import using_attributes

    app = (
        ApplicationBuilder()
        .with_actions(human_input, ai_response)
        .with_transitions(("human_input", "ai_response"), ("ai_response", "human_input"))
        .with_state(chat_history=[])
        .with_entrypoint("human_input")
        .with_hooks(OpenTelemetryBridge())
        .build()
    )

    with using_attributes(session_id=app.uid, user_id="user-42"):
        app.run(halt_after=["ai_response"], inputs={"prompt": "Where is order 123?"})

To record a tool call, open a span named ``tool.<tool name>`` with Burr's
:ref:`tracing API <opentelref>` and log the arguments and the result. Agnost AI shows it as a
tool call with its input and output:

.. code-block:: python

    import json

    from burr.core import State, action
    from burr.visibility import TracerFactory

    @action(reads=["chat_history"], writes=["chat_history"])
    def ai_response(state: State, __tracer: TracerFactory) -> State:
        ...
        with __tracer("tool.get_order_status") as t:
            result = get_order_status(**json.loads(call.function.arguments))
            t.log_attributes(
                **{"input.value": call.function.arguments, "output.value": result}
            )
        ...

In Agnost AI, each conversation lists its model calls and tool calls in order, with their inputs,
outputs and latency.

See the following resources for more information:

- `Agnost AI OpenTelemetry docs <https://docs.agnost.ai/otel>`_
- `Example in the repository <https://github.com/apache/burr/tree/main/examples/opentelemetry>`_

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

import argparse
import asyncio

import openai

from burr.core import Application, ApplicationBuilder, State, action
from burr.integrations.persisters.b_aerospike_sdk import AsyncAerospikeBasePersister

MODEL = "gpt-4o-mini"
MAX_HISTORY_ITEMS = 20
client = openai.AsyncClient()


@action(reads=["chat_history"], writes=["prompt", "chat_history"])
async def human_input(state: State, prompt: str) -> State:
    chat_item = {"content": prompt, "role": "user"}
    chat_history = [*state["chat_history"], chat_item][-MAX_HISTORY_ITEMS:]
    return state.update(prompt=prompt, chat_history=chat_history)


@action(reads=["chat_history"], writes=["response", "chat_history"])
async def ai_response(state: State) -> State:
    content = (
        (
            await client.chat.completions.create(
                model=MODEL,
                messages=state["chat_history"],
            )
        )
        .choices[0]
        .message.content
    )
    chat_item = {"content": content, "role": "assistant"}
    chat_history = [*state["chat_history"], chat_item][-MAX_HISTORY_ITEMS:]
    return state.update(response=content, chat_history=chat_history)


async def build_application(
    persister: AsyncAerospikeBasePersister, app_id: str, partition_key: str
):
    return await (
        ApplicationBuilder()
        .with_actions(human_input, ai_response)
        .with_transitions(
            ("human_input", "ai_response"),
            ("ai_response", "human_input"),
        )
        .initialize_from(
            persister,
            resume_at_next_action=True,
            default_state={"chat_history": []},
            default_entrypoint="human_input",
        )
        .with_state_persister(persister)
        .with_identifiers(app_id=app_id, partition_key=partition_key)
        .abuild()
    )


async def run_chat(app: Application, prompt: str | None = None):
    # A checkpoint after human_input resumes at ai_response. Finish that turn
    # before asking for or passing a new prompt, which ai_response doesn't read.
    next_action = app.get_next_action()
    if next_action is not None and next_action.name == "ai_response":
        *_, state = await app.arun(halt_after=["ai_response"])
        print("assistant:", state["response"])

    if prompt is not None:
        *_, state = await app.arun(halt_after=["ai_response"], inputs={"prompt": prompt})
        print(state["response"])
        return

    while True:
        prompt = input("you: ").strip()
        if prompt.lower() in {"exit", "quit"}:
            break
        *_, state = await app.arun(halt_after=["ai_response"], inputs={"prompt": prompt})
        print("assistant:", state["response"])


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--app-id", default="aerospike-async-chatbot")
    parser.add_argument("--partition-key", default="example-user")
    parser.add_argument("--prompt")
    args = parser.parse_args()

    async with AsyncAerospikeBasePersister.from_values(
        hosts=[("127.0.0.1", 3000)],
        namespace="test",
        key_prefix="aerospike-example",
    ) as persister:
        await persister.initialize()
        app = await build_application(persister, args.app_id, args.partition_key)
        await run_chat(app, args.prompt)


if __name__ == "__main__":
    asyncio.run(main())

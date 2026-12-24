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

"""Fault-injecting TCP proxy for Aerospike asyncio integration tests.

The proxy parses proto frames in both directions. Client-to-server data frames
(proto types 3 and 4) are counted separately from info traffic. Response
handling can pass, black-hole, or delay data responses while continuing to pass
info traffic; tests can also refuse new connections or sever all connections.
It is intentionally test-only and assumes a single-node cluster.
"""

import asyncio
from types import TracebackType
from typing import Optional

_PROTO_HEADER_SIZE = 8
_AS_MSG_TYPE = 3
_MSG_TYPE_COMPRESSED = 4
_DATA_TYPES = {_AS_MSG_TYPE, _MSG_TYPE_COMPRESSED}


class AerospikeTcpGate:
    """A mutable fault-injection gate in front of one Aerospike server."""

    def __init__(self, host: str, port: int):
        self._host = host
        self._port = port
        self._server: Optional[asyncio.AbstractServer] = None
        self._tasks: set[asyncio.Task] = set()
        self._writers: set[asyncio.StreamWriter] = set()
        self.mode = "pass"
        self.response_delay = 0.25
        self.client_data_messages = 0
        self.server_data_messages = 0

    @classmethod
    async def open(cls, host: str, port: int) -> "AerospikeTcpGate":
        gate = cls(host, port)
        gate._server = await asyncio.start_server(gate._handle, "127.0.0.1", 0)
        return gate

    @property
    def port(self) -> int:
        assert self._server is not None
        return self._server.sockets[0].getsockname()[1]

    def set_mode(self, mode: str, *, response_delay: float = 0.25) -> None:
        if mode not in {"pass", "blackhole_responses", "delay_responses", "refuse_new"}:
            raise ValueError(f"unknown gate mode {mode!r}")
        self.mode = mode
        self.response_delay = response_delay

    async def sever_all(self) -> None:
        self.mode = "refuse_new"
        for writer in list(self._writers):
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, asyncio.CancelledError):
                pass

    async def _handle(
        self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
    ) -> None:
        if self.mode == "refuse_new":
            client_writer.close()
            return
        try:
            server_reader, server_writer = await asyncio.open_connection(self._host, self._port)
        except OSError:
            client_writer.close()
            return
        self._writers.update((client_writer, server_writer))
        up = asyncio.create_task(self._pump_client_to_server(client_reader, server_writer))
        down = asyncio.create_task(self._pump_server_to_client(server_reader, client_writer))
        for task in (up, down):
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        try:
            await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for writer in (client_writer, server_writer):
                writer.close()
                self._writers.discard(writer)
            for task in (up, down):
                task.cancel()

    async def _read_frame(self, reader: asyncio.StreamReader) -> tuple[bytes, bytes]:
        header = await reader.readexactly(_PROTO_HEADER_SIZE)
        length = int.from_bytes(header[2:], "big")
        body = await reader.readexactly(length)
        return header, body

    async def _pump_client_to_server(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        while True:
            header, body = await self._read_frame(reader)
            if header[1] in _DATA_TYPES:
                self.client_data_messages += 1
            writer.write(header + body)
            await writer.drain()

    async def _pump_server_to_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        while True:
            header, body = await self._read_frame(reader)
            is_data = header[1] in _DATA_TYPES
            if is_data:
                self.server_data_messages += 1
            if is_data and self.mode == "blackhole_responses":
                continue
            if is_data and self.mode == "delay_responses":
                await asyncio.sleep(self.response_delay)
            writer.write(header + body)
            await writer.drain()

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        for writer in list(self._writers):
            writer.close()
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def __aenter__(self) -> "AerospikeTcpGate":
        return self

    async def __aexit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc: Optional[BaseException],
        tb: Optional[TracebackType],
    ) -> None:
        await self.close()

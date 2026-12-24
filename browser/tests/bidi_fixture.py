"""Stand-ins for Firefox's WebDriver BiDi endpoint, on loopback only."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close
from websockets.protocol import State


class FakeFirefox:
    """Answers every command with success. An evaluate of "close" is answered
    and then the connection is closed; one of "drop" closes it unanswered. Once
    a client subscribed to network events, each navigation is followed by
    `events` of them, as the requests of a loading page would be."""

    def __init__(self, events=0):
        self.events = events
        self.methods = []
        self.server = None
        self.port = None

    async def __aenter__(self):
        self.server = await serve(self.handler, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_):
        self.server.close()
        await self.server.wait_closed()

    async def handler(self, ws):
        async for raw in ws:
            message = json.loads(raw)
            self.methods.append(message["method"])
            expression = message["params"].get("expression", "")
            if expression == "drop":
                await ws.close(1011)
                return
            result = {"type": "success", "result": {"type": "boolean", "value": True}}
            if message["method"] == "browsingContext.getTree":
                result = {"contexts": [{"context": "page"}]}
            await ws.send(json.dumps({"id": message["id"], "type": "success", "result": result}))
            if expression == "close":
                await ws.close(1001)
                return
            if message["method"] == "browsingContext.navigate" and "session.subscribe" in self.methods:
                for index in range(self.events):
                    await ws.send(json.dumps({
                        "type": "event", "method": "network.responseCompleted",
                        "params": {"context": "page", "navigation": None,
                                   "request": {"url": "https://static.qobuz.com/%d.png" % index},
                                   "response": {"url": "https://static.qobuz.com/%d.png" % index,
                                                "status": 200, "headers": [{"name": "pad", "value": {
                                                    "type": "string", "value": "x" * 512}}]}},
                    }))


class ClosedSocket:
    """A control connection that the keepalive closed while Firefox lives on.
    Opened with `state=State.OPEN`, it closes on its first use instead."""

    def __init__(self, state=State.CLOSED):
        self.state = state
        self.close = AsyncMock()

    async def send(self, _):
        self.state = State.CLOSED
        raise ConnectionClosedError(Close(1011, "keepalive ping timeout"), None)

    async def recv(self):
        raise ConnectionClosedError(Close(1011, "keepalive ping timeout"), None)


def live_process():
    """A Firefox process that ends only when terminated."""
    # Closing on Windows hands the ID to taskkill: this one names no process.
    process = SimpleNamespace(pid="fixture", returncode=None, kill=Mock(), order=[])
    def terminate():
        process.order.append("terminate")
        process.returncode = 0
    async def wait():
        process.order.append("wait")
        return process.returncode
    process.terminate = Mock(side_effect=terminate)
    process.wait = AsyncMock(side_effect=wait)
    return process

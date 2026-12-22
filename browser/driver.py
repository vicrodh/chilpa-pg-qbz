"""Own one Firefox process and one serialized BiDi connection."""

import asyncio
import json
import os
import re
from pathlib import Path
import socket
import sys
import time
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed
from websockets.protocol import State
from launch import command as launch_command, external_environment

ROOT = Path(__file__).resolve().parent
STARTUP_SECONDS = 30
QOBUZ_OUTAGE_STATUSES = (502, 503, 504)
# Asked of Qobuz only after an operation failed, from the player's page and
# without its session: the API's account check and the player's own address.
# Qobuz up answers them 4xx and 2xx; only 502, 503 and 504 count. A request
# that fails, for any reason, answers 0, which claims nothing.
PROBE = (
    "(async()=>{const signal=AbortSignal.timeout(2000);"
    "const status=(url,options)=>fetch(url,{cache:'no-store',signal,...options}).then(r=>r.status,()=>0);"
    "return JSON.stringify(await Promise.all(["
    "status('https://www.qobuz.com/api.json/0.2/user/get',{headers:{'X-App-Id':'798273057'}}),"
    "status('https://play.qobuz.com/',{method:'HEAD'})]));})()"
)
# The signed-in account, as the player's page reads it from Qobuz.
ACCOUNT = "(async()=>JSON.stringify(await window.__relay.account()))()"
# The same single request, asked after Qobuz rejected a read: an answer that
# is not a success comes back as its HTTP status, which tells a refused session
# from a passing failure. The page's fetch is watched only while account()
# makes its request, before anything else can run. The token stays in the page.
ACCOUNT_STATUS = (
    "(async()=>{const real=window.fetch;let status=0,asked;"
    "window.fetch=function(){const sent=real.apply(this,arguments);"
    "sent.then(r=>{status=r.ok?0:r.status},()=>{});return sent;};"
    "try{asked=window.__relay.account();}finally{window.fetch=real;}"
    "try{return JSON.stringify(await asked);}"
    "catch(error){if(status)return JSON.stringify({http:status});throw error;}})()"
)
# One answer serves every failure for this long.
PROBE_SECONDS = 30
# The probe's own bound, past the 2 s of its requests. An expired session is
# judged after 12 s of polling and this: 14.5 s, inside the 17 s one call waits
# (companion.ACCOUNT_WAIT). A Qobuz slower than 2 s answers 0: no claim.
PROBE_WAIT = 2.5
# Looks at the player's page, a tenth of a second apart. They ask only the page.
# A healthy player is ready within the first few.
READY_POLLS = 60
# A player that loaded gets this many more to show its account before its
# session counts as expired: it finds its store before it restores the session.
SETTLE_POLLS = 60
# A page without its player gets this many more between two looks at it.
LOAD_POLLS = 40
# Milliseconds since the page finished loading, -1 while it loads. A page that
# is still blank waits for its first navigation to arrive.
PAGE_AGE = (
    "(()=>{const end=performance.getEntriesByType('navigation')[0]?.loadEventEnd;"
    "return document.readyState==='complete'&&location.protocol!=='about:'&&end"
    "?Math.round(performance.now()-end):-1;})()"
)
# A page is loaded again only if it finished this long ago and shows no player,
# or still loads this long after it was asked for: loading a slow page again
# only starts it over.
FINISHED_SECONDS = 20
STUCK_SECONDS = 120
# A page that keeps finishing without its player is loaded again for as long as
# somebody asks, but further apart: the first three reloads as soon as the rules
# above allow, the next a minute after the last load, and from then on this far.
# With the wait of the call that notices, a page that works again is back
# within two minutes, and one that never does is loaded under 40 times an hour.
RELOAD_SECONDS = 90


class BrowserQobuzOutage(RuntimeError):
    """Qobuz answered 502, 503 or 504 when asked after an operation failed."""
    def __init__(self, status=502):
        code = int(status) if str(status).isdigit() else 502
        self.status = code if code in QOBUZ_OUTAGE_STATUSES else 502
        super().__init__(
            f"Qobuz is temporarily unavailable (HTTP {self.status}). "
            "This is a Qobuz issue, not Chilpa; please wait for Qobuz to resolve it."
        )


class BrowserDisconnected(RuntimeError):
    """The control connection to Firefox closed; the process may live on."""


class BrowserSessionExpired(RuntimeError):
    """The official web player returned to sign-in after a browser restart."""


class BrowserNotReady(RuntimeError):
    """The player has not loaded yet. It says nothing about the session: the
    same question may be answered a moment later."""


class BrowserUnconfirmed(RuntimeError):
    """The account check failed for a reason that is not the session."""


class BrowserPageOperationError(RuntimeError):
    """Classify a page error without retaining its text, URLs or account data."""
    # What Qobuz answered the account check, where it was asked to say so.
    status = 0

    def __init__(self, expression, details):
        super().__init__("Firefox page operation failed")
        self.operation = next((name for name in ("drain", "prepare", "metadata", "stop", "local", "seek", "ready")
                               if name in expression), "other")
        text = str(details.get("text", ""))
        self.terms = [name for name in ("TypeError", "InvalidStateError", "NotSupportedError", "QuotaExceededError",
                                       "ReferenceError", "currentTime", "buffered", "getState", "null", "undefined", "finite", "SourceBuffer")
                      if name in text]


class Browser:
    def __init__(self, profile, firefox, headless=False, mode="native"):
        self.profile = profile
        self.firefox = firefox
        self.headless = headless
        self.mode = mode
        self.lock = asyncio.Lock()
        self.sequence = 0
        self.process = None
        self.instance = None
        self.ws = None
        self.probed = None
        self.reloaded = None
        # When the player's page was last asked for, whether Qobuz was asked
        # about that load, and how many loads followed the first.
        self.navigated = time.monotonic()
        self.questioned = False
        self.reloads = 0

    async def command(self, method, params):
        async with self.lock:
            self.sequence += 1
            ident = self.sequence
            try:
                await self.ws.send(
                    json.dumps({"id": ident, "method": method, "params": params})
                )
                while True:
                    result = json.loads(await asyncio.wait_for(self.ws.recv(), 25))
                    if result.get("id") != ident:
                        continue
                    if result.get("type") == "error":
                        raise RuntimeError("Firefox control command failed")
                    return result.get("result", {})
            except ConnectionClosed as error:
                raise BrowserDisconnected("Firefox control connection closed") from error

    @property
    def connected(self):
        """Whether commands can still reach Firefox."""
        return self.ws is not None and self.ws.state is State.OPEN

    async def evaluate(self, expression, *, user_activation=False):
        result = await self.command(
            "script.evaluate",
            {
                "expression": expression,
                "target": {"context": self.context},
                "awaitPromise": True,
                "resultOwnership": "none",
                "userActivation": user_activation,
            },
        )
        if result.get("type") == "exception":
            raise BrowserPageOperationError(expression, result.get("exceptionDetails", {}))
        return result.get("result", {}).get("value")

    async def start(self, landing):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.profile.mkdir(parents=True, exist_ok=True)
        self.profile.chmod(0o700)
        args = launch_command(
            self.mode, self.firefox, self.profile, port, self.headless
        )
        descriptor = None
        reader = None
        options = {}
        if self.mode == "flatpak":
            reader, descriptor = os.pipe()
            os.set_blocking(reader, False)
            args.insert(2, "--instance-id-fd=" + str(descriptor))
            options["pass_fds"] = (descriptor,)
        try:
            self.process = await asyncio.create_subprocess_exec(
                *args, env=external_environment(), stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL, **options,
            )
            if descriptor is not None:
                os.close(descriptor)
                descriptor = None
                value = b""
                for _ in range(100):
                    try:
                        chunk = os.read(reader, 128)
                        if not chunk:
                            break
                        value += chunk
                        if b"\n" in value:
                            break
                    except BlockingIOError:
                        pass
                    await asyncio.sleep(0.02)
                identity = value.decode("ascii").strip()
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identity):
                    raise RuntimeError("Firefox Flatpak did not report its instance")
                self.instance = identity
        finally:
            if descriptor is not None:
                os.close(descriptor)
            if reader is not None:
                os.close(reader)
        # A first Snap or Flatpak start on a cold disk takes well over ten seconds.
        deadline = asyncio.get_running_loop().time() + STARTUP_SECONDS
        while True:
            if self.process.returncode is not None:
                raise RuntimeError(
                    "Firefox could not open the Qobuz profile; close any other window using it"
                )
            try:
                self.ws = await connect(
                    f"ws://127.0.0.1:{port}/session",
                    open_timeout=1,
                    max_size=2 * 1024 * 1024,
                    close_timeout=1,
                )
                break
            except OSError:
                if asyncio.get_running_loop().time() >= deadline:
                    raise BrowserNotReady("Firefox startup timed out")
                await asyncio.sleep(0.1)
        await self.command("session.new", {"capabilities": {}})
        tree = await self.command("browsingContext.getTree", {})
        self.context = tree["contexts"][0]["context"]
        early = (ROOT / "vendor/early.js").read_text()
        bridge = (
            (ROOT / "vendor/bridge.js")
            .read_text()
            .replace("s.outputs || {}", "s.audioOutputs || s.outputs || {}")
        )
        capture = (ROOT / "capture.js").read_text()
        code = (
            '()=>{if(location.origin!=="https://play.qobuz.com")return;'
            + early
            + "\n"
            + capture
            + '\ndocument.addEventListener("DOMContentLoaded",()=>{'
            + bridge
            + "\n},{once:true});}"
        )
        await self.command("script.addPreloadScript", {"functionDeclaration": code})
        try:
            await self.open_player()
        except asyncio.TimeoutError:
            # The page goes on loading, and its readiness is asked apart from
            # this. Closing Firefox here would only start a slow machine over.
            pass
        if not self.headless and landing:
            tab = await self.command("browsingContext.create", {"type": "tab"})
            self.ui = tab["context"]
            await self.command(
                "browsingContext.navigate",
                {"context": self.ui, "url": landing, "wait": "complete"},
            )

    async def open_player(self):
        """Loads the player's page; a timeout leaves it loading."""
        self.navigated = time.monotonic()
        self.questioned = False
        await self.command(
            "browsingContext.navigate",
            {
                "context": self.context,
                "url": "https://play.qobuz.com/",
                "wait": "complete",
            },
        )

    async def reset_player(self):
        # A stopped MSE stream may retain only media fragments, without its init
        # segment. Each preparation starts with a fresh page and capture hooks.
        await self.open_player()
        await self.wait_ready()

    async def becomes_ready(self, polls):
        for _ in range(polls):
            if await self.evaluate("!!window.__relay?.ready()"):
                return True
            await asyncio.sleep(0.1)
        return False

    async def judge(self):
        """What a page that is not ready shows: "loading", or, for a player
        that loaded, "ready" or "expired" once it had its time to settle."""
        loaded = "!!window.__zbq?.ready() && !window.__relay?.ready()"
        if not await self.evaluate(loaded):
            return "loading"
        if await self.becomes_ready(SETTLE_POLLS):
            return "ready"
        return "expired" if await self.evaluate(loaded) else "loading"

    async def page_age(self):
        """Seconds since the page finished loading: negative while it loads,
        endless once it takes too long to be only slow."""
        age = await self.evaluate(PAGE_AGE)
        if type(age) not in (int, float):
            return float("inf")
        if age >= 0:
            return age / 1000
        return -1 if time.monotonic() - self.navigated < STUCK_SECONDS else float("inf")

    def distance(self):
        """Seconds between two loads of the page: longer after each reload,
        until the account answers."""
        return min(RELOAD_SECONDS, 30 * (self.reloads - 1))

    async def still_loading(self):
        """Whether a page without its player may yet show it by itself."""
        return await self.page_age() < FINISHED_SECONDS

    async def wait_ready(self, *, probe=True):
        if await self.becomes_ready(READY_POLLS):
            return
        state = await self.judge()
        if state == "loading" and await self.page_age() < 0:
            # Failing here has a preparation load the page again.
            while state == "loading" and await self.still_loading():
                if await self.becomes_ready(LOAD_POLLS):
                    return
                state = await self.judge()
        if state == "ready":
            return
        if state == "expired":
            # Final for a preparation, which does not retry an expired session:
            # Qobuz down is asked here, or never.
            expired = BrowserSessionExpired("Sign in again with Firefox in the Qobuz settings")
            if probe:
                await self.blame(expired)
            raise expired
        # A preparation retries this and asks Qobuz after its last attempt.
        raise BrowserNotReady("Firefox player did not become ready")

    async def account(self, *, probe=True, may_reload=lambda: True, explain=False):
        """The signed-in account. `probe=False` where no session is the
        ordinary state, as while the user signs in: a failure then asks
        nothing of Qobuz and reloads nothing, as before the probe existed.
        `may_reload` says, right before a reload, whether nothing else holds
        the page. `explain`, after Qobuz rejected the session, puts the HTTP
        status of a failed check in the error."""
        if not await self.becomes_ready(READY_POLLS):
            if not probe:
                raise BrowserSessionExpired("Sign in again with Firefox in the Qobuz settings")
            await self.unready_account(may_reload)
        try:
            account = json.loads(await self.evaluate(ACCOUNT_STATUS if explain else ACCOUNT))
            if explain and "http" in account:
                refused = BrowserPageOperationError(ACCOUNT, {})
                refused.status = account["http"]
                raise refused
            self.reloads = 0
            return account
        except BrowserPageOperationError as error:
            if not probe:
                raise
            await self.blame(error)

    async def unready_account(self, may_reload):
        """account() found no ready player: returns once it is, or says why
        not. A player that loaded and stays without an account is an expired
        session; one that did not load says nothing about it. A page still
        loading is left to it. Without a window, one that finished or stopped
        without its player while Qobuz serves it now is loaded again; the
        sign-in window never is. Qobuz down explains either."""
        not_ready = BrowserNotReady("Firefox player did not become ready")
        state = await self.judge()
        if state == "loading":
            if await self.becomes_ready(LOAD_POLLS):
                return
            state = await self.judge()
        if state == "loading" and await self.still_loading():
            # Asked once per load, and on while Qobuz is known to be down: a
            # slow page alone is no reason to ask again.
            down = self.probed and any(status in QOBUZ_OUTAGE_STATUSES for status in self.probed[1])
            if self.questioned and not down:
                raise not_ready
            self.questioned = True
            await self.blame(not_ready)
        if state == "loading" and self.headless and time.monotonic() - self.navigated >= self.distance():
            answers = await self.probe()
            asked = self.probed[0]
            # One reload per answer of Qobuz: the failures that share an answer
            # share its reload.
            if not await self.outage() and 200 <= answers[1] < 400 and self.reloaded != asked:
                # The probe took time: read the page again, which a preparation
                # may have loaded meanwhile, and leave a page one holds alone.
                if await self.evaluate("!!window.__relay?.ready()"):
                    return
                state = await self.judge()
                if state == "loading" and may_reload() and not await self.still_loading():
                    self.reloaded = asked
                    self.reloads += 1
                    try:
                        await self.open_player()
                    except asyncio.TimeoutError:
                        pass  # It goes on loading, as after the start.
                    if await self.becomes_ready(READY_POLLS + LOAD_POLLS):
                        return
                    state = await self.judge()
        if state == "ready":
            return
        if state == "expired":
            await self.blame(BrowserSessionExpired("Sign in again with Firefox in the Qobuz settings"))
        await self.blame(not_ready)

    async def probe(self):
        """Qobuz's answers to PROBE, [API, player], 0 for none. Asked at most
        once in PROBE_SECONDS, or as seldom as the page is loaded again, and
        only by an operation that already failed; a probe that fails answers
        [0, 0]."""
        now = time.monotonic()
        if self.probed and now - self.probed[0] < max(PROBE_SECONDS, self.distance()):
            return self.probed[1]
        answers = [0, 0]
        try:
            value = json.loads(await asyncio.wait_for(self.evaluate(PROBE), PROBE_WAIT))
            if type(value) is list and len(value) == 2 and all(type(status) is int for status in value):
                answers = value
        except Exception:
            pass
        self.probed = (now, answers)
        return answers

    async def outage(self):
        """The 502, 503 or 504 Qobuz answers now, if it does."""
        return next((status for status in await self.probe() if status in QOBUZ_OUTAGE_STATUSES), None)

    async def blame(self, error):
        """Raise `error`, or the outage that explains it if Qobuz is down now."""
        status = await self.outage()
        if status:
            raise BrowserQobuzOutage(status) from error
        raise error

    async def remember_session(self):
        if not await self.evaluate("window.__relay.rememberSession()"):
            raise RuntimeError("The browser could not retain this Qobuz session")

    async def local(self):
        await self.wait_ready()
        for _ in range(40):
            if await self.evaluate("window.__relay.local()", user_activation=True):
                return
            await asyncio.sleep(0.1)
        raise RuntimeError("The official player did not select its local output")

    async def prepare_capture(self, track, quality, *, metadata=None):
        try:
            already_started = metadata is None
            if metadata is None:
                metadata = json.loads(await self.evaluate(
                    "(async()=>JSON.stringify(await window.__relay.prepare("
                    + json.dumps(track) + "," + str(quality) + ")))()",
                    user_activation=True,
                ))
            if not metadata.get("available"):
                raise RuntimeError("This track is not available for full streaming")
            duration = metadata.get("duration_ms")
            if type(duration) not in (int, float) or not 0 < duration < float("inf"):
                raise RuntimeError("Track duration is unavailable")
            media = await self.start_capture(track, quality, duration_ms=duration, already_started=already_started)
            return metadata, media
        except BaseException:
            try:
                await self.evaluate("window.__relay.stop()")
            except Exception:
                pass
            raise

    async def start_capture(self, track, quality, *, duration_ms=None, already_started=False):
        # Retry only before any media bytes were accepted, never during playback.
        mismatched_stream = False
        for attempt in range(2):
            if attempt:
                await self.reset_player()
                await self.local()
            if attempt or not already_started:
                await self.evaluate("window.__relay.begin(" + json.dumps(track) + "," + str(quality) + ")", user_activation=True)
                # The official local player can restore the previous queue position.
                # Capture a new track from its beginning, including repeated plays.
                await self.evaluate("window.__zbq.seek(0)", user_activation=True)
            corrections = 0
            for _ in range(60):
                if not await self.evaluate("window.__relay.localSelected()"):
                    # QConnect's asynchronous favorite-output restoration can
                    # override the selection made before Play. Reloading here
                    # would restore that favorite again, so finish selecting the
                    # local player on this page before accepting media.
                    if corrections >= 2:
                        break
                    corrections += 1
                    await self.local()
                    await self.evaluate("window.__zbq.seek(0)", user_activation=True)
                    await self.evaluate("window.__zbq.resume()", user_activation=True)
                value = json.loads(await self.evaluate("JSON.stringify(window.__relay.drain())"))
                if value.get("format") or value.get("error") or value.get("data"):
                    if duration_ms is not None and value.get("format"):
                        original = value["format"]
                        rate = original.get("sample_rate", 0)
                        if not rate or abs(original.get("frames", 0) / rate - duration_ms / 1000) > 2:
                            # A restored web-player queue can still deliver the
                            # previous track while the new request is applied.
                            # Discard it before exposing any bytes to Chilpa.
                            mismatched_stream = True
                            break
                    return value
                await asyncio.sleep(0.1)
        if mismatched_stream:
            raise RuntimeError("The browser returned an incomplete preview")
        raise RuntimeError("The player delivered no initial media after one retry")

    async def close(self):
        # Over a closed connection browser.close cannot reach Firefox.
        requested_close = self.connected
        if self.ws:
            try:
                await asyncio.wait_for(self.command("browser.close", {}), 2)
            except Exception:
                pass
            await self.ws.close()
            self.ws = None
        # BiDi acknowledges shutdown before Firefox has flushed its profile.
        # Killing the process here loses a newly remembered login on disk.
        if requested_close and self.process and self.process.returncode is None:
            try:
                await asyncio.wait_for(self.process.wait(), 8)
            except asyncio.TimeoutError:
                pass
        if self.instance:
            process = await asyncio.create_subprocess_exec(
                "flatpak", "kill", self.instance, env=external_environment(),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(process.wait(), 3)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
            self.instance = None
        if self.process and self.process.returncode is None:
            if sys.platform == "win32":
                # The launcher's own process tree, by its process ID: ending
                # the launcher alone would leave the browser running.
                killer = await asyncio.create_subprocess_exec(
                    "taskkill", "/PID", str(self.process.pid), "/T", "/F",
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                await killer.wait()
            try:
                self.process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(self.process.wait(), 3)
            except asyncio.TimeoutError:
                self.process.kill()
                await self.process.wait()

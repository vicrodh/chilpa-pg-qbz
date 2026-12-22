"""Settings do not start a browser before the login action."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
import unittest.mock
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from setup import Setup
import driver
from driver import Browser, BrowserNotReady, BrowserPageOperationError, BrowserQobuzOutage, BrowserSessionExpired
from bidi_fixture import ClosedSocket, live_process
from websockets.protocol import State

real_sleep = asyncio.sleep


class SetupTests(unittest.IsolatedAsyncioTestCase):
    async def test_page_errors_never_retain_exception_text_or_stream_addresses(self):
        browser = Browser(Path("unused"), "fixture")
        browser.context = "fixture"
        private_text = "TypeError: currentTime undefined at https://example.invalid/private-stream?token=fixture-secret"
        browser.command = AsyncMock(return_value={"type":"exception", "exceptionDetails":{"text":private_text}})
        with self.assertRaises(BrowserPageOperationError) as caught:
            await browser.evaluate("JSON.stringify(window.__relay.drain())")
        error = caught.exception
        self.assertEqual(error.operation, "drain")
        self.assertEqual(error.terms, ["TypeError", "currentTime", "undefined"])
        self.assertNotIn("fixture-secret", str(error) + repr(vars(error)))

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.executable = self.root / "Firefox with spaces"
        self.executable.write_text("fixture")
        self.executable.chmod(0o700)
        self.companion = SimpleNamespace(directory=self.root, args=SimpleNamespace(mode="native", firefox="", ffmpeg="/usr/bin/ffmpeg"),
            browser=None, jobs={}, idle_task=None, browser_lock=asyncio.Lock(), start_browser=AsyncMock(),
            account=AsyncMock(), session=None, outage=AsyncMock(return_value=None))
        self.setup = Setup(self.companion)

    async def asyncTearDown(self):
        await self.setup.cancel()
        self.temp.cleanup()

    async def test_detection_and_restart_preserve_verified_state_without_opening_firefox(self):
        with patch("setup.candidates", return_value=[str(self.executable)]), patch("setup.flatpak_available", return_value=False):
            self.assertEqual((await self.setup.detect())["phase"], "login")
            self.companion.start_browser.assert_not_called()
            await self.setup.action({"action": "verified"})
            again = Setup(self.companion)
            self.assertEqual((await again.detect())["phase"], "ready")
            self.assertTrue(json.loads(again.file.read_text())["verified"])

    async def test_first_detection_runs_after_begin_and_requests_wait_for_it(self):
        release = asyncio.Event()
        def slow_flatpak():
            # Runs in a worker thread, as on a cold system.
            asyncio.run_coroutine_threadsafe(release.wait(), loop).result(5)
            return False
        loop = asyncio.get_running_loop()
        trace = SimpleNamespace(note=unittest.mock.Mock(), failure=unittest.mock.Mock())
        with patch("setup.candidates", return_value=[str(self.executable)]), patch("setup.flatpak_available", side_effect=slow_flatpak):
            self.setup.begin(trace)
            waiter = asyncio.create_task(self.setup.settled())
            await asyncio.sleep(0.05)
            self.assertFalse(waiter.done(), "a request answered before detection finished")
            release.set()
            await asyncio.wait_for(waiter, 5)
        self.assertEqual(self.setup.phase, "login")
        trace.note.assert_called_once()
        self.assertEqual(trace.note.call_args.args[0], "detected")

    async def test_a_failed_first_detection_leaves_the_detection_step_and_is_traced(self):
        trace = SimpleNamespace(note=unittest.mock.Mock(), failure=unittest.mock.Mock())
        with patch("setup.candidates", side_effect=PermissionError("fixture")):
            self.setup.begin(trace)
            await self.setup.settled()
        self.assertEqual(self.setup.phase, "detect")
        self.assertTrue(self.setup.problem)
        trace.failure.assert_called_once()

    async def test_snap_firefox_is_reported_in_detection_and_the_snapshot(self):
        wrapper = self.root / "firefox"
        wrapper.write_text('#!/bin/sh\nexec /snap/bin/firefox "$@"\n')
        wrapper.chmod(0o700)
        with patch("setup.candidates", return_value=[str(wrapper), str(self.executable)]), \
                patch("setup.flatpak_available", return_value=False), patch("launch.sys.platform", "linux"):
            snapshot = await self.setup.detect()
        self.assertEqual([entry["snap"] for entry in snapshot["found"]], [True, False])
        self.assertTrue(snapshot["snap"])

    async def test_portal_picker_resolves_the_original_installation(self):
        with patch("launch.os.getxattr", return_value=os.fsencode(str(self.executable)), create=True):
            await self.setup.action({"action": "select", "path": "file:///run/user/1000/doc/example/browser"})
        self.assertEqual(self.companion.args.firefox, str(self.executable))

    async def test_picker_decodes_spaces_and_refuses_remote_files(self):
        await self.setup.action({"action": "select", "path": self.executable.as_uri()})
        self.assertEqual(self.companion.args.firefox, str(self.executable))
        with self.assertRaises(ValueError):
            self.setup.select("native", "file://remote.example/firefox")

    async def test_missing_decoder_is_recoverable_in_the_detection_step(self):
        self.companion.args.ffmpeg = None
        with patch("setup.candidates", return_value=[str(self.executable)]), patch("setup.flatpak_available", return_value=False):
            state = await self.setup.detect()
        self.assertEqual(state["phase"], "detect")
        self.assertTrue(state["missing_decoder"])
        self.companion.start_browser.assert_not_called()
        state = await self.setup.action({"action": "select", "ffmpeg": self.executable.as_uri()})
        self.assertEqual(state["phase"], "login")
        self.assertFalse(state["missing_decoder"])

    async def test_flatpak_shutdown_targets_only_the_owned_instance(self):
        browser = Browser(self.root, "", mode="flatpak")
        browser.instance = "12345678"
        browser.process = SimpleNamespace(returncode=0)
        killer = SimpleNamespace(wait=AsyncMock(return_value=0))
        with patch("driver.asyncio.create_subprocess_exec", new=AsyncMock(return_value=killer)) as spawn:
            await browser.close()
        self.assertEqual(spawn.call_args.args, ("flatpak", "kill", "12345678"))
        self.assertIsNone(browser.instance)

    async def test_graceful_shutdown_finishes_before_process_termination(self):
        browser = Browser(self.root, "fixture")
        browser.ws = SimpleNamespace(state=State.OPEN, close=AsyncMock())
        browser.command = AsyncMock()
        process = SimpleNamespace(returncode=None, terminate=unittest.mock.Mock(), kill=unittest.mock.Mock())
        async def finish():
            process.returncode = 0
        process.wait = AsyncMock(side_effect=finish)
        browser.process = process
        await browser.close()
        process.wait.assert_awaited_once()
        process.terminate.assert_not_called()
        process.kill.assert_not_called()

    async def test_flatpak_profile_finishes_flushing_before_instance_cleanup(self):
        browser = Browser(self.root, "", mode="flatpak")
        browser.instance = "owned-instance"
        browser.ws = SimpleNamespace(state=State.OPEN, close=AsyncMock())
        browser.command = AsyncMock()
        process = SimpleNamespace(returncode=None)
        async def finish():
            process.returncode = 0
        process.wait = AsyncMock(side_effect=finish)
        browser.process = process
        async def cleanup(*args, **kwargs):
            self.assertEqual(process.returncode, 0)
            self.assertEqual(args, ("flatpak", "kill", "owned-instance"))
            return SimpleNamespace(wait=AsyncMock(return_value=0))
        with patch("driver.asyncio.create_subprocess_exec", new=cleanup):
            await browser.close()
        process.wait.assert_awaited_once()

    async def test_closing_a_browser_whose_connection_closed_does_not_wait_for_it(self):
        # browser.close never reached Firefox: waiting for it to exit on its
        # own only delays the fresh browser that replaces it.
        browser = Browser(self.root, "fixture")
        browser.ws = ClosedSocket()
        browser.process = live_process()
        await browser.close()
        self.assertEqual(browser.process.order, ["terminate", "wait"])

    async def test_sign_in_ends_when_the_control_connection_closes(self):
        # Firefox lives on, but the window can no longer be controlled: the
        # sign-in ends instead of waiting, and no hidden browser replaces it.
        browser = Browser(self.root, "fixture")
        browser.context = "page"
        browser.ws = ClosedSocket(State.OPEN)
        browser.process = live_process()
        async def start(**_):
            self.companion.browser = browser
        self.companion.start_browser.side_effect = start
        async def account(**_):
            return await browser.account()
        self.companion.account.side_effect = account
        # The pause yields, so a loop that never ends fails on the bound
        # instead of hanging the suite.
        with patch("setup.asyncio.sleep", new=lambda _: real_sleep(0)):
            await self.setup.action({"action": "login"})
            await asyncio.wait_for(asyncio.gather(self.setup.task, return_exceptions=True), 10)
        self.assertEqual(self.setup.phase, "login")
        self.assertEqual(self.setup.problem, "Sign-in did not complete. Try again in Firefox.")
        self.assertEqual(self.setup.problem_code, "")
        self.companion.start_browser.assert_awaited_once()
        self.companion.account.assert_called_once()
        browser.process.terminate.assert_called_once()

    async def test_cancel_closes_only_the_owned_browser_and_stops_login(self):
        browser = SimpleNamespace(process=SimpleNamespace(returncode=None), connected=True, close=AsyncMock(), remember_session=AsyncMock())
        async def start(**_):
            self.companion.browser = browser
        self.companion.start_browser.side_effect = start
        self.companion.account.side_effect = RuntimeError("Not signed in")
        await self.setup.action({"action": "login"})
        await asyncio.sleep(0.01)
        self.assertEqual(self.setup.phase, "waiting")
        await self.setup.action({"action": "cancel"})
        browser.close.assert_awaited_once()
        self.assertEqual(self.setup.phase, "login")
        self.assertIsNone(self.setup.task)

    async def test_sign_in_does_not_close_an_active_preparation(self):
        browser = SimpleNamespace(close=AsyncMock())
        self.companion.browser = browser
        self.companion.jobs = {"active": SimpleNamespace(finished=asyncio.Event())}
        with self.assertRaises(ValueError):
            await self.setup.action({"action": "login"})
        browser.close.assert_not_called()
        self.assertIsNone(self.setup.task)

    async def test_the_sign_in_ends_while_chilpa_still_reads_the_form(self):
        # Chilpa stops reading a form that waits after ten minutes of it. The
        # end, and the question about Qobuz before it, must come sooner.
        limits = []
        def timeout(seconds):
            limits.append(seconds)
            return asyncio.timeout(0)
        async def start(**_):
            await asyncio.Event().wait()
        self.companion.start_browser = start
        with patch("setup.asyncio", SimpleNamespace(**{**vars(asyncio), "timeout": timeout})):
            await self.setup.action({"action": "login"})
            await self.setup.task
        self.assertEqual(self.setup.phase, "login")
        self.assertEqual(len(limits), 1)
        self.assertLess(limits[0] + driver.PROBE_WAIT, 600)

    async def test_success_returns_to_credentials_step_and_closes_firefox(self):
        browser = SimpleNamespace(process=SimpleNamespace(returncode=None), connected=True, close=AsyncMock(), remember_session=AsyncMock())
        async def start(**_):
            self.companion.browser = browser
        self.companion.start_browser.side_effect = start
        await self.setup.action({"action": "login"})
        await self.setup.task
        self.assertEqual(self.setup.phase, "verify")
        browser.remember_session.assert_awaited_once()
        self.assertEqual(browser.close.await_count, 2)
        self.assertEqual(self.companion.start_browser.await_count, 2)
        self.assertEqual(self.companion.account.await_count, 2)

    async def test_cold_playback_waits_for_player_before_selecting_local_output(self):
        browser = Browser(self.root, "fixture")
        browser.evaluate = AsyncMock(side_effect=[False, False, True, True])
        with patch("driver.asyncio.sleep", new=AsyncMock()):
            await browser.local()
        self.assertEqual([call.args[0] for call in browser.evaluate.await_args_list],
                         ["!!window.__relay?.ready()"] * 3 + ["window.__relay.local()"])

    async def test_unready_player_times_out_without_selecting_output(self):
        browser = Browser(self.root, "fixture")
        browser.evaluate = AsyncMock(return_value=False)
        with patch("driver.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(RuntimeError):
                await browser.local()
        # Sixty readiness checks, the expired-session check and whether the
        # page still loads: a player that did not become ready asks Qobuz
        # nothing here.
        self.assertEqual(browser.evaluate.await_count, 62)
        self.assertNotIn(driver.PROBE, [call.args[0] for call in browser.evaluate.await_args_list])

    async def test_empty_capture_retries_once_and_preserves_the_first_media_reply(self):
        browser = Browser(self.root, "fixture")
        empty = json.dumps({"data": "", "error": "", "format": None})
        first = {"data": "AQID", "format": {"bits": 24}, "error": ""}
        browser.evaluate = AsyncMock(side_effect=[None, None] + [True, empty] * 60 + [None, None, True, json.dumps(first)])
        browser.reset_player = AsyncMock()
        browser.local = AsyncMock()
        with patch("driver.asyncio.sleep", new=AsyncMock()):
            self.assertEqual(await browser.start_capture("42", 27), first)
        browser.reset_player.assert_awaited_once()
        browser.local.assert_awaited_once()

    async def test_parallel_preparation_does_not_restart_the_requested_track(self):
        browser = Browser(self.root, "fixture")
        metadata = {"available": True, "duration_ms": 180000}
        media = {"data": "AQID", "error": "", "format": {"sample_rate": 48000, "frames": 8640000}}
        browser.evaluate = AsyncMock(side_effect=[json.dumps(metadata), True, json.dumps(media)])
        self.assertEqual(await browser.prepare_capture("42", 27), (metadata, media))
        expressions = [call.args[0] for call in browser.evaluate.await_args_list]
        self.assertFalse(any(".begin(" in expression or ".seek(" in expression for expression in expressions))
        self.assertTrue(browser.evaluate.await_args_list[0].kwargs["user_activation"])

    async def test_catalog_metadata_avoids_a_second_metadata_request(self):
        browser = Browser(self.root, "fixture")
        metadata = {"available": True, "duration_ms": 180000}
        media = {"data": "AQID", "error": "", "format": {"sample_rate": 48000, "frames": 8640000}}
        browser.evaluate = AsyncMock(side_effect=[None, None, True, json.dumps(media)])
        self.assertEqual(await browser.prepare_capture("42", 27, metadata=metadata), (metadata, media))
        expressions = [call.args[0] for call in browser.evaluate.await_args_list]
        self.assertFalse(any(".metadata(" in expression or ".prepare(" in expression for expression in expressions))
        self.assertEqual(expressions.count("window.__zbq.seek(0)"), 1)

    async def test_parallel_preparation_rejects_metadata_before_draining_audio(self):
        for metadata in ({"available": False, "duration_ms": 180000},
                         {"available": True, "duration_ms": 0},
                         {"available": True, "duration_ms": "180000"}):
            with self.subTest(metadata=metadata):
                browser = Browser(self.root, "fixture")
                browser.evaluate = AsyncMock(side_effect=[json.dumps(metadata), None])
                with self.assertRaises(RuntimeError):
                    await browser.prepare_capture("42", 27)
                self.assertEqual(browser.evaluate.await_args_list[-1].args[0], "window.__relay.stop()")
                self.assertFalse(any("drain" in call.args[0] for call in browser.evaluate.await_args_list))

    async def test_parallel_preparation_retries_a_mismatched_stream_from_zero(self):
        browser = Browser(self.root, "fixture")
        metadata = {"available": True, "duration_ms": 180000}
        wrong = {"data": "wrong", "error": "", "format": {"sample_rate": 48000, "frames": 48000 * 30}}
        right = {"data": "right", "error": "", "format": {"sample_rate": 48000, "frames": 48000 * 180}}
        browser.evaluate = AsyncMock(side_effect=[json.dumps(metadata), True, json.dumps(wrong), None, None, True, json.dumps(right)])
        browser.reset_player = AsyncMock()
        browser.local = AsyncMock()
        self.assertEqual(await browser.prepare_capture("42", 27), (metadata, right))
        browser.reset_player.assert_awaited_once()
        expressions = [call.args[0] for call in browser.evaluate.await_args_list]
        self.assertEqual(expressions.count("window.__zbq.seek(0)"), 1)

    async def test_empty_capture_stops_after_one_retry(self):
        browser = Browser(self.root, "fixture")
        browser.evaluate = AsyncMock(return_value=json.dumps({"data": "", "error": "", "format": None}))
        browser.reset_player = AsyncMock()
        browser.local = AsyncMock()
        with patch("driver.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(RuntimeError):
                await browser.start_capture("42", 27)
        browser.reset_player.assert_awaited_once()
        self.assertEqual(browser.evaluate.await_count, 244)

    async def test_output_restored_after_play_selects_local_before_accepting_media(self):
        browser = Browser(self.root, "fixture")
        first = {"data": "AQID", "format": {"bits": 24}, "error": ""}
        browser.evaluate = AsyncMock(side_effect=[None, None, False, None, None, json.dumps(first)])
        browser.reset_player = AsyncMock()
        browser.local = AsyncMock()
        self.assertEqual(await browser.start_capture("42", 27), first)
        browser.reset_player.assert_not_awaited()
        browser.local.assert_awaited_once()
        expressions = [call.args[0] for call in browser.evaluate.await_args_list]
        self.assertEqual(expressions.count("JSON.stringify(window.__relay.drain())"), 1)
        self.assertEqual(expressions.count("window.__zbq.seek(0)"), 2)

    async def test_repeated_output_changes_have_a_bounded_retry_budget(self):
        browser = Browser(self.root, "fixture")
        async def evaluate(expression, **_):
            if expression == "window.__relay.localSelected()":
                return False
            return json.dumps({"data": "", "error": "", "format": None})
        browser.evaluate = AsyncMock(side_effect=evaluate)
        browser.reset_player = AsyncMock()
        browser.local = AsyncMock()
        with patch("driver.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(RuntimeError):
                await browser.start_capture("42", 27)
        browser.reset_player.assert_awaited_once()
        self.assertEqual(browser.local.await_count, 5)
        self.assertEqual(browser.evaluate.await_count, 22)

    async def test_previous_track_media_is_discarded_before_retrying(self):
        browser = Browser(self.root, "fixture")
        previous = {"data": "old", "format": {"sample_rate": 48000, "frames": 48000 * 30}, "error": ""}
        requested = {"data": "new", "format": {"sample_rate": 48000, "frames": 48000 * 180}, "error": ""}
        browser.evaluate = AsyncMock(side_effect=[None, None, True, json.dumps(previous), None, None, True, json.dumps(requested)])
        browser.reset_player = AsyncMock()
        browser.local = AsyncMock()
        self.assertEqual(await browser.start_capture("42", 27, duration_ms=180000), requested)
        browser.reset_player.assert_awaited_once()

    async def test_repeated_wrong_track_is_never_returned_as_audio(self):
        browser = Browser(self.root, "fixture")
        previous = {"data": "old", "format": {"sample_rate": 48000, "frames": 48000 * 30}, "error": ""}
        browser.evaluate = AsyncMock(side_effect=[None, None, True, json.dumps(previous)] * 2)
        browser.reset_player = AsyncMock()
        browser.local = AsyncMock()
        with self.assertRaises(RuntimeError):
            await browser.start_capture("42", 27, duration_ms=180000)
        browser.reset_player.assert_awaited_once()

    async def test_failed_cold_session_check_does_not_report_login_success(self):
        browser = SimpleNamespace(process=SimpleNamespace(returncode=None), connected=True, close=AsyncMock(), remember_session=AsyncMock())
        async def start(**_):
            self.companion.browser = browser
        self.companion.start_browser.side_effect = start
        self.companion.account.side_effect = [None, RuntimeError("Session was not retained")]
        await self.setup.action({"action": "login"})
        await self.setup.task
        self.assertEqual(self.setup.phase, "login")
        self.assertTrue(self.setup.problem)
        self.assertEqual(browser.close.await_count, 2)
        # Signed in already: the ending of the wait is not what failed.
        self.companion.outage.assert_not_awaited()

    def _sign_in_browser(self):
        """A visible browser on which the user never finishes signing in."""
        browser = SimpleNamespace(process=SimpleNamespace(returncode=None), connected=True, close=AsyncMock(), remember_session=AsyncMock())
        async def start(**_):
            self.companion.browser = browser
        self.companion.start_browser.side_effect = start
        self.companion.account.side_effect = BrowserSessionExpired("Not signed in")
        return browser

    async def test_the_sign_in_wait_checks_the_account_without_asking_qobuz(self):
        browser = self._sign_in_browser()
        self.companion.account.side_effect = [BrowserSessionExpired("Not signed in")] * 3 + [None, None]
        with patch("setup.asyncio.sleep", new=AsyncMock()):
            await self.setup.action({"action": "login"})
            await self.setup.task
        self.assertEqual(self.setup.phase, "verify")
        calls = [call.kwargs for call in self.companion.account.await_args_list]
        # The four checks of the wait, then the cold verification, which is a
        # failure if it fails.
        self.assertEqual(calls, [{"refresh": True, "probe": False}] * 4 + [{"refresh": True}])
        self.companion.outage.assert_not_awaited()
        browser.remember_session.assert_awaited_once()

    async def test_sign_in_reports_an_outage_when_it_ends_on_one(self):
        browser = self._sign_in_browser()
        self.companion.outage.return_value = 502
        real_timeout = asyncio.timeout
        with patch("setup.asyncio.sleep", new=lambda _: real_sleep(0)), \
                patch("setup.asyncio.timeout", lambda _: real_timeout(0.05)):
            await self.setup.action({"action": "login"})
            await self.setup.task
        snapshot = self.setup.snapshot()
        self.assertEqual(snapshot["phase"], "login")
        self.assertEqual(snapshot["problem_code"], "qobuz_outage")
        self.assertEqual(snapshot["problem_status"], 502)
        self.assertIn("502", snapshot["problem"])
        self.companion.outage.assert_awaited_once()
        browser.remember_session.assert_not_awaited()
        browser.close.assert_awaited_once()

    async def test_sign_in_ending_on_another_failure_does_not_report_an_outage(self):
        self._sign_in_browser()
        real_timeout = asyncio.timeout
        with patch("setup.asyncio.sleep", new=lambda _: real_sleep(0)), \
                patch("setup.asyncio.timeout", lambda _: real_timeout(0.05)):
            await self.setup.action({"action": "login"})
            await self.setup.task
        self.assertEqual(self.setup.phase, "login")
        self.assertEqual(self.setup.problem, "Sign-in did not complete. Try again in Firefox.")
        self.assertEqual(self.setup.problem_code, "")
        self.assertEqual(self.setup.problem_status, 0)
        self.companion.outage.assert_awaited_once()


class Page:
    """The player's page as evaluate() sees it, and Qobuz's answers to the probe.
    `loaded`: the official player loaded; `ready`: with a signed-in session.
    `status`: what Qobuz answers the player's own account check, if not 200."""

    def __init__(self, browser, *, ready=True, loaded=True, probe=(401, 200), account=None, reloaded=None, status=None):
        self.ready, self.loaded, self.probe, self.account, self.reloaded = ready, loaded, probe, account, reloaded
        self.status = status
        self.expressions = []
        self.navigations = 0
        browser.evaluate = self.evaluate
        browser.command = self.command

    @property
    def probes(self):
        return self.expressions.count(getattr(driver, "PROBE", None))

    def age(self):
        """Milliseconds since the page finished loading: an hour ago."""
        return 3600000

    async def command(self, method, params):
        if method == "browsingContext.navigate":
            self.navigations += 1
            if self.reloaded:
                self.ready, self.loaded = self.reloaded
        return {}

    async def evaluate(self, expression, **_):
        self.expressions.append(expression)
        if expression == getattr(driver, "PROBE", None):
            if isinstance(self.probe, BaseException) or callable(self.probe):
                if callable(self.probe):
                    return await self.probe()
                raise self.probe
            return self.probe if isinstance(self.probe, str) else json.dumps(list(self.probe))
        if "__relay.account()" in expression:
            if self.status and expression == getattr(driver, "ACCOUNT_STATUS", None):
                return json.dumps({"http": self.status})
            if self.status:
                raise BrowserPageOperationError(expression, {"text": "Error: Firefox account validation failed"})
            if self.account:
                raise self.account
            return json.dumps({"id": 7})
        if expression == getattr(driver, "PAGE_AGE", None):
            return self.age()
        if expression == "!!window.__zbq?.ready() && !window.__relay?.ready()":
            return self.loaded and not self.ready
        if expression == "!!window.__zbq?.ready()":
            return self.loaded
        if expression == "!!window.__relay?.ready()":
            return self.ready
        if "__relay.prepare(" in expression:
            return json.dumps({"available": True, "duration_ms": 180000})
        if expression in ("window.__relay.local()", "window.__relay.localSelected()"):
            return True
        if "drain()" in expression:
            return json.dumps({"data": "AQID", "error": "", "format": {"sample_rate": 48000, "frames": 48000 * 180}})
        return None


class SlowPage(Page):
    """A page on a clock of its own: each navigation starts its load over. It
    finishes `loads` seconds later, never if None, and the player shows up
    with its account `boots` seconds after that. `later` replaces both from
    the second navigation on."""

    def __init__(self, browser, *, loads, boots=0, later=None, **page):
        super().__init__(browser, **{"ready": False, "loaded": False, **page})
        self.loads, self.boots, self.later = loads, boots, later
        self.now = self.navigated = 1000.0
        # When the page was loaded, and when Qobuz was asked.
        self.loaded_at, self.asked_at = [], []

    def __getattr__(self, name):
        # Stands in for the driver's asyncio and time.
        return getattr(asyncio, name)

    def monotonic(self):
        return self.now

    async def sleep(self, delay, result=None):
        self.now += delay
        await real_sleep(0)
        return result

    async def create_subprocess_exec(self, *_, **__):
        return live_process()

    def age(self):
        if self.loads is None or self.now < self.navigated + self.loads:
            return -1
        return round((self.now - self.navigated - self.loads) * 1000)

    async def command(self, method, params):
        if method == "browsingContext.navigate":
            self.navigations += 1
            self.loaded_at.append(self.now)
            if self.navigations > 1 and self.later:
                self.loads, self.boots = self.later
            self.navigated = self.now
            if self.loads is None or self.loads > 25:
                self.now += 25
                raise asyncio.TimeoutError()
            self.now += self.loads
        return {"contexts": [{"context": "page"}]}

    async def evaluate(self, expression, **options):
        self.ready = self.loaded = self.age() >= self.boots * 1000
        if expression == driver.PROBE:
            self.asked_at.append(self.now)
        return await super().evaluate(expression, **options)


class SlowLoadTests(unittest.IsolatedAsyncioTestCase):
    """A slow page is let finish; only one that finished or stopped without
    its player is loaded again, ever further apart."""

    async def cold(self, **page):
        """Firefox just started, with its first load under way."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        browser = Browser(Path(temp.name) / "profile", "fixture", headless=True)
        page = SlowPage(browser, **page)
        for target, stand_in in (("driver.asyncio", page), ("driver.time", page),
                                 ("driver.connect", AsyncMock(return_value=SimpleNamespace(state=State.OPEN))),
                                 ("driver.launch_command", lambda *_: ["firefox"])):
            patcher = patch(target, stand_in)
            patcher.start()
            self.addCleanup(patcher.stop)
        await browser.start(None)
        return browser, page

    async def ask(self, browser, page, seconds):
        """Callers that ask all the time; when the account came, if it did."""
        started, self.faults = page.now, []
        while page.now < started + seconds:
            try:
                await browser.account()
                return page.now - started
            except (BrowserNotReady, BrowserQobuzOutage) as error:
                self.faults.append(type(error))
                page.now += 0.5
        return None

    async def test_a_slow_load_is_left_to_finish(self):
        for loads, boots in ((45, 0), (45, 15), (60, 0), (60, 15), (90, 5)):
            with self.subTest(loads=loads, boots=boots):
                browser, page = await self.cold(loads=loads, boots=boots)
                self.assertIsNotNone(await self.ask(browser, page, 200))
                self.assertLess(page.now - page.navigated, loads + boots + 2)
                self.assertEqual(page.navigations, 1)
                # Once per load, however long it takes: is Qobuz down?
                self.assertEqual(page.probes, 1)
                self.assertEqual(set(self.faults), {BrowserNotReady})

    async def test_a_preparation_waits_for_a_slow_load_too(self):
        # The session is remembered for longer than an idle Firefox stays open:
        # a track may be the first to ask for a page that is still loading.
        for loads, boots in ((45, 0), (60, 15)):
            with self.subTest(loads=loads, boots=boots):
                browser, page = await self.cold(loads=loads, boots=boots)
                await browser.local()
                self.assertEqual((page.navigations, page.probes), (1, 0))

    async def test_a_stuck_load_is_started_again(self):
        browser, page = await self.cold(loads=None, later=(5, 1))
        took = await self.ask(browser, page, 400)
        self.assertIsNotNone(took)
        self.assertGreater(took, 90)
        self.assertLess(took, 150)
        self.assertEqual(page.navigations, 2)

    async def test_a_page_that_finished_without_its_player_is_started_again(self):
        browser, page = await self.cold(loads=3, boots=10**6, later=(3, 1))
        took = await self.ask(browser, page, 400)
        self.assertLess(took, 45)
        self.assertGreater(took, 20)
        self.assertEqual(page.navigations, 2)

    async def test_a_page_loaded_by_another_while_qobuz_was_asked_is_left_to_load(self):
        browser, page = await self.cold(loads=3, boots=10**6)
        async def answer():
            # A preparation, done since, asked for the page anew.
            page.loads, page.boots, page.navigated = 40, 0, page.now
            return json.dumps([401, 200])
        page.now += 60
        page.probe = answer
        self.assertIsNotNone(await self.ask(browser, page, 100))
        self.assertEqual(page.navigations, 1)

    async def test_a_cause_that_ends_after_any_number_of_reloads_is_recovered_from(self):
        # The worst moment: right after a load that still met the cause.
        for loads in (3, None):
            for reloads in (3, 4, 10):
                with self.subTest(loads=loads, reloads=reloads):
                    browser, page = await self.cold(loads=loads, boots=10**6)
                    while page.navigations < 1 + reloads:
                        self.assertIsNone(await self.ask(browser, page, 0.1))
                        self.assertLess(page.now, 5000)
                    ended = page.loaded_at[-1]
                    page.later = (3, 1)
                    self.assertIsNotNone(await self.ask(browser, page, 300))
                    self.assertLessEqual(page.now - ended, 140 if loads is None else 115)
                    self.assertEqual(page.navigations, 2 + reloads)

    async def test_a_page_that_never_works_is_loaded_ever_further_apart(self):
        for loads, navigations, probes in ((3, 22, 21), (None, 15, 17)):
            with self.subTest(loads=loads):
                browser, page = await self.cold(loads=loads, boots=10**6)
                self.assertIsNone(await self.ask(browser, page, 1800))
                gaps = [round(b - a) for a, b in zip(page.loaded_at, page.loaded_at[1:])]
                asked = [round(b - a) for a, b in zip(page.asked_at, page.asked_at[1:])]
                self.assertEqual((page.navigations, page.probes), (navigations, probes), (gaps, asked))
                self.assertEqual(set(self.faults), {BrowserNotReady})
                if loads:
                    # The first three as close as ever, then further and steady.
                    self.assertLess(max(gaps[:3]), 45)
                    self.assertGreaterEqual(gaps[3], 60)
                    self.assertGreaterEqual(min(gaps[4:]), 90)
                    self.assertLess(max(gaps), 110)
                # Qobuz is asked no more often than the page is loaded.
                self.assertGreaterEqual(min(asked[4:]), 90)

    async def test_qobuz_down_for_long_is_asked_about_no_faster_than_the_reloads(self):
        browser, page = await self.cold(loads=3, boots=10**6)
        self.assertIsNone(await self.ask(browser, page, 600))
        page.probe, page.later, loads, asked = (503, 503), (3, 1), page.navigations, page.probes
        self.assertIsNone(await self.ask(browser, page, 900))
        self.assertEqual(page.navigations, loads)
        self.assertLessEqual(page.probes - asked, 900 / 90 + 1)
        self.assertIn(BrowserQobuzOutage, self.faults)
        page.probe = (401, 200)
        self.assertLess(await self.ask(browser, page, 300), 120)

    async def test_a_load_by_a_preparation_counts_for_the_distance_too(self):
        browser, page = await self.cold(loads=3, boots=10**6)
        while page.navigations < 6:
            await self.ask(browser, page, 0.1)
            self.assertLess(page.now, 5000)
        self.assertIsNone(await self.ask(browser, page, 60))
        self.assertEqual(page.navigations, 6)
        with self.assertRaises(BrowserNotReady):
            await browser.reset_player()
        self.assertIsNone(await self.ask(browser, page, 200))
        gaps = [b - a for a, b in zip(page.loaded_at, page.loaded_at[1:])]
        self.assertGreaterEqual(gaps[6], 90, gaps)

    async def test_an_account_that_answers_starts_the_count_anew(self):
        browser, page = await self.cold(loads=3, boots=10**6)
        self.assertIsNone(await self.ask(browser, page, 900))
        page.loads, page.boots = 0, 0
        self.assertIsNotNone(await self.ask(browser, page, 60))
        page.boots, count = 10**6, len(page.loaded_at)
        self.assertIsNone(await self.ask(browser, page, 150))
        self.assertGreaterEqual(len(page.loaded_at) - count, 3)

    async def test_a_load_after_a_stuck_one_gets_its_own_time(self):
        browser, page = await self.cold(loads=None, later=(80, 5))
        self.assertIsNotNone(await self.ask(browser, page, 400))
        self.assertEqual(page.navigations, 2)

    async def test_qobuz_down_is_said_in_a_later_slow_load_too(self):
        browser, page = await self.cold(loads=45)
        self.assertIsNotNone(await self.ask(browser, page, 100))
        page.loads, page.probe = 80, (503, 0)
        with self.assertRaises(asyncio.TimeoutError):
            await browser.reset_player()
        self.assertIsNotNone(await self.ask(browser, page, 100))
        self.assertEqual(set(self.faults), {BrowserQobuzOutage})

    async def test_a_preparation_does_not_wait_for_a_page_that_finished_without_its_player(self):
        browser, page = await self.cold(loads=3, boots=10**6)
        started = page.now
        with self.assertRaises(BrowserNotReady):
            await browser.wait_ready()
        self.assertLess(page.now - started, 8)

    async def test_a_page_that_does_not_say_its_age_is_loaded_again(self):
        browser, page = await self.cold(loads=3, boots=10**6, later=(0, 0))
        page.age = lambda: None
        async def answer(expression, **options):
            page.ready = page.loaded = page.navigations > 1
            return await Page.evaluate(page, expression, **options)
        browser.evaluate = answer
        self.assertEqual((await browser.account()), {"id": 7})
        self.assertEqual(page.navigations, 2)

    async def test_qobuz_down_is_said_while_the_page_still_loads(self):
        browser, page = await self.cold(loads=80, probe=(503, 0))
        self.assertIsNotNone(await self.ask(browser, page, 200))
        self.assertEqual(set(self.faults), {BrowserQobuzOutage})
        self.assertEqual(page.navigations, 1)

    @unittest.skipUnless(shutil.which("node"), "runs the page's own script with Node")
    def test_the_age_of_a_page_counts_from_the_end_of_its_load(self):
        script = """
const [state, protocol, end] = JSON.parse(process.argv[1]);
globalThis.document = {readyState: state};
globalThis.location = {protocol};
Object.defineProperty(globalThis, "performance", {value: {now: () => 5000.4,
  getEntriesByType: () => end === null ? [] : [{loadEventEnd: end}]}});
console.log(JSON.stringify(%s));
""" % getattr(driver, "PAGE_AGE", "null")
        # A blank page is one whose first navigation has not arrived yet.
        for case, age in ((("complete", "https:", 2000), 3000), (("interactive", "https:", 0), -1), (("loading", "https:", 0), -1),
                          (("complete", "https:", 0), -1), (("complete", "about:", 2000), -1), (("complete", "https:", None), -1)):
            with self.subTest(case=case):
                run = subprocess.run(["node", "-e", script, json.dumps(case)], capture_output=True, text=True, timeout=30)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(json.loads(run.stdout), age)


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    """After an operation failed, the browser asks Qobuz once whether it is
    down; nothing else asks, and only 502, 503 or 504 from Qobuz count."""

    def browser(self, *, headless=False, **page):
        browser = Browser(Path("unused"), "fixture", headless=headless)
        browser.context = "page"
        return browser, Page(browser, **page)

    async def test_a_working_page_never_asks_qobuz(self):
        for headless in (False, True):
            with self.subTest(headless=headless):
                browser, page = self.browser(headless=headless, probe=(503, 503))
                self.assertEqual(await browser.account(), {"id": 7})
                await browser.wait_ready()
                await browser.local()
                await browser.prepare_capture("42", 27)
                await browser.start_capture("42", 27, already_started=True)
                self.assertEqual(page.probes, 0)
                self.assertFalse(any("qobuz.com/api.json" in expression for expression in page.expressions))
                self.assertEqual(page.navigations, 0)

    async def test_a_page_that_did_not_load_while_qobuz_is_down_is_an_outage(self):
        for answers, status in (((0, 503), 503), ((502, 0), 502), ((504, 503), 504)):
            with self.subTest(answers=answers):
                browser, page = self.browser(ready=False, loaded=False, probe=answers)
                with patch("driver.asyncio.sleep", new=AsyncMock()):
                    with self.assertRaises(BrowserQobuzOutage) as caught:
                        await browser.account()
                self.assertEqual(caught.exception.status, status)
                self.assertEqual(page.probes, 1)

    async def test_a_player_that_did_not_become_ready_is_left_to_its_operation(self):
        # A preparation retries this failure and asks Qobuz after its last
        # attempt; asking here would also ask on an attempt that a retry saves.
        browser, page = self.browser(ready=False, loaded=False, probe=(503, 503))
        with patch("driver.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(RuntimeError) as caught:
                await browser.wait_ready()
        self.assertNotIsInstance(caught.exception, BrowserQobuzOutage)
        self.assertEqual(str(caught.exception), "Firefox player did not become ready")
        self.assertEqual(page.probes, 0)

    async def test_a_player_without_session_is_expired_unless_qobuz_is_down(self):
        for operation in ("wait_ready", "account"):
            with self.subTest(operation=operation, qobuz="up"):
                browser, _ = self.browser(ready=False, probe=(401, 200))
                with patch("driver.asyncio.sleep", new=AsyncMock()):
                    with self.assertRaises(BrowserSessionExpired):
                        await getattr(browser, operation)()
            with self.subTest(operation=operation, qobuz="down"):
                # The player could not restore the session from an API that is down.
                browser, _ = self.browser(ready=False, probe=(503, 200))
                with patch("driver.asyncio.sleep", new=AsyncMock()):
                    with self.assertRaises(BrowserQobuzOutage) as caught:
                        await getattr(browser, operation)()
                self.assertEqual(caught.exception.status, 503)

    async def test_an_unloaded_page_while_qobuz_answers_is_not_ready_rather_than_expired(self):
        browser, _ = self.browser(ready=False, loaded=False, probe=(401, 200))
        with patch("driver.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(BrowserNotReady):
                await browser.account()
            with self.assertRaises(RuntimeError) as caught:
                await browser.wait_ready()
        self.assertEqual(str(caught.exception), "Firefox player did not become ready")

    async def test_only_502_503_and_504_from_qobuz_count_as_down(self):
        # Any other answer, a 5xx included, says nothing about an outage.
        for answers in ((500, 520), (501, 505), (500, 500), (429, 599)):
            with self.subTest(answers=answers):
                browser, _ = self.browser(ready=False, probe=answers)
                with patch("driver.asyncio.sleep", new=AsyncMock()):
                    with self.assertRaises(BrowserSessionExpired):
                        await browser.account()

    async def test_a_failed_account_check_is_blamed_on_qobuz_only_when_it_is_down(self):
        failure = BrowserPageOperationError("window.__relay.account()", {"text": "Error: Firefox account validation failed"})
        browser, _ = self.browser(account=failure, probe=(504, 0))
        with self.assertRaises(BrowserQobuzOutage) as caught:
            await browser.account()
        self.assertEqual(caught.exception.status, 504)
        browser, _ = self.browser(account=failure, probe=(400, 200))
        with self.assertRaises(BrowserPageOperationError) as caught:
            await browser.account()
        self.assertIs(caught.exception, failure)

    async def test_one_probe_answers_the_failures_of_thirty_seconds(self):
        browser, page = self.browser(ready=False, loaded=False, probe=(503, 503))
        with patch("driver.asyncio.sleep", new=AsyncMock()):
            for _ in range(5):
                with self.assertRaises(BrowserQobuzOutage):
                    await browser.account()
            self.assertEqual(page.probes, 1)
            # Thirty seconds later Qobuz answers again; it is asked again.
            asked, answers = browser.probed
            browser.probed = (asked - driver.PROBE_SECONDS - 1, answers)
            page.probe = (401, 200)
            with self.assertRaises(BrowserNotReady):
                await browser.account()
        self.assertEqual(page.probes, 2)

    async def test_a_probe_that_fails_claims_nothing(self):
        async def never():
            await asyncio.Event().wait()
        failures = {
            "timeout": asyncio.TimeoutError(),
            "closed": driver.__dict__.get("BrowserDisconnected", RuntimeError)("closed"),
            "page": BrowserPageOperationError("probe", {"text": "TypeError: NetworkError when attempting to fetch resource."}),
            "no answer": (0, 0),
            "malformed": "null",
            "hangs": never,
        }
        for name, probe in failures.items():
            with self.subTest(probe=name):
                browser, page = self.browser(ready=False, loaded=False, probe=probe)
                with patch("driver.asyncio.sleep", new=AsyncMock()), patch("driver.PROBE_WAIT", 0.05, create=True):
                    with self.assertRaises(BrowserNotReady):
                        await asyncio.wait_for(browser.account(), 5)
                self.assertEqual(page.navigations, 0)

    async def test_without_a_window_the_page_is_loaded_once_per_answer_of_qobuz(self):
        # A page that stays unloaded: four failures within thirty seconds share
        # one answer of Qobuz and one reload, not one reload each.
        browser, page = self.browser(headless=True, ready=False, loaded=False, probe=(401, 200))
        with patch("driver.asyncio.sleep", new=AsyncMock()):
            for _ in range(4):
                with self.assertRaises(BrowserNotReady):
                    await browser.account()
            self.assertEqual((page.probes, page.navigations), (1, 1))
            # A fresh answer, thirty seconds later, allows one more.
            asked, answers = browser.probed
            browser.probed = (asked - driver.PROBE_SECONDS - 1, answers)
            for _ in range(2):
                with self.assertRaises(BrowserNotReady):
                    await browser.account()
        self.assertEqual((page.probes, page.navigations), (2, 2))

    async def test_a_page_that_recovered_while_qobuz_was_asked_is_not_reloaded(self):
        # A preparation may load the shared page while the probe runs; the
        # page is read again before any reload.
        for recovered, outcome in (((True, True), {"id": 7}), ((False, True), BrowserSessionExpired)):
            with self.subTest(recovered=recovered):
                browser, page = self.browser(headless=True, ready=False, loaded=False, reloaded=(True, True))
                async def answer():
                    page.ready, page.loaded = recovered
                    return json.dumps([401, 200])
                page.probe = answer
                with patch("driver.asyncio.sleep", new=AsyncMock()):
                    if outcome is BrowserSessionExpired:
                        with self.assertRaises(BrowserSessionExpired):
                            await browser.account()
                    else:
                        self.assertEqual(await browser.account(), outcome)
                self.assertEqual(page.probes, 1)
                self.assertEqual(page.navigations, 0)

    async def test_a_page_a_preparation_holds_is_not_reloaded(self):
        browser, page = self.browser(headless=True, ready=False, loaded=False, probe=(401, 200), reloaded=(True, True))
        with patch("driver.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(BrowserNotReady):
                await browser.account(may_reload=lambda: False)
        self.assertEqual(page.navigations, 0)

    async def test_without_a_window_a_page_that_did_not_load_is_loaded_once_more(self):
        # The page left by an earlier failure, while Qobuz serves the player now.
        browser, page = self.browser(headless=True, ready=False, loaded=False, probe=(401, 200), reloaded=(True, True))
        with patch("driver.asyncio.sleep", new=AsyncMock()):
            self.assertEqual(await browser.account(), {"id": 7})
        self.assertEqual(page.navigations, 1)
        # Once only, then the earlier answer.
        browser, page = self.browser(headless=True, ready=False, loaded=False, probe=(401, 200))
        with patch("driver.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(BrowserNotReady):
                await browser.account()
        self.assertEqual(page.navigations, 1)

    async def test_the_sign_in_window_and_a_page_qobuz_cannot_serve_are_never_reloaded(self):
        cases = {
            "window": dict(headless=False, probe=(401, 200)),
            "qobuz down": dict(headless=True, probe=(503, 503)),
            "no answer": dict(headless=True, probe=(0, 0)),
            "player fails otherwise": dict(headless=True, probe=(401, 500)),
            "player loaded without session": dict(headless=True, loaded=True, probe=(401, 200)),
        }
        for name, case in cases.items():
            with self.subTest(case=name):
                case = {"loaded": False, **case}
                browser, page = self.browser(ready=False, reloaded=(True, True), **case)
                with patch("driver.asyncio.sleep", new=AsyncMock()):
                    with self.assertRaises(RuntimeError):
                        await browser.account()
                self.assertEqual(page.navigations, 0)

    async def test_an_expired_session_is_judged_inside_one_call(self):
        # A warm player whose session expired, while the API hangs: the polling,
        # the settling time and the probe fit what one /session waits for the
        # account (companion.ACCOUNT_WAIT), so the call says it expired.
        class Clock:
            """The driver's asyncio, adding up its pauses instead of taking them."""
            slept = 0
            def __getattr__(self, name):
                return getattr(asyncio, name)
            async def sleep(self, delay, result=None):
                Clock.slept += delay
                await real_sleep(0)
                return result
        async def hangs():
            await asyncio.Event().wait()
        browser, page = self.browser(headless=True, ready=False, loaded=True, probe=hangs)
        started = time.monotonic()
        with patch("driver.asyncio", Clock()):
            with self.assertRaises(BrowserSessionExpired):
                await browser.account()
        took = Clock.slept + time.monotonic() - started
        self.assertEqual(page.probes, 1)
        self.assertLessEqual(took, 16)

    def slow(self, browser, page, *, loaded_at=None, ready_at=None):
        """The driver's pauses, counted: the player loads and its session
        appears after that many of them."""
        self.pauses = 0
        async def sleep(_, result=None):
            self.pauses += 1
            if loaded_at is not None and self.pauses >= loaded_at:
                page.loaded = True
            if ready_at is not None and self.pauses >= ready_at:
                page.ready = page.loaded = True
        return patch("driver.asyncio.sleep", new=sleep)

    async def test_a_player_that_loads_late_is_waited_for(self):
        # Past the first six seconds: neither expired nor loaded again, and
        # Qobuz is asked nothing.
        for operation, loaded_at, ready_at in (("account", None, 90), ("account", 55, 100), ("wait_ready", 55, 100)):
            with self.subTest(operation=operation, loaded_at=loaded_at, ready_at=ready_at):
                browser, page = self.browser(headless=True, ready=False, loaded=False, probe=(401, 200))
                with self.slow(browser, page, loaded_at=loaded_at, ready_at=ready_at):
                    await getattr(browser, operation)()
                self.assertEqual((page.probes, page.navigations), (0, 0))

    async def test_a_loaded_player_gets_time_to_show_its_account(self):
        # Expired needs the player loaded and without an account all through
        # the settling time, counted from when it was first seen loaded.
        for operation in ("account", "wait_ready"):
            with self.subTest(operation=operation):
                browser, page = self.browser(headless=True, ready=False, loaded=True, probe=(401, 200))
                with self.slow(browser, page):
                    with self.assertRaises(BrowserSessionExpired):
                        await getattr(browser, operation)()
                self.assertEqual(self.pauses, driver.READY_POLLS + driver.SETTLE_POLLS)
                self.assertEqual(page.navigations, 0)

    async def test_a_page_reloaded_and_still_loading_is_not_expired(self):
        browser, page = self.browser(headless=True, ready=False, loaded=False, probe=(401, 200))
        with self.slow(browser, page):
            with self.assertRaises(BrowserNotReady):
                await browser.account()
        self.assertEqual((page.probes, page.navigations), (1, 1))

    @unittest.skipUnless(shutil.which("node"), "runs the page's own scripts with Node")
    def test_the_account_check_says_the_status_and_changes_nothing_else(self):
        # The player's own account(), from capture.js: one request, its status
        # when it is not a success, and the page's fetch left as it was.
        script = """
const fs = require("node:fs");
const [status, body] = JSON.parse(process.argv[1]), calls = [];
globalThis.window = globalThis;
globalThis.MediaSource = class { addSourceBuffer() {} endOfStream() {} };
globalThis.SourceBuffer = class { appendBuffer() {} abort() {} remove() {} };
globalThis.HTMLMediaElement = class {};
const state = {user: {token: "page-token"}};
const root = {__reactFiberX: {memoizedProps: {store: {getState: () => state, dispatch() {}}}}};
globalThis.document = {getElementById: () => root};
const page = globalThis.fetch = async (url, options) => {
  calls.push(url);
  if (!status) throw new TypeError("NetworkError");
  return new Response(body, {status});
};
(0, eval)(fs.readFileSync(process.argv[2], "utf8"));
(async () => {
  let answer = null, error = null;
  try { answer = await (%s); } catch (failure) { error = String(failure); }
  console.log(JSON.stringify({answer, error, calls: calls.length, kept: globalThis.fetch === page}));
})();
""" % getattr(driver, "ACCOUNT_STATUS", "Promise.reject(new Error('no script'))")
        capture = str(Path(driver.__file__).with_name("capture.js"))
        for status, body in ((200, '{"id":7}'), (401, "secret"), (403, "secret"), (429, "secret"), (500, "secret"),
                             (200, "<html>"), (200, "{}"), (0, "")):
            with self.subTest(status=status, body=body):
                run = subprocess.run(["node", "-e", script, json.dumps([status, body]), capture],
                                     capture_output=True, text=True, timeout=30)
                self.assertEqual(run.returncode, 0, run.stderr)
                output = json.loads(run.stdout)
                self.assertEqual((output["calls"], output["kept"]), (1, True))
                if body == '{"id":7}':
                    self.assertEqual(json.loads(output["answer"])["session"]["user_id"], 7)
                elif status >= 400:
                    self.assertEqual(json.loads(output["answer"]), {"http": status})
                else:
                    self.assertIsNone(output["answer"])
                    self.assertTrue(output["error"])

    @unittest.skipUnless(shutil.which("node"), "runs the probe's own script with Node")
    def test_the_probe_gives_up_on_a_hanging_qobuz_within_its_bound(self):
        # The page's own abort ends the requests before Python stops waiting,
        # so the question leaves nothing running in the page.
        script = """
const calls = [];
globalThis.fetch = (url, options) => new Promise((_, reject) => {
  calls.push(url);
  options.signal.addEventListener("abort", () => reject(options.signal.reason));
});
// Node does not wait for AbortSignal.timeout's timer; a page does.
const alive = setInterval(() => {}, 1000), started = Date.now();
(async () => {
  const result = JSON.parse(await (%s));
  clearInterval(alive);
  console.log(JSON.stringify({result, took: Date.now() - started, calls}));
})();
""" % driver.PROBE
        run = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        output = json.loads(run.stdout)
        self.assertEqual(output["result"], [0, 0])
        self.assertEqual(len(output["calls"]), 2)
        self.assertLess(output["took"], driver.PROBE_WAIT * 1000)

    @unittest.skipUnless(shutil.which("node"), "runs the probe's own script with Node")
    def test_the_probe_asks_qobuz_without_the_session_and_reads_failures_as_no_answer(self):
        script = """
const answers = JSON.parse(process.argv[1]), calls = [];
globalThis.fetch = (url, options) => {
  calls.push({url, method: options.method || "GET", cache: options.cache, headers: options.headers || {},
              signal: options.signal instanceof AbortSignal});
  const answer = answers[calls.length - 1];
  return answer === "reject" ? Promise.reject(new TypeError("NetworkError")) : Promise.resolve({status: answer});
};
(async () => console.log(JSON.stringify({result: JSON.parse(await (%s)), calls})))();
""" % getattr(driver, "PROBE", "Promise.reject(new Error('no probe'))")
        for answers, expected in (([401, 200], [401, 200]), ([503, 503], [503, 503]), (["reject", 504], [0, 504]),
                                  (["reject", "reject"], [0, 0])):
            with self.subTest(answers=answers):
                run = subprocess.run(["node", "-e", script, json.dumps(answers)], capture_output=True, text=True, timeout=30)
                self.assertEqual(run.returncode, 0, run.stderr)
                output = json.loads(run.stdout)
                self.assertEqual(output["result"], expected)
                api, player = output["calls"]
                self.assertEqual(api["url"], "https://www.qobuz.com/api.json/0.2/user/get")
                self.assertEqual(api["headers"], {"X-App-Id": "798273057"})
                self.assertEqual((api["method"], player["method"]), ("GET", "HEAD"))
                self.assertEqual(player["url"], "https://play.qobuz.com/")
                self.assertTrue(all(call["cache"] == "no-store" and call["signal"] for call in output["calls"]))

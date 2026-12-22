"""Settings do not start a browser before the login action."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
import unittest.mock
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from setup import Setup
from driver import Browser, BrowserPageOperationError, BrowserQobuzOutage, BrowserSessionExpired
from bidi_fixture import ClosedSocket, live_process
from websockets.protocol import State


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
            account=AsyncMock(), session=None)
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
        browser.ws = ClosedSocket(State.OPEN)
        browser.process = live_process()
        async def start(**_):
            self.companion.browser = browser
        self.companion.start_browser.side_effect = start
        async def account(**_):
            return await browser.account()
        self.companion.account.side_effect = account
        with patch("setup.asyncio.sleep", new=AsyncMock()):
            await self.setup.action({"action": "login"})
            await asyncio.gather(self.setup.task, return_exceptions=True)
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
        self.assertEqual(browser.evaluate.await_count, 61)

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

    async def test_qobuz_outage_events_fail_fast_without_blaming_session(self):
        for status in (502, 503, 504):
            with self.subTest(status=status):
                browser = Browser(self.root, "fixture")
                browser.context = "ctx-1"
                browser._observe_event({
                    "type": "event",
                    "method": "network.responseCompleted",
                    "params": {
                        "context": "ctx-1",
                        "navigation": "nav-1",
                        "response": {"url": "https://play.qobuz.com/", "status": status},
                    },
                })
                browser.evaluate = AsyncMock(return_value=False)
                with self.assertRaises(BrowserQobuzOutage) as caught:
                    await browser.wait_ready()
                self.assertEqual(caught.exception.status, status)
                browser.evaluate.assert_not_awaited()

    async def test_non_qobuz_502_is_ignored_and_200_clears_navigation_outage(self):
        browser = Browser(self.root, "fixture")
        browser.context = "ctx-1"
        browser._observe_event({
            "type": "event",
            "method": "network.responseCompleted",
            "params": {
                "context": "ctx-1",
                "navigation": None,
                "response": {"url": "https://analytics.example.invalid/ping", "status": 502},
            },
        })
        self.assertIsNone(browser.navigation_outage)
        self.assertIsNone(browser.request_outage)
        browser._observe_event({
            "type": "event",
            "method": "network.responseCompleted",
            "params": {
                "context": "ctx-1",
                "navigation": "nav-1",
                "response": {"url": "https://play.qobuz.com/", "status": 502},
            },
        })
        self.assertEqual(browser.navigation_outage, 502)
        browser._observe_event({
            "type": "event",
            "method": "network.responseCompleted",
            "params": {
                "context": "ctx-1",
                "navigation": "nav-2",
                "response": {"url": "https://play.qobuz.com/", "status": 200},
            },
        })
        self.assertIsNone(browser.navigation_outage)

    async def test_evaluate_maps_qobuz_outage_exception_without_leaking_text(self):
        browser = Browser(self.root, "fixture")
        browser.context = "ctx-1"
        browser.command = AsyncMock(return_value={
            "type": "exception",
            "exceptionDetails": {"text": "Error: QobuzOutage:503 at https://www.qobuz.com/api?token=secret"},
        })
        with self.assertRaises(BrowserQobuzOutage) as caught:
            await browser.evaluate("window.__relay.account()")
        self.assertEqual(caught.exception.status, 503)
        self.assertNotIn("secret", str(caught.exception))

    def _subrequest_5xx(self, browser, status, url="https://www.qobuz.com/api.json/0.2/track/getFileUrl"):
        browser._observe_event({
            "type": "event",
            "method": "network.responseCompleted",
            "params": {"context": "ctx-1", "navigation": None, "response": {"url": url, "status": status}},
        })

    async def test_a_passing_subrequest_5xx_does_not_stop_the_capture(self):
        browser = Browser(self.root, "fixture")
        browser.context = "ctx-1"
        empty = json.dumps({"data": "", "error": "", "format": None})
        first = {"data": "AQID", "format": {"bits": 24}, "error": ""}
        drains = [empty, json.dumps(first)]
        async def evaluate(expression, **_):
            if "drain()" in expression:
                if len(drains) == 2:
                    self._subrequest_5xx(browser, 503)
                return drains.pop(0)
            if expression == "window.__relay.localSelected()":
                return True
            return None
        browser.evaluate = AsyncMock(side_effect=evaluate)
        browser.reset_player = AsyncMock()
        browser.local = AsyncMock()
        with patch("driver.asyncio.sleep", new=AsyncMock()):
            self.assertEqual(await browser.start_capture("42", 27), first)
        browser.reset_player.assert_not_awaited()

    async def test_persistent_subrequest_5xx_reports_the_outage_after_the_same_retry(self):
        browser = Browser(self.root, "fixture")
        browser.context = "ctx-1"
        empty = json.dumps({"data": "", "error": "", "format": None})
        async def evaluate(expression, **_):
            if "drain()" in expression:
                self._subrequest_5xx(browser, 503)
                return empty
            if expression == "window.__relay.localSelected()":
                return True
            return None
        browser.evaluate = AsyncMock(side_effect=evaluate)
        browser.reset_player = AsyncMock()
        browser.local = AsyncMock()
        with patch("driver.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(BrowserQobuzOutage) as caught:
                await browser.start_capture("42", 27)
        self.assertEqual(caught.exception.status, 503)
        # The same budget as an empty capture without any 5xx: one retry.
        browser.reset_player.assert_awaited_once()
        self.assertEqual(browser.evaluate.await_count, 244)

    async def test_a_5xx_only_in_an_earlier_attempt_is_not_reported_as_an_outage(self):
        browser = Browser(self.root, "fixture")
        browser.context = "ctx-1"
        empty = json.dumps({"data": "", "error": "", "format": None})
        retried = []
        async def evaluate(expression, **_):
            if "drain()" in expression and not retried:
                self._subrequest_5xx(browser, 502)
            if "drain()" in expression:
                return empty
            if expression == "window.__relay.localSelected()":
                return True
            return None
        browser.evaluate = AsyncMock(side_effect=evaluate)
        browser.reset_player = AsyncMock(side_effect=lambda: retried.append(True))
        browser.local = AsyncMock()
        with patch("driver.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(RuntimeError) as caught:
                await browser.start_capture("42", 27)
        self.assertNotIsInstance(caught.exception, BrowserQobuzOutage)
        self.assertEqual(str(caught.exception), "The player delivered no initial media after one retry")

    def _sign_in_browser(self, failures):
        """A visible browser whose account check fails with each of `failures`
        in turn; the user closes Firefox after the last one if it fails."""
        browser = SimpleNamespace(process=SimpleNamespace(returncode=None), connected=True, close=AsyncMock(), remember_session=AsyncMock())
        async def start(**_):
            self.companion.browser = browser
        self.companion.start_browser.side_effect = start
        remaining = list(failures)
        async def account(**_):
            if remaining:
                failure = remaining.pop(0)
                if failure is not None:
                    if not remaining:
                        browser.process.returncode = 0
                    raise failure
            return {"id": 1}
        self.companion.account.side_effect = account
        return browser

    async def test_a_passing_outage_during_sign_in_keeps_the_window_and_completes(self):
        browser = self._sign_in_browser([BrowserQobuzOutage(503), None])
        with patch("setup.asyncio.sleep", new=AsyncMock()):
            await self.setup.action({"action": "login"})
            await self.setup.task
        self.assertEqual(self.setup.phase, "verify")
        self.assertEqual(self.setup.problem_code, "")
        browser.remember_session.assert_awaited_once()
        self.assertEqual(self.companion.account.await_count, 3)

    async def test_sign_in_reports_an_outage_when_it_ends_on_one(self):
        browser = self._sign_in_browser([BrowserQobuzOutage(502), BrowserQobuzOutage(502)])
        with patch("setup.asyncio.sleep", new=AsyncMock()):
            await self.setup.action({"action": "login"})
            await self.setup.task
        snapshot = self.setup.snapshot()
        self.assertEqual(self.companion.account.await_count, 2)
        self.assertEqual(snapshot["phase"], "login")
        self.assertEqual(snapshot["problem_code"], "qobuz_outage")
        self.assertEqual(snapshot["problem_status"], 502)
        self.assertIn("502", snapshot["problem"])
        browser.remember_session.assert_not_awaited()
        browser.close.assert_awaited_once()

    async def test_sign_in_ending_on_another_failure_does_not_report_an_outage(self):
        self._sign_in_browser([BrowserQobuzOutage(503), RuntimeError("Not signed in")])
        with patch("setup.asyncio.sleep", new=AsyncMock()):
            await self.setup.action({"action": "login"})
            await self.setup.task
        self.assertEqual(self.setup.phase, "login")
        self.assertEqual(self.setup.problem, "Sign-in did not complete. Try again in Firefox.")
        self.assertEqual(self.setup.problem_code, "")
        self.assertEqual(self.setup.problem_status, 0)

    def _player_without_session(self, browser):
        """The official player loaded, but no signed-in account in it."""
        async def evaluate(expression, **_):
            return "__zbq?.ready() &&" in expression
        browser.evaluate = AsyncMock(side_effect=evaluate)

    async def test_an_expired_session_is_reported_as_expired_despite_a_passing_5xx(self):
        for operation in ("wait_ready", "account"):
            with self.subTest(operation=operation):
                browser = Browser(self.root, "fixture")
                browser.context = "ctx-1"
                self._subrequest_5xx(browser, 503, "https://static.qobuz.com/js/app.js")
                self._player_without_session(browser)
                with patch("driver.asyncio.sleep", new=AsyncMock()):
                    with self.assertRaises(BrowserSessionExpired):
                        await getattr(browser, operation)()

    async def test_an_api_5xx_on_a_player_without_session_is_an_outage(self):
        for operation in ("wait_ready", "account"):
            with self.subTest(operation=operation):
                browser = Browser(self.root, "fixture")
                browser.context = "ctx-1"
                self._subrequest_5xx(browser, 504, "https://www.qobuz.com/api.json/0.2/user/login")
                self._player_without_session(browser)
                with patch("driver.asyncio.sleep", new=AsyncMock()):
                    with self.assertRaises(BrowserQobuzOutage) as caught:
                        await getattr(browser, operation)()
                self.assertEqual(caught.exception.status, 504)

    async def test_an_account_page_error_is_not_blamed_on_a_passing_static_5xx(self):
        browser = Browser(self.root, "fixture")
        browser.context = "ctx-1"
        async def evaluate(expression, **_):
            if "__relay.account()" in expression:
                self._subrequest_5xx(browser, 502, "https://static.qobuz.com/img/cover.jpg")
                raise BrowserPageOperationError(expression, {"text": "Error: Firefox account validation failed"})
            return True
        browser.evaluate = AsyncMock(side_effect=evaluate)
        with self.assertRaises(BrowserPageOperationError) as caught:
            await browser.account()
        self.assertNotIsInstance(caught.exception, BrowserQobuzOutage)

    def _failed_page(self, browser, status):
        browser._observe_event({
            "type": "event",
            "method": "network.responseCompleted",
            "params": {"context": "ctx-1", "navigation": "nav-1",
                       "response": {"url": "https://play.qobuz.com/", "status": status}},
        })

    async def test_account_reloads_a_page_left_by_an_earlier_outage(self):
        browser = Browser(self.root, "fixture")
        browser.context = "ctx-1"
        self._failed_page(browser, 503)
        async def reload():
            browser.navigation_outage = None
        browser.reset_player = AsyncMock(side_effect=reload)
        async def evaluate(expression, **_):
            if "__relay.account()" in expression:
                return json.dumps({"id": 7})
            return True
        browser.evaluate = AsyncMock(side_effect=evaluate)
        self.assertEqual(await browser.account(), {"id": 7})
        browser.reset_player.assert_awaited_once()

    async def test_account_reports_an_outage_only_from_its_own_reload(self):
        browser = Browser(self.root, "fixture")
        browser.context = "ctx-1"
        self._failed_page(browser, 503)
        browser.reset_player = AsyncMock(side_effect=BrowserQobuzOutage(502))
        browser.evaluate = AsyncMock(return_value=False)
        with self.assertRaises(BrowserQobuzOutage) as caught:
            await browser.account()
        self.assertEqual(caught.exception.status, 502)
        browser.reset_player.assert_awaited_once()
        browser.evaluate.assert_not_awaited()

    async def test_a_later_account_check_ignores_a_5xx_from_an_earlier_operation(self):
        browser = Browser(self.root, "fixture")
        browser.context = "ctx-1"
        ready = [True]
        async def evaluate(expression, **_):
            if "__relay.account()" in expression:
                return json.dumps({"id": 7})
            if "__zbq?.ready() &&" in expression:
                return True
            return ready[0]
        browser.evaluate = AsyncMock(side_effect=evaluate)
        self.assertEqual(await browser.account(), {"id": 7})
        # A capture that ran on this page saw the API answer 503.
        self._subrequest_5xx(browser, 503, "https://www.qobuz.com/api.json/0.2/track/getFileUrl")
        # Later the session is gone; nothing in this check answered 5xx.
        ready[0] = False
        with patch("driver.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(BrowserSessionExpired) as caught:
                await browser.account()
        self.assertNotIsInstance(caught.exception, BrowserQobuzOutage)

    async def test_account_does_not_reload_a_page_a_preparation_holds(self):
        browser = Browser(self.root, "fixture")
        browser.context = "ctx-1"
        self._failed_page(browser, 503)
        browser.reset_player = AsyncMock()
        browser.evaluate = AsyncMock(return_value=False)
        with self.assertRaises(BrowserQobuzOutage) as caught:
            await browser.account(reload=False)
        self.assertEqual(caught.exception.status, 503)
        browser.reset_player.assert_not_awaited()

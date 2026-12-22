import asyncio
import base64
import json
from pathlib import Path
import struct
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
import unittest.mock
from unittest.mock import patch, AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from companion import CAPTURE_ATTEMPTS, Companion, Job, run as companion_run
from driver import Browser, BrowserNotReady, BrowserQobuzOutage, BrowserSessionExpired
from bidi_fixture import ClosedSocket, live_process
from setup import Setup
from test_setup import Page
import companion
import driver
from websockets.protocol import State

POLL = asyncio.sleep


class QuickPolls:
    """The driver's asyncio, with its polling pauses cut to a yield."""
    def __getattr__(self, name):
        return getattr(asyncio, name)

    @staticmethod
    async def sleep(_, result=None):
        await POLL(0)
        return result
from launch import command, normalize, storage_paths
from pcm import header


class FormatTests(unittest.TestCase):
    def test_wave_preserves_rate_depth_and_frame_count(self):
        prefix, size = header(
            dict(bits=24, channels=2, sample_rate=192000, frames=97994240)
        )
        self.assertEqual(size, 587965440)
        self.assertEqual(len(prefix), 44)
        self.assertEqual(struct.unpack_from("<I", prefix, 24)[0], 192000)
        self.assertEqual(struct.unpack_from("<H", prefix, 34)[0], 24)
        self.assertEqual(struct.unpack_from("<I", prefix, 40)[0], size)

    def test_rejects_unsupported_or_impossible_formats(self):
        for changes in [
            dict(bits=32),
            dict(channels=0),
            dict(frames=0),
            dict(frames=2**40),
        ]:
            with self.assertRaises(ValueError):
                header(
                    dict(bits=24, channels=2, sample_rate=192000, frames=100, **{})
                    | changes
                )

    def test_flatpak_grant_is_scoped_and_paths_are_arguments(self):
        with patch("launch.sys.platform", "linux"), patch(
            "launch.shutil.which", return_value="/usr/bin/flatpak"
        ):
            result = command("flatpak", "", Path("/tmp/QBZ profile"), 12345, True)
        profile = str(Path("/tmp/QBZ profile").resolve())
        self.assertIn("--filesystem=" + profile, result)
        self.assertEqual(result[result.index("--profile") + 1], profile)
        self.assertNotIn("override", result)
        self.assertIn("--headless", result)
        self.assertEqual(
            normalize("/Applications/Firefox.app"),
            Path("/Applications/Firefox.app/Contents/MacOS/firefox"),
        )


class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        args = SimpleNamespace(data=root / "data", cache=root / "cache", port=0)
        self.companion = Companion(args)
        app = web.Application(client_max_size=65536)
        app.router.add_post("/session", self.companion.rpc)
        app.router.add_post("/stop", self.companion.rpc)
        app.router.add_post("/warm", self.companion.rpc)
        app.router.add_get("/audio/{ticket}", self.companion.media)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.companion.close()
        self.temp.cleanup()

    async def test_rpc_rejects_missing_key_before_launching_browser(self):
        result = await self.client.post("/session", json={})
        self.assertEqual(result.status, 403)
        self.assertIsNone(self.companion.browser)

    async def test_warming_requires_authorization_and_completed_login(self):
        self.companion.warm_browser = AsyncMock()
        response = await self.client.post("/warm", json={})
        self.assertEqual(response.status, 403)
        self.companion.setup = SimpleNamespace(phase="waiting", cancel=AsyncMock(), settled=AsyncMock())
        response = await self.client.post("/warm", headers={"Authorization": "Bearer " + self.companion.key}, json={})
        self.assertFalse((await response.json())["accepted"])
        self.companion.warm_browser.assert_not_awaited()

    async def test_browsing_does_not_wait_for_firefox_or_start_duplicate_warming(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def warm():
            entered.set()
            await release.wait()
        self.companion.setup = SimpleNamespace(phase="ready", cancel=AsyncMock(), settled=AsyncMock())
        self.companion.warm_browser = AsyncMock(side_effect=warm)
        for _ in range(2):
            response = await asyncio.wait_for(self.client.post("/warm", headers={"Authorization": "Bearer " + self.companion.key}, json={}), 1)
            self.assertTrue((await response.json())["accepted"])
            await entered.wait()
        self.companion.warm_browser.assert_awaited_once()
        release.set()
        await self.companion.warm_task

    async def test_warming_prepares_session_without_selecting_output_or_playing(self):
        browser = SimpleNamespace(wait_ready=AsyncMock(), local=AsyncMock(), start_capture=AsyncMock(), close=AsyncMock())
        self.companion.browser = browser
        self.companion.start_browser = AsyncMock()
        self.companion.account = AsyncMock()
        await self.companion.warm_browser()
        browser.wait_ready.assert_awaited_once()
        self.companion.account.assert_awaited_once()
        browser.local.assert_not_awaited()
        browser.start_capture.assert_not_awaited()
        self.assertIsNotNone(self.companion.idle_task)

    async def test_shutdown_cancels_warming_and_its_idle_timer(self):
        waiting = asyncio.Event()
        self.companion.start_browser = AsyncMock(side_effect=waiting.wait)
        self.companion.warm_task = asyncio.create_task(self.companion.warm_browser())
        await asyncio.sleep(0)
        await self.companion.close()
        self.assertIsNone(self.companion.warm_task)
        self.assertIsNone(self.companion.idle_task)

    async def test_expired_browser_session_returns_an_actionable_error(self):
        self.companion.setup = SimpleNamespace(phase="ready", cancel=AsyncMock(), settled=AsyncMock())
        self.companion.session = {"fixture": True}
        self.companion.account = AsyncMock(side_effect=BrowserSessionExpired("fixture"))
        response = await self.client.post("/session", headers={"Authorization": "Bearer " + self.companion.key}, json={})
        self.assertEqual(response.status, 401)
        self.assertEqual((await response.json())["code"], "session_expired")
        self.assertEqual(self.companion.setup.phase, "login")
        self.assertIsNone(self.companion.session)

    async def test_expired_session_releases_the_audio_preparation(self):
        self.companion.setup = SimpleNamespace(phase="ready", cancel=AsyncMock(), settled=AsyncMock())
        self.companion.start_browser = AsyncMock(side_effect=BrowserSessionExpired("fixture"))
        job = Job("42", 27, "fixture", self.companion.cache / "fixture.wav")
        await self.companion.prepare(job)
        self.assertTrue(job.first.is_set())
        self.assertTrue(job.finished.is_set())
        self.assertEqual(job.error_code, "session_expired")
        self.assertEqual(self.companion.setup.phase, "login")

    async def test_ranges_head_and_invalid_ranges(self):
        path = self.companion.cache / "test.wav"
        path.write_bytes(b"0123456789")
        job = Job("1", 27, "test", path)
        job.size = job.available = 10
        job.first.set()
        job.finished.set()
        self.companion.tickets["test"] = job
        self.companion.jobs[("1", 27)] = job
        response = await self.client.get("/audio/test", headers={"Range": "bytes=2-5"})
        self.assertEqual(response.status, 206)
        self.assertEqual(response.headers["Content-Range"], "bytes 2-5/10")
        self.assertEqual(await response.read(), b"2345")
        response = await self.client.head("/audio/test")
        self.assertEqual(response.headers["Content-Length"], "10")
        self.assertEqual(await response.read(), b"")
        for value in ["bytes=20-", "bytes=8-2", "bytes=1-2,4-5"]:
            response = await self.client.get("/audio/test", headers={"Range": value})
            self.assertEqual(response.status, 416)
        response = await self.client.post("/audio/test")
        self.assertEqual(response.status, 405)
        self.assertEqual(job.readers, 0)

    async def test_old_stop_ticket_cannot_cancel_a_new_preparation(self):
        job = Job("42", 27, "new", self.companion.cache / "pending.wav")
        job.task = asyncio.create_task(asyncio.sleep(100))
        self.companion.jobs[("42", 27)] = job
        self.companion.tickets["new"] = job
        response = await self.client.post(
            "/stop",
            headers={"Authorization": "Bearer " + self.companion.key},
            json={"ticket": "old"},
        )
        self.assertEqual(response.status, 200)
        self.assertFalse(job.task.cancelled())
        response = await self.client.post(
            "/stop",
            headers={"Authorization": "Bearer " + self.companion.key},
            json={"ticket": "new"},
        )
        self.assertEqual(response.status, 200)
        await asyncio.sleep(0)
        self.assertTrue(job.task.cancelled())

    async def test_pending_preparation_returns_a_ticket_without_inventing_format(self):
        job = Job("42", 27, "pending", self.companion.cache / "pending.wav")
        job.first.wait = AsyncMock(side_effect=asyncio.TimeoutError)
        self.companion.jobs[("42", 27)] = job
        self.companion.account = AsyncMock(
            return_value={"session": {"entitlements": {"lossless_streaming": True}}}
        )
        response = await self.companion.resolve({"track": "42", "quality": 27})
        result = json.loads(response.text)
        self.assertEqual(response.status, 200)
        self.assertEqual(result["format"], {"codec": "wav"})
        self.assertTrue(result["url"].endswith("/audio/pending"))

    async def test_a_track_already_prepared_is_handed_over_without_the_browser(self):
        # Chilpa opens a track again at its turn when opening it ahead timed out.
        # The audio is already here; checking the account would start Firefox,
        # closed meanwhile, and leave seconds of silence between two tracks.
        job = Job("42", 27, "ready", self.companion.cache / "ready.wav")
        job.format = {"codec": "wav", "sample_rate": 44100}
        job.first.set()
        job.finished.set()
        self.companion.jobs[("42", 27)] = job
        self.companion.tickets["ready"] = job
        self.companion.account = AsyncMock(side_effect=AssertionError("the browser was asked"))
        response = await self.companion.resolve({"track": "42", "quality": 27})
        self.assertEqual(response.status, 200)
        self.assertTrue(json.loads(response.text)["url"].endswith("/audio/ready"))
        self.companion.account.assert_not_awaited()
        self.companion.setup = SimpleNamespace(phase="login", cancel=AsyncMock(), settled=AsyncMock())
        self.companion.account = AsyncMock(return_value={"session": {"entitlements": {}}})
        response = await self.companion.resolve({"track": "42", "quality": 27})
        self.assertEqual(response.status, 403, "after signing out the account is asked again")

    async def test_a_track_whose_preparation_failed_checks_the_account_again(self):
        job = Job("42", 27, "failed", self.companion.cache / "failed.wav")
        job.error, job.error_code = "Capture failed", "capture_failed"
        job.first.set()
        job.finished.set()
        self.companion.jobs[("42", 27)] = job
        self.companion.account = AsyncMock(return_value={"session": {"entitlements": {}}})
        response = await self.companion.resolve({"track": "42", "quality": 27})
        self.assertEqual(response.status, 403)
        self.companion.account.assert_awaited_once()

    async def test_catalog_metadata_is_bound_to_the_requested_track(self):
        self.companion.account = AsyncMock(return_value={"session": {"entitlements": {"lossless_streaming": True}}})
        async def prepared(job):
            job.first.set()
            job.finished.set()
        self.companion.prepare = AsyncMock(side_effect=prepared)
        for index, metadata in enumerate([
            {"track":"42","duration_ms":180000,"available":True},
            {"track":"other","duration_ms":180000,"available":True},
            {"track":"44","duration_ms":True,"available":True},
            {"track":"45","duration_ms":180000},
        ]):
            track = str(42 + index)
            self.companion.jobs.clear()
            await self.companion.resolve({"track":track,"quality":27,"metadata":metadata})
            supplied = self.companion.jobs[(track,27)].metadata
            if index == 0:
                self.assertEqual(supplied, {"duration_ms":180000,"available":True})
            else:
                self.assertIsNone(supplied)

    def retried(self, pcm, attempts, gate=None):
        """A capture that decodes `attempts[n]` bytes of `pcm` on try n, after the gate."""
        form = {"codec": "flac", "sample_rate": 44100, "channels": 2, "bits": 16, "frames": len(pcm) // 4, "md5": ""}
        prefix, length = header(form)
        served = []
        async def capture(job, timings, mark, info, deadline=None):
            served.append(job.available)
            if job.format is None:
                job.format = {**form, "codec": "wav"}
                job.size, job.header = len(prefix) + length, len(prefix)
                job.path.write_bytes(prefix)
                job.available = len(prefix)
            attempt = attempts[len(served) - 1]
            if isinstance(attempt, Exception):
                raise attempt
            if gate and len(served) > 1:
                await gate.wait()
            stream = asyncio.StreamReader()
            stream.feed_data(attempt)
            stream.feed_eof()
            decoded = await self.companion.collect_pcm(job, SimpleNamespace(stdout=stream), timings, info, job.available)
            job.first.set()
            if decoded != job.size:
                raise RuntimeError("Decoded samples did not match the complete track length")
        self.companion.capture = capture
        return prefix, served

    @unittest.skipIf(sys.platform == "win32", "the stand-in decoder is a POSIX shell script running cat")
    async def test_a_retry_that_decodes_other_audio_ends_instead_of_hanging(self):
        """The real capture, with `cat` for FFmpeg: once the collector stops on a
        difference, nothing reads FFmpeg's output, and feeding it must not wait."""
        decoder = Path(self.temp.name) / "decoder"
        # What it says names a file by a path longer than what the log keeps.
        named = "/home/Ana P\u00e9rez/" + "music/" * 200 + "x: Invalid data"
        decoder.write_text(f"#!/bin/sh\necho '{named}' >&2\nexec cat\n", encoding="utf-8")
        decoder.chmod(0o755)
        mib = 1 << 20
        form = {"codec": "flac", "sample_rate": 44100, "channels": 2, "bits": 16, "frames": 4 * mib // 4, "md5": ""}
        class Page:
            def __init__(self):
                self.sent, self.process, self.connected = 0, SimpleNamespace(returncode=None), True
                self.reset_player, self.local = AsyncMock(), AsyncMock()
            def value(self):
                chunk = bytes(min(mib, 4 * mib - self.sent))
                self.sent += len(chunk)
                return {"data": base64.b64encode(chunk).decode(), "ended": not chunk,
                        "error": "", "format": form, "queued": 0}
            async def prepare_capture(self, track, quality, metadata=None):
                return {"duration_ms": round(mib / 44.1), "available": True}, self.value()
            async def evaluate(self, expression):
                return json.dumps(self.value()) if "drain" in expression else "null"
            async def close(self):
                pass
        self.companion.args.ffmpeg = str(decoder)
        self.companion.browser = Page()
        job = Job("7", 27, "differs", self.companion.cache / "differs.wav")
        prefix, length = header(form)
        job.format, job.size, job.header = {**form, "codec": "wav"}, len(prefix) + length, len(prefix)
        job.path.write_bytes(prefix + bytes([1]) * 65536)
        job.available = len(prefix) + 65536
        info = {}
        with self.assertRaisesRegex(RuntimeError, "A retried capture decoded different audio"):
            await asyncio.wait_for(
                self.companion.capture(job, {}, lambda stage: None, info, time.monotonic() + 180), 15)
        self.assertEqual(info["ffmpeg"], "<path>: Invalid data")
        self.assertEqual(job.path.read_bytes()[:job.available], prefix + bytes([1]) * 65536)

    def events(self):
        log = self.companion.directory / "playback.log"
        return [json.loads(line.split(" ", 1)[1]) for line in log.read_text().splitlines()]

    async def test_a_failed_capture_is_taken_again_into_the_same_file(self):
        pcm = bytes(range(256)) * 64
        prefix, served = self.retried(pcm, [pcm[:6000], pcm])
        job = Job("7", 27, "retry", self.companion.cache / "retry.wav")
        await self.companion.prepare(job)
        self.assertEqual(job.error, "")
        self.assertEqual(served, [0, len(prefix) + 6000], "the second try starts from what readers already hold")
        self.assertEqual(job.path.read_bytes(), prefix + pcm)
        events = [event for event in self.events() if event["event"] != "playback_start"]
        self.assertEqual([event["event"] for event in events], ["capture_failed", "track_ready"])
        self.assertEqual(events[0]["error"], "Decoded samples did not match the complete track length")
        self.assertTrue(events[0]["retry"])
        self.assertEqual(events[1]["attempts"], 2)

    async def test_a_reader_during_a_retry_gets_the_whole_track(self):
        pcm = bytes(range(256)) * 64
        gate = asyncio.Event()
        prefix, _ = self.retried(pcm, [pcm[:6000], pcm], gate)
        job = Job("7", 27, "retry", self.companion.cache / "retry.wav")
        self.companion.tickets["retry"] = job
        self.companion.jobs[("7", 27)] = job
        preparing = asyncio.create_task(self.companion.prepare(job))
        response = await self.client.get("/audio/retry")
        self.assertEqual(response.status, 200)
        reader = asyncio.create_task(response.read())
        await asyncio.sleep(0.05)
        self.assertFalse(reader.done(), "the reader waits through the retry instead of failing")
        gate.set()
        self.assertEqual(await asyncio.wait_for(reader, 2), prefix + pcm)
        await preparing
        self.assertEqual(job.error, "")

    async def test_a_retry_that_decodes_other_audio_fails_and_keeps_what_was_served(self):
        pcm = bytes(range(256)) * 64
        other = bytes(len(pcm))
        prefix, served = self.retried(pcm, [pcm[:6000], other])
        job = Job("7", 27, "retry", self.companion.cache / "retry.wav")
        await self.companion.prepare(job)
        self.assertEqual(job.error_code, "retry_mismatch")
        self.assertEqual(len(served), 2, "a mismatch is not taken a third time")
        self.assertEqual(job.path.read_bytes(), prefix + pcm[:6000])

    async def test_a_failure_another_capture_cannot_change_is_not_retried(self):
        pcm = bytes(range(256)) * 64
        _, served = self.retried(pcm, [RuntimeError("The browser returned an incomplete preview")])
        job = Job("7", 27, "retry", self.companion.cache / "retry.wav")
        await self.companion.prepare(job)
        self.assertEqual(len(served), 1)
        self.assertEqual(job.error_code, "track_stream_mismatch")
        self.assertEqual(self.events()[-1]["event"], "preparation_failed")

    async def test_unfinished_range_waits_for_real_bytes(self):
        path = self.companion.cache / "test.wav"
        path.write_bytes(b"01")
        job = Job("1", 27, "test", path)
        job.size = 4
        job.available = 2
        job.first.set()
        self.companion.tickets["test"] = job
        self.companion.jobs[("1", 27)] = job
        response = await self.client.get("/audio/test")
        reader = asyncio.create_task(response.read())
        await asyncio.sleep(0.02)
        self.assertFalse(reader.done())
        with path.open("ab") as out:
            out.write(b"23")
        async with job.changed:
            job.available = 4
            job.first.set()
            job.finished.set()
            job.changed.notify_all()
        self.assertEqual(await asyncio.wait_for(reader, 1), b"0123")


    def slot_captures(self, endless):
        """Captures that record their order. A track in `endless` keeps
        delivering audio, as Firefox does through a long track, until its event
        in the returned dict is set or the capture is cancelled; any other
        track is prepared at once."""
        captured = []
        finish = {track: asyncio.Event() for track in endless}
        async def capture(job, timings, mark, info, deadline=None):
            captured.append(job.track)
            frames = (1 << 24) if job.track in endless else 1024
            form = {"codec": "flac", "sample_rate": 44100, "channels": 2, "bits": 16, "frames": frames, "md5": ""}
            prefix, length = header(form)
            job.format = {**form, "codec": "wav"}
            job.size, job.header = len(prefix) + length, len(prefix)
            job.path.write_bytes(prefix)
            job.available = len(prefix)
            job.first.set()
            while job.track in endless and not finish[job.track].is_set():
                with job.path.open("ab") as out:
                    out.write(bytes(65536))
                async with job.changed:
                    job.available += 65536
                    job.changed.notify_all()
                await asyncio.sleep(0.005)
        self.companion.capture = capture
        self.companion.account = AsyncMock(
            return_value={"session": {"entitlements": {"lossless_streaming": True}}})
        return captured, finish

    def queued(self, track):
        """A preparation a /resolve still waits for, as the gapless preload of
        the next track does while the playing one is captured."""
        job = Job(track, 27, "ticket-" + track, self.companion.cache / (track + ".wav"))
        job.resolving = 1
        self.companion.jobs[(track, 27)] = job
        self.companion.tickets[job.ticket] = job
        job.task = asyncio.create_task(self.companion.prepare(job))
        return job

    async def ticket(self, track):
        reply = json.loads((await self.companion.resolve({"track": track, "quality": 27})).text)
        return reply["url"].split("/audio/")[1]

    async def audio(self, ticket):
        """The audio address on a server built as `run` builds it: unlike the
        test server, it lets a request run on after its client gave up."""
        if getattr(self, "served", None) is None:
            app = web.Application()
            app.router.add_get("/audio/{ticket}", self.companion.media)
            runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            self.addAsyncCleanup(runner.cleanup)
            self.served = "http://127.0.0.1:%d" % runner.addresses[0][1]
        return f"{self.served}/audio/{ticket}"

    async def read(self, session, ticket, start, size):
        async with session.get(
            await self.audio(ticket),
            headers={"Range": f"bytes={start}-{start + size - 1}"},
        ) as response:
            self.assertEqual(response.status, 206)
            return await response.read()

    async def reader(self, ticket):
        """Chilpa's ranged reader: a client of its own that reads a window at
        a time and keeps its connection between them; it opens a track with
        the windows at 0 and 512 KiB."""
        session = ClientSession()
        self.addAsyncCleanup(session.close)
        await self.read(session, ticket, 0, 512 * 1024)
        await self.read(session, ticket, 512 * 1024, 1024 * 1024)
        return session

    async def cast(self, ticket, start, size):
        """Chilpa's casting reader: a connection per request, closed at once."""
        async with ClientSession() as session:
            return await self.read(session, ticket, start, size)

    def cancelled(self):
        return sorted((e["track"], e.get("superseded_by")) for e in self.events()
                      if e["event"] == "preparation_cancelled")

    @patch("companion.LEFT_SECONDS", 0.3)
    async def test_next_takes_the_slot_from_the_track_it_left(self):
        # Qobuz plays one stream per account, so one track is prepared at a
        # time. Chilpa says a track was skipped only once the next one plays,
        # and the next one cannot play while the left track keeps the slot.
        captured, _ = self.slot_captures(endless={"1"})
        first = await self.ticket("1")
        playing = await self.reader(first)
        left = self.companion.tickets[first]
        # Next: Chilpa drops the left track's reader, then asks for the next.
        await playing.close()
        started = time.monotonic()
        response = await asyncio.wait_for(self.companion.resolve({"track": "2", "quality": 27}), 5)
        self.assertEqual(response.status, 200)
        self.assertLess(time.monotonic() - started, 2, "the next track waited for the left one")
        self.assertEqual(left.error, "Preparation cancelled")
        self.assertEqual(captured, ["1", "2"])
        self.assertEqual(self.cancelled(), [("1", "2")])

    @patch("companion.LEFT_SECONDS", 0.3)
    async def test_a_track_being_played_keeps_the_slot_between_its_windows(self):
        # Chilpa reads a playing track one window at a time and asks for the
        # next track 15 s in. Between two windows, and while it is paused or
        # seeking, nothing reads it, but its reader keeps the connection.
        captured, finish = self.slot_captures(endless={"1"})
        ticket = await self.ticket("1")
        reader = await self.reader(ticket)
        playing = self.companion.tickets[ticket]
        preload = self.queued("2")
        await asyncio.sleep(1.5)
        self.assertFalse(playing.finished.is_set(), "the playing track lost its slot")
        await self.read(reader, ticket, 1536 * 1024, 2048 * 1024)
        self.assertEqual(captured, ["1"])
        finish["1"].set()
        await asyncio.wait_for(preload.task, 2)
        self.assertEqual((playing.error, preload.error), ("", ""))
        self.assertEqual(captured, ["1", "2"])

    @patch("companion.LEFT_SECONDS", 0.6)
    async def test_a_reader_that_connects_again_keeps_the_slot(self):
        # Chilpa's reader drops a connection that failed, or one idle for 15 s,
        # and makes a new one for its next request, a quarter second later at
        # most of the time.
        captured, finish = self.slot_captures(endless={"1"})
        ticket = await self.ticket("1")
        reader = await self.reader(ticket)
        playing = self.companion.tickets[ticket]
        preload = self.queued("2")
        for start in (1536, 3584):
            await reader.close()
            await asyncio.sleep(0.25)
            reader = ClientSession()
            self.addAsyncCleanup(reader.close)
            await self.read(reader, ticket, start * 1024, 2048 * 1024)
            await asyncio.sleep(0.7)
        await asyncio.sleep(1)
        self.assertFalse(playing.finished.is_set(), "the playing track lost its slot")
        finish["1"].set()
        await asyncio.wait_for(preload.task, 2)
        self.assertEqual((playing.error, preload.error, captured), ("", "", ["1", "2"]))

    @patch("companion.LEFT_SECONDS", 0.3)
    async def test_a_track_read_by_casting_keeps_the_slot_as_before(self):
        # Casting opens a connection per request: nothing tells a track it
        # plays from one it left, so it keeps its turn as it always did.
        captured, finish = self.slot_captures(endless={"1"})
        ticket = await self.ticket("1")
        playing = self.companion.tickets[ticket]
        for start in range(0, 1024 * 1024, 256 * 1024):
            await self.cast(ticket, start, 256 * 1024)
        preload = self.queued("2")
        await asyncio.sleep(1.5)
        self.assertFalse(playing.finished.is_set(), "a cast track lost its slot")
        finish["1"].set()
        await asyncio.wait_for(preload.task, 2)
        self.assertEqual((playing.error, preload.error, captured), ("", "", ["1", "2"]))

    @patch("companion.LEFT_SECONDS", 0.3)
    async def test_a_track_nobody_read_keeps_its_turn(self):
        captured, finish = self.slot_captures(endless={"1"})
        ticket = await self.ticket("1")
        unread = self.companion.tickets[ticket]
        preload = self.queued("2")
        await asyncio.sleep(1.5)
        self.assertFalse(unread.finished.is_set())
        finish["1"].set()
        await asyncio.wait_for(preload.task, 2)
        self.assertEqual((unread.error, preload.error, captured), ("", "", ["1", "2"]))

    @patch("companion.LEFT_SECONDS", 0.3)
    async def test_a_track_that_gave_its_turn_away_serves_what_it_captured(self):
        self.slot_captures(endless={"1"})
        first = await self.ticket("1")
        playing = await self.reader(first)
        left = self.companion.tickets[first]
        await playing.close()
        await asyncio.wait_for(self.companion.resolve({"track": "2", "quality": 27}), 5)
        self.assertEqual(left.error, "Preparation cancelled")
        async with ClientSession() as late:
            self.assertEqual(len(await self.read(late, first, 1024, 4096)), 4096)
            async with late.get(
                await self.audio(first),
                headers={"Range": f"bytes={left.available}-{left.available + 4095}"},
            ) as response:
                self.assertEqual(response.status, 503)

    @patch("companion.LEFT_SECONDS", 0.3)
    async def test_a_reader_held_by_its_idle_connection_lets_go_on_next(self):
        # A reader proves it keeps its connection by keeping it idle, even
        # after a single request.
        captured, _ = self.slot_captures(endless={"1"})
        ticket = await self.ticket("1")
        playing = ClientSession()
        await self.read(playing, ticket, 0, 512 * 1024)
        await asyncio.sleep(0.7)
        await playing.close()
        await asyncio.wait_for(self.companion.resolve({"track": "2", "quality": 27}), 5)
        self.assertEqual(self.cancelled(), [("1", "2")])
        self.assertEqual(captured, ["1", "2"])

    async def test_a_track_opened_again_for_another_output_keeps_the_slot(self):
        # A new output, mode or Previous drops the track's reader and opens
        # it again, about a second later.
        captured, finish = self.slot_captures(endless={"1"})
        ticket = await self.ticket("1")
        reader = await self.reader(ticket)
        playing = self.companion.tickets[ticket]
        preload = self.queued("2")
        await reader.close()
        await asyncio.sleep(1.8)
        await self.reader(ticket)
        await asyncio.sleep(0.5)
        self.assertFalse(playing.finished.is_set(), "the track opened again lost its slot")
        finish["1"].set()
        await asyncio.wait_for(preload.task, 2)
        self.assertEqual((playing.error, preload.error, captured), ("", "", ["1", "2"]))

    @patch("companion.LEFT_SECONDS", 0.3)
    async def test_a_request_its_reader_gave_up_does_not_take_the_slot(self):
        # Chilpa gives up on a preload after 20 s; its request runs on in the
        # helper. Nobody waits for that track, so the slot stays where it is.
        captured, finish = self.slot_captures(endless={"1"})
        ticket = await self.ticket("1")
        reader = await self.reader(ticket)
        playing = self.companion.tickets[ticket]
        preload = self.queued("2")
        preload.resolving = 0
        async with ClientSession() as gone:
            asking = asyncio.create_task(gone.get(await self.audio(preload.ticket)))
            await asyncio.sleep(0.2)
            asking.cancel()
            await asyncio.gather(asking, return_exceptions=True)
        await asyncio.sleep(0.2)
        self.assertEqual(preload.readers, 1, "the request given up on no longer runs")
        await reader.close()
        await asyncio.sleep(1.2)
        self.assertFalse(playing.finished.is_set(), "a request nobody waits for took the slot")
        finish["1"].set()
        await asyncio.wait_for(preload.task, 2)
        self.assertEqual((playing.error, captured), ("", ["1", "2"]))

    def ask(self, track, purpose):
        """A /resolve from a host that marks its resolves."""
        return asyncio.create_task(self.companion.resolve({"track": track, "quality": 27, "purpose": purpose}))

    async def test_a_track_asked_to_play_takes_the_slot_at_once(self):
        # A host that marks its resolves says a Next asked for the next track:
        # the left track's three seconds are not waited for.
        captured, _ = self.slot_captures(endless={"1"})
        ticket = await self.ticket("1")
        playing = await self.reader(ticket)
        left = self.companion.tickets[ticket]
        await playing.close()
        started = time.monotonic()
        response = await asyncio.wait_for(self.ask("2", "play"), 5)
        self.assertEqual(response.status, 200)
        self.assertLess(time.monotonic() - started, 1, "the track asked for waited for the left one")
        self.assertEqual((left.error, captured), ("Preparation cancelled", ["1", "2"]))
        self.assertIn({"event": "slot_given", "track": "1", "to": "2", "why": "asked"}, self.events())

    @patch("companion.LEFT_SECONDS", 0.6)
    async def test_a_track_read_ahead_still_waits_for_the_left_one(self):
        captured, _ = self.slot_captures(endless={"1"})
        ticket = await self.ticket("1")
        playing = await self.reader(ticket)
        await playing.close()
        started = time.monotonic()
        response = await asyncio.wait_for(self.ask("2", "preload"), 5)
        self.assertEqual(response.status, 200)
        self.assertGreaterEqual(time.monotonic() - started, 0.6)
        self.assertEqual(captured, ["1", "2"])

    async def test_a_track_asked_to_play_leaves_the_slot_to_one_being_read(self):
        captured, finish = self.slot_captures(endless={"1"})
        ticket = await self.ticket("1")
        await self.reader(ticket)
        playing = self.companion.tickets[ticket]
        asked = self.ask("2", "play")
        await asyncio.sleep(1)
        self.assertFalse(playing.finished.is_set(), "a track being read lost its slot")
        finish["1"].set()
        self.assertEqual((await asyncio.wait_for(asked, 3)).status, 200)
        self.assertEqual((playing.error, captured), ("", ["1", "2"]))

    async def test_a_track_asked_later_keeps_the_slot_from_one_asked_before(self):
        # The listener asked for 2, then for 1: the request for 2 runs on in
        # the helper after Chilpa gave it up, and must not take 1's slot while
        # 1's reader is on its way.
        captured, finish = self.slot_captures(endless={"1"})
        await asyncio.wait_for(self.ask("1", "play"), 3)
        playing = self.companion.jobs[("1", 27)]
        stale = self.queued("2")
        stale.asked, stale.asked_at = 1, playing.asked_at - 1
        await asyncio.sleep(1)
        self.assertFalse(playing.finished.is_set(), "a request asked before took the slot")
        finish["1"].set()
        await asyncio.wait_for(stale.task, 2)
        self.assertEqual(captured, ["1", "2"])

    async def test_a_track_read_ahead_asked_to_play_takes_the_slot_at_once(self):
        # Next while the next track's preload waits for the slot: the host asks
        # for that track again, to play now.
        captured, _ = self.slot_captures(endless={"1"})
        ticket = await self.ticket("1")
        playing = await self.reader(ticket)
        preload = self.ask("2", "preload")
        await asyncio.sleep(0.3)
        await playing.close()
        started = time.monotonic()
        asked = await asyncio.wait_for(self.ask("2", "play"), 5)
        self.assertLess(time.monotonic() - started, 1, "the track asked for waited for the left one")
        read_ahead = await asyncio.wait_for(preload, 1)
        self.assertEqual((asked.status, read_ahead.status), (200, 200))
        self.assertEqual(json.loads(asked.text)["url"], json.loads(read_ahead.text)["url"])
        self.assertEqual(captured, ["1", "2"])

    async def test_a_track_asked_to_play_takes_the_place_of_one_passed_over(self):
        # A click on another track while the playing one is captured and the
        # next one's preload waits: the queue of two is full, and the track
        # clicked used to be refused and passed over.
        captured, _ = self.slot_captures(endless={"1"})
        ticket = await self.ticket("1")
        playing = await self.reader(ticket)
        preload = self.queued("2")
        await playing.close()
        response = await asyncio.wait_for(self.ask("3", "play"), 5)
        self.assertEqual(response.status, 200)
        await asyncio.gather(preload.task, return_exceptions=True)
        self.assertEqual(preload.error, "Preparation cancelled")
        self.assertNotIn(("2", 27), self.companion.jobs)
        self.assertEqual(captured, ["1", "3"])
        self.assertIn({"event": "preparation_dropped", "track": "2", "for": "3"}, self.events())

    async def test_a_track_asked_to_play_takes_the_place_of_one_whose_reader_waits_for_audio(self):
        # The resolve of a read-ahead is answered before its audio comes, and
        # Chilpa's preload then waits on that audio: the waiting read counted
        # as a reader, and a click while it waited for the slot was refused.
        captured, _ = self.slot_captures(endless={"1"})
        ticket = await self.ticket("1")
        playing = await self.reader(ticket)
        preload = self.queued("2")
        preload.resolving = 0
        session = ClientSession()
        self.addAsyncCleanup(session.close)
        waiting = asyncio.create_task(session.get(await self.audio(preload.ticket), headers={"Range": "bytes=0-1023"}))
        for _ in range(200):
            if preload.readers:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(preload.readers, 1)
        await playing.close()
        response = await asyncio.wait_for(self.ask("3", "play"), 5)
        self.assertEqual(response.status, 200)
        answer = await asyncio.wait_for(waiting, 5)
        self.assertNotEqual(answer.status, 206, "the waiting read hears nothing invented")
        answer.release()
        self.assertNotIn(("2", 27), self.companion.jobs)
        self.assertEqual(captured, ["1", "3"])
        self.assertIn({"event": "preparation_dropped", "track": "2", "for": "3"}, self.events())

    async def test_a_track_being_read_keeps_its_place(self):
        # One whose reader already hears it is not dropped for a click.
        self.slot_captures(endless={"1", "2"})
        first = await self.ticket("1")
        await self.reader(first)
        second = self.queued("2")
        second.first.set()
        second.readers = 1
        response = await asyncio.wait_for(self.ask("3", "play"), 2)
        self.assertEqual(response.status, 429)
        self.assertIn(("2", 27), self.companion.jobs)

    async def test_a_track_read_ahead_takes_no_place_from_others(self):
        self.slot_captures(endless={"1"})
        ticket = await self.ticket("1")
        await self.reader(ticket)
        self.queued("2")
        response = await asyncio.wait_for(self.ask("3", "preload"), 2)
        self.assertEqual(response.status, 429)
        unmarked = await asyncio.wait_for(self.companion.resolve({"track": "3", "quality": 27}), 2)
        self.assertEqual(unmarked.status, 429)

    async def stop(self, ticket):
        response = await self.client.post(
            "/stop", headers={"Authorization": "Bearer " + self.companion.key}, json={"ticket": ticket})
        self.assertEqual(response.status, 200)

    async def test_stop_spares_a_track_played_again(self):
        # Next then Previous, or the same track twice in a row: Chilpa reports
        # the first play stopped once the second one reads the same track.
        self.slot_captures(endless={"1"})
        ticket = await self.ticket("1")
        first = await self.reader(ticket)
        job = self.companion.tickets[ticket]
        again = await self.reader(ticket)
        await first.close()
        await self.stop(ticket)
        self.assertFalse(job.task.done(), "the track played again lost its capture")
        await again.close()
        await self.stop(ticket)
        await asyncio.gather(job.task, return_exceptions=True)
        self.assertEqual(job.error, "Preparation cancelled")

    async def test_qobuz_outage_on_session_keeps_login_and_reports_502(self):
        self.companion.setup = SimpleNamespace(phase="ready", cancel=AsyncMock(), settled=AsyncMock())
        self.companion.session = {"fixture": True}
        self.companion.account = AsyncMock(side_effect=BrowserQobuzOutage(502))
        response = await self.client.post("/session", headers={"Authorization": "Bearer " + self.companion.key}, json={})
        self.assertEqual(response.status, 502)
        payload = await response.json()
        self.assertEqual(payload["code"], "qobuz_outage")
        self.assertEqual(payload["status"], 502)
        self.assertEqual(self.companion.setup.phase, "ready")
        self.assertEqual(self.companion.session, {"fixture": True})
        self.assertEqual(self.companion.last_error_code, "qobuz_outage")
        self.assertEqual(self.companion.last_error_status, 502)

    async def test_a_passing_qobuz_outage_is_retried_and_the_track_plays(self):
        self.companion.setup = SimpleNamespace(phase="ready", cancel=AsyncMock(), settled=AsyncMock())
        self.companion.session = {"fixture": True}
        self.companion.capture = AsyncMock(side_effect=[BrowserQobuzOutage(503), None])
        job = Job("42", 27, "fixture", self.companion.cache / "fixture.wav")
        await self.companion.prepare(job)
        self.assertEqual(self.companion.capture.await_count, 2)
        self.assertEqual(job.error, "")
        self.assertEqual(job.error_code, "")
        self.assertEqual(self.companion.last_error_code, "")

    async def test_a_persistent_qobuz_outage_is_reported_after_the_usual_attempts(self):
        self.companion.setup = SimpleNamespace(phase="ready", cancel=AsyncMock(), settled=AsyncMock())
        self.companion.session = {"fixture": True}
        self.companion.capture = AsyncMock(side_effect=BrowserQobuzOutage(503))
        job = Job("42", 27, "fixture", self.companion.cache / "fixture.wav")
        await self.companion.prepare(job)
        self.assertEqual(self.companion.capture.await_count, CAPTURE_ATTEMPTS)
        self.assertTrue(job.first.is_set())
        self.assertTrue(job.finished.is_set())
        self.assertEqual(job.error_code, "qobuz_outage")
        self.assertEqual(job.error_status, 503)
        self.assertEqual(self.companion.setup.phase, "ready")
        self.assertEqual(self.companion.session, {"fixture": True})
        self.assertEqual(self.companion.last_error_code, "qobuz_outage")
        self.assertEqual(self.companion.last_error_status, 503)

    async def test_an_earlier_outage_is_not_reported_when_the_last_attempt_failed_otherwise(self):
        self.companion.setup = SimpleNamespace(phase="ready", cancel=AsyncMock(), settled=AsyncMock())
        stalled = RuntimeError("The player stopped delivering media")
        self.companion.capture = AsyncMock(side_effect=[BrowserQobuzOutage(503), stalled, stalled])
        job = Job("42", 27, "fixture", self.companion.cache / "fixture.wav")
        await self.companion.prepare(job)
        self.assertEqual(self.companion.capture.await_count, CAPTURE_ATTEMPTS)
        self.assertEqual(job.error_code, "capture_stalled")
        self.assertEqual(job.error_status, 0)

    async def test_a_browser_whose_control_connection_closed_is_replaced(self):
        # Firefox lives on, but every command on its closed connection would
        # fail at once: the next operation starts a fresh browser.
        self.companion.args.mode, self.companion.args.firefox, self.companion.args.profile = "native", "", None
        live = SimpleNamespace(process=SimpleNamespace(returncode=None), connected=True, close=AsyncMock())
        self.companion.browser = live
        with patch("companion.Browser") as made:
            await self.companion.start_browser()
        made.assert_not_called()
        live.close.assert_not_awaited()
        closed = SimpleNamespace(process=SimpleNamespace(returncode=None), connected=False, close=AsyncMock())
        fresh = SimpleNamespace(start=AsyncMock())
        self.companion.browser = closed
        with patch("companion.Browser", return_value=fresh) as made, \
                patch("companion.profile_for", return_value=Path(self.temp.name)):
            await self.companion.start_browser()
        closed.close.assert_awaited_once()
        made.assert_called_once()
        fresh.start.assert_awaited_once()
        self.assertIs(self.companion.browser, fresh)
        self.companion.browser = None

    async def test_session_on_a_closed_control_connection_answers_in_json(self):
        # Chilpa reads the helper's reply as JSON; a closed connection gave a
        # plain-text 500, shown as "Invalid browser reply".
        browser = Browser(Path(self.temp.name), "fixture")
        browser.context = "page"
        browser.ws = ClosedSocket()
        browser.process = live_process()
        self.companion.browser = browser
        self.companion.start_browser = AsyncMock()
        response = await self.client.post("/session", headers={"Authorization": "Bearer " + self.companion.key}, json={})
        self.assertEqual(response.status, 409)
        self.assertEqual(response.content_type, "application/json")
        self.assertTrue((await response.json())["error"])

    def asking_browser(self, outage):
        """A live browser whose probe answers `outage`, counting the questions."""
        browser = SimpleNamespace(process=SimpleNamespace(returncode=None), connected=True, close=AsyncMock(),
                                  outage=AsyncMock(side_effect=outage) if callable(outage) else AsyncMock(return_value=outage))
        self.companion.browser = browser
        return browser

    async def test_a_track_that_fails_while_qobuz_is_down_reports_the_outage_once(self):
        # The whole preparation, with the real capture and browser: the player
        # loads, but no media comes in any of the three attempts.
        browser = Browser(Path(self.temp.name), "fixture", headless=True)
        browser.context = "page"
        browser.ws = SimpleNamespace(state=State.OPEN, close=AsyncMock())
        browser.process = live_process()
        browser.command = AsyncMock(return_value={})
        expressions = []
        async def evaluate(expression, **_):
            expressions.append(expression)
            if expression == getattr(driver, "PROBE", None):
                return json.dumps([503, 503])
            if "__relay.prepare(" in expression:
                return json.dumps({"available": True, "duration_ms": 180000})
            if "drain()" in expression:
                return json.dumps({"data": "", "error": "", "format": None})
            if "stats" in expression:
                return "null"
            return expression in ("!!window.__relay?.ready()", "window.__relay.local()", "window.__relay.localSelected()") or None
        browser.evaluate = evaluate
        browser.outage = AsyncMock(wraps=getattr(browser, "outage", AsyncMock(return_value=None)))
        self.companion.browser = browser
        job = Job("42", 27, "fixture", self.companion.cache / "fixture.wav")
        with patch("driver.asyncio", QuickPolls()):
            await asyncio.wait_for(self.companion.prepare(job), 30)
        events = [event for event in self.events() if event["event"] in ("capture_failed", "preparation_failed")]
        self.assertEqual([event.get("error") for event in events[:3]],
                         ["The player delivered no initial media after one retry"] * CAPTURE_ATTEMPTS)
        self.assertEqual(job.error_code, "qobuz_outage")
        self.assertEqual(job.error_status, 503)
        self.assertEqual(events[-1], {"event": "preparation_failed", "track": "42", "type": "BrowserQobuzOutage",
                                      "code": "qobuz_outage", "attempts": CAPTURE_ATTEMPTS, "status": 503})
        self.assertEqual((self.companion.last_error_code, self.companion.last_error_status), ("qobuz_outage", 503))
        # Once for the track, after its last attempt: not once per attempt.
        browser.outage.assert_awaited_once()
        self.assertEqual(expressions.count(driver.PROBE), 1)
        self.companion.browser = None

    async def test_a_page_error_explained_by_an_outage_still_counts_as_a_page_error(self):
        self.asking_browser(503)
        failure = driver.BrowserPageOperationError("window.__relay.prepare()", {"text": "TypeError: null"})
        self.companion.capture = AsyncMock(side_effect=failure)
        job = Job("42", 27, "fixture", self.companion.cache / "fixture.wav")
        await self.companion.prepare(job)
        self.assertEqual((job.error_code, job.error_status), ("qobuz_outage", 503))
        self.assertEqual(self.companion.metrics["page_errors"], [{"operation": "prepare", "terms": ["TypeError", "null"]}])
        self.companion.browser = None

    async def test_qobuz_is_not_asked_after_an_expired_session_or_a_final_failure(self):
        for failure, code in ((BrowserSessionExpired("fixture"), "session_expired"),
                              (RuntimeError("The browser returned an incomplete preview"), "track_stream_mismatch"),
                              (RuntimeError("This track is not available for full streaming"), "preparation_failed")):
            with self.subTest(failure=str(failure)):
                browser = self.asking_browser(503)
                self.companion.capture = AsyncMock(side_effect=failure)
                job = Job("42", 27, "fixture", self.companion.cache / "fixture.wav")
                await self.companion.prepare(job)
                self.assertEqual(job.error_code, code)
                browser.outage.assert_not_awaited()
        self.companion.browser = None

    async def test_qobuz_is_not_asked_when_a_retry_plays(self):
        browser = self.asking_browser(503)
        pcm = bytes(range(256)) * 64
        prefix, _ = self.retried(pcm, [RuntimeError("The player delivered no initial media after one retry"), pcm])
        job = Job("7", 27, "retry", self.companion.cache / "retry.wav")
        await self.companion.prepare(job)
        self.assertEqual(job.error, "")
        self.assertEqual(job.path.read_bytes(), prefix + pcm)
        browser.outage.assert_not_awaited()
        self.companion.browser = None

    async def test_qobuz_is_not_asked_through_a_browser_that_cannot_answer(self):
        for dead in ({"connected": False}, {"process": SimpleNamespace(returncode=0)}):
            with self.subTest(**{key: str(value) for key, value in dead.items()}):
                browser = self.asking_browser(503)
                for key, value in dead.items():
                    setattr(browser, key, value)
                self.companion.capture = AsyncMock(side_effect=RuntimeError("Firefox control connection closed"))
                job = Job("42", 27, "fixture", self.companion.cache / "fixture.wav")
                await self.companion.prepare(job)
                self.assertEqual(job.error_code, "preparation_failed")
                browser.outage.assert_not_awaited()
        self.companion.browser = None

    async def test_a_track_cancelled_while_qobuz_is_asked_is_reported_cancelled(self):
        asked = asyncio.Event()
        async def outage():
            asked.set()
            await asyncio.Event().wait()
        self.asking_browser(outage)
        self.companion.capture = AsyncMock(side_effect=RuntimeError("The player stopped delivering media"))
        job = Job("42", 27, "fixture", self.companion.cache / "fixture.wav")
        job.task = asyncio.create_task(self.companion.prepare(job))
        await asyncio.wait_for(asked.wait(), 5)
        job.task.cancel()
        await asyncio.gather(job.task, return_exceptions=True)
        self.assertEqual(job.error, "Preparation cancelled")
        self.assertTrue(job.finished.is_set())
        self.companion.browser = None

    async def test_stop_does_not_cut_short_a_cancellation_under_way(self):
        job = Job("42", 27, "new", self.companion.cache / "pending.wav")
        cleanup = asyncio.Event()
        async def slow_cleanup():
            try:
                await asyncio.sleep(100)
            finally:
                await asyncio.sleep(0.3)
                cleanup.set()
        job.task = asyncio.create_task(slow_cleanup())
        self.companion.tickets["new"] = job
        await asyncio.sleep(0)
        job.task.cancel()
        await asyncio.sleep(0.05)
        await self.stop("new")
        await asyncio.gather(job.task, return_exceptions=True)
        self.assertTrue(cleanup.is_set(), "a second cancel cut the first one's cleanup short")


class SignInTests(unittest.IsolatedAsyncioTestCase):
    """While the user signs in, a player without a session is the ordinary
    state, not a failure: nothing asks Qobuz whether it is down."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        args = SimpleNamespace(data=root / "data", cache=root / "cache", port=0, mode="native",
                               firefox="", ffmpeg="/usr/bin/ffmpeg", profile=None, managed=True)
        self.companion = Companion(args)
        self.companion.setup = Setup(self.companion)
        self.accounts = 0

    async def asyncTearDown(self):
        await self.companion.setup.cancel()
        self.companion.browser = None
        await self.companion.close()
        self.temp.cleanup()

    def window(self, signed_in_after=None, **page):
        """The sign-in window: a visible browser whose player loaded without a
        session. The user signs in after `signed_in_after` account checks."""
        browser = Browser(Path(self.temp.name), "fixture", headless=False)
        browser.context = "page"
        browser.process = live_process()
        browser.ws = SimpleNamespace(state=State.OPEN, close=AsyncMock())
        browser.close = AsyncMock()
        browser.remember_session = AsyncMock()
        page = Page(browser, **{"ready": False, "loaded": True, **page})
        account = browser.account
        async def counted(**options):
            self.accounts += 1
            if self.accounts == signed_in_after:
                page.ready = True
            return await account(**options)
        browser.account = counted
        async def start(visible=False):
            self.companion.browser = browser
        self.companion.start_browser = AsyncMock(side_effect=start)
        return browser, page

    def minutes(self):
        """The driver's clock, at 7.5 s per account check: 6 s of polling and
        the loop's pause of 1.5 s."""
        return patch("driver.time", SimpleNamespace(monotonic=lambda: self.accounts * 7.5))

    async def test_the_sign_in_wait_never_asks_qobuz(self):
        # Ten minutes of typing: 80 checks find no session, the 81st finds one.
        _, page = self.window(signed_in_after=81, probe=(503, 503))
        with patch("driver.asyncio", QuickPolls()), patch("setup.asyncio.sleep", new=AsyncMock()), self.minutes():
            await self.companion.setup.action({"action": "login"})
            await asyncio.wait_for(self.companion.setup.task, 30)
        self.assertEqual(self.companion.setup.phase, "verify")
        # The 80 failures, the signed-in check and the cold verification.
        self.assertEqual(self.accounts, 82)
        self.assertEqual(page.probes, 0)
        self.assertEqual(page.navigations, 0)

    async def test_a_sign_in_that_runs_out_of_time_asks_qobuz_once(self):
        real_timeout = asyncio.timeout
        for probe, code, status in (((503, 200), "qobuz_outage", 503), ((401, 200), "", 0)):
            with self.subTest(probe=probe):
                self.accounts = 0
                _, page = self.window(probe=probe)
                with patch("driver.asyncio", QuickPolls()), patch("setup.asyncio.sleep", new=AsyncMock()), \
                        patch("setup.asyncio.timeout", lambda _: real_timeout(0.3)), self.minutes():
                    await self.companion.setup.action({"action": "login"})
                    await asyncio.wait_for(self.companion.setup.task, 30)
                snapshot = self.companion.setup.snapshot()
                self.assertGreater(self.accounts, 1)
                self.assertEqual(page.probes, 1)
                self.assertEqual((snapshot["phase"], snapshot["problem_code"], snapshot["problem_status"]),
                                 ("login", code, status))
                if not code:
                    self.assertEqual(snapshot["problem"], "Sign-in did not complete. Try again in Firefox.")

    async def test_a_sign_in_whose_window_was_closed_does_not_ask_qobuz(self):
        browser, page = self.window(probe=(503, 503))
        account = browser.account
        async def closing(**options):
            if self.accounts == 5:
                browser.process.returncode = 0
            return await account(**options)
        browser.account = closing
        with patch("driver.asyncio", QuickPolls()), patch("setup.asyncio.sleep", new=AsyncMock()), self.minutes():
            await self.companion.setup.action({"action": "login"})
            await asyncio.wait_for(self.companion.setup.task, 30)
        self.assertEqual(self.companion.setup.problem_code, "")
        self.assertEqual(self.companion.setup.problem, "Sign-in did not complete. Try again in Firefox.")
        self.assertEqual(page.probes, 0)

    async def test_continue_on_the_sign_in_page_never_asks_qobuz(self):
        # The landing page beside the sign-in window, outside Chilpa.
        browser, page = self.window(probe=(503, 503))
        self.companion.browser = browser
        request = make_mocked_request("POST", "/ui/" + self.companion.ui_key, match_info={"key": self.companion.ui_key})
        with patch("driver.asyncio", QuickPolls()):
            response = await self.companion.ui(request)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.accounts, 1)
        self.assertEqual(page.probes, 0)


    async def test_warming_never_asks_qobuz(self):
        # Warming runs right after a cold start, and its failures are dropped:
        # Play reports them, asking then if it must.
        for loaded in (True, False):
            with self.subTest(loaded=loaded):
                browser, page = self.window(probe=(503, 503), loaded=loaded)
                browser.headless = True
                self.companion.setup.phase = "ready"
                with patch("driver.asyncio", QuickPolls()):
                    await self.companion.warm_browser()
                self.assertEqual(self.companion.metrics["warm_ready"], 0)
                self.assertEqual(page.probes, 0)
                self.assertEqual(page.navigations, 0)

    async def test_starting_without_a_window_waits_for_the_player_without_asking_qobuz(self):
        # The startup outside Chilpa waits for the player the way the sign-in
        # waits for the user; its failure is reported without a status.
        browser, page = self.window(signed_in_after=4, probe=(503, 503))
        browser.headless = True
        root = Path(self.temp.name)
        args = SimpleNamespace(data=root / "run", cache=root / "run-cache", port=0, mode="native", firefox="",
                               ffmpeg="/usr/bin/ffmpeg", profile=None, managed=False, headless=True)
        started = []
        async def start(companion, visible=False):
            companion.browser = browser
            started.append(companion)
        account = browser.account
        async def stopping(**options):
            signed = await account(**options)
            started[-1].stopping.set()
            return signed
        browser.account = stopping
        trace = SimpleNamespace(note=unittest.mock.Mock())
        with patch("companion.Companion.start_browser", start), patch("driver.asyncio", QuickPolls()), \
                patch("companion.asyncio", QuickPolls()), self.minutes(), patch("companion.print", create=True):
            await asyncio.wait_for(companion_run(args, trace), 30)
        self.assertEqual(self.accounts, 4)
        self.assertEqual(page.probes, 0)
        self.assertEqual(page.navigations, 0)


    async def test_the_account_check_does_not_reload_a_page_a_preparation_holds(self):
        for preparing, navigations in ((True, 0), (False, 1)):
            with self.subTest(preparing=preparing):
                browser, page = self.window(loaded=False, probe=(401, 200), reloaded=(True, True))
                browser.headless = True
                self.companion.browser = browser
                job = SimpleNamespace(finished=asyncio.Event())
                if not preparing:
                    job.finished.set()
                self.companion.jobs = {("42", 27): job}
                with patch("driver.asyncio", QuickPolls()):
                    if preparing:
                        with self.assertRaises(BrowserNotReady):
                            await self.companion.account(refresh=True)
                    else:
                        self.assertEqual(await self.companion.account(refresh=True), {"id": 7})
                self.assertEqual(page.navigations, navigations)
                self.companion.jobs = {}


class ColdStartTests(unittest.IsolatedAsyncioTestCase):
    """A slow start is not an expired session, and an expiry that was not one
    heals without the user; a sign-out stays a sign-out."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.firefox = root / "firefox"
        self.firefox.write_text("")
        self.firefox.chmod(0o700)
        args = SimpleNamespace(data=root / "data", cache=root / "cache", port=0, mode="native",
                               firefox=str(self.firefox), ffmpeg="/usr/bin/ffmpeg", profile=None, managed=True)
        self.companion = Companion(args)
        self.companion.setup = Setup(self.companion)
        await self.companion.setup.action({"action": "verified"})
        self.starts = 0

    async def asyncTearDown(self):
        await self.companion.setup.cancel()
        self.companion.browser = None
        await self.companion.close()
        self.temp.cleanup()

    def player(self, **page):
        browser = Browser(Path(self.temp.name), "fixture", headless=True)
        browser.context = "page"
        browser.process = live_process()
        browser.ws = SimpleNamespace(state=State.OPEN, close=AsyncMock())
        browser.close = AsyncMock()
        page = Page(browser, **page)
        async def start(visible=False):
            self.starts += self.companion.browser is None
            self.companion.browser = browser
        self.companion.start_browser = start
        return browser, page

    async def post(self, path, **body):
        async def read():
            return body
        request = SimpleNamespace(path=path, headers={"Authorization": "Bearer " + self.companion.key}, json=read)
        with patch("driver.asyncio", QuickPolls()):
            response = await asyncio.wait_for(self.companion.rpc(request), 5)
        return response.status, json.loads(response.text)

    async def test_a_page_still_loading_is_starting_and_then_answers(self):
        _, page = self.player(ready=False, loaded=False, probe=(401, 200))
        status, answer = await self.post("/session")
        self.assertEqual((status, answer["code"]), (503, "starting"))
        self.assertEqual(self.companion.setup.phase, "ready")
        self.assertEqual(self.companion.last_error, "")
        page.ready = page.loaded = True
        self.assertEqual(await self.post("/session"), (200, {"id": 7}))
        self.assertEqual(self.companion.setup.phase, "ready")

    async def test_callers_share_one_start_and_an_early_leaver_does_not_end_it(self):
        self.player()
        opened, checks = asyncio.Event(), []
        async def account(**options):
            checks.append(options)
            await opened.wait()
            self.companion.session = {"id": 7}
            return self.companion.session
        self.companion.account = account
        waiting = [asyncio.create_task(self.post("/session")) for _ in range(5)]
        status, answer = await self.post("/session", wait=0.05)
        self.assertEqual((status, answer["code"]), (503, "starting"))
        waiting.pop().cancel()
        opened.set()
        self.assertEqual(await asyncio.gather(*waiting), [(200, {"id": 7})] * 4)
        self.assertEqual(len(checks), 1)

    async def test_a_track_asked_for_during_a_cold_start_shares_it_within_its_time(self):
        self.player()
        checks = []
        async def account(**options):
            checks.append(options)
            await asyncio.Event().wait()
        self.companion.account = account
        first = asyncio.create_task(self.post("/session", wait=0.2))
        started = time.monotonic()
        status, answer = await self.post("/resolve", track="42", quality=27, wait=0.1)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual((status, answer["code"]), (503, "starting"))
        self.assertEqual((await first)[0], 503)
        self.assertEqual(len(checks), 1)

    async def test_an_expiry_that_was_not_one_heals_on_the_next_question(self):
        _, page = self.player(ready=False, loaded=True, probe=(401, 200))
        status, answer = await self.post("/session")
        self.assertEqual((status, answer["code"]), (401, "session_expired"))
        self.assertEqual(self.companion.setup.phase, "login")
        self.assertTrue(self.companion.setup.snapshot()["recoverable"])
        page.ready = True
        self.assertEqual((await self.post("/session"))[0], 200)
        snapshot = self.companion.setup.snapshot()
        self.assertEqual((snapshot["phase"], snapshot["recoverable"]), ("ready", False))
        self.assertEqual(snapshot["playback_error"], "")
        self.assertTrue(json.loads(self.companion.setup.file.read_text())["verified"])

    async def test_an_expired_session_is_not_judged_anew_on_every_question(self):
        browser, page = self.player(ready=False, loaded=True, probe=(401, 200))
        await self.post("/session")
        looks = len(page.expressions)
        for _ in range(5):
            self.assertEqual((await self.post("/session"))[0], 401)
        self.assertEqual(len(page.expressions), looks + 5)
        self.assertEqual((page.probes, page.navigations), (1, 0))

    async def test_what_the_user_chose_after_an_expiry_stays(self):
        for action in ("disconnect", "cancel", "change", "select", "login"):
            with self.subTest(action=action):
                await self.companion.setup.action({"action": "verified"})
                self.companion.session = self.companion.lapsed_at = None
                _, page = self.player(ready=False, loaded=True, probe=(401, 200))
                await self.post("/session")
                self.assertTrue(self.companion.setup.snapshot()["recoverable"])
                with patch.object(self.companion.setup, "login", AsyncMock()):
                    await self.post("/setup", action=action)
                phase = self.companion.setup.phase
                self.assertFalse(self.companion.setup.snapshot()["recoverable"])
                page.ready = True
                await self.post("/session")
                self.assertEqual(self.companion.setup.phase, phase)
                self.assertNotEqual(phase, "ready")

    async def test_a_sign_out_during_a_cold_start_ends_it(self):
        self.player()
        started = asyncio.Event()
        async def account(**_):
            started.set()
            await asyncio.Event().wait()
        self.companion.account = account
        asked = asyncio.create_task(self.post("/session"))
        await asyncio.wait_for(started.wait(), 5)
        await self.post("/setup", action="disconnect")
        status, answer = await asyncio.wait_for(asked, 5)
        self.assertEqual((status, answer["code"]), (503, "starting"))
        self.assertEqual(self.companion.setup.phase, "login")
        self.assertIsNone(self.companion.session)

    async def test_an_expiry_seen_after_a_sign_out_does_not_undo_it(self):
        # A track being prepared may find no session once the user signed out:
        # that is no expiry to recover from.
        for action in ("disconnect", "cancel", "change"):
            with self.subTest(action=action):
                await self.companion.setup.action({"action": "verified"})
                _, page = self.player(ready=False, loaded=True, probe=(401, 200))
                await self.post("/setup", action=action)
                self.companion.expire()
                self.companion.expire("account_refused")
                self.assertFalse(self.companion.setup.snapshot()["recoverable"])
                page.ready = True
                await self.post("/session")
                self.assertEqual(self.companion.setup.phase, "login")

    async def test_a_failed_sign_in_is_not_an_expiry_to_recover_from(self):
        # The user chose to sign in again, and did not finish.
        self.player(ready=False, loaded=True, probe=(401, 200))
        await self.post("/session")
        self.assertTrue(self.companion.setup.snapshot()["recoverable"])
        self.companion.start_browser = AsyncMock(side_effect=OSError("fixture"))
        await self.companion.setup.action({"action": "login"})
        await asyncio.wait_for(self.companion.setup.task, 5)
        snapshot = self.companion.setup.snapshot()
        self.assertEqual((snapshot["phase"], snapshot["recoverable"]), ("login", False))

    async def test_only_a_setup_at_sign_in_is_recoverable(self):
        self.companion.lapsed_at = time.monotonic()
        for phase in ("detect", "waiting", "checking", "verify", "ready", "login"):
            self.companion.setup.phase = phase
            self.assertEqual(self.companion.setup.snapshot()["recoverable"], phase == "login", phase)

    def endless_check(self):
        """An account check under way that ends only when cancelled."""
        self.player()
        started = asyncio.Event()
        async def account(**_):
            started.set()
            await asyncio.Event().wait()
        self.companion.account = account
        asked = asyncio.create_task(self.post("/session"))
        return started, asked

    async def test_the_window_and_the_shutdown_end_the_check_under_way(self):
        for ending in ("open", "close"):
            with self.subTest(ending=ending):
                started, asked = self.endless_check()
                await asyncio.wait_for(started.wait(), 5)
                check = self.companion.check
                if ending == "open":
                    self.assertEqual((await self.post("/open"))[0], 200)
                else:
                    await self.companion.close()
                self.assertTrue(check.cancelled())
                self.assertEqual((await asked)[0], 503)

    async def test_a_firefox_opened_for_the_check_closes_when_idle(self):
        self.player()
        self.assertIsNone(self.companion.idle_task)
        self.assertEqual((await self.post("/session"))[0], 200)
        self.assertFalse(self.companion.idle_task.done())

    async def test_warming_outlasts_the_start_of_firefox(self):
        # Cut short, it closes the Firefox the account check waits for.
        self.assertGreaterEqual(companion.WARM_SECONDS, 2 * driver.STARTUP_SECONDS)

    async def test_no_check_or_warming_starts_between_a_choice_and_its_effect(self):
        # A page asks for the account, and another warms Firefox, in the very
        # moment the check under way ends for the sign-in: a Firefox without a
        # window would then take the profile from the one the user needs.
        for path in ("/session", "/warm"):
            with self.subTest(path=path):
                await self.companion.setup.action({"action": "verified"})
                started, asked = self.endless_check()
                await asyncio.wait_for(started.wait(), 5)
                late, starts = [], []
                async def start(visible=False):
                    starts.append((self.companion.setup.phase, visible))
                    await asyncio.Event().wait()
                self.companion.check.add_done_callback(
                    lambda _: late.append(asyncio.create_task(self.post(path, wait=0.1))))
                self.companion.start_browser = start
                account = Companion.account
                self.companion.account = lambda **options: account(self.companion, **options)
                await self.post("/setup", action="login")
                self.assertEqual(self.companion.setup.phase, "waiting")
                for _ in range(20):
                    await POLL(0)
                self.assertEqual(starts, [("waiting", True)])
                self.assertTrue(self.companion.check is None or self.companion.check.done())
                self.assertTrue(self.companion.warm_task is None or self.companion.warm_task.done())
                await asyncio.gather(asked, *late)
                await self.companion.setup.cancel()

    async def test_the_sign_in_wait_is_not_asked_for_an_account(self):
        _, page = self.player(ready=False, loaded=True, probe=(503, 503))
        for phase in ("waiting", "checking"):
            self.companion.setup.phase = phase
            self.assertEqual((await self.post("/session"))[0], 409)
            self.assertEqual(self.companion.setup.phase, phase)
        self.assertEqual((page.expressions, page.probes), ([], 0))

    async def test_a_renewal_reads_the_account_again_past_the_cache(self):
        _, page = self.player()
        reads = lambda: sum("__relay.account()" in expression for expression in page.expressions)
        for _ in range(3):
            await self.post("/session")
        self.assertEqual(reads(), 1)
        self.assertEqual((await self.post("/session", refresh=True))[0], 200)
        self.assertEqual(reads(), 2)
        await self.post("/session")
        self.assertEqual(reads(), 2)
        self.assertEqual((page.probes, page.navigations), (0, 0))

    async def test_a_renewal_the_player_is_refused_too_is_an_expired_session(self):
        # Qobuz rejected the token, and then the player's own account check.
        for status in (401, 403):
            with self.subTest(status=status):
                self.companion.session = self.companion.lapsed_at = None
                self.companion.setup.phase = "ready"
                _, page = self.player(status=status, probe=(401, 200))
                # Outside a renewal the same failure judges nothing.
                self.assertEqual((await self.post("/session"))[0], 409)
                self.assertEqual(self.companion.setup.phase, "ready")
                self.assertEqual((await self.post("/session", refresh=True))[0], 401)
                self.assertEqual(self.companion.setup.phase, "login")
                self.assertTrue(self.companion.setup.snapshot()["recoverable"])
                # For a minute the refusal stands without asking Qobuz.
                looks = len(page.expressions)
                for again in (False, True):
                    self.assertEqual((await self.post("/session", refresh=again))[0], 401)
                self.assertEqual(len(page.expressions), looks)
                self.companion.lapsed_at -= 61
                self.assertEqual((await self.post("/session"))[0], 401)
                self.companion.lapsed_at -= 61
                page.status = None
                self.assertEqual((await self.post("/session"))[0], 200)
                self.assertEqual(self.companion.setup.phase, "ready")

    async def test_a_renewal_that_fails_in_passing_leaves_the_session_alone(self):
        # Only a 401 or a 403 of the account check is about the session.
        page_error = lambda text: driver.BrowserPageOperationError("window.__relay.account()", {"text": text})
        failures = {
            "429": dict(status=429), "500": dict(status=500), "520": dict(status=520),
            "network": dict(account=page_error("TypeError: NetworkError")),
            "not json": dict(account=page_error("SyntaxError: JSON.parse: unexpected character")),
            "no identity": dict(account=page_error("Error: Account has no identity")),
            "disconnected": dict(account=driver.BrowserDisconnected("closed")),
        }
        for name, failure in failures.items():
            with self.subTest(failure=name):
                self.companion.session = self.companion.lapsed_at = None
                self.companion.last_error = ""
                self.companion.setup.phase = "ready"
                _, page = self.player(probe=(401, 200), **failure)
                status, answer = await self.post("/session", refresh=True)
                self.assertEqual((status, answer["code"]), (503, "unconfirmed"))
                self.assertNotIn("ign in", answer["error"] + self.companion.last_error)
                snapshot = self.companion.setup.snapshot()
                self.assertEqual((snapshot["phase"], snapshot["recoverable"]), ("ready", False))
                asked = sum("__relay.account()" in expression for expression in page.expressions)
                self.assertEqual((asked, page.navigations), (1, 0))
                # The next one is asked for real, and heals.
                page.status = page.account = None
                self.assertEqual((await self.post("/session", refresh=True))[0], 200)

    async def test_a_passing_failure_does_not_renew_a_refusal(self):
        # Refused a minute ago, and now Qobuz limits the check: nothing new is
        # known, so the refusal is not judged again.
        _, page = self.player(status=401, probe=(401, 200))
        await self.post("/session", refresh=True)
        self.companion.lapsed_at -= 61
        page.status = 429
        status, answer = await self.post("/session")
        self.assertEqual((status, answer["code"]), (503, "unconfirmed"))
        self.assertFalse(self.companion.recently_lapsed())
        page.status = None
        self.assertEqual((await self.post("/session"))[0], 200)
        self.assertEqual(self.companion.setup.phase, "ready")
        events = [event for event in self.noted() if event["event"] == "session_unconfirmed"]
        self.assertEqual(events, [{"event": "session_unconfirmed", "type": "BrowserPageOperationError", "status": 429}])

    async def test_a_renewal_that_finds_the_page_unready_or_qobuz_down_keeps_their_answer(self):
        # Neither is a check that failed in passing: each has its own answer.
        for page, code in ((dict(loaded=False, probe=(401, 200)), (503, "starting")),
                           (dict(loaded=False, probe=(503, 503)), (502, "qobuz_outage")),
                           (dict(loaded=True, probe=(503, 503)), (502, "qobuz_outage"))):
            for refused in (False, True):
                with self.subTest(page=page, refused=refused):
                    self.player(ready=False, **page)
                    self.companion.refused = refused
                    status, answer = await self.post("/session", refresh=not refused)
                    self.assertEqual((status, answer["code"]), code)
                    self.assertEqual(self.companion.setup.phase, "ready")
                    self.assertNotIn("session_unconfirmed", [event["event"] for event in self.noted()])
        self.companion.refused = False

    def noted(self):
        lines = (self.companion.directory / "playback.log").read_text().splitlines()
        return [json.loads(line.split(" ", 1)[1]) for line in lines]

    async def test_the_log_says_what_happened_to_the_session_and_nothing_private(self):
        secrets = {"user_auth_token": "token-one", "user_id": 90210, "display_name": "Somebody", "email": "a@b.example"}
        trace = SimpleNamespace(note=unittest.mock.Mock())
        self.companion.trace = trace
        _, page = self.player(ready=False, loaded=False, probe=(401, 200))
        await self.post("/session")
        page.loaded = True
        await self.post("/session")
        await self.post("/session")
        page.ready = True
        await self.post("/session")
        account = AsyncMock(return_value={"session": dict(secrets)})
        browser = self.companion.browser
        with patch.object(browser, "account", account):
            await self.post("/session", refresh=True)
            await self.post("/session", refresh=True)
            account.return_value = {"session": dict(secrets, user_auth_token="token-two")}
            await self.post("/session", refresh=True)
        events = self.noted()
        for event in events:
            event.pop("seconds", None)
        self.assertEqual(events, [
            {"event": "session_not_ready", "reason": "page_loading"},
            {"event": "session_expired", "evidence": "player_loaded_without_account"},
            {"event": "session_ready_again"},
            {"event": "session_renewed", "token": "new"},
            {"event": "session_renewed", "token": "same"},
            {"event": "session_renewed", "token": "new"},
        ])
        text = (self.companion.directory / "playback.log").read_text() + str(trace.note.mock_calls)
        for private in [*map(str, secrets.values()), "token-two", self.companion.key, "http", str(self.temp.name)]:
            self.assertNotIn(private, text)
        # The startup log gets the first answer only.
        trace.note.assert_called_once()
        self.assertEqual(trace.note.call_args.args, ("account",))
        self.assertEqual(trace.note.call_args.kwargs["outcome"], "BrowserNotReady")

    async def test_the_log_says_a_start_was_slow(self):
        self.player()
        clock = [100.0]
        async def account():
            clock[0] += 14.2
            return {"id": 7}
        self.companion.account = account
        with patch("companion.time", SimpleNamespace(monotonic=lambda: clock[0], strftime=time.strftime, gmtime=time.gmtime)):
            self.assertEqual(await self.companion.signed_in(200), {"id": 7})
        self.assertEqual(self.noted(), [{"event": "slow_start", "seconds": 14.2}])

    async def test_a_browser_slower_than_its_first_load_is_kept(self):
        # Firefox did not report the page complete in time; the page goes on
        # loading, and closing Firefox would only start it over.
        browser = Browser(Path(self.temp.name) / "profile", "fixture", headless=True)
        async def command(method, params):
            if method == "browsingContext.navigate":
                raise asyncio.TimeoutError()
            return {"contexts": [{"context": "page"}]}
        browser.command = command
        with patch("driver.asyncio.create_subprocess_exec", AsyncMock(return_value=live_process())), \
                patch("driver.connect", AsyncMock(return_value=SimpleNamespace(state=State.OPEN))), \
                patch("driver.launch_command", return_value=["firefox"]):
            await browser.start(None)
        self.assertEqual(browser.context, "page")


if __name__ == "__main__":
    unittest.main()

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
from unittest.mock import patch, AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from companion import Companion, Job
from driver import BrowserSessionExpired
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
        decoder.write_text("#!/bin/sh\nexec cat\n")
        decoder.chmod(0o755)
        mib = 1 << 20
        form = {"codec": "flac", "sample_rate": 44100, "channels": 2, "bits": 16, "frames": 4 * mib // 4, "md5": ""}
        class Page:
            def __init__(self):
                self.sent, self.process = 0, SimpleNamespace(returncode=None)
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
        with self.assertRaisesRegex(RuntimeError, "A retried capture decoded different audio"):
            await asyncio.wait_for(
                self.companion.capture(job, {}, lambda stage: None, {}, time.monotonic() + 180), 15)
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


if __name__ == "__main__":
    unittest.main()

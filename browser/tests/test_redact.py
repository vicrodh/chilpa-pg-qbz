"""The logs a user posts in public name no file and no folder."""
import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import redact
from companion import Companion, tail
from startup_trace import StartupTrace

PATHS = [
    "C:\\Users\\Jos\u00e9 P\u00e9rez\\AppData\\Local\\chilpa\\startup.log",
    "D:/M\u00fasica de Jos\u00e9/ffmpeg.exe",
    "\\\\nas\\Jos\u00e9 P\u00e9rez\\track.wav",
    "\\\\?\\C:\\Users\\Jos\u00e9 P\u00e9rez\\x",
    "\\Users\\Jos\u00e9 P\u00e9rez\\x",
    "/home/jos\u00e9 p\u00e9rez/.local/share/chilpa/firefox",
    "/Users/Jos\u00e9 P\u00e9rez/Library/Application Support/chilpa",
    "/Applications/Firefox de Jos\u00e9.app/Contents/MacOS/firefox",
    "~/snap/Jos\u00e9 P\u00e9rez",
    "C:\\Program Files (x86)\\Jos\u00e9 P\u00e9rez\\ffmpeg.exe",
    "file:///C:/Users/Jos%C3%A9%20P%C3%A9rez/x.wav",
    "file:///home/jos\u00e9 p\u00e9rez/x.wav",
    "file:/home/jos\u00e9/P\u00e9rez",
    "file://localhost/home/jos\u00e9/P\u00e9rez",
    "/home/Jos\u00e9 O'P\u00e9rez/x",
]
PRIVATE = ("jos", "rez", "chilpa", "ffmpeg.exe", "firefox", "track.wav", "x86", "nas", "support")


class RedactTests(unittest.TestCase):
    def clean(self, text):
        for private in PRIVATE:
            self.assertNotIn(private, text.lower(), text)

    def test_a_path_goes_wherever_an_error_puts_it_and_the_reason_stays(self):
        for path in PATHS:
            for text, kept in (
                    (str(FileNotFoundError(2, "No such file or directory", path)), "[Errno 2] No such file or directory: "),
                    (f"[WinError 32] In use by another process: {path!r} -> {path!r}", "[WinError 32] In use by another process: "),
                    (f"{path}: Permission denied", ": Permission denied"),
                    (f"Error opening input: {path}: Invalid data\nConversion failed!", ": Invalid data\nConversion failed!"),
                    (f'cannot run "{path}" (exit 1)', " (exit 1)"),
                    (f"cannot run '{path}' (exit 1)", " (exit 1)"),
                    (f"profile={path}", "profile="),
                    (f"cannot run {path}", "cannot run ")):
                with self.subTest(text=text):
                    clean = redact.without_paths(text)
                    self.clean(clean)
                    self.assertIn(kept, clean)
                    self.assertIn("<path>", clean)

    def test_other_addresses_go_and_ordinary_text_stays(self):
        self.assertEqual(redact.without_paths("ws://127.0.0.1:4711/session?key=secret failed"), "<url> failed")
        for text in ("Firefox startup timed out", "[flac @ 0x55d1c0] invalid sync code", "24/96 kHz and/or N/A",
                     "Decoded audio exceeded the declared frame count", "a / b", "it's 'quoted' text: 3 < 4",
                     "test_launch.py:12 < launch.py:3", "Linux-7.3.9-x86_64-with-glibc2.41", "RuntimeError: fixture failure"):
            self.assertEqual(redact.without_paths(text), text)

    def test_text_made_of_beginnings_takes_no_time(self):
        # The helper's one thread writes the log: a pattern that tries every
        # way to read a text would stop the audio. Run apart, to be stoppable.
        script = ("import sys; sys.path.insert(0, sys.argv[1]); from redact import without_paths\n"
                  "for piece in ('a\\\\', '/ab ', \"'/x\", '\\\\', 'C:/', 'ab'): "
                  "[without_paths(start + piece * (4096 // len(piece))) for start in ('', \"'/\")]")
        subprocess.run([sys.executable, "-c", script, str(Path(redact.__file__).parent)], check=True, timeout=10)

    def test_the_user_name_goes_even_outside_a_path(self):
        with patch("redact.Path.home", return_value=Path("/home/Mar\u00eda L\u00f3pez")):
            text = redact.without_paths("Profile of MAR\u00cdA L\u00d3PEZ is locked; L\u00f3pez music")
        self.assertEqual(text, "Profile of <user> is locked; L\u00f3pez music")
        # Too short a name would garble ordinary messages.
        with patch("redact.Path.home", return_value=Path("/home/al")):
            self.assertEqual(redact.without_paths("al final"), "al final")

    def test_the_startup_log_keeps_the_error_and_not_the_path(self):
        with tempfile.TemporaryDirectory() as directory:
            trace = StartupTrace(directory)
            trace.failure(PermissionError(13, "Permission denied", PATHS[0]))
            trace.note("detected", path=PATHS[5])
            log = (Path(directory) / "startup.log").read_text(encoding="utf-8")
        self.clean(log.partition(" age=")[2])
        self.assertIn("failed error=PermissionError: [Errno 13] Permission denied: <path>", log)
        self.assertIn("detected path=<path>", log)

    def test_the_playback_log_keeps_the_event_and_not_the_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            companion = Companion(SimpleNamespace(data=root / "data", cache=root / "cache", port=0))
            event = {"event": "capture_failed", "track": "42", "size": 7, "retry": True, "page": {"failed": [PATHS[0]]},
                     "error": str(OSError(28, "No space left on device", PATHS[5])), "type": "OSError",
                     "ffmpeg": f"{PATHS[1]}: Invalid argument"}
            with patch("companion.print", create=True) as printed:
                companion.record(event)
            line = (root / "data/playback.log").read_text().split(" ", 1)[1]
            self.assertEqual(printed.call_args.args[0], line.strip())
        self.clean(line)
        self.assertEqual(json.loads(line), {**event, "page": {"failed": ["<path>"]}, "ffmpeg": "<path>: Invalid argument",
                                            "error": "[Errno 28] No space left on device: <path>"})


class TailTests(unittest.IsolatedAsyncioTestCase):
    async def tail(self, data):
        stream = asyncio.StreamReader()
        stream.feed_data(data)
        stream.feed_eof()
        return await tail(stream)

    async def test_a_cut_line_does_not_leave_half_a_path(self):
        # What the limit cuts has lost the start that shows it is a path.
        path = PATHS[0].encode()
        cut = await self.tail(path + b": " + b"x" * (4096 - 20) + b"\nInvalid data\n")
        self.assertEqual(cut, "Invalid data")
        whole = await self.tail(b"first\n" + path + b": Invalid data\n")
        self.assertEqual(whole, "first\n" + PATHS[0] + ": Invalid data")
        self.assertEqual(await self.tail(b"y" * 5000), "")


if __name__ == "__main__":
    unittest.main()

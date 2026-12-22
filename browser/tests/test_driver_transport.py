"""The control connection to Firefox, exercised over loopback with websockets."""
import asyncio
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from websockets.asyncio.client import connect
import driver
from driver import Browser
from bidi_fixture import FakeFirefox


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def browser(self, firefox):
        browser = Browser(Path("unused"), "fixture")
        browser.context = "page"
        browser.ws = await connect(f"ws://127.0.0.1:{firefox.port}/session")
        self.addAsyncCleanup(browser.ws.close)
        return browser

    async def test_a_connection_firefox_closed_is_a_dead_browser(self):
        async with FakeFirefox() as firefox:
            browser = await self.browser(firefox)
            self.assertTrue(browser.connected)
            self.assertTrue(await browser.evaluate("close"))
            await browser.ws.wait_closed()
            self.assertFalse(browser.connected)
            # Callers handle RuntimeError; the library's own closing errors are not one.
            with self.assertRaises(RuntimeError) as caught:
                await browser.evaluate("window.__relay.ready()")
            self.assertIsInstance(caught.exception, driver.BrowserDisconnected)

    async def test_a_quiet_connection_survives_the_page_loading(self):
        # The real start() against a Firefox that, once subscribed, reports
        # each request of the loading page. Nobody reads between commands: more
        # than 16 unread messages stop the reading, the keepalive's pong is
        # never seen and the connection is closed. Nothing may be left unread.
        with tempfile.TemporaryDirectory() as profile:
            async with FakeFirefox(events=200) as firefox:
                async def to_firefox(url, **options):
                    options.update(ping_interval=0.2, ping_timeout=0.5)
                    return await connect(f"ws://127.0.0.1:{firefox.port}/session", **options)
                process = SimpleNamespace(returncode=None)
                browser = Browser(Path(profile), "fixture", headless=True)
                with patch("driver.launch_command", return_value=["fixture"]), \
                        patch("driver.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)), \
                        patch("driver.connect", new=to_firefox):
                    await browser.start(None)
                self.addAsyncCleanup(browser.ws.close)
                self.assertNotIn("session.subscribe", firefox.methods)
                # Several keepalive rounds without a command, as after warming.
                await asyncio.sleep(2)
                self.assertTrue(await browser.evaluate("window.__relay.ready()"))
                self.assertTrue(browser.connected)

    async def test_a_connection_closed_while_a_command_waits_is_a_dead_browser(self):
        async with FakeFirefox() as firefox:
            browser = await self.browser(firefox)
            with self.assertRaises(RuntimeError) as caught:
                await browser.evaluate("drop")
            self.assertIsInstance(caught.exception, driver.BrowserDisconnected)
            self.assertFalse(browser.connected)


if __name__ == "__main__":
    unittest.main()

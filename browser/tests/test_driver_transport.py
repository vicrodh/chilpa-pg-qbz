"""The control connection to Firefox, exercised over loopback with websockets."""
from pathlib import Path
import sys
import unittest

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

    async def test_a_connection_closed_while_a_command_waits_is_a_dead_browser(self):
        async with FakeFirefox() as firefox:
            browser = await self.browser(firefox)
            with self.assertRaises(RuntimeError) as caught:
                await browser.evaluate("drop")
            self.assertIsInstance(caught.exception, driver.BrowserDisconnected)
            self.assertFalse(browser.connected)


if __name__ == "__main__":
    unittest.main()

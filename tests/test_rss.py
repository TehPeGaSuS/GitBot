"""RSS fetching: HTTP errors and oversized feeds count as failures, and
parsing happens off the event loop."""

import unittest
from unittest import mock

from modules import rss

FEED = b"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel><title>Example</title>
<item><title>First</title><link>https://example.org/1</link><guid>1</guid></item>
</channel></rss>"""


class FakeContent:
    def __init__(self, body):
        self.body = body

    async def read(self, n):
        return self.body[:n]


class FakeResponse:
    def __init__(self, status=200, body=FEED):
        self.status = status
        self.content = FakeContent(body)


class TestFeedFetching(unittest.IsolatedAsyncioTestCase):
    async def test_http_error_is_a_failure(self):
        with self.assertRaisesRegex(RuntimeError, "HTTP 404"):
            await rss._read_feed(FakeResponse(status=404))

    async def test_oversized_feed_is_refused(self):
        with mock.patch.object(rss, "MAX_FEED_BYTES", 100):
            with self.assertRaisesRegex(RuntimeError, "larger than"):
                await rss._read_feed(FakeResponse(body=b"x" * 101))

    async def test_parse_in_thread(self):
        with mock.patch("asyncio.to_thread", wraps=rss.asyncio.to_thread) as to_thread:
            parsed = await rss._parse(await rss._read_feed(FakeResponse()))
        to_thread.assert_called_once()
        self.assertEqual(parsed["feed"]["title"], "Example")
        self.assertEqual(parsed["entries"][0]["title"], "First")


if __name__ == "__main__":
    unittest.main()


class DictDB:
    def __init__(self):
        self.chan, self.bot = {}, {}

    def get_channel(self, net, channel, key, default=None):
        return self.chan.get((net, channel, key), default)

    def set_channel(self, net, channel, key, value):
        self.chan[(net, channel, key)] = value

    def del_channel(self, net, channel, key):
        self.chan.pop((net, channel, key), None)

    def get_bot(self, key, default=None):
        return self.bot.get(key, default)

    def set_bot(self, key, value):
        self.bot[key] = value

    def del_bot(self, key):
        self.bot.pop(key, None)


class FakeCtx(mock.Mock):
    @property
    def channel(self):
        return (self._pm_channel if self.is_pm and self._pm_channel
                else "#here")


class TestRssCommand(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = DictDB()
        self.db.bot["rss-feeds"] = {"weechat": "https://weechat.org/feed"}

    async def run_cmd(self, args, pm=True):
        from modules import rss
        ctx = FakeCtx()
        ctx.is_admin, ctx.is_pm, ctx.args = True, pm, args
        ctx.net_name = "net"
        ctx._pm_channel = None
        ctx.bot.db = self.db
        ctx.bot.config.rss_interval = 300
        with mock.patch.object(rss, "_preseed_seen", mock.AsyncMock()):
            await rss.handle_command(ctx)
        return ctx

    def said(self, ctx):
        return " ".join(c[0][0] for c in
                        ctx.reply.call_args_list + ctx.error.call_args_list)

    async def test_pm_channel_after_announce_word(self):
        for args in (["announce", "add", "#gitlog", "weechat"],
                     ["announce", "#gitlog", "add", "weechat"]):
            self.db.chan.clear()
            ctx = await self.run_cmd(args)
            self.assertEqual(ctx._pm_channel, "#gitlog")
            self.assertIn("Now announcing: weechat", self.said(ctx))

    async def test_pm_missing_channel_gives_rss_usage(self):
        ctx = await self.run_cmd(["format"])
        text = self.said(ctx)
        self.assertIn("!rss format #channel", text)
        self.assertNotIn("webhook", text)

    async def test_format_set_and_reset(self):
        await self.run_cmd(["format", "#gitlog", "$title", "$link"])
        self.assertEqual(self.db.chan[("net", "#gitlog", "rss-format")], "$title $link")
        ctx = await self.run_cmd(["format", "#gitlog", "reset"])
        self.assertNotIn(("net", "#gitlog", "rss-format"), self.db.chan)
        self.assertIn("reset to the default", self.said(ctx))

    async def test_hideprefix_pm_uses_channel_and_resets(self):
        await self.run_cmd(["hideprefix", "#gitlog", "on"])
        self.assertTrue(self.db.chan[("net", "#gitlog", "rss-hide-prefix")])
        await self.run_cmd(["hideprefix", "#gitlog", "default"])
        self.assertNotIn(("net", "#gitlog", "rss-hide-prefix"), self.db.chan)
        ctx = await self.run_cmd(["hideprefix", "#gitlog", "maybe"])
        self.assertIn("Usage: !rss hideprefix", self.said(ctx))

    async def test_interval_reset(self):
        await self.run_cmd(["interval", "120"])
        self.assertEqual(self.db.bot["rss-interval"], 120)
        ctx = await self.run_cmd(["interval", "reset"])
        self.assertNotIn("rss-interval", self.db.bot)
        self.assertIn("300 seconds", self.said(ctx))

    async def test_announce_clear(self):
        self.db.chan[("net", "#here", "rss-announce")] = ["weechat"]
        ctx = await self.run_cmd(["announce", "clear"], pm=False)
        self.assertNotIn(("net", "#here", "rss-announce"), self.db.chan)
        self.assertIn("Stopped announcing: weechat", self.said(ctx))

    async def test_channel_usage_has_no_channel_placeholder(self):
        ctx = await self.run_cmd(["announce"], pm=False)
        self.assertIn("Usage: !rss announce <add|remove>", self.said(ctx))


    async def test_remove_stops_announcing_everywhere(self):
        url = "https://weechat.org/feed"
        self.db.chan[("net", "#a", "rss-announce")] = ["weechat", "other"]
        self.db.chan[("net", "#b", "rss-announce")] = [url]
        self.db.chan[("net2", "#c", "rss-announce")] = ["weechat"]
        self.db.chan[("net", "#d", "rss-announce")] = ["other"]
        self.db.find_by_channel_key = lambda key: [
            (n, c, v) for (n, c, k), v in list(self.db.chan.items()) if k == key]
        ctx = await self.run_cmd(["remove", "weechat"])
        self.assertEqual(self.db.chan[("net", "#a", "rss-announce")], ["other"])
        self.assertNotIn(("net", "#b", "rss-announce"), self.db.chan)
        self.assertNotIn(("net2", "#c", "rss-announce"), self.db.chan)
        self.assertEqual(self.db.chan[("net", "#d", "rss-announce")], ["other"])
        self.assertIn("stopped announcing it in #a, #b, net2/#c", self.said(ctx))

    async def test_read_in_pm_without_channel(self):
        from modules import rss
        with mock.patch.object(rss, "_cmd_read", mock.AsyncMock()) as read:
            ctx = await self.run_cmd(["read", "weechat"])
        read.assert_awaited_once()
        self.assertNotIn("name the channel", self.said(ctx))

class TestHelpSubcommands(unittest.IsolatedAsyncioTestCase):
    async def help(self, *args):
        from modules import help as help_mod
        ctx = mock.Mock()
        ctx.is_pm, ctx.args = True, list(args)
        await help_mod.handle_command(ctx)
        return " ".join(c[0][0] for c in
                        ctx.reply.call_args_list + ctx.error.call_args_list)

    async def test_rss_subcommand(self):
        self.assertIn("!rss announce #channel", await self.help("rss", "announce"))

    async def test_webhook_alias_subcommand(self):
        self.assertIn("!webhook events #channel", await self.help("wh", "events"))

    async def test_unknown_subcommand(self):
        self.assertIn("Use one of:", await self.help("rss", "nope"))


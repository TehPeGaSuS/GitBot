"""Admins by services account (account-tag, WHOIS auth), global admins in
config, and the `admins` command."""

import unittest
from unittest import mock

from modules import admin
from src.bot import Bot
from src.network import _parse_tags
from tests.test_auth import make_ctx, replies
from tests.test_network import make_network, sent


class TestCaps(unittest.IsolatedAsyncioTestCase):
    async def test_requests_account_tag_and_sasl(self):
        net = make_network(sasl_password="pw")
        await net._handle_line(":irc.example CAP * LS * :multi-prefix sasl=PLAIN")
        self.assertEqual(sent(net), [])
        await net._handle_line(":irc.example CAP * LS :account-tag away-notify")
        self.assertEqual(sent(net), ["CAP REQ :account-tag sasl"])
        await net._handle_line(":irc.example CAP * ACK :account-tag sasl")
        self.assertEqual(sent(net), ["AUTHENTICATE PLAIN"])
        self.assertIn("account-tag", net.caps)

    async def test_ends_when_nothing_wanted(self):
        net = make_network()
        await net._handle_line(":irc.example CAP * LS :multi-prefix")
        self.assertEqual(sent(net), ["CAP END"])

    async def test_ack_without_sasl_ends(self):
        net = make_network()
        await net._handle_line(":irc.example CAP * LS :account-tag")
        await net._handle_line(":irc.example CAP * ACK :account-tag")
        self.assertEqual(sent(net), ["CAP REQ :account-tag", "CAP END"])

    async def test_new_and_del_after_registration(self):
        net = make_network()
        net._registered = True
        await net._handle_line(":irc.example CAP gitbot NEW :account-tag")
        self.assertEqual(sent(net), ["CAP REQ :account-tag"])
        await net._handle_line(":irc.example CAP gitbot ACK :account-tag")
        self.assertEqual(sent(net), [])      # no CAP END once registered
        await net._handle_line(":irc.example CAP gitbot DEL :account-tag")
        self.assertNotIn("account-tag", net.caps)


class TestAccountTag(unittest.IsolatedAsyncioTestCase):
    def test_parse_tags(self):
        self.assertEqual(_parse_tags(r"account=Pe\sGa;time=x;flag"),
                         {"account": "Pe Ga", "time": "x", "flag": ""})

    async def test_account_passed_only_with_cap(self):
        net = make_network()
        line = "@account=PeGaSuS :pg!u@h PRIVMSG gitbot :networks"
        await net._handle_line(line)
        self.assertEqual(net.bot.dispatch_command.call_args.kwargs["account"], "")
        net.caps.add("account-tag")
        await net._handle_line(line)
        kw = net.bot.dispatch_command.call_args.kwargs
        self.assertEqual((kw["account"], kw["hostmask"], kw["command"]),
                         ("PeGaSuS", "pg!u@h", "networks"))

    def test_account_admin_per_network(self):
        net = make_network(admin_accounts=["Alice"])
        self.assertTrue(Bot._is_admin(None, net, "x!y@z", "x", "alice"))
        self.assertFalse(Bot._is_admin(None, net, "x!y@z", "x", "bob"))
        self.assertFalse(Bot._is_admin(None, net, "x!y@z", "x", ""))

    def test_admins_entries_are_always_masks(self):
        # An old config's bare nick must not turn into a services account.
        net = make_network(admins=["Vitor"])
        self.assertFalse(Bot._is_admin(None, net, "x!y@z", "x", "Vitor"))

    def test_global_mask(self):
        net = make_network()
        net.bot.config.admins = ["*!*@my.cloak"]
        self.assertTrue(Bot._is_admin(None, net, "a!b@my.cloak", "a"))
        self.assertFalse(Bot._is_admin(None, net, "a!b@other", "a"))


class TestAuthByAccount(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.net = make_network(admin_accounts=["PeGaSuS"])
        self.net._registered = True

    async def auth(self):
        ctx = make_ctx(self.net, "pg!u@home", [])
        ctx.is_admin = False
        await admin.handle_auth(ctx)
        self.assertEqual(sent(self.net), ["WHOIS pg"])

    async def test_admin_account_logs_in(self):
        await self.auth()
        await self.net._handle_line(":irc.example 311 gitbot pg u home * :x")
        await self.net._handle_line(":irc.example 330 gitbot pg PeGaSuS :is logged in as")
        await self.net._handle_line(":irc.example 318 gitbot pg :End of /WHOIS list.")
        self.assertIn("account PeGaSuS", replies(self.net)[0])
        self.assertTrue(self.net.is_authed("pg!u@home"))

    async def test_other_account(self):
        await self.auth()
        await self.net._handle_line(":irc.example 311 gitbot PG u home * :x")
        await self.net._handle_line(":irc.example 330 gitbot PG mallory :is logged in as")
        await self.net._handle_line(":irc.example 318 gitbot PG :End of /WHOIS list.")
        self.assertIn("mallory is not an admin", replies(self.net)[0])
        self.assertFalse(self.net.is_authed("pg!u@home"))

    async def test_reply_about_someone_else_ignored(self):
        await self.auth()
        await self.net._handle_line(":irc.example 311 gitbot pg real admin * :x")
        await self.net._handle_line(":irc.example 330 gitbot pg PeGaSuS :is logged in as")
        await self.net._handle_line(":irc.example 318 gitbot pg :End of /WHOIS list.")
        self.assertFalse(self.net.authed)

    async def test_nick_change_drops_pending_whois(self):
        await self.auth()
        await self.net._handle_line(":pg!u@home NICK other")
        await self.net._handle_line(":irc.example 311 gitbot pg u home * :x")
        await self.net._handle_line(":irc.example 330 gitbot pg PeGaSuS :is logged in as")
        await self.net._handle_line(":irc.example 318 gitbot pg :End of /WHOIS list.")
        self.assertEqual(sent(self.net), [])
        self.assertFalse(self.net.authed)

    async def test_not_identified(self):
        await self.auth()
        await self.net._handle_line(":irc.example 318 gitbot pg :End of /WHOIS list.")
        self.assertIn("not identified", replies(self.net)[0])
        self.assertFalse(self.net.authed)


class TestAdminsCommand(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.net = make_network(admins=["me!*@*"], admin_accounts=["Acc"])
        self.net.bot.config.admins = ["*!*@root.cloak"]
        self.net._registered = True

    async def run_cmd(self, *args, hostmask="r!u@root.cloak"):
        ctx = mock.Mock()
        ctx.network, ctx.bot, ctx.is_admin = self.net, self.net.bot, True
        ctx.command, ctx.args = "admins", list(args)
        ctx.hostmask, ctx.nick = hostmask, hostmask.split("!")[0]
        await admin.handle_command(ctx)
        if args[:1] == ("list",):
            return sent(self.net)[0].split(" :", 1)[1]
        call = ctx.reply.call_args or ctx.error.call_args
        return call[0][0]

    async def test_add_list_remove(self):
        self.assertIn("Added admins on test: Bob, *!*@cloak",
                      await self.run_cmd("add", "Bob", "*!*@cloak"))
        self.assertIn("Added admins on every network: *!*@ann",
                      await self.run_cmd("add", "global", "*!*@ann"))
        self.assertIn("must be nick!user@host",
                      await self.run_cmd("add", "global", "Ann"))
        self.assertIn("Already", await self.run_cmd("add", "bob"))
        self.assertTrue(Bot._is_admin(None, self.net, "x!y@z", "x", "BOB"))
        self.assertTrue(Bot._is_admin(None, self.net, "x!y@cloak", "x"))
        self.assertEqual(
            await self.run_cmd("list"),
            "Admins -- global (config): *!*@root.cloak | global: *!*@ann "
            "| test (config): me!*@*, Acc | test: Bob, *!*@cloak")
        out = await self.run_cmd("remove", "bob", "me!*@*", "nobody")
        self.assertIn("Removed admins on test: Bob", out)
        self.assertIn("In config.json, edit it there: me!*@*", out)
        self.assertIn("Not saved as admins on test: nobody", out)
        await self.run_cmd("remove", "global", "*!*@ANN")
        self.assertEqual(self.net.saved_admins("*"), [])

    async def test_bad_mask_and_usage(self):
        self.assertIn("Not a nick!user@host", await self.run_cmd("add", "foo@bar"))
        self.assertIn("Usage: !admins", await self.run_cmd("add"))
        self.assertIn("Usage: !admins", await self.run_cmd("add", "global"))

    async def test_only_global_admins_change_global(self):
        out = await self.run_cmd("add", "global", "*!*@mine", hostmask="me!u@net")
        self.assertIn("Only global admins", out)
        self.assertEqual(self.net.saved_admins("*"), [])

    def test_purge_drops_saved_admins(self):
        self.net.bot.db.set_bot("admins:test", ["Bob"])
        self.net.bot.db.purge_network("test")
        self.assertEqual(self.net.saved_admins("test"), [])

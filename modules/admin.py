"""
modules/admin.py
================

Basic bot administration commands.

  !join <#channel>              -- join a channel
  !part [#channel] [reason]     -- part a channel
  !say <#channel|nick> <text>   -- make the bot say something
  !raw <irc line>               -- send a raw IRC line (use with care)
  !networks                     -- list connected networks
  !quit [reason]                -- disconnect from all networks and exit
  !reload [--purge]             -- reload config from disk (--purge deletes
                                    DB rows for networks removed from config)
  !admins list|add|remove [global] <mask|account>  -- manage admins
  auth [password]                -- authenticate this session as admin (PM only);
                                    without a password, by services account (WHOIS)
  deauth                         -- drop your authenticated admin session (PM only)

All commands work via PM too (prefix optional):
  /msg gitbot webhook list #channel
  /msg gitbot rss announce list #channel
"""

import asyncio
import logging
import sys
import time

log = logging.getLogger(__name__)


async def handle_command(ctx):
    """Admin commands — work from both channel and PM.

    Channel:  !join #foo
    PM:       join #foo          (prefix optional in PMs)
    """
    if not ctx.is_admin:
        ctx.error("You must be an admin to use that command.")
        return

    cmd = ctx.command.lower()
    args = ctx.args

    if cmd == "join":
        if not args or not _is_channel(args[0]):
            ctx.error(usage(ctx, "join"))
            return
        channel, key = args[0], (args[1] if len(args) > 1 else "")
        ctx.network._raw(("JOIN %s %s" % (channel, key)).rstrip())
        ctx.network.remember_channel(channel, key)
        ctx.reply("Joining %s." % channel)

    elif cmd == "part":
        if args and _is_channel(args[0]):
            channel, args = args[0], args[1:]
        elif not ctx.is_pm:
            channel = ctx.target
        else:
            ctx.error(usage(ctx, "part"))
            return
        reason = " ".join(args) or "Parting"
        ctx.network._raw("PART %s :%s" % (channel, reason))
        ctx.network.forget_channel(channel)
        if ctx.is_pm:
            ctx.reply("Leaving %s." % channel)

    elif cmd == "say":
        if len(args) < 2:
            ctx.error(usage(ctx, "say"))
            return
        target = args[0]
        text   = " ".join(args[1:])
        ctx.network.send_privmsg(target, text)

    elif cmd == "raw":
        if not args:
            ctx.error(usage(ctx, "raw"))
            return
        ctx.network._raw(" ".join(args))

    elif cmd == "networks":
        ctx.reply("Networks: " + ", ".join(
            "%s (%s)" % (name, "connected" if net.is_registered else "disconnected")
            for name, net in ctx.bot.networks.items()))

    elif cmd == "quit":
        reason = " ".join(args) if args else "Shutting down"
        for net in ctx.bot.networks.values():
            net._raw("QUIT :%s" % reason)
        await asyncio.sleep(1)
        sys.exit(0)

    elif cmd == "admins":
        _admins(ctx, args)

    elif cmd == "reload":
        purge = "--purge" in args
        ctx.reply("Reloading config…")
        added, removed = await ctx.bot.reload_config(purge=purge)
        parts = []
        if added:
            parts.append("added: " + ", ".join(added))
        if removed:
            if purge:
                parts.append("removed: " + ", ".join(removed) + " (DB rows purged)")
            else:
                parts.append(
                    "removed: " + ", ".join(removed)
                    + " (DB rows kept — reload --purge to delete)"
                )
        detail = " | ".join(parts) if parts else "no network changes"
        ctx.reply("Reload complete — %s." % detail)


USAGE = {
    "join":     "<#channel> [key] -- join a channel and rejoin it on every connect",
    "part":     "<#channel> [reason] -- leave a channel and stop rejoining it "
                "(in a channel, the channel defaults to that one)",
    "say":      "<#channel|nick> <message> -- make the bot say something",
    "raw":      "<irc line> -- send a raw IRC line, use with care",
    "networks": "-- list networks and whether each is connected",
    "quit":     "[reason] -- disconnect from all networks and exit",
    "reload":   "[--purge] -- reload config.json; --purge also deletes DB rows "
                "for removed networks",
    "admins":   "list | add|remove [global] <nick!user@host|account> ... -- manage "
                "admins for this network, or with global for every network",
}


def _admins(ctx, args):
    from src.network import is_mask

    net = ctx.network
    sub = args[0].lower() if args else ""
    if sub == "list":
        cfg = ctx.bot.config
        groups = [
            ("global (config)", list(cfg.admins)),
            ("global", net.saved_admins("*")),
            ("%s (config)" % net.name,
             list(net.config.admins) + list(net.config.admin_accounts)),
            (net.name, net.saved_admins(net.name)),
        ]
        shown = ["%s: %s" % (label, ", ".join(items))
                 for label, items in groups if items]
        # Always privately: the list says which accounts and hosts to aim for.
        net.send_privmsg(ctx.nick,
            "Admins -- " + (" | ".join(shown) if shown else "none"))
        return
    if sub not in ("add", "remove", "del") or len(args) < 2:
        ctx.error(usage(ctx, "admins"))
        return
    rest = args[1:]
    scope, where = net.name, "on %s" % net.name
    if rest[0].lower() == "global":
        if not net.is_global_admin(ctx.hostmask):
            ctx.error("Only global admins (a hostmask in the top-level "
                      "admins of config.json, or added with global) can "
                      "change the global list.")
            return
        scope, where, rest = "*", "on every network", rest[1:]
    if not rest:
        ctx.error(usage(ctx, "admins"))
        return
    if scope == "*" and sub == "add":
        accounts = [e for e in rest if not is_mask(e)]
        if accounts:
            ctx.error("Global admins must be nick!user@host masks; services "
                      "accounts only count per network (anyone can register "
                      "the same name elsewhere): %s" % ", ".join(accounts))
            return
    bad = [e for e in rest if is_mask(e) and not _valid_mask(e)]
    if bad:
        ctx.error("Not a nick!user@host mask: %s" % ", ".join(bad))
        return

    key = "admins:%s" % scope
    saved = net.saved_admins(scope)
    folded = {e.casefold(): e for e in saved}
    if sub == "add":
        new = [e for e in dict.fromkeys(rest) if e.casefold() not in folded]
        if not new:
            ctx.reply("Already admins %s: %s" % (where, ", ".join(rest)))
            return
        ctx.bot.db.set_bot(key, saved + new)
        ctx.reply("Added admins %s: %s" % (where, ", ".join(new)))
        return

    gone = [folded[e.casefold()] for e in rest if e.casefold() in folded]
    missing = [e for e in rest if e.casefold() not in folded]
    if gone:
        kept = [e for e in saved if e not in gone]
        if kept:
            ctx.bot.db.set_bot(key, kept)
        else:
            ctx.bot.db.del_bot(key)
    msg = []
    if gone:
        msg.append("Removed admins %s: %s" % (where, ", ".join(gone)))
    if missing:
        cfg_entries = {e.casefold() for e in _config_entries(ctx, scope)}
        in_cfg = [e for e in missing if e.casefold() in cfg_entries]
        other = [e for e in missing if e.casefold() not in cfg_entries]
        if in_cfg:
            msg.append("In config.json, edit it there: %s" % ", ".join(in_cfg))
        if other:
            msg.append("Not saved as admins %s: %s" % (where, ", ".join(other)))
    ctx.reply(" | ".join(msg))


def _config_entries(ctx, scope):
    if scope == "*":
        return list(ctx.bot.config.admins)
    cfg = ctx.network.config
    return list(cfg.admins) + list(cfg.admin_accounts)


def _valid_mask(mask: str) -> bool:
    nick, sep, userhost = mask.partition("!")
    user, sep2, host = userhost.partition("@")
    return bool(sep and sep2 and nick and user and host)


def usage(ctx, cmd: str) -> str:
    return "Usage: !%s %s" % (cmd, USAGE[cmd])


def _is_channel(name: str) -> bool:
    return name[:1] in ("#", "&", "+", "!") and len(name) > 1


# Wrong auth passwords per (network, user@host): after AUTH_FREE_TRIES
# failures, each further one locks that user@host out for twice as long,
# from AUTH_LOCK_BASE seconds up to AUTH_LOCK_MAX.
AUTH_FREE_TRIES = 3
AUTH_LOCK_BASE = 30
AUTH_LOCK_MAX = 3600
_failures: dict = {}   # key -> (failure count, locked until)


def _userhost(hostmask: str) -> str:
    return hostmask.split("!", 1)[-1]


def _locked_for(key, now=None) -> int:
    """Seconds left on the lockout for key, 0 if none."""
    now = time.monotonic() if now is None else now
    _count, until = _failures.get(key, (0, 0.0))
    return max(0, int(until - now + 0.999))


def _record_failure(key, now=None) -> int:
    """Count a wrong password; return the new lockout in seconds (0 = none)."""
    now = time.monotonic() if now is None else now
    count = _failures.get(key, (0, 0.0))[0] + 1
    lock = 0
    if count >= AUTH_FREE_TRIES:
        lock = min(AUTH_LOCK_MAX, AUTH_LOCK_BASE * 2 ** (count - AUTH_FREE_TRIES))
    _failures[key] = (count, now + lock)
    return lock


async def handle_auth(ctx):
    """Handle auth/deauth — always via PM, always replies to nick privately.

    /msg gitbot auth <password>   — authenticate for this session
    /msg gitbot deauth            — drop your session
    """
    import hmac as _hmac

    # Auth commands must come via PM — never accept them in a channel
    # to avoid leaking the password into channel logs.
    if not ctx.is_pm:
        ctx.network.send_privmsg(ctx.nick,
            "auth/deauth must be sent via private message.")
        return

    password = ctx.bot.config.auth_password
    cmd = ctx.command.lower()

    if cmd == "auth" and not ctx.args:
        _auth_by_account(ctx)
        return

    if cmd == "auth":
        if not password:
            ctx.network.send_privmsg(ctx.nick,
                "No auth password configured for this network.")
            return
        key = (ctx.network.name, _userhost(ctx.hostmask))
        wait = _locked_for(key)
        if wait:
            ctx.network.send_privmsg(ctx.nick,
                "Too many wrong passwords. Try again in %d seconds." % wait)
            return
        given = ctx.args[0]
        if _hmac.compare_digest(given.encode(), password.encode()):
            _failures.pop(key, None)
            ctx.network.authed.add(ctx.hostmask)
            ctx.network.send_privmsg(ctx.nick,
                "You are now authenticated as admin on %s." % ctx.network.name)
        else:
            wait = _record_failure(key)
            log.warning("[%s] Wrong auth password from %s",
                        ctx.network.name, ctx.hostmask)
            if wait:
                ctx.network.send_privmsg(ctx.nick,
                    "Wrong password. Too many attempts: wait %d seconds before "
                    "trying again." % wait)
            else:
                ctx.network.send_privmsg(ctx.nick, "Wrong password.")

    elif cmd == "deauth":
        ctx.network.deauth(ctx.nick)
        ctx.network.send_privmsg(ctx.nick,
            "Session dropped. You are no longer authenticated.")


def _auth_by_account(ctx):
    """auth with no password: WHOIS the caller and log them in if the
    services account it shows is an admin account (like Limnoria's
    NickAuth `auth`)."""
    net, nick, hostmask = ctx.network, ctx.nick, ctx.hostmask
    if ctx.is_admin:
        net.send_privmsg(nick, "You are already an admin on %s." % net.name)
        return

    def done(account):
        if not account:
            net.send_privmsg(nick,
                "You are not identified to services, so there is no account "
                "to check. Identify first, or use: auth <password>")
        elif net.is_admin_account(account):
            net.authed.add(hostmask)
            net.send_privmsg(nick,
                "You are now authenticated as admin on %s (account %s)."
                % (net.name, account))
        else:
            net.send_privmsg(nick,
                "Your account %s is not an admin on %s." % (account, net.name))

    net.whois_account(nick, _userhost(hostmask), done)

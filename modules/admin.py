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
  auth <password>                -- authenticate this session as admin (PM only)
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
}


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

    if cmd == "auth":
        if not password:
            ctx.network.send_privmsg(ctx.nick,
                "No auth password configured for this network.")
            return
        if not ctx.args:
            ctx.network.send_privmsg(ctx.nick, "Usage: auth <password>")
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

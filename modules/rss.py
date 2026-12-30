"""
modules/rss.py
==============

RSS/Atom feed announcer + on-demand reader.

Features (modelled after Limnoria's RSS plugin + bitbot's rss module)
----------------------------------------------------------------------
  • Named global feeds  (!rss add <name> <url>)
  • Per-channel announce lists  (!rss announce add/remove/list)
  • On-demand read  (!rss read [<name|url>] [<n>])
  • Feed info  (!rss info <name|url>)
  • Configurable format template per channel
  • Entry deduplication via ID hashing (survives restarts)
  • Etag / Last-Modified HTTP caching
  • Warns subscribed channels after repeated consecutive fetch failures
  • Max 3 new entries announced per poll cycle (prevents flood on first add)
  • Poll interval configurable via !rss interval, persisted in the DB
    (falls back to config.json's rss_interval, default 300 s, until set)

IRC commands (all require admin unless noted)
---------------------------------------------
  !rss add <name> <url>             -- register a named global feed
  !rss remove <name>                -- remove a named global feed
  !rss list                         -- list all named feeds (anyone)
  !rss announce add <name|url> ...  -- start announcing in this channel
  !rss announce remove <name|url> . -- stop announcing
  !rss announce list                -- list feeds announced here (anyone)
  !rss feeds [global|#channel]      -- list feeds announced here, everywhere,
                                        or in another channel (anyone)
  !rss read [<name|url>] [<n>]      -- read latest n entries (anyone)
  !rss info <name|url>              -- show feed metadata (anyone)
  !rss format [<template>]          -- show/set channel format template
  !rss interval [<seconds>]         -- show/set poll interval (admin)

Format template variables
-------------------------
  $title   $link   $author   $date   $description
  $feed_title  $feed_name  (plus any raw feedparser entry fields)

Default template:  [$feed_name] $title — $link
"""

import asyncio
import hashlib
import logging
import string
import typing
from datetime import datetime, timezone

import aiohttp
import feedparser
from src import formatting as fmt

log = logging.getLogger(__name__)

DEFAULT_FORMAT   = "[$feed_name] $title — $link"
MAX_NEW_PER_POLL = 3
MAX_SEEN_IDS     = 500      # cap stored seen-IDs per channel/feed
MAX_FEED_BYTES   = 10 * 1024 * 1024
FAIL_WARN_EVERY  = 5        # warn on the 5th consecutive failure, then every 5th after

# ------------------------------------------------------------------- helpers

async def _read_feed(resp) -> bytes:
    """Body of a feed response; an HTTP error or an oversized body raises,
    so it counts as a failed fetch."""
    if resp.status >= 400:
        raise RuntimeError("HTTP %d" % resp.status)
    body = await resp.content.read(MAX_FEED_BYTES + 1)
    if len(body) > MAX_FEED_BYTES:
        raise RuntimeError("feed is larger than %d MB" % (MAX_FEED_BYTES // 1024 ** 2))
    return body


async def _parse(body: bytes):
    """Parse in a worker thread: a big feed would otherwise stall IRC and
    the webhook server while feedparser runs. Bytes (not str) also let
    feedparser honour the feed's own encoding declaration."""
    return await asyncio.to_thread(feedparser.parse, body)


def _entry_id(entry) -> str:
    raw = entry.get("id") or entry.get("link") or entry.get("title") or ""
    return "sha1:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _strip_html(text: str) -> str:
    import re
    return re.sub(r"<[^>]+>", "", text).strip()


def _format_date(t) -> str:
    if not t:
        return ""
    try:
        dt = datetime(*t[:6], tzinfo=timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(t)


def _format_entry(feed_name: str, feed_data: dict, entry: dict,
                  template: str) -> str:
    feed_title = feed_data.get("title", feed_name)
    title = _strip_html(entry.get("title", "(no title)"))
    link  = entry.get("link", "")
    author = entry.get("author", "")
    date   = _format_date(entry.get("published_parsed") or
                          entry.get("updated_parsed"))
    description = _strip_html(
        entry.get("summary", "") or entry.get("description", ""))

    # Build kwargs from entry + feed metadata
    kwargs = {k: v for k, v in entry.items() if isinstance(v, str)}
    kwargs.update({
        "feed_name":  feed_name,
        "feed_title": feed_title,
        "title":      title,
        "link":       link,
        "author":     author,
        "date":       date,
        "description": description,
    })
    # feedparser sometimes gives list values; flatten them
    for k, v in list(kwargs.items()):
        if isinstance(v, list):
            kwargs[k] = ", ".join(
                str(i.get("value", i) if isinstance(i, dict) else i) for i in v)

    try:
        return string.Template(template).safe_substitute(**kwargs)
    except Exception:
        return "%s: %s — %s" % (feed_name, title, link)


# ============================================================= poller class

class RSSPoller:
    def __init__(self, bot):
        self.bot = bot

    async def run(self):
        while True:
            interval = self.bot.db.get_bot("rss-interval", self.bot.config.rss_interval)
            await asyncio.sleep(interval)
            try:
                await self._poll()
            except Exception as e:
                log.exception("RSS poll error: %s", e)

    async def _poll(self):
        # Collect (url → [(net_name, channel_name)]) from announce settings
        url_map: typing.Dict[str, typing.List[typing.Tuple[str, str]]] = {}

        rows = self.bot.db.find_by_channel_key("rss-announce")
        for net_name, channel_name, names in rows:
            for name_or_url in names:
                url = self._resolve_url(name_or_url)
                if url:
                    url_map.setdefault(url, []).append((net_name, channel_name))

        if not url_map:
            return

        log.debug("RSS polling %d feeds", len(url_map))
        async with aiohttp.ClientSession() as session:
            tasks = {url: asyncio.ensure_future(
                        self._fetch(session, url, net_name, channel_name))
                     for url, targets in url_map.items()
                     for net_name, channel_name in targets[:1]}  # one fetch per URL
            results = {}
            failed = set()
            for url, task in tasks.items():
                try:
                    results[url] = await task
                except Exception as e:
                    log.warning("RSS fetch failed for %s: %s", url, e)
                    failed.add(url)

        for url, targets in url_map.items():
            if url in failed:
                await self._handle_failure(url, targets)
                continue
            self._reset_failures(url)

            parsed = results.get(url)
            if not parsed:
                continue
            feed_data = parsed.get("feed", {})
            entries   = parsed.get("entries", [])

            for net_name, channel_name in targets:
                await self._announce_new(
                    net_name, channel_name, url, feed_data, entries)

    async def _handle_failure(self, url, targets):
        """Track consecutive fetch failures for *url* and warn subscribed
        channels once the failure streak crosses FAIL_WARN_EVERY (and every
        FAIL_WARN_EVERY failures after that), so a dead feed doesn't fail
        silently into the logs forever."""
        fail_key = "rss-fails:%s" % url
        count = self.bot.db.get_bot(fail_key, 0) + 1
        self.bot.db.set_bot(fail_key, count)

        if count % FAIL_WARN_EVERY != 0:
            return

        feed_name = self._name_for_url(url) or url
        for net_name, channel_name in targets:
            self.bot.send(net_name, channel_name,
                "[RSS] Warning: '%s' has failed to fetch %d times in a row."
                % (feed_name, count))

    def _reset_failures(self, url):
        fail_key = "rss-fails:%s" % url
        if self.bot.db.get_bot(fail_key, 0):
            self.bot.db.set_bot(fail_key, 0)

    async def _fetch(self, session, url, net_name, channel_name):
        headers = {}
        etag_key  = "rss-etag:%s"  % url
        mtime_key = "rss-mtime:%s" % url
        etag  = self.bot.db.get_bot(etag_key)
        mtime = self.bot.db.get_bot(mtime_key)
        if etag:
            headers["If-None-Match"] = etag
        if mtime:
            headers["If-Modified-Since"] = mtime

        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status == 304:
                return None
            body = await _read_feed(resp)
            if resp.headers.get("ETag"):
                self.bot.db.set_bot(etag_key, resp.headers["ETag"])
            if resp.headers.get("Last-Modified"):
                self.bot.db.set_bot(mtime_key, resp.headers["Last-Modified"])

        return await _parse(body)

    async def _announce_new(self, net_name, channel_name, url,
                            feed_data, entries):
        seen_key = "rss-seen:%s:%s:%s" % (net_name, channel_name,
                                           hashlib.sha1(url.encode()).hexdigest()[:12])
        seen_ids = self.bot.db.get_channel(net_name, channel_name, seen_key, [])

        template = self.bot.db.get_channel(
            net_name, channel_name, "rss-format", DEFAULT_FORMAT)

        net = self.bot.networks.get(net_name)

        # Resolve name for this url
        feed_name = self._name_for_url(url) or url

        announced = 0
        new_ids = []
        for entry in reversed(entries):
            eid = _entry_id(entry)
            if eid in seen_ids:
                continue
            if announced >= MAX_NEW_PER_POLL:
                new_ids.append(eid)
                continue
            announced += 1
            new_ids.append(eid)
            text = _format_entry(feed_name, feed_data, entry, template)
            text = _apply_prefix(text, self.bot, net_name, channel_name, net)
            self.bot.send(net_name, channel_name, text)

        # Merge and trim seen list
        all_seen = seen_ids + new_ids
        if len(all_seen) > MAX_SEEN_IDS:
            all_seen = all_seen[-MAX_SEEN_IDS:]
        self.bot.db.set_channel(net_name, channel_name, seen_key, all_seen)

    # ---------------------------------------------------------------- helpers

    def _resolve_url(self, name_or_url: str) -> typing.Optional[str]:
        """Return URL for a feed name, or the value itself if it's already a URL."""
        if name_or_url.startswith(("http://", "https://")):
            return name_or_url
        feeds = self.bot.db.get_bot("rss-feeds", {})
        return feeds.get(name_or_url)

    def _name_for_url(self, url: str) -> typing.Optional[str]:
        feeds = self.bot.db.get_bot("rss-feeds", {})
        for name, u in feeds.items():
            if u == url:
                return name
        return None


# ============================================================= IRC command

# Subcommands that need a target #channel when used via PM.
# "list", "info", "interval", "add", "remove" are global (no channel context needed).
_CHANNEL_SUBCOMMANDS = {"announce", "read", "format", "hideprefix"}
_CHAN_PREFIXES = ("#", "&", "+", "!")

# Arguments after "!rss <sub>"; "#channel" marks where it goes in a PM.
USAGE = {
    "list":       "",
    "feeds":      "[global|#channel]",
    "add":        "<name> <url>",
    "remove":     "<name>",
    "announce":   "#channel <add|remove> <name|url> [...] | #channel <list|clear>",
    "read":       "#channel [<name|url>] [<n>]",
    "info":       "<name|url>",
    "format":     "#channel [<template>|reset]",
    "interval":   "[<seconds>|reset]",
    "hideprefix": "#channel [on|off|reset]",
}
# Appended to the usage line, so the three overlapping lists point at each other.
NOTES = {
    "list":     " -- every registered feed (see also: feeds, announce list)",
    "feeds":    " -- feeds announced in a channel, or everywhere with global "
                "(see also: list)",
    "announce": " -- list shows this channel's feeds (see also: feeds global)",
    "read":     " -- in a PM the #channel is only needed without a feed name",
}
RESET_WORDS = ("reset", "default", "defaults")
ANNOUNCE_WORDS = ("add", "remove", "list", "clear")


def usage(ctx, sub: str) -> str:
    args = USAGE[sub]
    if not ctx.is_pm:
        args = args.replace("#channel ", "").replace("#channel", "")
    if sub == "read" and ctx.is_pm:
        args = "[#channel] [<name|url>] [<n>]"
    return ("Usage: !rss %s %s" % (sub, args)).rstrip() + NOTES.get(sub, "")


def _pop_channel(sub: str, rest: list):
    """Find the #channel of a PM command: right after the subcommand or,
    for announce, after its add/remove/list/clear word too."""
    spots = (0, 1) if sub == "announce" else (0,)
    for i in spots:
        if i < len(rest) and rest[i].startswith(_CHAN_PREFIXES):
            if i == 1 and rest[0].lower() not in ANNOUNCE_WORDS:
                break
            return rest[i], rest[:i] + rest[i + 1:]
    return None, rest

async def handle_command(ctx):
    """Handle !rss commands.

    In a channel:  !rss announce add feedname
    Via PM:        rss announce add #channel feedname
                   rss read #channel feedname 3
                   rss format #channel $title — $link
    Global (no channel needed, same in both modes):
                   rss add feedname https://...
                   rss remove feedname
                   rss list
                   rss info feedname
                   rss interval 120
    """
    if not ctx.args:
        ctx.reply("Usage: !rss <%s> ... or !rss <feedname> [<n>] "
                  "(help rss <subcommand> shows its syntax)" % "|".join(USAGE))
        return

    sub = ctx.args[0].lower()
    rest = ctx.args[1:]

    # For channel-scoped subcommands in a PM, pop #channel from args first.
    if ctx.is_pm and sub in _CHANNEL_SUBCOMMANDS:
        channel, rest = _pop_channel(sub, rest)
        if channel is None and sub == "read" and rest:
            pass    # a named feed needs no channel; defaults apply
        elif channel is None:
            ctx.reply("When messaging me directly, name the channel. %s"
                      % usage(ctx, sub))
            return
        ctx._pm_channel = channel

    if sub == "list":
        await _cmd_list(ctx)
    elif sub == "feeds":
        await _cmd_feeds(ctx, rest)
    elif sub == "add":
        await _cmd_add(ctx, rest)
    elif sub == "remove":
        await _cmd_remove(ctx, rest)
    elif sub == "announce":
        await _cmd_announce(ctx, rest)
    elif sub == "read":
        await _cmd_read(ctx, rest)
    elif sub == "info":
        await _cmd_info(ctx, rest)
    elif sub == "format":
        await _cmd_format(ctx, rest)
    elif sub == "interval":
        await _cmd_interval(ctx, rest)
    elif sub == "hideprefix":
        await _cmd_hideprefix(ctx, rest)
    elif _is_feed_name(ctx.bot, sub):
        # Limnoria-style shortcut: !rss feedname  →  show latest entry.
        # In a PM this also works but needs no #channel since it just prints.
        # Optional count arg: !rss feedname 3
        n = 1
        if rest:
            try:
                n = int(rest[0])
            except ValueError:
                pass
        await _cmd_read(ctx, [sub, str(n)])
    else:
        ctx.error(
            "Unknown subcommand '%s'. "
            "Use: add remove list feeds announce read info format interval hideprefix  "
            "— or just '!rss <feedname>' to show the latest entry." % sub
        )


# ---------------------------------------------------------------- sub-commands

def _is_feed_name(bot, name: str) -> bool:
    """Return True if *name* is a registered feed name (case-insensitive)."""
    feeds = bot.db.get_bot("rss-feeds", {})
    return name.lower() in {k.lower() for k in feeds}


async def _cmd_list(ctx):
    feeds = ctx.bot.db.get_bot("rss-feeds", {})
    if not feeds:
        ctx.reply("No named feeds registered.")
    else:
        ctx.reply("Named feeds: " + ", ".join(
            "%s (%s)" % (n, u) for n, u in sorted(feeds.items())))


async def _cmd_feeds(ctx, rest):
    """!rss feeds [global|#channel]

    No argument   -- feeds announced in the current channel.
    global        -- every named feed and every network/channel announcing it.
    #channel      -- feeds announced in that specific channel (any network the
                      command is run from). Usable in-channel or via PM.
    """
    if rest and rest[0].lower() == "global":
        await _cmd_feeds_global(ctx)
        return

    if rest and rest[0].startswith(("#", "&", "+", "!")):
        channel = rest[0]
    elif ctx.is_pm:
        channel, _ = ctx.pm_channel(rest, usage(ctx, "feeds"))
        if channel is None:
            return
    else:
        channel = ctx.channel

    announced = ctx.bot.db.get_channel(ctx.net_name, channel, "rss-announce", [])
    if not announced:
        ctx.reply("No feeds announced in %s." % channel)
    else:
        ctx.reply("Feeds announced in %s: %s" % (channel, ", ".join(announced)))


async def _cmd_feeds_global(ctx):
    feeds = ctx.bot.db.get_bot("rss-feeds", {})
    if not feeds:
        ctx.reply("No named feeds registered.")
        return

    # feed name (or bare URL) -> ["net/#channel", ...]
    consumers: typing.Dict[str, typing.List[str]] = {}
    for net_name, channel_name, names in ctx.bot.db.find_by_channel_key("rss-announce"):
        for name_or_url in names:
            consumers.setdefault(name_or_url, []).append(
                "%s/%s" % (net_name, channel_name))

    for name, url in sorted(feeds.items()):
        used_by = consumers.get(name) or consumers.get(url) or []
        where = ", ".join(used_by) if used_by else "not announced anywhere"
        ctx.reply("%s (%s): %s" % (name, url, where))


async def _cmd_add(ctx, rest):
    if not ctx.is_admin:
        ctx.error("Admins only.")
        return
    if len(rest) < 2:
        ctx.error(usage(ctx, "add"))
        return
    name, url = rest[0], rest[1]
    if not url.startswith(("http://", "https://")):
        ctx.error("URL must start with http:// or https://")
        return
    feeds = ctx.bot.db.get_bot("rss-feeds", {})
    if name in feeds:
        ctx.error("A feed named '%s' already exists." % name)
        return
    # Quick validation
    try:
        import aiohttp
        async with aiohttp.ClientSession() as s:
            async with s.get(url, timeout=aiohttp.ClientTimeout(total=15)) as r:
                body = await _read_feed(r)
        parsed = await _parse(body)
        if not parsed.get("feed"):
            ctx.error("Could not parse that URL as an RSS/Atom feed.")
            return
        feed_title = parsed["feed"].get("title", "(unknown)")
    except Exception as e:
        ctx.error("Failed to fetch feed: %s" % e)
        return
    feeds[name] = url
    ctx.bot.db.set_bot("rss-feeds", feeds)
    ctx.reply("Added feed '%s' → %s  (title: %s)" % (name, url, feed_title))


async def _cmd_remove(ctx, rest):
    if not ctx.is_admin:
        ctx.error("Admins only.")
        return
    if not rest:
        ctx.error(usage(ctx, "remove"))
        return
    name = rest[0]
    feeds = ctx.bot.db.get_bot("rss-feeds", {})
    if name not in feeds:
        ctx.error("No feed named '%s'." % name)
        return
    url = feeds.pop(name)
    ctx.bot.db.set_bot("rss-feeds", feeds)
    # Stop announcing it wherever it was, by name or by its URL.
    dropped = []
    for net_name, channel, names in ctx.bot.db.find_by_channel_key("rss-announce"):
        kept = [n for n in names if n != name and n != url]
        if len(kept) == len(names):
            continue
        if kept:
            ctx.bot.db.set_channel(net_name, channel, "rss-announce", kept)
        else:
            ctx.bot.db.del_channel(net_name, channel, "rss-announce")
        dropped.append(channel if net_name == ctx.net_name
                       else "%s/%s" % (net_name, channel))
    if dropped:
        ctx.reply("Removed feed '%s' and stopped announcing it in %s."
                  % (name, ", ".join(sorted(dropped))))
    else:
        ctx.reply("Removed feed '%s' (it was not announced anywhere)." % name)


async def _cmd_announce(ctx, rest):
    if not rest:
        ctx.error(usage(ctx, "announce"))
        return
    sub = rest[0].lower()
    names = rest[1:]

    announced = ctx.bot.db.get_channel(
        ctx.net_name, ctx.channel, "rss-announce", [])

    if sub == "list":
        if not announced:
            ctx.reply("No feeds announced in this channel.")
        else:
            ctx.reply("Announced feeds: " + ", ".join(announced))
        return

    if not ctx.is_admin:
        ctx.error("Admins only.")
        return

    if sub == "add":
        if not names:
            ctx.error("Specify at least one feed name or URL.")
            return
        added = []
        for n in names:
            if n in announced:
                ctx.reply("'%s' is already announced in this channel." % n)
                continue
            # Must be a known name or a valid URL
            url = _resolve_url_static(ctx.bot, n)
            if not url:
                ctx.error("'%s' is not a known feed name or URL." % n)
                continue
            announced.append(n)
            added.append(n)
            # Pre-mark existing entries as seen so we don't flood on first announce
            asyncio.ensure_future(_preseed_seen(ctx, n, url))
        if added:
            ctx.bot.db.set_channel(ctx.net_name, ctx.channel,
                                   "rss-announce", announced)
            ctx.reply("Now announcing: %s" % ", ".join(added))

    elif sub == "remove":
        if not names:
            ctx.error("Specify at least one feed name or URL.")
            return
        removed = []
        for n in names:
            if n in announced:
                announced.remove(n)
                removed.append(n)
            else:
                ctx.reply("'%s' is not announced here." % n)
        if removed:
            ctx.bot.db.set_channel(ctx.net_name, ctx.channel,
                                   "rss-announce", announced)
            ctx.reply("Removed: %s" % ", ".join(removed))

    elif sub == "clear":
        if not announced:
            ctx.reply("No feeds announced in this channel.")
            return
        ctx.bot.db.del_channel(ctx.net_name, ctx.channel, "rss-announce")
        ctx.reply("Stopped announcing: %s" % ", ".join(announced))
    else:
        ctx.error(usage(ctx, "announce"))


async def _preseed_seen(ctx, name_or_url, url):
    """Fetch feed and mark all current entries as seen (no announcement)."""
    try:
        import aiohttp
        async with aiohttp.ClientSession() as s:
            async with s.get(url, timeout=aiohttp.ClientTimeout(total=20)) as r:
                body = await _read_feed(r)
        parsed = await _parse(body)
        entries = parsed.get("entries", [])
        seen_key = "rss-seen:%s:%s:%s" % (
            ctx.net_name, ctx.channel,
            hashlib.sha1(url.encode()).hexdigest()[:12])
        ids = [_entry_id(e) for e in entries]
        ctx.bot.db.set_channel(ctx.net_name, ctx.channel, seen_key, ids)
        log.debug("Pre-seeded %d entries for %s in %s/%s",
                  len(ids), name_or_url, ctx.net_name, ctx.channel)
    except Exception as e:
        log.warning("Pre-seed failed for %s: %s", url, e)


def _apply_prefix(text: str, bot, net_name: str, channel: str,
                  network=None) -> str:
    """Apply [RSS] prefix (green, or plain on +c) unless rss-hide-prefix is set."""
    hide = bot.db.get_channel(net_name, channel, "rss-hide-prefix", False)
    if hide:
        return text
    monochrome = network.has_channel_mode(channel, "c") if network else False
    label = "RSS" if monochrome else fmt.color("RSS", fmt.GREEN)
    text = "[%s] %s" % (label, text)
    if monochrome:
        text = fmt.strip_formatting(text)
    return text


async def _cmd_read(ctx, rest):
    """Read and display entries from a feed on demand."""
    name_or_url = rest[0] if rest else None
    n = 3
    if rest and len(rest) >= 2:
        try:
            n = int(rest[-1])
            name_or_url = rest[0] if len(rest) > 1 else None
        except ValueError:
            pass
    n = max(1, min(n, 10))

    # If no arg, use first announced feed for this channel
    if not name_or_url:
        announced = ctx.bot.db.get_channel(
            ctx.net_name, ctx.channel, "rss-announce", [])
        if not announced:
            ctx.error("No feed specified and no feeds announced in this channel.")
            return
        name_or_url = announced[0]

    url = _resolve_url_static(ctx.bot, name_or_url)
    if not url:
        ctx.error("'%s' is not a known feed name or URL." % name_or_url)
        return

    try:
        import aiohttp
        async with aiohttp.ClientSession() as s:
            async with s.get(url, timeout=aiohttp.ClientTimeout(total=20)) as r:
                body = await _read_feed(r)
        parsed = await _parse(body)
    except Exception as e:
        ctx.error("Failed to fetch feed: %s" % e)
        return

    entries = parsed.get("entries", [])
    if not entries:
        ctx.reply("No entries found in that feed.")
        return

    feed_data  = parsed.get("feed", {})
    feed_name  = _name_for_url_static(ctx.bot, url) or name_or_url
    template   = ctx.bot.db.get_channel(
        ctx.net_name, ctx.channel, "rss-format", DEFAULT_FORMAT)

    net = ctx.bot.networks.get(ctx.net_name)
    for entry in entries[:n]:
        text = _format_entry(feed_name, feed_data, entry, template)
        ctx.reply(_apply_prefix(text, ctx.bot, ctx.net_name, ctx.channel, net))


async def _cmd_info(ctx, rest):
    if not rest:
        ctx.error(usage(ctx, "info"))
        return
    name_or_url = rest[0]
    url = _resolve_url_static(ctx.bot, name_or_url)
    if not url:
        ctx.error("'%s' is not a known feed name or URL." % name_or_url)
        return
    try:
        import aiohttp
        async with aiohttp.ClientSession() as s:
            async with s.get(url, timeout=aiohttp.ClientTimeout(total=20)) as r:
                body = await _read_feed(r)
        parsed = await _parse(body)
    except Exception as e:
        ctx.error("Failed to fetch: %s" % e)
        return
    f = parsed.get("feed", {})
    ctx.reply("Feed: %s | URL: %s | Entries: %d | Updated: %s"
              % (f.get("title", "?"), url, len(parsed.get("entries", [])),
                 _format_date(f.get("updated_parsed"))))


async def _cmd_format(ctx, rest):
    if not rest:
        tmpl = ctx.bot.db.get_channel(
            ctx.net_name, ctx.channel, "rss-format", DEFAULT_FORMAT)
        ctx.reply("Current format: %s" % tmpl)
    else:
        if not ctx.is_admin:
            ctx.error("Admins only.")
            return
        if len(rest) == 1 and rest[0].lower() in RESET_WORDS:
            ctx.bot.db.del_channel(ctx.net_name, ctx.channel, "rss-format")
            ctx.reply("Format reset to the default: %s" % DEFAULT_FORMAT)
            return
        tmpl = " ".join(rest)
        ctx.bot.db.set_channel(ctx.net_name, ctx.channel, "rss-format", tmpl)
        ctx.reply("Format updated: %s" % tmpl)


async def _cmd_interval(ctx, rest):
    if not ctx.is_admin:
        ctx.error("Admins only.")
        return
    if not rest:
        interval = ctx.bot.db.get_bot("rss-interval", ctx.bot.config.rss_interval)
        ctx.reply("Current RSS poll interval: %d seconds." % interval)
    elif rest[0].lower() in RESET_WORDS:
        ctx.bot.db.del_bot("rss-interval")
        ctx.reply("RSS poll interval reset to the config value: %d seconds."
                  % ctx.bot.config.rss_interval)
    else:
        try:
            secs = int(rest[0])
            if secs < 30:
                ctx.error("Minimum interval is 30 seconds.")
                return
        except ValueError:
            ctx.error("Interval must be a number of seconds.")
            return
        ctx.bot.db.set_bot("rss-interval", secs)
        ctx.reply("RSS poll interval set to %d seconds." % secs)


async def _cmd_hideprefix(ctx, rest):
    """Show or toggle the [RSS] prefix for this channel.

    !rss hideprefix          -- show current value
    !rss hideprefix on       -- hide the [RSS] prefix
    !rss hideprefix off      -- show the [RSS] prefix (default)
    """
    if not rest:
        current = ctx.bot.db.get_channel(
            ctx.net_name, ctx.channel, "rss-hide-prefix", False)
        ctx.reply("rss-hide-prefix is currently %s." % ("on" if current else "off"))
    else:
        if not ctx.is_admin:
            ctx.error("Admins only.")
            return
        word = rest[0].lower()
        if word in RESET_WORDS:
            ctx.bot.db.del_channel(ctx.net_name, ctx.channel, "rss-hide-prefix")
            ctx.reply("rss-hide-prefix reset to the default (off).")
            return
        if word not in ("true", "1", "yes", "on", "false", "0", "no", "off"):
            ctx.error(usage(ctx, "hideprefix"))
            return
        val = word in ("true", "1", "yes", "on")
        ctx.bot.db.set_channel(ctx.net_name, ctx.channel, "rss-hide-prefix", val)
        ctx.reply("rss-hide-prefix set to %s." % ("on" if val else "off"))


# ---------------------------------------------------------------- static helpers

def _resolve_url_static(bot, name_or_url: str) -> typing.Optional[str]:
    if name_or_url.startswith(("http://", "https://")):
        return name_or_url
    feeds = bot.db.get_bot("rss-feeds", {})
    return feeds.get(name_or_url)


def _name_for_url_static(bot, url: str) -> typing.Optional[str]:
    feeds = bot.db.get_bot("rss-feeds", {})
    for name, u in feeds.items():
        if u == url:
            return name
    return None

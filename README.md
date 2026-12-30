# GitBot

A single IRC bot that combines:
- **Bitbot's** GitHub / Gitea / GitLab webhook announcements
- **Limnoria's** RSS/Atom feed polling and announcement system

Multi-network, SQLite-backed, configured entirely through IRC commands.

---

## Requirements

- Python 3.9+
- `pip install -r requirements.txt`  (aiohttp, feedparser)

---

## Quick start

```bash
cp config.example.json config.json
# edit config.json — set your networks, nick, admins, webhook port
python bot.py config.json
```

---

## Configuration (`config.json`)

| Field | Default | Description |
|---|---|---|
| `networks` | — | List of IRC network objects (see below) |
| `webhook.host` | `127.0.0.1` | IP to bind the webhook HTTP server |
| `webhook.port` | `8765` | Port for the webhook HTTP server |
| `webhook.secret` | `""` | HMAC secret (GitHub/Gitea) or token (GitLab). **Required**: without it the webhook server doesn't start |
| `webhook.allow_unsigned` | `false` | Set to `true` to run without a secret anyway. Then anyone who finds the URL can make the bot post in your channels |
| `auth_password` | `""` | Global password for `!auth` (PM-only admin login); leave empty to disable |
| `admins` | `[]` | `nick!user@host` masks that are admins on **every** network (e.g. your cloak). Services accounts only go in each network's `admin_accounts` |
| `shlink.url` | `""` | Base URL of your [Shlink](https://shlink.io) instance |
| `shlink.api_key` | `""` | Shlink REST API key |
| `db_path` | `data/gitbot.db` | SQLite database path |
| `rss_interval` | `300` | RSS poll interval in seconds |
| `log_level` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |

### Network object

```json
{
  "name":           "libera",
  "host":           "irc.libera.chat",
  "port":           6697,
  "tls":            true,
  "nick":           "mybot",
  "username":       "mybot",
  "realname":       "Gitbot",
  "password":       "",
  "sasl_password":  "",
  "sasl_username":  "",
  "channels":       ["#myproject"],
  "command_prefix": "!",
  "bind":           "",
  "on_connect":     [],
  "nick_recover":   [],
  "nick_regain_tries": 12,
  "admins":         ["mynick!myuser@myhost"]
}
```

`admins` are glob patterns matched against `nick!user@host`.
`admin_accounts` (optional) lists services accounts that are admins on that
network: when the server offers the IRCv3 `account-tag` capability, each
message carries the account its sender is identified to, so you're
recognised with no password and no hostmask to keep up to date. Entries in
`admins` are always hostmasks. A top-level `admins` list in `config.json`
counts on every network; accounts can't be global, because anyone may
register the same account name on another network. More entries can be
added from IRC with `!admins` (see below).  
`sasl_password` enables SASL PLAIN authentication, with the account name in
`sasl_username` (defaults to `nick`). If SASL fails, the bot logs it and
connects without it.  
If `nick` is taken, the bot connects as `nick_` and takes its nick back as
soon as it's free. It also retries every 5 minutes, up to
`nick_regain_tries` times (default 12, about an hour; `0` = forever), then
logs that it gave up; the holder quitting or changing nick still frees it.  
`on_connect` (optional) lists raw IRC lines sent every time the bot
connects, right after registering and before it joins `channels`. `$nick` is
replaced by `nick` and `$me` by the nick the bot actually got (they differ
when it connected as `nick_`). For example, a bot user mode and an IRC
operator login:

```json
"on_connect": ["MODE $me +B", "OPER mybot <password>"]
```

On a network without SASL, a `PRIVMSG NickServ :IDENTIFY $nick <password>`
here identifies before joining, though services may still take a moment to
answer, so `sasl_password` is better where it's available.  
`nick_recover` (optional) lists raw IRC lines sent right after connecting,
only when the bot didn't get its nick; `$nick` is replaced by `nick`. Use it
to have services free the nick, for example:

```json
"nick_recover": ["PRIVMSG NickServ :REGAIN $nick"]
```

(Atheme; Anope uses `RECOVER`). DALnet needs two lines, a `GHOST` with the
password and then the nick change:

```json
"nick_recover": ["PRIVMSG NickServ@services.dal.net :GHOST $nick <password>",
                 "NICK $nick"]
```

With SASL the bot is already identified, so most services need no password
in these lines.  
`bind` (optional) binds the outbound connection to a specific local IP —
useful on a multi-homed box, or to give each network its own source IP.
Leave empty to use the default route.

---

## URL shortening (Shlink)

Gitbot can shorten webhook URLs via a self-hosted [Shlink](https://shlink.io) instance:

```json
"shlink": {
  "url":     "https://s.example.com",
  "api_key": "YOUR-API-KEY"
}
```

Omit the block (or leave `url`/`api_key` empty) to disable. Can also be toggled
per-channel with `!webhook settings git-shlink false` (see below).

---

## Reloading config

Config can be reloaded without restarting the bot in two ways:

- **IRC:** `!reload` — reloads `config.json` and reports what changed
- **Terminal:** `kill -HUP <pid>` — same effect, no IRC output

On reload, networks added to `config.json` are connected automatically.  
Networks removed from `config.json` are disconnected, but their channel
settings are **kept** in the database in case the removal was accidental.
Use `!reload --purge` to also delete DB rows for removed networks.

---

## Webhook setup

### 1. Start the bot

The built-in HTTP server listens on `webhook.host:webhook.port`.

Webhook endpoints:
| Platform | URL path |
|---|---|
| GitHub   | `POST /github` |
| Gitea    | `POST /gitea`  |
| GitLab   | `POST /gitlab` |

### 2. Reverse-proxy (recommended)

Put nginx, Apache, or Caddy in front so you can use HTTPS:

nginx:
```nginx
location /github {
    proxy_pass http://127.0.0.1:8765;
    proxy_set_header X-Real-IP $remote_addr;
}
```

Apache:
```apache
ProxyPass /github http://127.0.0.1:8765/github
ProxyPassReverse /github http://127.0.0.1:8765/github
ProxyPreserveHost On
RequestHeader set X-Real-IP %{REMOTE_ADDR}s
```

Caddy:
```caddy
handle /github {
    reverse_proxy 127.0.0.1:8765
}
```

### 3. Register a webhook in IRC

```
!webhook add github owner/repo
```

Then point your GitHub/Gitea/GitLab webhook at `https://your.host/github`  
(or `/gitea`, `/gitlab`).

### 4. Webhook secret (required)

Set `webhook.secret` in `config.json` and paste the same value into  
GitHub → Settings → Webhooks → Secret (Gitea/Forgejo: *Secret*, GitLab:
*Secret token*).

Without a secret the webhook server does not start, because anyone who found
the URL could make the bot say whatever they want in your channels. If you
really need that (a test setup on a private network), set
`"allow_unsigned": true` in the `webhook` section.

---

## IRC commands — Webhooks

All webhook commands require admin.

```
!webhook list
    List all hooks registered in this channel. In a PM without a
    #channel, lists every channel's hooks on that network.

!webhook add <github|gitea|gitlab> <owner/repo|owner|org> [category ...]
    Register a new webhook hook on a specific platform, with the default
    events or the categories given.
    Use "owner/repo" for a specific repo, "owner" for all repos from a user,
    or an org name for all repos in an organisation.
    The same repo name is tracked independently per platform, so
    "gitea:acme/widget" and "github:acme/widget" never collide.

!webhook remove <github|gitea|gitlab> <hook>
    Remove a hook.

!webhook events <github|gitea|gitlab> <hook> [add|remove] [category ...]
    Show or change the event category filter.
    No categories: shows the current list. "add ci" / "remove star" change
    the list; categories without add/remove REPLACE it. Unknown names are
    refused, and the error lists the categories that platform has.
    "reset" (or "default") puts back the defaults: ping code pr issue repo.
    Example: !webhook events github acme/widget add ci

!webhook branches <github|gitea|gitlab> <hook> [add|remove] [branch ...]
    Show or change the branch filter, the same way; "reset" clears it
    (all branches).
    No branches: shows the current filter (empty = all branches).

Each subcommand given too few arguments replies with its own usage line.

!webhook show <github|gitea|gitlab> <hook>
    Show the full configuration for a hook.

!webhook settings
    Show all display settings for this channel.

!webhook settings <key> <true|false|reset>
!webhook settings reset
    Toggle a display setting, or put one (or all) back to the default. Keys:
      git-hide-organisation   -- hide the "owner/" prefix in repo names
      git-hide-prefix         -- hide the "[git]" prefix from announcements
      git-prevent-highlight   -- insert ZWNJ to avoid pinging channel users
      git-show-private        -- announce events from private repositories
      git-shlink              -- shorten URLs via Shlink (default: true)
```

### Event categories

Pass one or more to `!webhook events <hook> <category ...>`:

| Category | Events included |
|---|---|
| `ping` | new webhook |
| `code` | push, commit_comment |
| `pr-minimal` | PR opened/closed/reopened |
| `pr` | all common PR events |
| `pr-all` | every PR sub-event |
| `pr-review-minimal` | review submitted/dismissed |
| `issue-minimal` | issue opened/closed/reopened/deleted |
| `issue` | all common issue events |
| `issue-all` | every issue sub-event |
| `issue-comment-minimal` | issue comment created |
| `pr-review-comment-minimal` | PR review comment created |
| `repo` | create, delete, release, fork |
| `star` | watch (GitHub star) |
| `team` | membership changes |
| `ci` | GitHub Actions: every finished workflow run (`workflow_run`) |
| `ci-failures` | GitHub Actions: only failed, timed-out or failed-to-start runs |

Default: `ping code pr issue repo`. `ci` and `ci-failures` are not in the
default set; add one to a hook to get build results, e.g.
`[CI @bf569f3 main] Windows CI passed - <link>`. The hook's branch filter
applies to the run's branch.

---

## IRC commands — RSS

```
!rss list
    List all globally registered named feeds.

!rss add <name> <url>
    Register a named feed.  (admin)
    Example: !rss add limnoria https://github.com/progval/Limnoria/releases.atom

!rss remove <name>
    Remove a named feed.  (admin)
    It also stops being announced in every channel that had it; the reply
    names those channels.

!rss announce list
    List feeds being announced in this channel.

!rss announce clear
    Stop announcing every feed in this channel.  (admin)

!rss feeds [global|#channel]
    List feeds announced in this channel, in another channel, or (with
    "global") every named feed alongside every network/channel announcing it.

!rss announce add <name|url> [<name|url> ...]
    Start announcing a feed in this channel.  (admin)
    Accepts either a registered feed name or a direct URL.
    Existing entries are silently marked as seen — no flood on first add.

!rss announce remove <name|url> [...]
    Stop announcing a feed in this channel.  (admin)

!rss read [<name|url>] [<n>]
    Fetch and display the latest n entries (default 3, max 10).
    If no feed specified, uses the first announced feed.

!rss info <name|url>
    Show feed metadata (title, entry count, last updated).

!rss format [<template>|reset]
    Show or set the announcement format template for this channel.
    "reset" goes back to the default: [$feed_name] $title — $link

!rss interval [<seconds>|reset]
    Show or set the poll interval.  (admin, minimum 30 s)
    "reset" goes back to rss_interval from config.json.

!rss hideprefix [on|off|reset]
    Show or toggle the "[RSS]" prefix for this channel.  (admin to set)
    Default: off (prefix shown)

"default" or "defaults" work in place of "reset".
!rss on its own lists the subcommands; "help rss <subcommand>" shows the
syntax of one.
```

### Format template variables

| Variable | Content |
|---|---|
| `$feed_name` | Registered name or URL |
| `$feed_title` | Title from the feed itself |
| `$title` | Entry title (HTML stripped) |
| `$link` | Entry URL |
| `$author` | Entry author |
| `$date` | Published/updated date |
| `$description` | Entry summary (HTML stripped) |

Plus any raw field from the feedparser entry dict.

Example custom format:
```
!rss format [$feed_name] $title by $author ($date) → $link
```

---

## Help

```
!help              -- list available commands
!help <command>    -- show usage for one command
!help <rss|webhook> <subcommand>  -- syntax of one subcommand
```

---

## Admin commands

```
!join <#channel> [key]
!part <#channel> [reason]
!say <#channel|nick> <message>
!raw <irc line>
!networks
!quit [reason]
!reload [--purge]
```

`!part` in a channel defaults to that channel; in a PM the channel is
required. `!networks` shows whether each network is connected.
`help <command>` gives the usage of any of these.

Channels joined with `!join` (with their key, if given) are saved per network and joined again every
time the bot connects, after the config's `channels`. `!part` removes a
channel from that list; a channel listed in the config is still joined on
the next connect, so take it out of `channels` to drop it for good.

## Managing admins

```
!admins list
!admins add [global] <nick!user@host|account> ...
!admins remove [global] <nick!user@host|account> ...
```

Entries containing `!` or `@` are hostmasks; anything else is a services
account (compared without case). Without `global` they apply to the current
network. With `global` they apply to every network: only hostmasks are
allowed there, and only global admins (a mask in the top-level `admins` or
the saved global list) may change it. Entries are saved in the database,
beside the lists in `config.json`; `list` shows both, sent by PM, and
entries from the config can only be removed by editing it (then `!reload`).

## Authenticating as admin (PM only)

On a server without `account-tag`, identify to services and send `auth` with
no password: the bot WHOISes you and logs you in for the session if the
account shown is an admin account.

```
/msg gitbot auth
```

If `auth_password` is set in `config.json`, anyone who knows it can gain
admin rights for their current session without being listed in a
network's `admins` masks:

```
/msg gitbot auth <password>
/msg gitbot deauth
```

`auth` is PM-only (it would leak the password to the channel otherwise).
The session belongs to your whole `nick!user@host`: it follows you when you
change nick, and someone who takes your old nick doesn't get it. `deauth`
drops the session's admin rights early; sessions also end when you quit and
when the bot reconnects.

After 3 wrong passwords from the same `user@host`, `auth` is locked for 30
seconds, doubling with every further wrong password (up to an hour).

---

## Using commands via PM

All commands work in a private message to the bot. The `!` prefix is
optional in PMs — there's no channel chatter to disambiguate from, so
either form works.  
Channel-scoped commands need a `#channel`. For `webhook` it can go
anywhere after the subcommand; for `rss` it goes right after the
subcommand (for `rss announce` it may also follow add/remove/list/clear).
`rss read <feed>` needs no channel:

```
/msg gitbot webhook list #mychannel
/msg gitbot webhook add #mychannel github owner/repo
/msg gitbot webhook events add #mychannel github owner/repo ci
/msg gitbot webhook settings #mychannel reset
/msg gitbot webhook settings #mychannel git-shlink false
/msg gitbot rss announce #mychannel list
/msg gitbot rss announce add #mychannel weechat
/msg gitbot rss hideprefix #mychannel reset
/msg gitbot rss format #mychannel [$feed_name] $title → $link
/msg gitbot reload
```

This is useful for keeping configuration chatter out of public channels.

---

## Multi-network behaviour

- Each network is an independent connection with its own nick, channels, and admin list.
- Webhook hooks and RSS announcements are stored per-**network**/channel, so the same  
  webhook can fan out to different channels on different networks simultaneously.
- Adding or removing a network in `config.json` and running `!reload` (or `kill -HUP`)
  connects/disconnects it live. Removed networks keep their DB entries unless you
  run `!reload --purge`.
- To see which network a channel is on, use `!networks`.

---

## Architecture

```
bot.py                  entry point, asyncio.run()
src/
  config.py             JSON config loader (incl. ShlinkConfig)
  database.py           SQLite wrapper (channel_settings, bot_settings)
  formatting.py         IRC colour/bold helpers
  network.py            async IRC connection (TLS, SASL, flood throttle, reconnect)
  bot.py                Bot class, command router, reload_config(), SIGHUP handler
  shlink.py             async Shlink URL shortener client
modules/
  webhooks.py           HTTP server + !webhook IRC command
  wh_github.py          GitHub payload handler
  wh_gitea.py           Gitea payload handler
  wh_gitlab.py          GitLab payload handler
  rss.py                RSS poller + !rss IRC command
  admin.py              !join !part !say !raw !quit !reload !admins !auth !deauth
  help.py               !help IRC command
tests/                  unit tests (python -m unittest discover)
  payloads/             example webhook payloads used by the tests
data/
  gitbot.db         auto-created SQLite database (not in git)
```

### Running the tests

```
pip install -r requirements.txt
python -m unittest discover
```

They need no network or IRC server. GitHub Actions runs them, and ruff, on
every push.

---

## Licence

MIT — feel free to use, modify, and redistribute.

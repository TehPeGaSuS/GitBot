"""
Configuration loader.  Reads config.json and provides typed access.
"""

import json5
import logging

log = logging.getLogger(__name__)


class NetworkConfig:
    def __init__(self, data: dict):
        self.name: str = data["name"]           # e.g. "libera"
        self.host: str = data["host"]
        self.port: int = data.get("port", 6697)
        self.tls: bool = data.get("tls", True)
        self.nick: str = data["nick"]
        self.username: str = data.get("username", data["nick"])
        self.realname: str = data.get("realname", "Gitbot")
        self.password: str = data.get("password", "")
        self.sasl_password: str = data.get("sasl_password", "")
        # SASL account name, when it differs from the nick
        self.sasl_username: str = data.get("sasl_username", "")
        self.channels: list = data.get("channels", [])
        self.admins: list = data.get("admins", [])   # nick!user@host masks
        # Services accounts that are admins on this network (needs the
        # server's account-tag capability, or `auth` with no password).
        self.admin_accounts: list = data.get("admin_accounts", [])
        self.command_prefix: str = data.get("command_prefix", "!")
        self.bind: str = data.get("bind", "")   # local IP to bind outbound connection to
        # Raw lines sent after registering when we didn't get our nick
        # ("$nick" = the configured nick), e.g. a NickServ GHOST/REGAIN.
        # Raw lines sent on every connect, before joining channels ("$nick" =
        # the configured nick, "$me" = the nick we actually got), e.g.
        # user modes, OPER, or IDENTIFY on networks without SASL.
        on_connect = data.get("on_connect", [])
        self.on_connect: list = [on_connect] if isinstance(on_connect, str) else list(on_connect)
        recover = data.get("nick_recover", [])
        self.nick_recover: list = [recover] if isinstance(recover, str) else list(recover)
        # Give up the periodic NICK retries after this many (0 = never).
        self.nick_regain_tries: int = data.get("nick_regain_tries", 12)


class ShlinkConfig:
    def __init__(self, data: dict):
        self.url: str = data.get("url", "")           # e.g. "https://s.example.com"
        self.api_key: str = data.get("api_key", "")   # Shlink REST API key

    @property
    def enabled(self) -> bool:
        return bool(self.url and self.api_key)


class WebhookConfig:
    def __init__(self, data: dict):
        self.host: str = data.get("host", "127.0.0.1")
        self.port: int = data.get("port", 8765)
        self.secret: str = data.get("secret", "")     # HMAC secret / token
        # Without a secret anyone who finds the URL can make the bot talk, so
        # an empty secret only works if this is explicitly set to true.
        self.allow_unsigned: bool = data.get("allow_unsigned", False)
        self.commit_lines_max: int = data.get("commit_lines_max", 3)


class Config:
    def __init__(self, path: str):
        self.path = path
        with open(path) as f:
            data = json5.load(f)

        self.networks = [NetworkConfig(n) for n in data.get("networks", [])]
        self.webhook = WebhookConfig(data.get("webhook", {}))
        self.shlink = ShlinkConfig(data.get("shlink", {}))
        self.db_path: str = data.get("db_path", "data/gitbot.db")
        self.rss_interval: int = data.get("rss_interval", 300)   # seconds
        self.log_level: str = data.get("log_level", "INFO")
        self.log_file: str = data.get("log_file", "gitbot.log")  # "" = disabled
        self.log_stdout: bool = data.get("log_stdout", True)
        self.log_rotate_days: int = data.get("log_rotate_days", 0)  # 0 = no rotation
        self.auth_password: str = data.get("auth_password", "")  # global session auth password
        # nick!user@host masks that are admins on every network (e.g. a
        # cloak). There's no global admin_accounts on purpose: an account
        # name belongs to one network's services.
        self.admins: list = data.get("admins", [])
        if data.get("admin_accounts"):
            log.warning("Top-level admin_accounts is ignored: services "
                        "accounts only count per network (put them in each "
                        "network's admin_accounts)")

    def reload(self):
        self.__init__(self.path)

"""Pluggable notifiers. Secrets come from environment variables, never the config file."""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from typing import Any, Protocol, TextIO

from .state import Event


class Notifier(Protocol):
    def send(self, title: str, lines: list[str], *, mention: bool = False) -> None: ...


class StdoutNotifier:
    key = "stdout"

    def __init__(self, stream: TextIO | None = None):
        self.stream = stream or sys.stdout

    def send(self, title: str, lines: list[str], *, mention: bool = False) -> None:
        prefix = "[mention owner] " if mention else ""
        print(f"{prefix}{title}", file=self.stream)
        for line in lines:
            print(f"  {line}", file=self.stream)
        self.stream.flush()


class DiscordWebhookNotifier:
    """Posts to a Discord webhook. URL and optional owner user id come from env vars."""

    def __init__(self, webhook_url_env: str, mention_user_id_env: str | None = None, opener=None):
        self.webhook_url_env = webhook_url_env
        self.mention_user_id_env = mention_user_id_env
        self._open = opener or urllib.request.urlopen
        self.key = f"discord_webhook:{webhook_url_env}"  # the env var name, never the URL

    max_chars = 1990  # Discord's content limit is 2000

    def _prefix(self, title: str, mention: bool) -> str:
        uid = os.environ.get(self.mention_user_id_env or "", "") if mention else ""
        return (f"<@{uid}> " if uid else "") + f"**{title}**"

    def line_budget(self, title: str, mention: bool) -> int:
        """Characters left for lines in one message; each line also costs one newline."""
        return self.max_chars - len(self._prefix(title, mention))

    def payload(self, title: str, lines: list[str], mention: bool) -> dict[str, Any]:
        uid = os.environ.get(self.mention_user_id_env or "", "") if mention else ""
        content = "\n".join([self._prefix(title, mention), *lines])
        return {
            "content": content[: self.max_chars],  # deliver() splits batches so this never cuts
            # Never let monitor text trigger @everyone/role pings.
            "allowed_mentions": {"parse": [], "users": [uid] if uid else []},
        }

    def send(self, title: str, lines: list[str], *, mention: bool = False) -> None:
        url = os.environ.get(self.webhook_url_env)
        if not url:
            raise RuntimeError(f"environment variable {self.webhook_url_env} is not set")
        req = urllib.request.Request(
            url,
            data=json.dumps(self.payload(title, lines, mention)).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "self-healing-homelab-monitor"},
            method="POST",
        )
        with self._open(req, timeout=20):
            pass


def build_notifiers(specs: list[dict[str, Any]], *, dry_run: bool = False) -> list[Notifier]:
    if dry_run:
        return [StdoutNotifier()]
    out: list[Notifier] = []
    for s in specs:
        if s["type"] == "stdout":
            out.append(StdoutNotifier())
        elif s["type"] == "discord_webhook":
            out.append(DiscordWebhookNotifier(s["webhook_url_env"], s.get("mention_user_id_env")))
    return out


MAX_UNDELIVERED = 500  # lines kept per notifier while it keeps failing (oldest dropped beyond this)


def notifier_key(n: Notifier) -> str:
    return getattr(n, "key", type(n).__name__)


def batches(lines: list[str], budget: int | None) -> list[list[str]]:
    """Split lines into messages that fit ``budget`` (None = no limit). Nothing is dropped:
    a line longer than one message is cut into consecutive pieces."""
    if budget is None:
        return [lines] if lines else []
    width = max(budget - 1, 1)
    out: list[list[str]] = []
    cur: list[str] = []
    used = 0
    for line in lines:
        for piece in [line[i : i + width] for i in range(0, len(line), width)] or [""]:
            if cur and used + len(piece) + 1 > budget:
                out.append(cur)
                cur, used = [], 0
            cur.append(piece)
            used += len(piece) + 1
    if cur:
        out.append(cur)
    return out


def deliver(notifiers: list[Notifier], host_label: str, events: list[Event], undelivered: dict[str, Any] | None = None) -> dict[str, Any]:
    """Send new events plus lines each notifier failed to deliver before.

    Returns what is still undelivered, per notifier key; the caller saves it and passes it back next run.
    Entries for notifiers not in ``notifiers`` (e.g. during --dry-run) are kept unchanged.
    """
    pending = dict(undelivered or {})
    new_lines = [e.render() for e in events]
    new_mention = any(e.urgent for e in events)
    for n in notifiers:
        key = notifier_key(n)
        old = pending.pop(key, None) or {"lines": [], "mention": False}
        lines = [*old["lines"], *new_lines]
        if not lines:
            continue
        mention = bool(old["mention"]) or new_mention
        budget = n.line_budget(host_label, mention) if hasattr(n, "line_budget") else None
        parts = batches(lines, budget)
        for i, part in enumerate(parts):
            try:
                n.send(host_label, part, mention=mention)
            except Exception as exc:  # one broken notifier must not block the others
                print(f"notifier {type(n).__name__} failed: {type(exc).__name__}", file=sys.stderr)
                rest = [line for p in parts[i:] for line in p]  # only lines actually sent are removed
                pending[key] = {"lines": rest[-MAX_UNDELIVERED:], "mention": mention}
                break
    return pending


def notify_events(notifiers: list[Notifier], host_label: str, events: list[Event]) -> bool:
    """Change-only: nothing is sent when there are no events. Returns True if at least one notifier delivered."""
    if not events:
        return False
    failed = sum(1 for n in notifiers if deliver([n], host_label, events))
    return failed < len(notifiers)

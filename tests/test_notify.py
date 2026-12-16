import io
import json

from homelab_monitor.notify import DiscordWebhookNotifier, StdoutNotifier, build_notifiers, deliver, notify_events
from homelab_monitor.state import Event


class Recorder:
    def __init__(self):
        self.sent = []

    def send(self, title, lines, *, mention=False):
        self.sent.append((title, lines, mention))


class Broken:
    def send(self, *a, **k):
        raise RuntimeError("boom")


def test_no_events_no_notification():
    r = Recorder()
    assert notify_events([r], "Host", []) is False
    assert r.sent == []


def test_events_sent_with_mention_only_when_urgent():
    r = Recorder()
    notify_events([r], "Host", [Event("problem", "h", "k", "disk 95%")])
    notify_events([r], "Host", [Event("problem", "h", "vm:1", "VM stopped", urgent=True)])
    assert r.sent[0] == ("Host", ["⚠️ [h] disk 95%"], False)
    assert r.sent[1][2] is True


def test_broken_notifier_does_not_block_others(capsys):
    r = Recorder()
    notify_events([Broken(), r], "Host", [Event("recovered", "h", "k", "t")])
    assert len(r.sent) == 1
    assert "Broken failed" in capsys.readouterr().err


def test_all_notifiers_failing_is_not_success(capsys):
    assert notify_events([Broken(), Broken()], "Host", [Event("problem", "h", "k", "t")]) is False
    assert notify_events([Broken(), Recorder()], "Host", [Event("problem", "h", "k", "t")]) is True


def test_failed_lines_kept_per_notifier_and_retried(capsys):
    ok, bad = Recorder(), Broken()
    ok.key, bad.key = "ok", "bad"
    pending = deliver([ok, bad], "Host", [Event("problem", "h", "vm:1", "VM stopped", urgent=True)])
    assert pending == {"bad": {"lines": ["⚠️ [h] VM stopped"], "mention": True}}
    assert len(ok.sent) == 1
    fixed = Recorder()
    fixed.key = "bad"
    pending = deliver([ok, fixed], "Host", [Event("recovered", "h", "k", "disk")], pending)
    assert pending == {}
    assert fixed.sent == [("Host", ["⚠️ [h] VM stopped", "✅ [h] recovered: disk"], True)]
    assert ok.sent[1] == ("Host", ["✅ [h] recovered: disk"], False)  # nothing re-sent to the one that worked
    assert deliver([fixed], "Host", [], {"gone": {"lines": ["x"], "mention": False}}) == {"gone": {"lines": ["x"], "mention": False}}


class FakeDiscord:
    """Opener for DiscordWebhookNotifier that records posted contents and fails on chosen call numbers."""

    def __init__(self, fail_on=()):
        self.posted, self.calls, self.fail_on = [], 0, set(fail_on)

    def __call__(self, req, timeout):
        self.calls += 1
        if self.calls in self.fail_on:
            raise OSError("discord down")
        self.posted.append(json.loads(req.data)["content"])

        class R:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return R()


def _discord(monkeypatch, opener):
    monkeypatch.setenv("TEST_HOOK", "https://discord.invalid/api/webhooks/x/y")
    monkeypatch.setenv("TEST_UID", "123456789012345678")
    return DiscordWebhookNotifier("TEST_HOOK", "TEST_UID", opener=opener)


def _posted_lines(posted):
    return [line for content in posted for line in content.split("\n")[1:]]


def test_long_retry_queue_is_split_not_truncated(monkeypatch):
    fake = FakeDiscord()
    n = _discord(monkeypatch, fake)
    queued = [f"{i:02d} " + "x" * 97 for i in range(20)]  # 20 lines of 100 chars
    pending = {n.key: {"lines": queued, "mention": False}}
    left = deliver([n], "Host", [Event("problem", "h", "vm:1", "VM stopped", urgent=True)], pending)
    assert left == {}
    assert len(fake.posted) >= 2 and all(len(c) <= 1990 for c in fake.posted)
    assert _posted_lines(fake.posted) == [*queued, "⚠️ [h] VM stopped"]
    assert all(c.startswith("<@123456789012345678> **Host**") for c in fake.posted)


def test_failed_later_batch_keeps_only_unsent_lines(monkeypatch, capsys):
    fake = FakeDiscord(fail_on={2})
    n = _discord(monkeypatch, fake)
    lines = [f"{i:02d} " + "y" * 97 for i in range(40)]
    left = deliver([n], "Host", [], {n.key: {"lines": lines, "mention": True}})
    sent = _posted_lines(fake.posted)
    assert sent == lines[: len(sent)] and 0 < len(sent) < len(lines)
    assert left == {n.key: {"lines": lines[len(sent) :], "mention": True}}
    assert deliver([n], "Host", [], left) == {}  # next run delivers the rest
    assert _posted_lines(fake.posted) == lines


def test_single_line_longer_than_a_message_is_split(monkeypatch):
    fake = FakeDiscord()
    n = _discord(monkeypatch, fake)
    long_line = "".join(chr(ord("a") + i % 26) for i in range(5000))
    assert deliver([n], "Host", [Event("problem", "h", "k", long_line)]) == {}
    assert len(fake.posted) == 3 and all(len(c) <= 1990 for c in fake.posted)
    assert "".join(_posted_lines(fake.posted)) == f"⚠️ [h] {long_line}"


def test_stdout_notifier_format():
    buf = io.StringIO()
    StdoutNotifier(buf).send("T", ["a", "b"], mention=True)
    assert buf.getvalue() == "[mention owner] T\n  a\n  b\n"


def test_discord_payload_reads_env_and_blocks_mass_mentions(monkeypatch):
    captured = {}

    def fake_open(req, timeout):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data)

        class R:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return R()

    monkeypatch.setenv("TEST_HOOK", "https://discord.invalid/api/webhooks/x/y")
    monkeypatch.setenv("TEST_UID", "42")
    n = DiscordWebhookNotifier("TEST_HOOK", "TEST_UID", opener=fake_open)
    n.send("Title", ["@everyone line"], mention=True)
    assert captured["url"].startswith("https://discord.invalid/")
    assert captured["body"]["content"].startswith("<@42> **Title**")
    assert captured["body"]["allowed_mentions"] == {"parse": [], "users": ["42"]}


def test_discord_missing_env_raises(monkeypatch):
    monkeypatch.delenv("NOPE", raising=False)
    try:
        DiscordWebhookNotifier("NOPE").send("t", [])
    except RuntimeError as e:
        assert "NOPE" in str(e)
    else:
        raise AssertionError("expected RuntimeError")


def test_build_notifiers_dry_run_forces_stdout():
    ns = build_notifiers([{"type": "discord_webhook", "webhook_url_env": "X"}], dry_run=True)
    assert len(ns) == 1 and isinstance(ns[0], StdoutNotifier)
    ns = build_notifiers([{"type": "stdout"}, {"type": "discord_webhook", "webhook_url_env": "X"}])
    assert [type(n).__name__ for n in ns] == ["StdoutNotifier", "DiscordWebhookNotifier"]

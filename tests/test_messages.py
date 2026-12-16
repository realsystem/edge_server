# ruff: noqa: F811, F401, E402 - pytest fixtures are imported from test_telegram_bot and used as arguments
"""telegram-bot/messages.py and every message kind of the bot against the shared layout.

The golden texts in tests/golden/ are copied byte for byte from the examples of the autonomy
repository, design/telegram-messages.md (ADR-020); a wording change is made there first.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "telegram-bot"))
import messages as m
from test_telegram_bot import ALICE, NOW, T0, bot, frigate, host, make_bot, send, telegram

GOLDEN = Path(__file__).resolve().parent / "golden"
GIB = 2**30


def golden(name: str) -> str:
    return (GOLDEN / f"{name}.txt").read_bytes().decode("utf-8")


class TestGoldenExamples:
    def test_alert(self):
        text = bot.format_disk_alert("recordings", 36 * GIB, 400 * GIB, 15.0, node="example-nvr")
        assert text == golden("alert")

    def test_reminder(self):
        text = bot.format_disk_alert(
            "recordings", 32 * GIB, 400 * GIB, 15.0, reminder=True, node="example-nvr"
        )
        assert text == golden("reminder")

    def test_recovery(self):
        assert m.recovery("example-nvr", "Low disk space") == golden("recovery")

    def test_test_message(self):
        text = m.render(
            "attention", "example-nvr", "Low disk space", "This is a test message.", test=True
        )
        assert text == golden("test")

    def test_the_test_command_message_keeps_the_first_two_lines_of_the_golden(self):
        text = bot.format_disk_alert(
            "recordings", 36 * GIB, 400 * GIB, 15.0, test=True, node="example-nvr"
        )
        assert text.splitlines()[:3] == golden("test").splitlines()

    def test_feature_off(self):
        text = m.feature_off(
            "example-nvr",
            "governed actions",
            "approval state could not be read",
            "status, alerts, /id, /help",
            "Restore the file from a backup or remove it, then restart the bot.",
            kept="approvals.json.unreadable-20261214T175500Z",
            plural=True,
        )
        assert text == golden("feature-off")

    def test_feature_off_attention_line(self):
        line = m.feature_off_line("governed actions", "approval state could not be read")
        text = m.status("example-nvr", [line], [])
        assert golden("status-attention-feature-off") in text

    def test_feature_off_without_a_kept_file_has_no_kept_line(self):
        text = m.feature_off(
            "example-nvr", "/ask", "it could not start (OSError)", "all else", "Fix it."
        )
        assert "Kept:" not in text
        assert text.splitlines()[1] == "/ask is off: it could not start (OSError)."

    def test_status_nvr(self):
        text = m.status(
            "example-nvr",
            ["Camera driveway has no video"],
            ["CPU: 18%   Memory: 52%   Disk: 63%   Temp: 49 C   Uptime: 12 d"],
            [("Frigate", ["Detector: ok"]), ("Cameras", ["Online: 5/6"])],
            ["example-pi: ok (seen 1 min ago)"],
        )
        assert text == golden("status-nvr")

    def test_status_pi(self):
        text = m.status(
            "example-pi",
            [],
            ["CPU: 9%   Memory: 38%   Disk: 41%   Temp: 52 C   Uptime: 31 d"],
            [
                ("Home Assistant", ["Core: ok   Integrations: all loaded"]),
                ("Sensors", ["Receiver: up   Nodes: 5/5 reporting"]),
                ("Power", ["Solar: 1.2 kW   Battery: 87%"]),
            ],
            ["example-nvr: ok (seen 1 min ago)"],
        )
        assert text == golden("status-pi")


class TestRender:
    def test_icons_and_markers(self):
        assert m.render("ok", "a-1", "T", "S") == "✅ T [a-1]\nS"
        assert m.render("failed", "a-1", "T", "S") == "❌ T [a-1]\nS"
        assert m.render("info", "a-1", "T", "S", reminder=True) == "ℹ️ T [a-1] (reminder)\nS"
        with pytest.raises(ValueError):
            m.render("loud", "a-1", "T", "S")

    def test_blocks_are_separated_by_one_blank_line(self):
        text = m.render("attention", "n", "T", "S", ["a: 1", "b: 2"], "Do this.")
        assert text == "⚠️ T [n]\nS\n\na: 1\nb: 2\n\nDo this."

    @pytest.mark.parametrize(
        ("raw", "label"),
        [
            ("example-nvr", "example-nvr"),
            ("Example_NVR", "example-nvr"),
            ("  pi a ", "pia"),
            ("", "unnamed"),
            (None, "unnamed"),
            ("!!!", "unnamed"),
            ("a" * 40, "a" * 24),
            ("-x-", "x"),
        ],
    )
    def test_node_label(self, raw, label):
        assert m.node_label(raw) == label
        assert f"[{label}]" in m.render("info", raw, "T", "S")

    def test_an_unset_label_shows_unnamed(self):
        assert m.render("info", "", "T", "S").splitlines()[0] == "ℹ️ T [unnamed]"

    def test_escape_and_pre_are_the_only_markup(self):
        assert m.escape("a <b> & c") == "a &lt;b&gt; &amp; c"
        assert m.pre("<x>") == "<pre>&lt;x&gt;</pre>"
        assert "<" not in m.render("info", "n", "T", "S")

    def test_split_cuts_at_lines_and_keeps_everything(self):
        text = "\n".join(f"line {i:04d}" for i in range(2000))
        chunks = m.split(text, 1000)
        assert all(len(c) <= 1000 for c in chunks) and len(chunks) > 5
        assert "".join(chunks).splitlines() == text.splitlines()
        assert all(c.endswith("\n") or c is chunks[-1] for c in chunks)

    def test_split_cuts_a_single_long_line(self):
        chunks = m.split("x" * 2500, 1000)
        assert [len(c) for c in chunks] == [1000, 1000, 500]

    def test_split_drops_blank_chunks(self):
        assert m.split("") == [] and m.split("\n\n") == []


class TestEveryKindOfMessage:
    """The inventory: each message the bot can send, by kind, has the layout's first line."""

    HEAD = re.compile(
        r"^(TEST - not a real alert\n)?(✅|⚠️|❌|ℹ️) [A-Z][A-Za-z0-9 ()/.-]* \[example-nvr\]( \(reminder\))?\n"
    )

    def node_bot(self, telegram, frigate, host, **kw):
        return make_bot(telegram, frigate, host, node="example-nvr", **kw)

    @pytest.mark.parametrize(
        "text",
        [
            *(
                bot.format_redeploy_result(
                    {"status": s, "from": "a" * 40, "to": "b" * 40, **x}, "example-nvr"
                )
                for s, x in [
                    ("ok", {}),
                    ("ok", {"to": "a" * 40}),
                    ("ok", {"platform": "haos"}),
                    ("ok", {"platform": "haos", "to": "a" * 40}),
                    ("rolled_back", {"detail": "health check"}),
                    ("refused", {"detail": "no green tag"}),
                    ("refused", {"platform": "haos"}),
                    ("failed", {}),
                    ("failed", {"platform": "haos"}),
                ]
            ),
            *(
                bot.format_restart_result(d, "example-nvr")
                for d in (
                    {"status": "ok", "service": "frigate"},
                    {"status": "ok", "service": "frigate", "detail": "took 3 s"},
                    {"status": "refused", "detail": "not allowed"},
                    {"status": "failed", "service": "frigate"},
                    {"status": "failed"},
                )
            ),
            bot.no_video_message(["front"], node="example-nvr"),
            bot.no_video_message(["front"], reminder=True, node="example-nvr"),
            bot.no_video_message(["front", "back"], node="example-nvr"),
            bot.no_video_message(["front", "back"], reminder=True, node="example-nvr"),
            bot.format_disk_alert("system disk", 10 * GIB, 100 * GIB, 15.0, node="example-nvr"),
            bot.format_disk_alert(
                "recordings and system disk", 5 * GIB, 100 * GIB, 15.0, node="example-nvr"
            ),
            m.recovery("example-nvr", "Camera offline", ["Camera: front"]),
        ],
    )
    def test_builders(self, text):
        assert self.HEAD.match(text), text
        assert len(text) < 700 or "Cameras offline" in text

    def test_judge_alert_reminder_and_recovery(self, telegram, frigate, host):
        b = self.node_bot(telegram, frigate, host)
        alert = b.judge("k", "CPU temperature", "CPU temperature 90 °C. Check the fan.", 0, 1)
        assert alert == "⚠️ CPU temperature [example-nvr]\nCPU temperature 90 °C. Check the fan."
        reminder = b.judge("k", "CPU temperature", "CPU temperature 90 °C.", 100000, 1)
        assert reminder.startswith("⚠️ CPU temperature [example-nvr] (reminder)\n")
        assert b.judge("k", "CPU temperature", None, 100001, 1) == (
            "✅ CPU temperature [example-nvr]\nBack to normal."
        )

    def test_redeploy_result_keeps_the_old_sentences(self):
        text = bot.format_redeploy_result(
            {"status": "ok", "from": "a" * 40, "to": "b" * 40}, "example-nvr"
        )
        assert text == (
            "✅ Redeploy [example-nvr]\nRedeployed: updated aaaaaaa → bbbbbbb. "
            "All containers are running."
        )
        failed = bot.format_redeploy_result({"status": "failed", "detail": "x"}, "example-nvr")
        assert failed.startswith("❌ Redeploy [example-nvr]\nRedeploy failed (x)")
        assert failed.endswith(
            "\n\nThe server may be half-updated; see /var/log/edge-server-deploy.log."
        )

    @pytest.mark.parametrize(
        "command",
        [
            "/help",
            "/id",
            "/status",
            "/testalert",
            "/testalert abc",
            "/fleet",
            "/farm",
            "/ask why",
            "/ask",
            "/audit",
            "/pending",
            "/approve",
            "/deny",
            "/suspend",
            "/resume",
            "/reboot",
            "/reboot 123456",
            "/redeploy",
            "/restart",
            "/logs",
            "/remote",
        ],
    )
    def test_every_command_answers_in_the_layout(self, telegram, frigate, host, command):
        b = self.node_bot(telegram, frigate, host)
        send(b, command)
        for thread in list(b.threads):
            thread.join(5)
        texts = telegram.texts()
        assert texts, command
        for text in texts:
            text = re.sub(r"^<pre>|</pre>$", "", text)
            assert self.HEAD.match(text), (command, text[:120])

    def test_status_of_a_node_with_peers_lists_them(self, telegram, frigate, host):
        b = self.node_bot(telegram, frigate, host)

        class Plane:
            @staticmethod
            def peer_lines():
                return ["example-pi: ok (seen 1 min ago)"]

        b.control = Plane()
        send(b, "/status")
        assert (
            telegram.texts()[-1]
            .rstrip("</pre>")
            .endswith("Peers\n example-pi: ok (seen 1 min ago)")
        )

    def test_a_node_without_a_label_says_unnamed_everywhere(self, telegram, frigate, host):
        b = make_bot(telegram, frigate, host)
        send(b, "/help")
        assert telegram.texts()[-1].startswith("ℹ️ Help [unnamed]\n")


class TestStatusLayout:
    def test_sections_in_order(self, telegram, frigate, host):
        text = bot.build_status(
            make_bot(telegram, frigate, host, node="example-nvr").cfg, lambda s: None
        )
        names = [
            line for line in text.splitlines() if line and not line.startswith((" ", "⚠", "✅"))
        ]
        assert names == ["All OK", "Host", "Frigate", "Cameras", "Storage", "Power"]

    def test_host_keys_in_order(self, telegram, frigate, host):
        b = make_bot(telegram, frigate, host)
        b.sleep = lambda _: (host / "proc/stat").write_text("cpu  200 0 200 900 0 0 0 0 0 0\n")
        line = bot.build_status(b.cfg, b.sleep).split("Host\n ")[1].splitlines()[0]
        keys = re.findall(r"(\w+): ", line)
        assert keys == ["CPU", "Memory", "Disk", "Temp", "Uptime"]

    def test_a_node_without_frigate_has_the_pi_sections(self, telegram, host):
        b = make_bot(telegram, None, host, node="example-pi")
        b.cfg.frigate_url = ""
        text = bot.build_status(b.cfg, lambda s: None)
        assert text.startswith("✅ Status [example-pi]\nAll OK\n\nHost\n")
        assert (
            "Frigate" not in text
            and "Storage" not in text
            and text.rstrip().endswith("Battery: 100% full")
        )

    def test_cannot_evaluate_when_nothing_can_be_read(self, telegram, tmp_path):
        cfg = bot.Config(
            token=bot.TOKEN if hasattr(bot, "TOKEN") else "1:x",
            frigate_url="",
            proc=tmp_path / "none",
            sys=tmp_path / "none",
            app_dir=tmp_path / "none",
            storage_path=tmp_path / "none",
            node="example-nvr",
        )
        cfg.ha_host = ""
        text = bot.build_status(cfg, lambda s: None)
        assert text == "❌ Status [example-nvr]\nCannot evaluate: the host figures cannot be read"

    def test_attention_count_wording(self):
        assert m.count_summary(0) == "All OK"
        assert m.count_summary(1) == "1 needs attention"
        assert m.count_summary(3) == "3 need attention"

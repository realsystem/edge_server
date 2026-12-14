# ruff: noqa: F811, F401, E402 - pytest fixtures are imported from test_telegram_bot and used as arguments
"""The "High CPU load" and "High memory use" alerts of the bot.

Spec: autonomy design/telegram-messages.md (layout), design/notes/nasa-reliability-patterns.md
(P5, P7: an alert must not add load, so nothing here sleeps or runs a command).
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_telegram_bot import (
    ALICE,
    NOW,
    T0,
    TOKEN,
    bot,
    frigate,
    host,
    make_bot,
    run_checks,
    send,
    telegram,
    watcher,
)

layout = bot.layout

WINTER = datetime(2026, 12, 14, 7, 23, tzinfo=timezone.utc).timestamp()  # 23:23 PST the day before
SUMMER = datetime(2026, 7, 14, 6, 23, tzinfo=timezone.utc).timestamp()  # 23:23 PDT the day before
STEP = 60  # the watcher interval of the fixture


def env(**extra):
    return {"TELEGRAM_BOT_TOKEN": TOKEN, **extra}


class Machine:
    """A fake /proc whose CPU counters and memory the test moves, one check at a time."""

    def __init__(self, watcher, host):
        self.b, self.host = watcher, host
        self.busy = self.total = 0.0
        self.wall = WINTER
        watcher.clock = lambda: self.wall
        watcher.cfg.bot_timezone = "America/Los_Angeles"
        self.memory(25)

    def cpu(self, percent, jiffies=1000):
        self.busy += jiffies * percent / 100
        self.total += jiffies
        idle = self.total - self.busy
        (self.host / "proc/stat").write_text(f"cpu  {self.busy:.0f} 0 0 {idle:.0f} 0 0 0 0 0 0\n")

    def memory(self, percent, total_kb=8 * 1024 * 1024):
        free = total_kb - total_kb * percent // 100
        (self.host / "proc/meminfo").write_text(
            f"MemTotal: {total_kb} kB\nMemAvailable: {free} kB\nSwapTotal: 0 kB\n"
        )

    def check(self, index, cpu=None, mem=None):
        """One watcher run, `index` minutes after T0; `cpu` and `mem` are the load of that minute."""
        if cpu is not None:
            self.cpu(cpu)
        if mem is not None:
            self.memory(mem)
        self.wall = WINTER + index * STEP
        return self.b.watch_messages(T0 + index * STEP)


@pytest.fixture
def machine(watcher, host):
    return Machine(watcher, host)


def cpu_alert(since="23:24 PST", percent=97, limit=90, minutes=5, reminder=False):
    return layout.render(
        "attention",
        "[unnamed]",
        "High CPU load",
        f"CPU has been above {limit:g}% for {minutes:g} minutes. Recording may fall behind.",
        [layout.pairs(("CPU", f"{percent}%"), ("Since", since))],
        "Check the Frigate processes, or wait if a job is running.",
        reminder=reminder,
    )


def mem_alert(since="23:23 PST", percent=93, available="0.6", limit=90, minutes=5, reminder=False):
    return layout.render(
        "attention",
        "[unnamed]",
        "High memory use",
        f"Memory has been above {limit:g}% for {minutes:g} minutes. "
        "The system may start killing processes.",
        [
            layout.pairs(
                ("Memory", f"{percent}%"), ("Available", f"{available} GB"), ("Since", since)
            )
        ],
        "Check which container is growing; restart it if it keeps climbing.",
        reminder=reminder,
    )


class TestCpuLoad:
    def test_alerts_only_after_the_confirm_count(self, machine):
        assert machine.check(0, cpu=97) == []  # the first check only stores a sample
        for minute in range(1, 5):
            assert machine.check(minute, cpu=97) == []
        assert machine.check(5, cpu=97) == [cpu_alert()]

    def test_the_first_check_only_stores_a_sample(self, machine):
        machine.cpu(100)
        assert machine.b._cpu_sample is None
        assert machine.check(0) == []
        assert machine.b._cpu_sample is not None
        assert machine.b._incidents.get("cpu_load") is None

    def test_one_high_reading_then_normal_gives_nothing(self, machine):
        machine.check(0, cpu=10)
        assert machine.check(1, cpu=99) == []
        for minute in range(2, 12):
            assert machine.check(minute, cpu=10) == []

    def test_since_is_the_first_high_reading_not_the_alert(self, machine):
        machine.check(0, cpu=10)
        for minute in range(1, 6):
            alerts = machine.check(minute, cpu=95)
        assert "Since: 23:24 PST" in alerts[0]  # minute 1; 23:23 is minute 0

    def test_reminder_after_alert_repeat_then_recovery(self, machine):
        machine.check(0, cpu=97)
        for minute in range(1, 5):
            machine.check(minute, cpu=97)
        assert machine.check(5, cpu=97) == [cpu_alert()]
        assert machine.check(6, cpu=97) == []  # not before the repeat time
        reminder = machine.check(5 + 60, cpu=97)  # alert_repeat is an hour in the fixture
        assert reminder == [cpu_alert(reminder=True)] and "(reminder)" in reminder[0]
        assert machine.check(66, cpu=10) == [layout.recovery("[unnamed]", "High CPU load")]
        assert machine.check(67, cpu=10) == []

    def test_between_limit_and_limit_minus_five_nothing_changes(self, machine):
        machine.check(0, cpu=10)
        for minute in range(1, 6):
            machine.check(minute, cpu=97)
        assert machine.check(6, cpu=87) == []  # inside the band: no recovery
        assert machine.b._incidents["cpu_load"].alerted
        assert machine.check(7, cpu=84) == [layout.recovery("[unnamed]", "High CPU load")]

    def test_the_band_does_not_count_as_a_high_reading(self, machine):
        machine.check(0, cpu=10)
        for minute in range(1, 5):
            machine.check(minute, cpu=97)
        machine.check(5, cpu=87)  # band: the count stays at 4
        assert machine.check(6, cpu=97) == [cpu_alert()]  # the fifth high reading

    def test_since_is_forgotten_when_the_incident_ends(self, machine):
        machine.check(0, cpu=10)
        for minute in range(1, 6):
            machine.check(minute, cpu=97)
        machine.check(6, cpu=10)
        assert "cpu_load" not in machine.b._load_since
        for minute in range(7, 12):
            alerts = machine.check(minute, cpu=97)
        assert "Since: 23:30 PST" in alerts[0]  # minute 7 of the second incident

    def test_limit_zero_is_off(self, machine):
        machine.b.cfg.alert_cpu_percent = 0
        for minute in range(10):
            assert machine.check(minute, cpu=100) == []

    def test_a_custom_limit_and_time_appear_in_the_message(self, machine):
        machine.b.cfg.alert_cpu_percent = 75.5
        machine.b.cfg.alert_load_minutes = 2
        machine.check(0, cpu=10)
        assert machine.check(1, cpu=80) == []
        assert machine.check(2, cpu=80) == [cpu_alert(percent=80, limit=75.5, minutes=2)]

    def test_minutes_are_rounded_up_to_whole_checks(self, machine):
        machine.b.cfg.watch_interval = 90.0
        machine.b.cfg.alert_load_minutes = 5
        assert machine.b.load_confirm() == 4  # ceil(300 / 90)
        assert machine.b.load_minutes() == 6.0  # what the message says: the real wait

    def test_at_least_one_check(self, machine):
        machine.b.cfg.alert_load_minutes = 1
        machine.b.cfg.watch_interval = 300.0
        assert machine.b.load_confirm() == 1

    def test_unreadable_proc_stat_is_quiet(self, machine, host):
        machine.check(0, cpu=97)
        (host / "proc/stat").unlink()
        for minute in range(1, 8):
            assert machine.check(minute) == []

    def test_garbage_in_proc_stat_is_quiet(self, machine, host):
        machine.check(0, cpu=97)
        (host / "proc/stat").write_text("cpu  a b c\n")
        for minute in range(1, 8):
            assert machine.check(minute) == []

    def test_a_counter_that_goes_back_is_ignored(self, machine, host):
        machine.check(0, cpu=97)
        (host / "proc/stat").write_text("cpu  1 0 0 1 0 0 0 0 0 0\n")  # after a reboot
        assert machine.check(1) == []
        assert machine.b._incidents.get("cpu_load") is None

    def test_a_sample_after_a_gap_is_measured_from_the_last_good_one(self, machine, host):
        machine.check(0, cpu=10)
        machine.check(1, cpu=97)
        (host / "proc/stat").unlink()
        machine.check(2)  # unreadable: the stored sample is dropped
        assert machine.b._cpu_sample is None
        machine.cpu(97)
        assert machine.check(3) == []  # only stores a sample again


class TestMemoryLoad:
    def test_alerts_after_the_confirm_count_with_available_memory(self, machine):
        for minute in range(4):
            assert machine.check(minute, mem=93) == []
        assert machine.check(4, mem=93) == [mem_alert(since="23:23 PST")]

    def test_used_is_total_minus_available(self, machine, host):
        (host / "proc/meminfo").write_text(
            "MemTotal: 1000000 kB\nMemFree: 10 kB\nMemAvailable: 100000 kB\nCached: 800000 kB\n"
        )
        for minute in range(5):
            alerts = machine.check(minute)
        assert "Memory: 90%" in alerts[0]  # free and cached are not what counts

    def test_reminder_and_recovery(self, machine):
        for minute in range(5):
            machine.check(minute, mem=93)
        assert machine.check(5, mem=93) == []
        assert machine.check(4 + 60, mem=93) == [mem_alert(reminder=True)]
        assert machine.check(70, mem=60) == [layout.recovery("[unnamed]", "High memory use")]

    def test_hysteresis_band(self, machine):
        for minute in range(5):
            machine.check(minute, mem=93)
        assert machine.check(5, mem=87) == []
        assert machine.check(6, mem=84) == [layout.recovery("[unnamed]", "High memory use")]

    def test_one_high_reading_then_normal_gives_nothing(self, machine):
        assert machine.check(0, mem=99) == []
        for minute in range(1, 12):
            assert machine.check(minute, mem=30) == []

    def test_limit_zero_is_off(self, machine):
        machine.b.cfg.alert_mem_percent = 0
        for minute in range(10):
            assert machine.check(minute, mem=99) == []

    def test_unreadable_meminfo_is_quiet(self, machine, host):
        (host / "proc/meminfo").unlink()
        for minute in range(8):
            assert machine.check(minute) == []

    def test_meminfo_without_memavailable_is_quiet(self, machine, host):
        (host / "proc/meminfo").write_text("MemTotal: 1000 kB\nMemFree: 1 kB\n")
        for minute in range(8):
            assert machine.check(minute) == []

    def test_cpu_and_memory_are_separate_incidents(self, machine):
        machine.check(0, cpu=10, mem=93)
        sent = []
        for minute in range(1, 6):
            sent += machine.check(minute, cpu=97, mem=93)
        assert [m.splitlines()[0] for m in sent] == [
            "⚠️ High memory use [unnamed]",
            "⚠️ High CPU load [unnamed]",
        ]


class TestMessages:
    def test_alerts_are_short_and_in_the_shared_layout(self, machine):
        machine.check(0, cpu=10, mem=95)
        sent = []
        for minute in range(1, 6):
            sent += machine.check(minute, cpu=99, mem=95)
        assert len(sent) == 2
        for text in sent:
            assert len(text) < 600
            assert text.startswith("⚠️ ")
            assert text.splitlines()[-1].startswith("Check ")  # the next step comes last

    def test_the_site_node_name_is_in_the_title(self, machine):
        machine.b.cfg.node = "example-nvr"
        machine.check(0, cpu=10)
        for minute in range(1, 6):
            sent = machine.check(minute, cpu=97)
        assert sent[0].splitlines()[0] == "⚠️ High CPU load [example-nvr]"


class TestTimezone:
    def test_winter_is_pst(self, machine):
        machine.b.cfg.bot_timezone = "America/Los_Angeles"
        machine.check(0, cpu=10)
        for minute in range(1, 6):
            alerts = machine.check(minute, cpu=97)
        assert "Since: 23:24 PST" in alerts[0]

    def test_summer_is_pdt(self, machine):
        machine.b.cfg.bot_timezone = "America/Los_Angeles"
        machine.check(0, cpu=10)
        for minute in range(1, 6):
            machine.wall = SUMMER + minute * STEP
            machine.cpu(97)
            alerts = machine.b.watch_messages(T0 + minute * STEP)
        assert "Since: 23:24 PDT" in alerts[0]

    def test_default_is_utc(self, machine):
        machine.b.cfg.bot_timezone = "UTC"
        machine.check(0, cpu=10)
        for minute in range(1, 6):
            alerts = machine.check(minute, cpu=97)
        assert "Since: 07:24 UTC" in alerts[0]

    def test_config_default_is_utc(self):
        assert bot.Config.from_env(env()).bot_timezone == "UTC"

    def test_config_accepts_a_zone_name(self):
        cfg = bot.Config.from_env(env(BOT_TIMEZONE="America/Los_Angeles"))
        assert cfg.bot_timezone == "America/Los_Angeles"

    @pytest.mark.parametrize("name", ["Mars/Olympus", "PST8PDT-nope", "../etc/passwd", "no zone"])
    def test_config_rejects_a_wrong_name(self, name):
        with pytest.raises(ValueError, match="BOT_TIMEZONE must be a time zone name"):
            bot.Config.from_env(env(BOT_TIMEZONE=name))

    def test_an_empty_name_means_the_default(self):
        assert bot.Config.from_env(env(BOT_TIMEZONE="  ")).bot_timezone == "UTC"


class TestSettings:
    def test_defaults(self):
        cfg = bot.Config.from_env(env())
        assert (cfg.alert_cpu_percent, cfg.alert_mem_percent, cfg.alert_load_minutes) == (90, 90, 5)

    def test_values_are_read(self):
        cfg = bot.Config.from_env(
            env(ALERT_CPU_PERCENT="80", ALERT_MEM_PERCENT="0", ALERT_LOAD_MINUTES="10")
        )
        assert (cfg.alert_cpu_percent, cfg.alert_mem_percent, cfg.alert_load_minutes) == (80, 0, 10)

    @pytest.mark.parametrize("name", ["ALERT_CPU_PERCENT", "ALERT_MEM_PERCENT"])
    @pytest.mark.parametrize("value", ["-1", "100.5", "101"])
    def test_percent_out_of_range(self, name, value):
        with pytest.raises(ValueError, match=f"{name} must be between 0 and 100"):
            bot.Config.from_env(env(**{name: value}))

    @pytest.mark.parametrize("name", ["ALERT_CPU_PERCENT", "ALERT_MEM_PERCENT"])
    def test_percent_not_a_number(self, name):
        with pytest.raises(ValueError, match=f"{name} must be a number"):
            bot.Config.from_env(env(**{name: "high"}))

    @pytest.mark.parametrize("value", ["0", "0.5", "61", "-3"])
    def test_minutes_out_of_range(self, value):
        with pytest.raises(ValueError, match="ALERT_LOAD_MINUTES must be between 1 and 60"):
            bot.Config.from_env(env(ALERT_LOAD_MINUTES=value))

    def test_minutes_not_a_number(self):
        with pytest.raises(ValueError, match="ALERT_LOAD_MINUTES must be a number"):
            bot.Config.from_env(env(ALERT_LOAD_MINUTES="soon"))

    def test_edges_are_valid(self):
        cfg = bot.Config.from_env(
            env(ALERT_CPU_PERCENT="100", ALERT_MEM_PERCENT="0", ALERT_LOAD_MINUTES="60")
        )
        assert cfg.alert_cpu_percent == 100 and cfg.alert_load_minutes == 60

    def test_the_error_does_not_echo_the_value(self):
        with pytest.raises(ValueError) as error:
            bot.Config.from_env(env(ALERT_CPU_PERCENT="123456:SECRET-LOOKING"))
        assert "SECRET" not in str(error.value)


class TestJudgeIsBackwardsCompatible:
    def test_an_alert_without_details_renders_as_before(self, watcher):
        text = watcher.judge("k", "Frigate", "Frigate is not responding.", T0, confirm=1)
        assert text == layout.render(
            "attention", "[unnamed]", "Frigate", "Frigate is not responding."
        )

    def test_a_reminder_without_details_renders_as_before(self, watcher):
        watcher.judge("k", "Frigate", "Down.", T0, confirm=1)
        text = watcher.judge("k", "Frigate", "Down.", T0 + 7200, confirm=1)
        assert text == layout.render("attention", "[unnamed]", "Frigate", "Down.", reminder=True)

    def test_recovery_is_unchanged(self, watcher):
        watcher.judge("k", "Frigate", "Down.", T0, confirm=1)
        assert watcher.judge("k", "Frigate", None, T0 + 1) == layout.recovery(
            "[unnamed]", "Frigate"
        )

    def test_details_and_next_step_are_rendered(self, watcher):
        text = watcher.judge(
            "k", "Thing", "It is bad.", T0, confirm=1, details=["A: 1"], next_step="Fix it."
        )
        assert text == layout.render(
            "attention", "[unnamed]", "Thing", "It is bad.", ["A: 1"], "Fix it."
        )

    def test_details_are_ignored_for_a_recovery(self, watcher):
        watcher.judge("k", "Thing", "Bad.", T0, confirm=1, details=["A: 1"], next_step="Fix.")
        text = watcher.judge("k", "Thing", None, T0 + 1, details=["A: 1"], next_step="Fix.")
        assert text == layout.recovery("[unnamed]", "Thing")

    def test_a_healthy_machine_stays_quiet_for_a_long_time(self, machine):
        for minute in range(30):
            assert machine.check(minute, cpu=20, mem=40) == []

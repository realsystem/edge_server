# ruff: noqa: F811, F401, E402 - pytest fixtures are imported from the other test modules and used as arguments
"""ADR-021 on the node bot: unreadable state is kept aside and reported, a feature that cannot
start is told to the owner once per boot and listed in /status, and the signing key is never
replaced. The wording is autonomy's design/telegram-messages.md (golden files in tests/golden/)."""

from __future__ import annotations

import sys
from pathlib import Path

import autonomy_core as core
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "telegram-bot"))

import bot as botmod  # noqa: E402
import governance as gov  # noqa: E402
from test_governance import governed  # noqa: E402,F401 - fixtures
from test_telegram_bot import (
    bot,
    code_now,
    frigate,
    host,
    reboot,
    send,
    telegram,
)  # noqa: E402,F401

BYTES = b"\x00{not json"


def reload_governance(b):
    b.governance = None
    b.features_off = []
    b._features_told = set()
    b.setup_governance()
    b.note_state_problems()


def feature_messages(telegram):
    return [t for t in telegram.texts() if t.startswith("⚠️ Feature off")]


class TestUnreadableKey:
    def test_an_unreadable_key_is_never_replaced(self, tmp_path):
        key_file = tmp_path / "k.pem"
        key_file.write_bytes(BYTES)
        with pytest.raises(core.KeyUnreadable):
            gov.load_or_create_key(key_file)
        assert key_file.read_bytes() == BYTES  # same bytes: no new identity

    def test_a_missing_key_is_created(self, tmp_path):
        key = gov.load_or_create_key(tmp_path / "new.pem")
        assert core.encode_public_key(key) == core.encode_public_key(
            gov.load_or_create_key(tmp_path / "new.pem")
        )

    def test_governance_is_off_and_the_owner_is_told(self, governed, telegram):
        b = governed
        key_file = b.cfg.control_state / "gateway.key"
        key_file.write_bytes(BYTES)
        reload_governance(b)
        assert b.governance is None
        assert key_file.read_bytes() == BYTES
        b.tell_features_off()
        (text,) = feature_messages(telegram)
        assert "Governed actions are off: its signing key could not be read." in text
        assert "A new key is never made for you." in text
        assert "Kept:" not in text  # nothing was moved: the file is where it was


class TestFeatureOffMessage:
    def test_once_per_boot_and_in_status(self, governed, telegram):
        b = governed
        (b.cfg.control_state / "audit.jsonl").write_bytes(BYTES)
        reload_governance(b)
        assert b.governance is None
        b.tell_features_off()
        b.tell_features_off()  # a second call sends nothing
        (text,) = feature_messages(telegram)
        assert text.splitlines()[1].startswith("Governed actions are off: ")
        assert "Still works: " in text and "/restart" in text
        assert str(b.cfg.control_state) not in text  # no paths, no exception text
        send(b, "/status")
        assert "Attention:\n - Feature off: governed actions (" in telegram.texts()[-1]

    def test_nothing_is_sent_when_nothing_is_off(self, governed, telegram):
        governed.tell_features_off()
        assert feature_messages(telegram) == []
        send(governed, "/status")
        assert "Feature off" not in telegram.texts()[-1]

    def test_an_unconfigured_ask_is_not_reported(self, governed):
        governed.cfg = governed.cfg.__class__(
            **{**governed.cfg.__dict__, "models_config": None, "llm_model": ""}
        )
        governed.setup_assistant()
        assert all(f.id != "ask" for f in governed.features_off)


class TestUnreadableControlState:
    def test_hold_survives_and_the_owner_can_resume(self, governed, telegram):
        b = governed
        send(b, "/hold test")
        control = b.cfg.control_state / "control.json"
        control.write_bytes(BYTES)
        reload_governance(b)
        assert b.governance.hold_mode() == "hold"  # fail closed: act as `hold all`
        (off,) = [f for f in b.features_off if f.id == "automatic-actions"]
        assert off.kept and off.kept.startswith("control.json.unreadable-")
        assert (b.cfg.control_state / off.kept).read_bytes() == BYTES  # evidence kept
        b.tell_features_off()
        (text,) = feature_messages(telegram)
        assert f"Kept: {off.kept}" in text and "Send /resume all" in text
        send(b, f"/resume all {code_now()}")
        assert b.governance.hold_mode() == "none"
        assert b.features_off == []

    def test_a_missing_control_file_is_normal(self, governed):
        reload_governance(governed)
        assert governed.governance.hold_mode() == "none"
        assert governed.features_off == []


class TestOwnerContactAndHealth:
    def test_age_is_none_until_the_owner_writes(self, governed, telegram):
        b = governed
        assert b.health_extra()["owner_contact_age_s"] is None
        send(b, "/status")
        extra = b.health_extra()
        assert isinstance(extra["owner_contact_age_s"], int) and extra["owner_contact_age_s"] >= 0
        assert extra["hold_mode"] == "none" and extra["features_off"] == []

    def test_age_survives_a_restart(self, governed):
        b = governed
        send(b, "/id")  # not an allowed command, must not count
        b._owner_contact = None
        send(b, "/status")
        assert (b.cfg.control_state / botmod.OWNER_CONTACT_FILE).is_file()
        b._owner_contact = None
        b.load_owner_contact()
        assert b._owner_contact is not None

    def test_unreadable_contact_file_means_never(self, governed):
        (governed.cfg.control_state / botmod.OWNER_CONTACT_FILE).write_bytes(BYTES)
        governed.load_owner_contact()
        assert governed.health_extra()["owner_contact_age_s"] is None

    def test_features_off_and_hold_are_in_the_heartbeat_fields(self, governed):
        b = governed
        send(b, "/hold test")
        b.switch_off(botmod.FeatureOff("ask", "/ask", "it could not start (OSError)", "x", "y"))
        extra = b.health_extra()
        assert extra["hold_mode"] == "hold"
        assert extra["features_off"] == [{"id": "ask", "reason": "it could not start (OSError)"}]

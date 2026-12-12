# ruff: noqa: F811, F401, E402 - pytest fixtures are imported from test_telegram_bot and used as arguments
"""The bot never leaks its token (it is in every Bot API URL) and does not answer strangers.

Spec: autonomy design/telegram-messages.md, "Secrets in bots" and "Who is answered".
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_telegram_bot import ALICE, EVE, NOW, TOKEN, bot, frigate, host, make_bot, send, telegram

SECRET_PART = TOKEN.split(":")[1]


def leaks(text: str) -> bool:
    return TOKEN in text or SECRET_PART in text or f"/bot{TOKEN}" in text or "/bot123456789" in text


@pytest.fixture
def lines(caplog):
    caplog.set_level(logging.DEBUG)
    return caplog


def logged(caplog) -> str:
    return "\n".join(r.getMessage() for r in caplog.records) + "\n" + caplog.text


class TestRequestFailures:
    def test_connection_refused(self, lines):
        api = bot.Telegram(TOKEN, "http://127.0.0.1:9")
        with pytest.raises(bot.TelegramError) as e:
            api.call("sendMessage", {"chat_id": 1, "text": "x"})
        assert not leaks(str(e.value))
        b = bot.Bot.__new__(bot.Bot)
        b.api = api
        bot.Bot.reply(b, 1, "hello")  # logs "could not send message"
        assert "could not send message" in lines.text and not leaks(logged(lines))

    @pytest.mark.parametrize(
        "base", ["http://127.0.0.1:9/a b", "http://127.0.0.1:9\nx", "http://[::1"]
    )
    def test_malformed_url(self, lines, base):
        api = bot.Telegram(TOKEN, base)
        with pytest.raises(bot.TelegramError) as e:
            api.call("getUpdates")
        assert not leaks(str(e.value)) and e.value.__cause__ is None
        with pytest.raises(bot.TelegramError) as e:
            api.send_document(1, "f.txt", b"data")
        assert not leaks(str(e.value))

    def test_invalid_url_raised_while_sending(self, monkeypatch):
        import http.client
        import urllib.request

        def boom(*a, **k):
            raise http.client.InvalidURL(f"URL can't contain control characters. '/bot{TOKEN}/x'")

        monkeypatch.setattr(urllib.request, "urlopen", boom)
        with pytest.raises(bot.TelegramError) as e:
            bot.Telegram(TOKEN).call("sendMessage")
        assert not leaks(str(e.value)) and "invalid request" in str(e.value)

    def test_other_http_client_errors(self, monkeypatch):
        import http.client
        import urllib.request

        def boom(*a, **k):
            raise http.client.RemoteDisconnected(f"closed /bot{TOKEN}/getUpdates")

        monkeypatch.setattr(urllib.request, "urlopen", boom)
        with pytest.raises(bot.TelegramError) as e:
            bot.Telegram(TOKEN).call("getUpdates")
        assert not leaks(str(e.value))

    def test_a_rejected_request_leaves_no_token_in_the_messages(self, telegram, frigate, host):
        telegram.routes["sendMessage"] = (401, {"ok": False, "description": "Unauthorized"})
        b = make_bot(telegram, frigate, host)
        send(b, "/id")
        assert not leaks(" ".join(telegram.texts()))


class TestRedaction:
    def test_bot_url_form_is_masked_whatever_the_token(self):
        for token in (TOKEN, "987654321:ZZZ-rotated_and_never_registered_1234", "x:y"):
            text = f"HTTPSConnectionPool: url: /bot{token}/getUpdates (Caused by ...)"
            assert token not in bot.mask_bot_urls(text)
            assert "/bot[REDACTED]/getUpdates" in bot.mask_bot_urls(text)

    def test_text_without_a_bot_url_is_unchanged(self):
        assert bot.mask_bot_urls("robot/arm/ok, /boot/loader") == "robot/arm/ok, /boot/loader"

    def test_the_log_filter_masks_what_a_library_logs(self, caplog):
        cfg = bot.Config.from_env({"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_ALLOWED_IDS": "1"})
        root = logging.getLogger()
        handler = logging.StreamHandler()
        root.addHandler(handler)
        try:
            bot.install_redaction(cfg)
            record = logging.LogRecord(
                "urllib3", logging.WARNING, __file__, 1, "GET /bot%s/getMe failed", (TOKEN,), None
            )
            assert all(f.filter(record) for f in handler.filters)
            assert not leaks(record.getMessage())
        finally:
            root.removeHandler(handler)

    def test_a_missing_autonomy_core_is_said_once_in_the_log(self, monkeypatch, caplog):
        caplog.set_level(logging.WARNING)
        monkeypatch.setitem(sys.modules, "autonomy_core", None)  # makes the import fail
        cfg = bot.Config.from_env({"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_ALLOWED_IDS": "1"})
        assert bot.install_redaction(cfg) is False
        warnings = [r for r in caplog.records if "autonomy-core is not installed" in r.getMessage()]
        assert len(warnings) == 1 and not leaks(caplog.text)


class TestWhoIsAnswered:
    @pytest.mark.parametrize("command", ["/start", "/help", "/status", "/diag", "/reboot 123456"])
    def test_a_stranger_gets_no_reply(self, telegram, frigate, host, command, caplog):
        caplog.set_level(logging.INFO)
        b = make_bot(telegram, frigate, host)
        send(b, command, user=EVE)
        assert telegram.sent() == [] and telegram.sent("sendDocument") == []
        # the id and the command name are logged, never the text
        assert f"{EVE}" in caplog.text and command.split()[0] in caplog.text
        assert "123456" not in caplog.text

    def test_start_in_a_group_from_a_stranger_gets_nothing_either(self, telegram, frigate, host):
        from test_telegram_bot import message

        b = make_bot(telegram, frigate, host)
        b.handle_update(message(EVE, "/start@somebot", date=NOW, chat=-100, chat_type="group"))
        assert telegram.sent() == []

    def test_id_answers_a_stranger_with_only_their_own_id(self, telegram, frigate, host):
        b = make_bot(telegram, frigate, host)
        send(b, "/id", user=EVE)
        assert telegram.texts() == [f"ℹ️ Your id [unnamed]\nYour Telegram user id: {EVE}"]

    def test_the_allowed_user_is_still_answered(self, telegram, frigate, host):
        b = make_bot(telegram, frigate, host)
        send(b, "/help", user=ALICE)
        assert len(telegram.texts()) == 1

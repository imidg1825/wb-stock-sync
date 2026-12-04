"""Telegram notification text must not repeat the same reason."""

from wb_stock_sync.config import Settings
from wb_stock_sync.services.telegram_notifier import TelegramNotifier
from wb_stock_sync.storage.sqlite import SQLiteStorage


def _notifier(tmp_path) -> TelegramNotifier:
    config = Settings.model_construct(
        telegram_enabled=True,
        telegram_bot_token="123456:ABC",
        telegram_chat_id="42",
    )
    return TelegramNotifier(SQLiteStorage(tmp_path / "tg.db"), config)


def test_problem_text_uses_details_once_without_title_echo(tmp_path):
    text = _notifier(tmp_path)._problem_text(
        "missing",
        "Файл остатков отсутствует; остатки на WB не изменялись",
    )
    assert text.count("файл остатков отсутствует") + text.count("Файл остатков отсутствует") == 1
    assert text.count("не изменял") == 1
    assert "Состояние:" not in text


def test_problem_text_falls_back_to_title_and_adds_unchanged_note(tmp_path):
    text = _notifier(tmp_path)._problem_text("empty", "")
    assert "файл остатков пустой" in text
    assert "Остатки на Wildberries не изменялись." in text
    assert text.count("не изменял") == 1

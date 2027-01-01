import asyncio
import importlib.util
import sys
import types
from pathlib import Path

import pytest


@pytest.fixture
def bot(monkeypatch):
    def module(name, **attributes):
        result = types.ModuleType(name)
        for key, value in attributes.items():
            setattr(result, key, value)
        monkeypatch.setitem(sys.modules, name, result)
        return result

    class Message:
        def __init__(self, chat_id):
            self.chat_id = chat_id
            self.text = "Exact proposal preview"
            self.edited = None

        async def edit_text(self, text, **_kwargs):
            self.edited = text

    class Query:
        def __init__(self, user_id, chat_id):
            self.from_user = types.SimpleNamespace(id=user_id)
            self.message = Message(chat_id)
            self.data = "schedule:12345678-1234-1234-1234-123456789abc"
            self.answers = []

        async def answer(self, text, **kwargs):
            self.answers.append((text, kwargs))

    module("langchain_core.messages", HumanMessage=object, AIMessage=object)
    module("telegram", InlineKeyboardButton=object, InlineKeyboardMarkup=object, Update=object)
    module("telegram.constants", ChatAction=types.SimpleNamespace(TYPING="typing"), ParseMode=object)
    module(
        "telegram.ext",
        Application=object,
        CallbackQueryHandler=object,
        CommandHandler=object,
        MessageHandler=object,
        ContextTypes=types.SimpleNamespace(DEFAULT_TYPE=object),
        filters=object,
    )
    module("chat_agent", run_agent=lambda *_args, **_kwargs: "")
    module(
        "activity_notifications",
        build_activity_keyboard=lambda *_args: None,
        build_note_keyboard=lambda *_args: None,
        build_rpe_keyboard=lambda *_args: None,
    )
    module(
        "injury_agent",
        run_injury_assessment=lambda *_args: None,
        close_db_memory=lambda: None,
    )
    module(
        "coach_tools",
        memory=object(),
        save_activity_note=lambda *_args: None,
        save_activity_rpe=lambda *_args: None,
    )
    module("sync_pipeline", build_pipeline_from_env=lambda: None)
    module("training_schedule", apply_approved_schedule_proposal=lambda **_kwargs: {}, format_proposal_preview=str)

    spec = importlib.util.spec_from_file_location(
        "telegram_bot_approval_test", Path(__file__).with_name("telegram_bot.py")
    )
    imported = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(imported)
    imported.ALLOWED_USER_IDS = {101}
    imported._apply_schedule_proposal = lambda *_args: {"status": "applied"}

    class Loop:
        async def run_in_executor(self, _executor, function, *args):
            return function(*args)

    monkeypatch.setattr(imported.asyncio, "get_event_loop", lambda: Loop())
    return imported, Query


def test_schedule_approval_requires_allowlisted_owner_in_private_chat(bot):
    module, Query = bot
    group_query = Query(101, -100)
    asyncio.run(module.handle_schedule_callback(
        types.SimpleNamespace(callback_query=group_query), None
    ))
    assert "No tienes acceso" in group_query.answers[0][0]
    assert group_query.message.edited is None

    unauthorized_query = Query(202, 202)
    asyncio.run(module.handle_schedule_callback(
        types.SimpleNamespace(callback_query=unauthorized_query), None
    ))
    assert "No tienes acceso" in unauthorized_query.answers[0][0]
    assert unauthorized_query.message.edited is None

    allowed_query = Query(101, 101)
    asyncio.run(module.handle_schedule_callback(
        types.SimpleNamespace(callback_query=allowed_query), None
    ))
    assert allowed_query.message.edited.endswith("Cambios aprobados y verificados en Intervals.icu.")


def test_schedule_approval_is_disabled_without_an_allowlist(bot):
    module, _query = bot
    module.ALLOWED_USER_IDS = set()
    assert not module._is_notification_chat_allowed(101, 101)

"""Отметка «бот жив и отвечает» для внешнего сторожа (02.12.2026).

Сторож живёт на хосте VPS вне контейнера (tools/potsdambot_guard.py) и читает файл
config/health_beat.json. Здесь только запись отметок, без сети и без сообщений:

- last_poll_ok: когда последний раз успешно вернулся getUpdates (Telegram доставляет обновления);
- last_in: последнее входящее (любое, только для справки);
- pending: вопросы, на которые бот ОБЯЗАН ответить (обработчик вопросов к базе знаний): ставит сам обработчик при
  приёме и снимает, когда обработчик закончил (ответ, заглушка или ошибка). Служебные сообщения (Mini App,
  вступления, кнопки, ответы в диалогах) сюда не попадают: на них бот по замыслу не отвечает (ложная тревога 02.12);
- last_answer / err_n: когда обработчик последний раз ответил по существу или заглушкой; сколько раз подряд упал;
- last_out: когда последний раз успешно ушло сообщение (sendMessage/editMessageText/фото и т.п.);
- ai: серия ответов-заглушек «спробуйте за годину» (модель недоступна).

Всё в памяти, на диск раз в FLUSH_SECONDS отдельным потоком. Любая ошибка здесь проглатывается:
отметка не должна ломать бота.
"""

import json
import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

FLUSH_SECONDS = 15
PENDING_KEEP_SECONDS = 3 * 3600   # неотвеченное старше трёх часов уже не считаем
_OUT_ENDPOINTS = {
    "sendMessage", "sendPhoto", "sendDocument", "sendMediaGroup", "sendVideo", "sendAnimation",
    "sendAudio", "sendVoice", "sendLocation", "sendVenue", "sendContact", "sendPoll", "sendSticker",
    "editMessageText", "editMessageMedia", "editMessageCaption", "editMessageReplyMarkup",
}

_lock = threading.Lock()
_state = {
    "started": 0.0,
    "last_poll_ok": 0.0,
    "last_in": 0.0,
    "last_out": 0.0,
    "last_answer": 0.0,
    "err_n": 0,
    "err_last": 0.0,
    "pending": {},   # «человек:сообщение» -> время приёма вопроса, пока обработчик не закончил
    "ai": {"busy_since": 0.0, "busy_last": 0.0, "busy_n": 0, "last_ok": 0.0},
}
_installed = False


def _path() -> str:
    return os.getenv("HEALTH_BEAT_PATH") or os.path.join("config", "health_beat.json")


def _now() -> float:
    return time.time()


def poll_ok() -> None:
    _state["last_poll_ok"] = _now()


def incoming(chat_id=None, private_message: bool = False) -> None:
    """Любое входящее от человека (только отметка времени)."""
    with _lock:
        _state["last_in"] = _now()


def question_in(key) -> None:
    """Обработчик принял вопрос, на который обязан ответить. key = «id человека:id сообщения»."""
    now = _now()
    with _lock:
        _state["last_in"] = now
        _state["pending"][str(key)] = now


def question_done(key) -> None:
    """Обработчик закончил (ответом, заглушкой или ошибкой): вопрос больше не ждёт."""
    with _lock:
        _state["pending"].pop(str(key), None)


def handler_error() -> None:
    """Обработчик вопросов упал с исключением."""
    with _lock:
        _state["err_n"] += 1
        _state["err_last"] = _now()


def outgoing(chat_id=None) -> None:
    with _lock:
        _state["last_out"] = _now()


def ai_busy() -> None:
    """Бот ответил заглушкой «Зараз не можу відповісти»."""
    now = _now()
    with _lock:
        ai = _state["ai"]
        _state["last_answer"] = now
        _state["err_n"] = 0
        if not ai["busy_since"]:
            ai["busy_since"] = now
        ai["busy_last"] = now
        ai["busy_n"] += 1


def ai_ok() -> None:
    """Модель ответила по существу: серия заглушек закончилась."""
    now = _now()
    with _lock:
        ai = _state["ai"]
        _state["last_answer"] = now
        _state["err_n"] = 0
        ai["last_ok"] = now
        ai["busy_since"] = 0.0
        ai["busy_n"] = 0


def snapshot() -> dict:
    now = _now()
    with _lock:
        pending = {k: v for k, v in _state["pending"].items() if now - v < PENDING_KEEP_SECONDS}
        _state["pending"] = dict(pending)
        data = dict(_state)
        data["pending"] = pending
        data["ai"] = dict(_state["ai"])
    data["now"] = now
    data["pid"] = os.getpid()
    return data


def flush() -> bool:
    path = _path()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(snapshot(), fh)
        os.replace(tmp, path)
        return True
    except Exception:
        logger.debug("health beat flush failed", exc_info=True)
        return False


def _flush_loop() -> None:
    while True:
        time.sleep(FLUSH_SECONDS)
        flush()


def _on_update(update, context=None) -> None:
    try:
        chat = update.effective_chat
        user = update.effective_user
        if chat is None or user is None or getattr(user, "is_bot", False):
            return
        if update.message is not None or update.callback_query is not None or update.edited_message is not None:
            incoming()
    except Exception:
        logger.debug("health beat update hook failed", exc_info=True)


def install(updater) -> None:
    """Подключить отметки: обёртка Bot._post (getUpdates и исходящие) и первый обработчик обновлений."""
    global _installed
    if _installed:
        return
    _installed = True
    _state["started"] = _now()
    try:
        from telegram import Bot, Update
        from telegram.ext import TypeHandler

        orig = Bot._post

        def _post(self, endpoint, data=None, *args, **kwargs):
            result = orig(self, endpoint, data, *args, **kwargs)
            try:
                if endpoint == "getUpdates":
                    poll_ok()
                elif endpoint in _OUT_ENDPOINTS:
                    outgoing((data or {}).get("chat_id"))
            except Exception:
                pass
            return result

        Bot._post = _post
        updater.dispatcher.add_handler(TypeHandler(Update, _on_update), group=-100)
    except Exception:
        logger.exception("health beat install failed")
        return
    flush()
    threading.Thread(target=_flush_loop, name="health-beat", daemon=True).start()

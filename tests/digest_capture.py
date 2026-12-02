"""Тесты монитора-тревог: тревога теперь идёт в копилку (user_jobs/admin_digest), а не админу сразу.

`route(testcase, bot)` подменяет `admin_digest.queue` так, что событие попадает в `bot.send_message`
подставного бота - тесты по-прежнему видят текст и число тревог, а то, что мгновенного сообщения
в боевом коде нет, проверяет tests/test_admin_digest.py (поиск `send_message(...ADMIN_ID` в мониторах).
"""

from unittest import mock

from user_jobs import admin_digest

ADMIN = 312029534


def route(testcase, bot, kw=False, admin=ADMIN):
    def fake_queue(source, text, kind="error", keep_body=False):
        if kw:
            bot.send_message(chat_id=admin, text=text)
        else:
            bot.send_message(admin, text)
        return True

    patcher = mock.patch.object(admin_digest, "queue", side_effect=fake_queue)
    patcher.start()
    testcase.addCleanup(patcher.stop)

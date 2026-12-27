"""Отметка «модель ответила» — одна на все пути и процессы (27.12.2026).

Повод: сводка 27.12 написала «ИИ-модель сломана, удачных ответов с перезапуска не было», хотя модель весь день
отвечала людям (справочник, kb_common.chat) и собирала справочник (kb_builder — отдельный процесс). Отметку ставил
только старый поиск, и жила она в памяти бота. Теперь каждый удачный ответ (msg_ai.ai_request, kb_common.chat)
пишет время в маленький файл config/ai_ok.json: он общий для процессов и переживает перезапуск.

Любая ошибка здесь проглатывается: отметка не должна ломать ответ. Не записался файл — помним в памяти процесса.
"""

import json
import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

_unsaved = 0.0   # удачный ответ, который не удалось записать в файл


def _path() -> str:
    return os.getenv("AI_OK_PATH") or os.path.join("config", "ai_ok.json")


def _now() -> float:
    return time.time()


def _read() -> float:
    try:
        with open(_path(), encoding="utf-8") as fh:
            return float(json.load(fh)["ts"])
    except FileNotFoundError:
        return 0.0
    except Exception:
        logger.warning("Could not read the AI answer mark", exc_info=True)
        return 0.0


def ok(model: str = "") -> None:
    """Модель ответила (непустой текст)."""
    global _unsaved
    now = _now()
    path = _path()
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"   # пишут два процесса и несколько потоков
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"ts": now, "model": str(model or "")[:80]}, fh)
        os.replace(tmp, path)
        _unsaved = 0.0
    except Exception:
        _unsaved = now
        logger.warning("Could not save the AI answer mark", exc_info=True)
        try:
            os.remove(tmp)
        except OSError:
            pass


def last_ok() -> float:
    """Время последнего удачного ответа модели из любого пути; 0 — ни одного не отмечено."""
    return max(_read(), _unsaved)

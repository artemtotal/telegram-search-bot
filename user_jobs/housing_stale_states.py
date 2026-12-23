"""Висящие состояния без срока (23.12.2026).

* Оплата жилья «жду чек» (`awaiting_receipt`): человек выбрал пакет и не прислал
  чек. Чек к ней и так принимается только 3 дня (`housing_payment.RECEIPT_WINDOW`),
  а напоминание идёт на 24–72 ч (`housing_pay_nudge`), но запись висела вечно: на
  23.12 их 9, старейшая с 28.10. Старше `HOUSING_PAY_RECEIPT_EXPIRE_DAYS` (7) дней
  → `expired`. Человеку ничего не пишем; отправленные чеки (`sent`) не трогаем —
  там решение за админом и деньги.
* Черновик автоответа справочника (`proactive.status = 'preview'` в kb.db),
  на который админ не нажал кнопку: старше `KB_DRAFT_EXPIRE_HOURS` (24) часов →
  `expired` (кнопка под ним ответит «Вже оброблено»). Отдельный статус, а не
  `rejected`: отказы админа — образец «когда молчать», истёкшие туда не мешаем.

Раз в день перед вечерней сводкой; одна строка «истекло N» в копилку
`admin_digest` только с `HOUSING_EXPIRE_DIGEST_LINE=1` (по умолчанию без строки, итог в журнале).
"""

import logging
import os
from datetime import datetime, timedelta
from datetime import time as dtime
from typing import Dict, Optional

import pytz

from user_jobs import admin_digest

logger = logging.getLogger(__name__)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


PAY_EXPIRE_DAYS = _env_float("HOUSING_PAY_RECEIPT_EXPIRE_DAYS", 7)
DRAFT_EXPIRE_HOURS = _env_float("KB_DRAFT_EXPIRE_HOURS", 24)
# Независимая проверка 23.12: по умолчанию без строки. Правило Артёма того же дня - в сводке
# только то, что требует его действия или сломалось и не прошло; «истекло» - ни то, ни другое,
# а ветка digest-quiet-2312 показала бы его в «Сломано». Число и так в журнале («Expired: …»).
DIGEST_LINE = os.getenv("HOUSING_EXPIRE_DIGEST_LINE", "0") == "1"
RUN_TIME = dtime(20, 40, tzinfo=pytz.timezone("Europe/Berlin"))


def _receipt_window_days() -> float:
    try:
        from user_handlers import housing_payment  # noqa: PLC0415

        return housing_payment.RECEIPT_WINDOW.total_seconds() / 86400
    except Exception:
        return 3.0


def expire_payments(now: Optional[datetime] = None) -> int:
    if PAY_EXPIRE_DAYS <= 0:
        return 0
    from database import DBSession, HousingPayment

    now = now or datetime.utcnow()
    # 24.12.2026 (стык с автопроверкой чеков, pay_autocheck): срок не короче окна приёма чека (RECEIPT_WINDOW, 3 дня) +
    # сутки. Тогда «жду чек», к которому ещё можно прислать чек (open_payment в чате и на сайте), не истекает
    # посреди его проверки, даже если HOUSING_PAY_RECEIPT_EXPIRE_DAYS поставить меньше; чек к уже истёкшей
    # оплате не принимается вовсе (open_payment берёт только awaiting_receipt и sent).
    days = max(PAY_EXPIRE_DAYS, _receipt_window_days() + 1)
    session = DBSession()
    try:
        count = session.query(HousingPayment).filter(
            HousingPayment.status == "awaiting_receipt",
            HousingPayment.created_at < now - timedelta(days=days),
        ).update({"status": "expired", "decided_at": now}, synchronize_session=False)
        session.commit()
        return int(count or 0)
    except Exception:
        session.rollback()
        logger.exception("Could not expire housing payments without a receipt")
        return 0
    finally:
        session.close()


def expire_drafts(now: Optional[datetime] = None, path: Optional[str] = None) -> int:
    if DRAFT_EXPIRE_HOURS <= 0:
        return 0
    from user_jobs import kb_common

    path = path or kb_common.KB_DB_PATH
    if not os.path.exists(path):
        return 0
    now = now or datetime.utcnow()
    cutoff = (now - timedelta(hours=DRAFT_EXPIRE_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        store = kb_common.connect(path)
    except Exception:
        logger.exception("Could not open the knowledge base to expire drafts")
        return 0
    try:
        cursor = store.execute(
            "UPDATE proactive SET status = 'expired' WHERE status = 'preview' AND created_at < ?", (cutoff,),
        )
        store.commit()
        return int(cursor.rowcount or 0)
    except Exception:
        logger.exception("Could not expire answer drafts")
        return 0
    finally:
        store.close()


def run(now: Optional[datetime] = None) -> Dict[str, int]:
    payments = expire_payments(now)
    drafts = expire_drafts(now)
    if (payments or drafts) and DIGEST_LINE:
        parts = []
        if payments:
            parts.append(f"оплат жилья «жду чек» старше {int(PAY_EXPIRE_DAYS)} дн.: {payments}")
        if drafts:
            parts.append(f"черновиков автоответа старше {int(DRAFT_EXPIRE_HOURS)} ч: {drafts}")
        admin_digest.queue("housing:expired", "Истекло без ответа\n" + "; ".join(parts), kind="warn")
    if payments or drafts:
        logger.info("Expired: payments=%s drafts=%s", payments, drafts)
    return {"payments": payments, "drafts": drafts}


def daily_job(context) -> None:
    try:
        run()
    except Exception:
        logger.exception("Could not expire hanging states")

from telegram import Update
from telegram.ext import Updater
from threading import Thread
import asyncio
import datetime
import logging
import os
import subprocess
import sys

import pytz

from user_handlers import (
    anonymous_posts,
    bot_help,
    chat_start,
    chat_stop,
    chat_delete,
    chatid_get,
    kb_search,
    ad_shadow,
    msg_ai,
    msg_store,
    faq_admin,
    equeue_monitor,
    equeue_receiver,
    econsul_monitor,
    housing_monitor,
    housing_card,
    housing_digest,
    housing_free_daily,
    housing_leave,
    housing_payment,
    housing_receiver,
    housing_relax,
    housing_send_audit,
    housing_tracker,
    join_gate,
    support,
)
from user_handlers import housing_winback
from user_handlers import housing_pay_nudge
from user_handlers import pay_autocheck
from user_handlers import masters_hint
from user_handlers import kb_auto
from user_handlers import housing_site
from user_handlers import webapp_access
from user_handlers import app_news
from user_jobs.commands_set import set_bot_commands
from user_jobs.faq_learn import run_faq_learn, run_faq_learn_missed
from user_jobs import propotsdam_monitor
from user_jobs import semmelhaack_monitor
from user_jobs import schoba_monitor
from user_jobs import regiomakler_monitor
from user_jobs import kleinanzeigen_monitor
from user_jobs import locals_monitor
from user_jobs import coop_watchdog
from user_jobs import karlmarx_monitor
from user_jobs import vonovia_monitor
from user_jobs import immoscout_monitor
from user_jobs import inberlin_monitor
from user_jobs import ohnemakler_monitor
from user_jobs import wggesucht_monitor
from user_jobs import coop_offers
from user_jobs import housing_missed
from user_jobs import housing_letter_store
from user_jobs import housing_stale_watch
from user_jobs import housing_stale_states
from user_jobs import housing_tier


from userbot import run_telethon
from utils import is_userbot_mode, get_text_func

logging.basicConfig(format="%(asctime)s - %(threadName)s - %(levelname)s - %(message)s",
                    level=logging.INFO)
_ = get_text_func()

bot_token = os.getenv("BOT_TOKEN")
# Из контейнера примерно половина соединений к api.telegram.org повисает, хотя с
# хоста тот же адрес отвечает всегда — сеть Docker на этой машине теряет пакеты.
# С дефолтными 5 с уведомление о квартире просто не уходило: приёмник отдавал
# 500, и объявление ждало следующего обхода. Успешный коннект занимает 0.04 с,
# так что запас ничего не замедляет — он нужен только медленным попыткам.
_REQUEST_KWARGS = {
    "connect_timeout": float(os.getenv("TELEGRAM_CONNECT_TIMEOUT", "20") or 20),
    "read_timeout": float(os.getenv("TELEGRAM_READ_TIMEOUT", "20") or 20),
}
updater = Updater(token=bot_token, workers=8, request_kwargs=_REQUEST_KWARGS)
dispatcher = updater.dispatcher
# 02.12.2026: отметки «жив и отвечает» для внешнего сторожа на хосте (config/health_beat.json), на работу бота не влияют
from user_jobs import health_beat
health_beat.install(updater)

job = updater.job_queue
job.run_once(set_bot_commands, 30)
# «✍️ Лист орендодавцю» під квартирою - посилання t.me/<бот>?start=lt<id>.
try:
    housing_letter_store.set_bot_username(updater.bot.get_me().username)
except Exception as exc:
    print(f"Could not read the bot username for letter links: {exc}")


def _next_sunday_3am_utc(now=None):
    """Return the next Sunday at 03:00 UTC as an aware datetime."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)
    else:
        now = now.astimezone(datetime.timezone.utc)

    days_until_sunday = (6 - now.weekday()) % 7
    first_run = (now + datetime.timedelta(days=days_until_sunday)).replace(
        hour=3, minute=0, second=0, microsecond=0,
    )
    if first_run <= now:
        first_run += datetime.timedelta(days=7)
    return first_run


# Weekly FAQ auto-learn job — every Sunday at 03:00 UTC
# An explicit datetime is required because a time-only value means the next
# 03:00 on any day, not specifically Sunday.
job.run_repeating(run_faq_learn, interval=604800, first=_next_sunday_3am_utc())
# 27.12.2026: categories left without a model answer are picked up every night at 03:30 UTC, not a week later
job.run_daily(run_faq_learn_missed, time=datetime.time(3, 30, tzinfo=pytz.utc))

_qdrant_update_process = None


def run_qdrant_update(context=None):
    """Keep native embedding work outside the Telegram polling process."""
    global _qdrant_update_process
    if (
        _qdrant_update_process is not None
        and _qdrant_update_process.poll() is None
    ):
        logging.warning("Qdrant updater is already running; skipping invocation")
        return False
    _qdrant_update_process = subprocess.Popen(
        [sys.executable, "-m", "user_jobs.qdrant_updater", "--once"],
        env=os.environ.copy(),
    )
    return True


# Hourly updates are enabled only after the shadow index is verified.
if os.getenv("QDRANT_UPDATER_ENABLED", "0") == "1":
    job.run_repeating(run_qdrant_update, interval=3600, first=300)

_kb_builder_process = None


def run_kb_builder(context=None):
    """Chat knowledge base (31.10.2026). The subprocess itself only works on
    weekdays 09:00-17:00 (KB_WINDOW, Artem: nobody is at home then) and exits
    right away otherwise, so a 15-minute tick is cheap."""
    global _kb_builder_process
    if _kb_builder_process is not None and _kb_builder_process.poll() is None:
        return False
    _kb_builder_process = subprocess.Popen(
        [sys.executable, "-m", "user_jobs.kb_builder", "--once"],
        env=os.environ.copy(),
    )
    return True


if os.getenv("KB_BUILDER_ENABLED", "1") == "1":
    job.run_repeating(run_kb_builder, interval=900, first=240)

if equeue_monitor.ENABLED:   # 17.12.2026: ДП «Документ» вимкнено
    job.run_repeating(equeue_monitor.check_job, interval=900, first=90)
job.run_repeating(join_gate.expire_job, interval=600, first=120)   # заявки, на які не відповіли за timeout_minutes
# 23.12.2026: автовідповіді довідника, що чекають (затримка, ніч): раз на хвилину (kb_auto, answers_mode).
job.run_repeating(kb_auto.tick_job, interval=60, first=75)
# DP Document test weeks: the check-log report goes to the admin on day 7 and 14.
if equeue_monitor.ENABLED:
    job.run_daily(equeue_monitor.report_job, time=equeue_monitor.REPORT_TIME)
if os.getenv("PROPOTSDAM_CHECK_ENABLED", "0") == "1":
    job.run_repeating(
        propotsdam_monitor.check_job,
        interval=propotsdam_monitor.CHECK_INTERVAL_SECONDS,
        first=120,
    )
if semmelhaack_monitor.CHECK_ENABLED:
    job.run_repeating(
        semmelhaack_monitor.check_job,
        interval=semmelhaack_monitor.CHECK_INTERVAL_SECONDS,
        first=150,
    )
if schoba_monitor.CHECK_ENABLED:
    job.run_repeating(
        schoba_monitor.check_job,
        interval=schoba_monitor.CHECK_INTERVAL_SECONDS,
        first=180,
    )
if regiomakler_monitor.CHECK_ENABLED:
    job.run_repeating(
        regiomakler_monitor.check_job,
        interval=regiomakler_monitor.CHECK_INTERVAL_SECONDS,
        first=210,
    )
if kleinanzeigen_monitor.CHECK_ENABLED:
    job.run_repeating(
        kleinanzeigen_monitor.check_job,
        interval=kleinanzeigen_monitor.CHECK_INTERVAL_SECONDS,
        first=240,
    )
if locals_monitor.CHECK_ENABLED:
    job.run_repeating(
        locals_monitor.check_job,
        interval=locals_monitor.CHECK_INTERVAL_SECONDS,
        first=270,
    )
if coop_watchdog.CHECK_ENABLED:
    job.run_repeating(
        coop_watchdog.check_job,
        interval=coop_watchdog.CHECK_INTERVAL_SECONDS,
        first=300,
    )
if karlmarx_monitor.CHECK_ENABLED:
    job.run_repeating(
        karlmarx_monitor.check_job,
        interval=karlmarx_monitor.CHECK_INTERVAL_SECONDS,
        first=330,
    )
if vonovia_monitor.CHECK_ENABLED:
    job.run_repeating(
        vonovia_monitor.check_job,
        interval=vonovia_monitor.CHECK_INTERVAL_SECONDS,
        # Кожне джерело стартує на 30 секунд пізніше за попереднє, щоб усі
        # обходи не збігалися в одну мить.
        first=390,
    )
if immoscout_monitor.CHECK_ENABLED:
    job.run_repeating(
        immoscout_monitor.check_job,
        interval=immoscout_monitor.CHECK_INTERVAL_SECONDS,
        first=440,
    )
# Міські компанії Берліна (inberlinwohnen.de, етап 8, 02.11.2026).
if inberlin_monitor.CHECK_ENABLED:
    job.run_repeating(
        inberlin_monitor.check_job,
        interval=inberlin_monitor.CHECK_INTERVAL_SECONDS,
        first=470,
    )
# Приватні оголошення без комісії (ohne-makler.net, етап 6, 02.11.2026).
if ohnemakler_monitor.CHECK_ENABLED:
    job.run_repeating(
        ohnemakler_monitor.check_job,
        interval=ohnemakler_monitor.CHECK_INTERVAL_SECONDS,
        first=500,
    )
# WG-Gesucht (30.12.2026): рідкий обхід списку; поки в bot_switches.json нікого не ввімкнено, запитів немає.
job.run_repeating(
    wggesucht_monitor.check_job,
    interval=wggesucht_monitor.CHECK_INTERVAL_SECONDS,
    first=560,
)
# Кооперативи Берліна: нові посилання на сторінках пропозицій (етап 9, 02.11.2026).
if coop_offers.CHECK_ENABLED:
    job.run_repeating(coop_offers.check_job, interval=coop_offers.CHECK_INTERVAL_SECONDS, first=530)

# Housing access subscriptions: daily check for 3-day expiry warnings and
# auto-closing access once the paid period actually runs out.
job.run_daily(housing_monitor.check_access_expiry, time=housing_monitor.ACCESS_EXPIRY_TIME)   # 25.11.2026: не вночі
# The 1-day access given while a payment receipt waits for the admin.
job.run_repeating(housing_payment.provisional_expiry_job, interval=600, first=300)
# Подарочные дни «🎁 миттєві» и возврат ушедших через 7 дней (user_handlers/housing_winback.py).
job.run_repeating(housing_winback.gift_expiry_job, interval=600, first=330)
job.run_repeating(housing_winback.winback_job, interval=1800, first=660)
# 26.11.2026: одне нагадування тим, хто кинув оплату на екрані з карткою; ВИМКНЕНО (HOUSING_PAY_NUDGE_ENABLED=1).
job.run_repeating(housing_pay_nudge.pay_nudge_job, interval=1800, first=690)
# e-Consul: fewer checks (and no login prompts) when few people subscribe.
if econsul_monitor.ENABLED:   # 17.12.2026: посольство вимкнено
    job.run_repeating(econsul_monitor.schedule_job, interval=1800, first=60)
# Free tier: Immowelt flats held back for FREE_DELAY go out from here (the
# other sources just wait until a listing is old enough on their own scans).
job.run_repeating(housing_receiver.send_due_immowelt, interval=300, first=420)
# Free tier: a held flat taken down before its delay ran out -> a short note
# instead of silence (user_jobs/housing_missed.py).
job.run_repeating(housing_missed.missed_flats_job, interval=600, first=480)
# «📋 Мої заявки»: нагадування про перегляд (HOUSING_APPLY_TRACKER).
job.run_repeating(housing_tracker.reminders_job, interval=300, first=510)
# Follow-ups: the "you haven't created a filter yet" nudge and the
# two-weeks-after-the-first-filter survey.
job.run_repeating(housing_monitor.housing_followups_job, interval=1800, first=450)
# Once after start: group every person's per-portal filter rows into the one
# filter they created (housing_search), so "My filters" shows one card each.
job.run_once(housing_monitor.migrate_legacy_searches_job, 90)
# Weekly digest: every new flat vs the ones that matched each person's filters.
job.run_daily(
    housing_digest.weekly_digest_job, time=housing_digest.DIGEST_TIME, days=(housing_digest.DIGEST_WEEKDAY,),
)
# Admin: one evening summary of new/edited filters instead of a message per filter.
job.run_daily(housing_monitor.daily_filter_summary_job, time=housing_monitor.FILTER_SUMMARY_TIME)
# Admin: slow chat searches counted once in the evening instead of one message each.
job.run_daily(msg_ai.daily_slow_search_summary_job, time=msg_ai.SLOW_SUMMARY_TIME)
# A week without a single flat: tell the person why and offer one-tap relaxations.
job.run_daily(housing_relax.quiet_filters_job, time=housing_relax.QUIET_CHECK_TIME)
# З 01.01.2027 (HOUSING_TIERS=1): бесплатным квартиры не идут, раз в сутки днём одно сообщение «за добу вийшло N» (N>0).
job.run_daily(housing_free_daily.daily_job, time=housing_free_daily.SEND_TIME)
# Admin: every evening re-check the day's sends (implausible numbers, flats that
# no longer fit the filter they went out under) - a parsing bug shows up the
# same day instead of weeks later in a survey.
job.run_daily(housing_send_audit.daily_send_audit_job, time=housing_send_audit.AUDIT_TIME)
# 23.12.2026: источник или регион без успешного обхода > суток (или новых почти нет) - строкой
# в сводку 21:00 (сам сторож в 20:50, наблюдения раз в 30 мин); висящие «жду чек» и черновики - в «истекло».
job.run_repeating(housing_stale_watch.sample_job, interval=housing_stale_watch.SAMPLE_INTERVAL_SECONDS, first=900)
job.run_daily(housing_stale_watch.daily_job, time=housing_stale_watch.CHECK_TIME)
job.run_daily(housing_stale_states.daily_job, time=housing_stale_states.RUN_TIME)
# 23.12.2026: кто заблокировал бота - помнить и после перезапуска (housing_leave_event).
housing_tier.enable_gone_persistence()


dispatcher.add_handler(msg_ai.handler)
dispatcher.add_handler(kb_search.callback_handler)
dispatcher.add_handler(kb_auto.callback_handler)   # 23.12.2026: «✖ Прибрати» під автовідповіддю
dispatcher.add_handler(faq_admin.handler)
dispatcher.add_handler(equeue_monitor.command_handler)
dispatcher.add_handler(equeue_monitor.callback_handler)
dispatcher.add_handler(equeue_monitor.stats_handler)
dispatcher.add_handler(econsul_monitor.command_handler)
dispatcher.add_handler(econsul_monitor.callback_handler)
dispatcher.add_handler(support.command_handler)
dispatcher.add_handler(support.callback_handler)
dispatcher.add_handler(housing_monitor.command_handler)
dispatcher.add_handler(housing_monitor.callback_handler)
dispatcher.add_handler(housing_card.callback_handler)
dispatcher.add_handler(housing_tracker.callback_handler)
dispatcher.add_handler(housing_monitor.add_handler)
dispatcher.add_handler(housing_monitor.list_handler)
dispatcher.add_handler(housing_monitor.enable_handler)
dispatcher.add_handler(housing_monitor.disable_handler)
# Payment receipts (photo/PDF) - own group so msg_store and the rest still see them.
dispatcher.add_handler(housing_payment.receipt_handler, group=3)
pay_autocheck.install(dispatcher, job)   # 23.12.2026: автоперевірка чеків, /payauto (PAY_AUTO_MODE, за замовчуванням off)
dispatcher.add_handler(chat_start.handler)
# Заявки на вступ у групу: правила + питання в особисті, потім схвалення (07.11.2026, замість LOLS).
dispatcher.add_handler(housing_leave.my_chat_member_handler)   # 07.11.2026: блок бота → вечірнє зведення
dispatcher.add_handler(housing_leave.any_update_handler, group=-20)   # 01.12.2026: написав боту → знову можна слати квартири
dispatcher.add_handler(join_gate.join_request_handler)
dispatcher.add_handler(join_gate.callback_handler)
dispatcher.add_handler(join_gate.command_handler)
dispatcher.add_handler(chat_stop.handler)
dispatcher.add_handler(chat_delete.handler)
dispatcher.add_handler(bot_help.handler)
dispatcher.add_handler(masters_hint.command_handler)   # 27.11.2026: /masters, /maistry, /mastera
dispatcher.add_handler(housing_site.command_handler)   # 27.11.2026: /site, вхід на сайт «Потсдам» у браузері
dispatcher.add_handler(app_news.callback_handler)   # 28.11.2026: «Не надсилати новини» під розсилкою про застосунок
dispatcher.add_handler(chatid_get.handler)

if not is_userbot_mode():
    dispatcher.add_handler(msg_store.handler)

# Anonymous posting runs in separate groups so message indexing remains active.
dispatcher.add_handler(anonymous_posts.private_start_handler, group=1)
dispatcher.add_handler(anonymous_posts.bind_topic_handler, group=1)
dispatcher.add_handler(anonymous_posts.list_topics_handler, group=1)
dispatcher.add_handler(anonymous_posts.reset_user_handler, group=1)
dispatcher.add_handler(anonymous_posts.callback_handler, group=1)
dispatcher.add_handler(anonymous_posts.private_text_handler, group=1)
dispatcher.add_handler(anonymous_posts.forum_observer_handler, group=2)
# Proactive answers to questions in the chat: own group, so storing and the
# other handlers still see every message (31.10.2026, KB_PROACTIVE).
dispatcher.add_handler(kb_search.group_handler, group=4)
# 26.11.2026: тіньовий підрахунок реклами повз оплату, у чат нічого не пише (AD_SHADOW_ENABLED / bot_switches.json).
dispatcher.add_handler(ad_shadow.group_handler, group=5)
# 27.11.2026: службові повідомлення Mini App каталогу (write_access_allowed, web_app_data): лише відмітка в базі, без відповіді.
dispatcher.add_handler(webapp_access.handler, group=6)
# 23.12.2026: команди власника /answers, /auto_off, /auto_on — окрема група, щоб інші обробники їх не перехопили.
dispatcher.add_handler(kb_auto.command_handler, group=7)

def run_telethon_thread():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.run_until_complete(run_telethon())

if __name__ == "__main__":
    if equeue_monitor.ENABLED or econsul_monitor.ENABLED:   # приймач відчетів ДП/посольства не потрібен, поки вони вимкнені
        equeue_receiver.start_receiver(updater.bot)
    housing_receiver.start_receiver(updater.bot)
    # Сайт підписника (етап 10): працює, лише коли задано HOUSING_WEB_URL.
    from user_handlers import housing_web
    housing_web.start()

    if is_userbot_mode():
        telethon_thread = Thread(target=run_telethon_thread, name="Thread-userbot")
        telethon_thread.start()
        logging.info(_("userbot start..."))

    mode_env = os.getenv("BOT_MODE")
    if mode_env == "webhook":
        url_path = os.getenv("URL_PATH")
        hook_url = os.getenv("HOOK_URL")
        updater.start_webhook(listen="0.0.0.0", port=9968, url_path=url_path, webhook_url=hook_url)
    else:
        updater.start_polling(
            poll_interval=1.0,       # check for updates every 1s
            timeout=20,              # long-poll timeout (seconds)
            drop_pending_updates=True,  # ignore updates queued while bot was down
            # 07.11.2026: явно всі типи — інакше Telegram лишає попередній перелік і chat_join_request може не приходити
            allowed_updates=Update.ALL_TYPES,
        )

    logging.info(_("robot start..."))
    updater.idle()

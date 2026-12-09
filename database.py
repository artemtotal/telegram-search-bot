# coding: utf-8
import logging
import os

from sqlalchemy import Column, INTEGER, TEXT, BOOLEAN, DATETIME, FLOAT, create_engine, event, UniqueConstraint
from sqlalchemy.orm import sessionmaker
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.pool import QueuePool

# Local test and first-run environments may not have the mounted directory yet.
os.makedirs('./config', exist_ok=True)

# A pool, not StaticPool: StaticPool hands the SAME sqlite connection to every
# thread, so two scheduler jobs hitting the DB in the same second reset each
# other's cursors ("Cursor needed to be reset", "cannot rollback - no
# transaction is active"). ProPotsdam and the Immowelt release job both fire
# at xx:09:27 / xx:39:27, and every 2nd-4th ProPotsdam scan died that way
# (16.10.2026). Each session now checks out its own connection.
engine = create_engine('sqlite:///./config/bot.db',
                       connect_args={'check_same_thread': False},
                       poolclass=QueuePool,
                       pool_size=10,
                       max_overflow=20,
                       echo=False)


@event.listens_for(engine, 'connect')
def _sqlite_pragmas(dbapi_connection, _record):
    # busy_timeout is per connection, so it must be set on every new one.
    cursor = dbapi_connection.cursor()
    cursor.execute('PRAGMA busy_timeout=10000')
    cursor.close()


# WAL mode allows concurrent readers while a writer is active,
# which is essential because robot.py and json_receive.py both
# import this module at startup.
engine.execute('PRAGMA journal_mode=WAL')
DBSession = sessionmaker(bind=engine)
Base = declarative_base()


class Message(Base):
    __tablename__ = 'message'

    _id = Column(INTEGER, primary_key=True)
    id = Column(INTEGER)
    link = Column(TEXT)
    type = Column(TEXT)  # 文本、图像、视频、音频、语音
    category = Column(TEXT)  # 分类
    text = Column(TEXT)
    # Python-lowercased shadow copy of `text`.
    # SQLite's built-in lower()/LIKE only folds ASCII, so ILIKE on Cyrillic
    # is effectively case-SENSITIVE. All keyword search must go through this column.
    text_lower = Column(TEXT)
    # Telegram message_id this message replies to (None if not a reply).
    # Needed to reconstruct question->answer pairs for search context.
    reply_to_msg_id = Column(INTEGER)
    video = Column(TEXT)
    photo = Column(TEXT)
    audio = Column(TEXT)
    voice = Column(TEXT)
    date = Column(DATETIME)
    from_id = Column(INTEGER)
    from_chat = Column(INTEGER)


class User(Base):
    __tablename__ = 'user'

    id = Column(INTEGER, primary_key=True)
    fullname = Column(TEXT)
    username = Column(TEXT)


class Chat(Base):
    __tablename__ = 'chat'

    id = Column(INTEGER, primary_key=True)
    title = Column(TEXT)
    enable = Column(BOOLEAN)


class AnonymousTopic(Base):
    __tablename__ = 'anonymous_topic'
    __table_args__ = (
        UniqueConstraint('chat_id', 'message_thread_id', name='uq_anonymous_topic_chat_thread'),
    )

    id = Column(INTEGER, primary_key=True)
    chat_id = Column(INTEGER, nullable=False)
    message_thread_id = Column(INTEGER, nullable=False, default=0)
    name = Column(TEXT, nullable=False)
    is_active = Column(BOOLEAN, nullable=False, default=True)
    created_at = Column(DATETIME, nullable=False)
    updated_at = Column(DATETIME, nullable=False)


class AnonymousUser(Base):
    __tablename__ = 'anonymous_user'

    user_id = Column(INTEGER, primary_key=True)
    username = Column(TEXT)
    display_name = Column(TEXT)
    is_blocked = Column(BOOLEAN, nullable=False, default=False)
    captcha_failures = Column(INTEGER, nullable=False, default=0)
    captcha_locked_until = Column(DATETIME)
    captcha_passed_at = Column(DATETIME)
    last_submission_at = Column(DATETIME)
    created_at = Column(DATETIME, nullable=False)
    updated_at = Column(DATETIME, nullable=False)


class AnonymousPost(Base):
    __tablename__ = 'anonymous_post'

    id = Column(INTEGER, primary_key=True)
    submit_token = Column(TEXT, nullable=False, unique=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    topic_id = Column(INTEGER, nullable=False)
    chat_id = Column(INTEGER, nullable=False)
    message_thread_id = Column(INTEGER, nullable=False, default=0)
    target_message_id = Column(INTEGER)
    message_link = Column(TEXT)
    text = Column(TEXT, nullable=False)
    text_fingerprint = Column(TEXT, nullable=False, index=True)
    status = Column(TEXT, nullable=False, default='pending')
    can_delete_until = Column(DATETIME)
    created_at = Column(DATETIME, nullable=False)
    updated_at = Column(DATETIME, nullable=False)
    deleted_at = Column(DATETIME)


class EqueueSubscription(Base):
    __tablename__ = 'equeue_subscription'
    __table_args__ = (
        UniqueConstraint('user_id', 'service', name='uq_equeue_subscription_user_service'),
    )

    id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    username = Column(TEXT)
    display_name = Column(TEXT)
    service = Column(TEXT, nullable=False, default='dp_document_berlin')
    active = Column(BOOLEAN, nullable=False, default=True)
    last_status = Column(TEXT)
    last_checked_at = Column(DATETIME)
    last_notified_at = Column(DATETIME)
    created_at = Column(DATETIME, nullable=False)
    updated_at = Column(DATETIME, nullable=False)


class EqueueStatus(Base):
    """Останній браузерний результат сервісу, окремо від підписок.

    Перевірку робить Chrome один раз на всіх, тому її відмітка не належить
    жодній підписці. Поки вона писалась лише в активні рядки, вимкнена
    підписка морозила час у меню на моменті останнього вмикання.
    """

    __tablename__ = 'equeue_status'

    service = Column(TEXT, primary_key=True)
    last_checked_at = Column(DATETIME)
    last_status = Column(TEXT)
    last_reason = Column(TEXT)
    # Коли адміну справді пішло попередження про несправну перевірку - окремо
    # від last_checked_at, який оновлюється щоразу незалежно від статусу і
    # тому не годиться як мітка кулдауна (див. _notify_admin_error).
    last_admin_alert_at = Column(DATETIME)
    # Кулдаун окремого попередження "давно не бачили вільних термінів"
    # (див. _notify_admin_stale). Тримається окремо від last_admin_alert_at,
    # бо це різні за суттю тривоги: та про зламану перевірку, ця про підозріло
    # довгу тишу за цілком справної перевірки.
    last_stale_alert_at = Column(DATETIME)


class EqueueAvailableSighting(Base):
    """Історія моментів, коли перевірка справді побачила вільні терміни.

    `EqueueStatus` зберігає лише останній результат, тож по ньому не видно
    ні коли терміни траплялися востаннє, ні як давно їх не було. Кожна
    знахідка лягає сюди окремим рядком - меню показує кілька останніх, а
    `check_equeue_stale` по них розуміє, чи не занадто довго тиша.
    """

    __tablename__ = 'equeue_available_sighting'

    id = Column(INTEGER, primary_key=True)
    service = Column(TEXT, nullable=False, index=True)
    found_at = Column(DATETIME, nullable=False, index=True)
    reason = Column(TEXT)


class EqueueCheckLog(Base):
    """Кожна браузерна перевірка ДП Документ цілком - для тестових тижнів.

    `EqueueStatus` тримає лише останній результат, а `EqueueAvailableSighting`
    лише знахідки, тож по них не видно ні моментів, коли форма запису
    з'являється після "всі місця зайняті", ні того, як часто перевірка
    впирається в Cloudflare. Звідси звіт (`/dps_stats`) і вибір розкладу.
    """

    __tablename__ = 'equeue_check_log'

    id = Column(INTEGER, primary_key=True)
    service = Column(TEXT, nullable=False, index=True)
    checked_at = Column(DATETIME, nullable=False, index=True)
    status = Column(TEXT, nullable=False)
    reason = Column(TEXT)
    page_hash = Column(TEXT)
    # Текст сторінки пишеться лише коли він змінився відносно попередньої
    # перевірки: оголошення центру видно, а база не росте на 2 КБ щочверть години.
    page_text = Column(TEXT)
    subscribers = Column(INTEGER)
    notified = Column(INTEGER)


class EconsulState(Base):
    """Останній стан перевірки e-Consul (посольство України в Берліні).

    Перевіряє Chrome під одним акаунтом адміна для всіх, тож стан - один рядок
    на джерело, а не на підписку.
    """

    __tablename__ = 'econsul_state'

    source = Column(TEXT, primary_key=True)
    institution_name = Column(TEXT)
    last_checked_at = Column(DATETIME)
    last_ok_at = Column(DATETIME)
    last_status = Column(TEXT)
    last_reason = Column(TEXT)
    token_expires_at = Column(DATETIME)
    # Для якого строку входу адміну вже нагадали перелогінитись - щоб одне
    # нагадування на один вхід, а не на кожну перевірку останньої години.
    token_reminded_for = Column(DATETIME)
    last_admin_alert_at = Column(DATETIME)
    # Повідомлення адміну з кнопкою входу через monobank: одне на спробу входу
    # (login_id від розширення), далі лише редагується - нове посилання, успіх
    # чи «не підтвердили».
    login_id = Column(TEXT)
    login_message_id = Column(INTEGER)
    # Перший вдалий результат лише запам'ятовується: інакше підписники
    # отримали б "нові" терміни, які насправді висіли вже давно.
    baseline_done = Column(BOOLEAN, nullable=False, default=False)


class EconsulSnapshot(Base):
    """Кожна вдала перевірка цілком: скільки вільного по днях у кожній послузі.

    Для тестового тижня - щоб за кілька днів побачити, коли посольство
    насправді викладає терміни, і вибрати частоту перевірок.
    """

    __tablename__ = 'econsul_snapshot'

    id = Column(INTEGER, primary_key=True)
    checked_at = Column(DATETIME, nullable=False, index=True)
    services = Column(TEXT, nullable=False)


class EconsulService(Base):
    """Послуга посольства з останньої перевірки й те, що по ній вільно зараз."""

    __tablename__ = 'econsul_service'

    code = Column(TEXT, primary_key=True)
    name = Column(TEXT, nullable=False)
    minutes = Column(INTEGER)
    served = Column(BOOLEAN, nullable=False, default=True)
    free_count = Column(INTEGER, nullable=False, default=0)
    nearest = Column(TEXT)
    updated_at = Column(DATETIME)


class EconsulDay(Base):
    """Епізод доступності: дата послуги з вільним часом, від появи до зникнення.

    Нове для підписників - це дата, що з'явилась, або дата, де вільних часів
    стало більше, ніж уже повідомляли (`notified_count`). Закриті епізоди
    дають оцінку, як швидко терміни розбирають.
    """

    __tablename__ = 'econsul_day'

    id = Column(INTEGER, primary_key=True)
    service_code = Column(TEXT, nullable=False, index=True)
    date = Column(TEXT, nullable=False)
    count = Column(INTEGER, nullable=False, default=0)
    notified_count = Column(INTEGER, nullable=False, default=0)
    first_time = Column(TEXT)
    first_seen_at = Column(DATETIME, nullable=False)
    gone_at = Column(DATETIME, index=True)


class HousingFilterEvent(Base):
    """Новий або змінений фільтр житла - для щоденного зведення адміну.

    Раніше кожен такий фільтр одразу йшов адміну окремим повідомленням; тепер
    одразу йдуть лише завузькі, решта збирається тут до вечора.
    """

    __tablename__ = 'housing_filter_event'

    id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    edited = Column(BOOLEAN, nullable=False, default=False)
    sources = Column(TEXT)
    total_hits = Column(INTEGER)
    thin = Column(BOOLEAN, nullable=False, default=False)
    created_at = Column(DATETIME, nullable=False, index=True)


class HousingLeaveEvent(Base):
    """07.11.2026 (Артём): хто за добу заблокував бота або вимкнув моніторинг житла - у вечірнє зведення.

    kind: blocked (заблокував бота, Telegram my_chat_member → kicked), unblocked (повернувся),
    stopped (видалив останній фільтр житла - моніторинг вимкнено).
    """

    __tablename__ = 'housing_leave_event'

    id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    kind = Column(TEXT, nullable=False)
    had_filters = Column(BOOLEAN, nullable=False, default=False)
    created_at = Column(DATETIME, nullable=False, index=True)


class HousingAccessUser(Base):
    __tablename__ = 'housing_access_user'

    user_id = Column(INTEGER, primary_key=True)
    display_name = Column(TEXT, nullable=False, default='')
    active = Column(BOOLEAN, nullable=False, default=True)
    expires_at = Column(DATETIME)
    expiry_notice_sent = Column(BOOLEAN, nullable=False, default=False)
    # True while this grant is the free self-service trial rather than an
    # admin-approved paid grant. Cleared (False) the moment an admin grants
    # real months, so the row falls back into the ordinary paid-expiry path.
    is_trial = Column(BOOLEAN, nullable=False, default=False)
    # Unused since 2026-09-27. Used to hold the deadline after which an
    # expired trial's filters were deleted; now filters are only paused and
    # kept for good (see `_pause_access` in housing_monitor.py). The column
    # stays because SQLite can't drop it cheaply and old rows still carry it.
    trial_grace_ends_at = Column(DATETIME)
    # Тариф (HOUSING_TIERS=1, user_jobs/housing_tiers.py): bot / plus / max. None - оплатил
    # до введения тарифов (или подарок/ручная выдача): функции как сейчас, «legacy».
    tier = Column(TEXT)
    # Переход на другой тариф без ожидания конца срока (housing_tiers.plan_purchase): после tier_switch_at
    # действует tier_next (остаток прежнего срока на прежнем тарифе). Оба пусты - перехода нет.
    tier_next = Column(TEXT)
    tier_switch_at = Column(DATETIME)
    created_at = Column(DATETIME, nullable=False)
    updated_at = Column(DATETIME, nullable=False)


class HousingTrialUsed(Base):
    """Permanent record of Telegram IDs that already burned their one free
    7-day trial. Kept separate from HousingAccessUser because the admin can
    delete that row outright (the 🗑 button in the access list) - this one
    must survive that deletion so nobody can re-trigger the trial by asking
    again."""

    __tablename__ = 'housing_trial_used'

    user_id = Column(INTEGER, primary_key=True)
    used_at = Column(DATETIME, nullable=False)


class ImmoweltListing(Base):
    """Immowelt-оголошення, зафіксовані в момент доставки людині — на відміну
    від решти джерел, Immowelt не має власного повного сканування в цьому
    боті (окремий сервіс лише пересилає збіги з чиїмось фільтром), тож це не
    "всі оголошення на сайті", а "всі, що колись комусь підійшли". Досить для
    статистики "скільки знайдено" за період."""

    __tablename__ = 'immowelt_listing'

    listing_key = Column(TEXT, primary_key=True)
    title = Column(TEXT)
    address = Column(TEXT)
    rooms = Column(FLOAT)
    area_m2 = Column(FLOAT)
    price_eur = Column(FLOAT)
    detail_url = Column(TEXT)
    first_seen_at = Column(DATETIME, nullable=False)


class ProPotsdamListing(Base):
    __tablename__ = 'propotsdam_listing'

    listing_key = Column(TEXT, primary_key=True)
    title = Column(TEXT, nullable=False)
    address = Column(TEXT)
    district = Column(TEXT)
    rooms = Column(FLOAT)
    area_m2 = Column(FLOAT)
    total_rent_eur = Column(FLOAT)
    # Список порталу друкує лише Gesamtmiete; холодна оренда та її складові
    # стоять усередині картки оголошення, у блоці «Kosten».
    price_eur = Column(FLOAT)
    nebenkosten_eur = Column(FLOAT)
    heizkosten_eur = Column(FLOAT)
    available_from = Column(TEXT)
    detail_url = Column(TEXT)
    image_url = Column(TEXT)
    raw_json = Column(TEXT)
    first_seen_at = Column(DATETIME, nullable=False)
    last_seen_at = Column(DATETIME, nullable=False)
    is_active = Column(BOOLEAN, nullable=False, default=True)


class ProPotsdamFilter(Base):
    __tablename__ = 'propotsdam_filter'

    filter_id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    title = Column(TEXT, nullable=False)
    districts = Column(TEXT)
    min_rooms = Column(FLOAT)
    max_rooms = Column(FLOAT)
    min_area_m2 = Column(FLOAT)
    max_area_m2 = Column(FLOAT)
    min_total_rent_eur = Column(FLOAT)
    max_total_rent_eur = Column(FLOAT)
    # Межі холодної оренди — ті самі, що й в інших джерел; повну оренду
    # цей портал зберігає під власною назвою (min/max_total_rent_eur).
    min_price_eur = Column(FLOAT)
    max_price_eur = Column(FLOAT)
    active = Column(BOOLEAN, nullable=False, default=True)
    created_at = Column(DATETIME, nullable=False)
    # WBS людини (housing_wbs): порожньо — не важливо.
    wbs = Column(TEXT)
    # Місце (JSON, housing_area); порожньо — лише Потсдам.
    area = Column(TEXT)


class ProPotsdamStatus(Base):
    __tablename__ = 'propotsdam_status'

    key = Column(TEXT, primary_key=True)
    last_checked_at = Column(DATETIME)
    last_status = Column(TEXT)
    last_error = Column(TEXT)
    listings_count = Column(INTEGER)


class ProPotsdamDelivery(Base):
    __tablename__ = 'propotsdam_delivery'
    __table_args__ = (
        UniqueConstraint('filter_id', 'listing_key', name='uq_propot_delivery_filter_listing'),
    )

    id = Column(INTEGER, primary_key=True)
    filter_id = Column(INTEGER, nullable=False, index=True)
    listing_key = Column(TEXT, nullable=False, index=True)
    sent_at = Column(DATETIME, nullable=False)


class SemmelhaackListing(Base):
    """SEMMELHAACK-квартири в Потсдамі: без районів — сайт цього не показує."""

    __tablename__ = 'semmelhaack_listing'

    listing_key = Column(TEXT, primary_key=True)
    title = Column(TEXT, nullable=False)
    address = Column(TEXT)
    rooms = Column(FLOAT)
    area_m2 = Column(FLOAT)
    price_eur = Column(FLOAT)
    # Повна оренда (з комуналкою). Обидва джерела дають її на тій самій
    # сторінці, що й холодну, тож другого запиту це не коштує.
    price_warm_eur = Column(FLOAT)
    detail_url = Column(TEXT)
    image_url = Column(TEXT)
    first_seen_at = Column(DATETIME, nullable=False)
    last_seen_at = Column(DATETIME, nullable=False)
    is_active = Column(BOOLEAN, nullable=False, default=True)


class SemmelhaackFilter(Base):
    __tablename__ = 'semmelhaack_filter'

    filter_id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    title = Column(TEXT, nullable=False)
    min_rooms = Column(FLOAT)
    max_rooms = Column(FLOAT)
    min_area_m2 = Column(FLOAT)
    max_area_m2 = Column(FLOAT)
    min_price_eur = Column(FLOAT)
    max_price_eur = Column(FLOAT)
    # Тепла оренда (з комуналкою) — друга межа ціни поруч із холодною.
    # Джерело застосовує ту, для якої в нього є число: у частини порталів
    # є обидві, у частини — лише одна.
    min_price_warm_eur = Column(FLOAT)
    max_price_warm_eur = Column(FLOAT)
    active = Column(BOOLEAN, nullable=False, default=True)
    created_at = Column(DATETIME, nullable=False)
    # WBS людини (housing_wbs): порожньо — не важливо.
    wbs = Column(TEXT)
    # Місце (JSON, housing_area); порожньо — лише Потсдам.
    area = Column(TEXT)


class SemmelhaackStatus(Base):
    __tablename__ = 'semmelhaack_status'

    key = Column(TEXT, primary_key=True)
    last_checked_at = Column(DATETIME)
    last_status = Column(TEXT)
    last_error = Column(TEXT)
    listings_count = Column(INTEGER)


class SemmelhaackDelivery(Base):
    __tablename__ = 'semmelhaack_delivery'
    __table_args__ = (
        UniqueConstraint('filter_id', 'listing_key', name='uq_semmelhaack_delivery_filter_listing'),
    )

    id = Column(INTEGER, primary_key=True)
    filter_id = Column(INTEGER, nullable=False, index=True)
    listing_key = Column(TEXT, nullable=False, index=True)
    sent_at = Column(DATETIME, nullable=False)


class SchobaListing(Base):
    """SCHOBA-квартири в Потсдамі: без надійного словника районів, як і SEMMELHAACK."""

    __tablename__ = 'schoba_listing'

    listing_key = Column(TEXT, primary_key=True)
    title = Column(TEXT, nullable=False)
    address = Column(TEXT)
    rooms = Column(FLOAT)
    area_m2 = Column(FLOAT)
    price_eur = Column(FLOAT)
    # Повна оренда з комуналкою — з сторінки самого оголошення:
    # каталог друкує лише холодну.
    price_warm_eur = Column(FLOAT)
    detail_url = Column(TEXT)
    first_seen_at = Column(DATETIME, nullable=False)
    last_seen_at = Column(DATETIME, nullable=False)
    is_active = Column(BOOLEAN, nullable=False, default=True)


class SchobaFilter(Base):
    __tablename__ = 'schoba_filter'

    filter_id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    title = Column(TEXT, nullable=False)
    min_rooms = Column(FLOAT)
    max_rooms = Column(FLOAT)
    min_area_m2 = Column(FLOAT)
    max_area_m2 = Column(FLOAT)
    min_price_eur = Column(FLOAT)
    max_price_eur = Column(FLOAT)
    # Тепла оренда (з комуналкою) — друга межа ціни поруч із холодною.
    # Джерело застосовує ту, для якої в нього є число: у частини порталів
    # є обидві, у частини — лише одна.
    min_price_warm_eur = Column(FLOAT)
    max_price_warm_eur = Column(FLOAT)
    active = Column(BOOLEAN, nullable=False, default=True)
    created_at = Column(DATETIME, nullable=False)
    # WBS людини (housing_wbs): порожньо — не важливо.
    wbs = Column(TEXT)
    # Місце (JSON, housing_area); порожньо — лише Потсдам.
    area = Column(TEXT)


class SchobaStatus(Base):
    __tablename__ = 'schoba_status'

    key = Column(TEXT, primary_key=True)
    last_checked_at = Column(DATETIME)
    last_status = Column(TEXT)
    last_error = Column(TEXT)
    listings_count = Column(INTEGER)


class SchobaDelivery(Base):
    __tablename__ = 'schoba_delivery'
    __table_args__ = (
        UniqueConstraint('filter_id', 'listing_key', name='uq_schoba_delivery_filter_listing'),
    )

    id = Column(INTEGER, primary_key=True)
    filter_id = Column(INTEGER, nullable=False, index=True)
    listing_key = Column(TEXT, nullable=False, index=True)
    sent_at = Column(DATETIME, nullable=False)


class RegiomaklerListing(Base):
    """Спільна стрічка ImmoTeam Potsdam + alpha Immobilien (плагін immomakler) —
    один і той самий Objekt-ID зустрічається на обох сайтах, тож зберігаємо
    по одному запису на listing_key, а не окремо для кожного сайту."""

    __tablename__ = 'regiomakler_listing'

    listing_key = Column(TEXT, primary_key=True)
    title = Column(TEXT, nullable=False)
    address = Column(TEXT)
    rooms = Column(FLOAT)
    area_m2 = Column(FLOAT)
    price_eur = Column(FLOAT)
    # Повна оренда (з комуналкою). Обидва джерела дають її на тій самій
    # сторінці, що й холодну, тож другого запиту це не коштує.
    price_warm_eur = Column(FLOAT)
    detail_url = Column(TEXT)
    source = Column(TEXT)
    first_seen_at = Column(DATETIME, nullable=False)
    last_seen_at = Column(DATETIME, nullable=False)
    is_active = Column(BOOLEAN, nullable=False, default=True)


class RegiomaklerFilter(Base):
    __tablename__ = 'regiomakler_filter'

    filter_id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    title = Column(TEXT, nullable=False)
    min_rooms = Column(FLOAT)
    max_rooms = Column(FLOAT)
    min_area_m2 = Column(FLOAT)
    max_area_m2 = Column(FLOAT)
    min_price_eur = Column(FLOAT)
    max_price_eur = Column(FLOAT)
    # Тепла оренда (з комуналкою) — друга межа ціни поруч із холодною.
    # Джерело застосовує ту, для якої в нього є число: у частини порталів
    # є обидві, у частини — лише одна.
    min_price_warm_eur = Column(FLOAT)
    max_price_warm_eur = Column(FLOAT)
    active = Column(BOOLEAN, nullable=False, default=True)
    created_at = Column(DATETIME, nullable=False)
    # WBS людини (housing_wbs): порожньо — не важливо.
    wbs = Column(TEXT)
    # Місце (JSON, housing_area); порожньо — лише Потсдам.
    area = Column(TEXT)


class RegiomaklerStatus(Base):
    __tablename__ = 'regiomakler_status'

    key = Column(TEXT, primary_key=True)
    last_checked_at = Column(DATETIME)
    last_status = Column(TEXT)
    last_error = Column(TEXT)
    listings_count = Column(INTEGER)


class RegiomaklerDelivery(Base):
    __tablename__ = 'regiomakler_delivery'
    __table_args__ = (
        UniqueConstraint('filter_id', 'listing_key', name='uq_regiomakler_delivery_filter_listing'),
    )

    id = Column(INTEGER, primary_key=True)
    filter_id = Column(INTEGER, nullable=False, index=True)
    listing_key = Column(TEXT, nullable=False, index=True)
    sent_at = Column(DATETIME, nullable=False)


class KleinanzeigenListing(Base):
    """Kleinanzeigen-оголошення: без районів, без Kalt/Warm-мітки на ціні.

    З 02.11.2026 (етап 2) — ще Берлін і Бранденбург: `region` — якою сторінкою
    знайдено (порожньо = «potsdam», усі старі записи); у місце фільтра
    квартира потрапляє за індексом з адреси (`housing_area`)."""

    __tablename__ = 'kleinanzeigen_listing'

    listing_key = Column(TEXT, primary_key=True)
    title = Column(TEXT, nullable=False)
    address = Column(TEXT)
    rooms = Column(FLOAT)
    area_m2 = Column(FLOAT)
    price_eur = Column(FLOAT)
    # Уся галерея оголошення, по одному URL на рядок. Забирається тим
    # самим запитом, що й повна ціна, тож зайвих походів на площадку
    # це не додає.
    gallery_urls = Column(TEXT)
    # Повна оренда з комуналкою — з сторінки самого оголошення:
    # каталог друкує лише холодну.
    price_warm_eur = Column(FLOAT)
    detail_url = Column(TEXT)
    cover_image_url = Column(TEXT)
    first_seen_at = Column(DATETIME, nullable=False)
    last_seen_at = Column(DATETIME, nullable=False)
    is_active = Column(BOOLEAN, nullable=False, default=True)
    region = Column(TEXT)


class KleinanzeigenFilter(Base):
    __tablename__ = 'kleinanzeigen_filter'

    filter_id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    title = Column(TEXT, nullable=False)
    min_rooms = Column(FLOAT)
    max_rooms = Column(FLOAT)
    min_area_m2 = Column(FLOAT)
    max_area_m2 = Column(FLOAT)
    min_price_eur = Column(FLOAT)
    max_price_eur = Column(FLOAT)
    # Тепла оренда (з комуналкою) — друга межа ціни поруч із холодною.
    # Джерело застосовує ту, для якої в нього є число: у частини порталів
    # є обидві, у частини — лише одна.
    min_price_warm_eur = Column(FLOAT)
    max_price_warm_eur = Column(FLOAT)
    active = Column(BOOLEAN, nullable=False, default=True)
    created_at = Column(DATETIME, nullable=False)
    # WBS людини (housing_wbs): порожньо — не важливо.
    wbs = Column(TEXT)
    # Місце (JSON, housing_area); порожньо — лише Потсдам.
    area = Column(TEXT)


class KleinanzeigenStatus(Base):
    __tablename__ = 'kleinanzeigen_status'

    key = Column(TEXT, primary_key=True)
    last_checked_at = Column(DATETIME)
    last_status = Column(TEXT)
    last_error = Column(TEXT)
    listings_count = Column(INTEGER)


class KleinanzeigenDelivery(Base):
    __tablename__ = 'kleinanzeigen_delivery'
    __table_args__ = (
        UniqueConstraint('filter_id', 'listing_key', name='uq_kleinanzeigen_delivery_filter_listing'),
    )

    id = Column(INTEGER, primary_key=True)
    filter_id = Column(INTEGER, nullable=False, index=True)
    listing_key = Column(TEXT, nullable=False, index=True)
    sent_at = Column(DATETIME, nullable=False)


class LocalsListing(Base):
    """locals®-квартири в Потсдамі: без районів, ціна — Kaltmiete."""

    __tablename__ = 'locals_listing'

    listing_key = Column(TEXT, primary_key=True)
    title = Column(TEXT, nullable=False)
    address = Column(TEXT)
    rooms = Column(FLOAT)
    area_m2 = Column(FLOAT)
    price_eur = Column(FLOAT)
    # Повна оренда з комуналкою — з сторінки самого оголошення:
    # каталог друкує лише холодну.
    price_warm_eur = Column(FLOAT)
    detail_url = Column(TEXT)
    cover_image_url = Column(TEXT)
    first_seen_at = Column(DATETIME, nullable=False)
    last_seen_at = Column(DATETIME, nullable=False)
    is_active = Column(BOOLEAN, nullable=False, default=True)


class LocalsFilter(Base):
    __tablename__ = 'locals_filter'

    filter_id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    title = Column(TEXT, nullable=False)
    min_rooms = Column(FLOAT)
    max_rooms = Column(FLOAT)
    min_area_m2 = Column(FLOAT)
    max_area_m2 = Column(FLOAT)
    min_price_eur = Column(FLOAT)
    max_price_eur = Column(FLOAT)
    # Тепла оренда (з комуналкою) — друга межа ціни поруч із холодною.
    # Джерело застосовує ту, для якої в нього є число: у частини порталів
    # є обидві, у частини — лише одна.
    min_price_warm_eur = Column(FLOAT)
    max_price_warm_eur = Column(FLOAT)
    active = Column(BOOLEAN, nullable=False, default=True)
    created_at = Column(DATETIME, nullable=False)
    # WBS людини (housing_wbs): порожньо — не важливо.
    wbs = Column(TEXT)
    # Місце (JSON, housing_area); порожньо — лише Потсдам.
    area = Column(TEXT)


class LocalsStatus(Base):
    __tablename__ = 'locals_status'

    key = Column(TEXT, primary_key=True)
    last_checked_at = Column(DATETIME)
    last_status = Column(TEXT)
    last_error = Column(TEXT)
    listings_count = Column(INTEGER)


class LocalsDelivery(Base):
    __tablename__ = 'locals_delivery'
    __table_args__ = (
        UniqueConstraint('filter_id', 'listing_key', name='uq_locals_delivery_filter_listing'),
    )

    id = Column(INTEGER, primary_key=True)
    filter_id = Column(INTEGER, nullable=False, index=True)
    listing_key = Column(TEXT, nullable=False, index=True)
    sent_at = Column(DATETIME, nullable=False)


class VonoviaListing(Base):
    """Квартири Vonovia: без районів, ціна в каталозі — Kaltmiete.

    Галерея приходить уже в каталозі (на відміну від locals®/Kleinanzeigen, де
    по фото треба йти на сторінку оголошення), тож `gallery_urls` заповнюється
    з першого ж обходу.
    """

    __tablename__ = 'vonovia_listing'

    listing_key = Column(TEXT, primary_key=True)
    title = Column(TEXT, nullable=False)
    address = Column(TEXT)
    rooms = Column(FLOAT)
    area_m2 = Column(FLOAT)
    price_eur = Column(FLOAT)
    # Повна оренда — зі сторінки самого оголошення: каталог друкує лише холодну.
    price_warm_eur = Column(FLOAT)
    gallery_urls = Column(TEXT)
    detail_url = Column(TEXT)
    cover_image_url = Column(TEXT)
    first_seen_at = Column(DATETIME, nullable=False)
    last_seen_at = Column(DATETIME, nullable=False)
    is_active = Column(BOOLEAN, nullable=False, default=True)
    # Місто пошуку (етап 4, 02.11.2026); порожньо — «potsdam», усі старі записи.
    region = Column(TEXT)


class VonoviaFilter(Base):
    __tablename__ = 'vonovia_filter'

    filter_id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    title = Column(TEXT, nullable=False)
    min_rooms = Column(FLOAT)
    max_rooms = Column(FLOAT)
    min_area_m2 = Column(FLOAT)
    max_area_m2 = Column(FLOAT)
    min_price_eur = Column(FLOAT)
    max_price_eur = Column(FLOAT)
    # Vonovia — одне з небагатьох джерел, де відомі обидві ціни, тож обидві
    # межі тут справді застосовуються.
    min_price_warm_eur = Column(FLOAT)
    max_price_warm_eur = Column(FLOAT)
    active = Column(BOOLEAN, nullable=False, default=True)
    created_at = Column(DATETIME, nullable=False)
    # WBS людини (housing_wbs): порожньо — не важливо.
    wbs = Column(TEXT)
    # Місце (JSON, housing_area); порожньо — лише Потсдам.
    area = Column(TEXT)


class VonoviaStatus(Base):
    __tablename__ = 'vonovia_status'

    key = Column(TEXT, primary_key=True)
    last_checked_at = Column(DATETIME)
    last_status = Column(TEXT)
    last_error = Column(TEXT)
    listings_count = Column(INTEGER)


class VonoviaDelivery(Base):
    __tablename__ = 'vonovia_delivery'
    __table_args__ = (
        UniqueConstraint('filter_id', 'listing_key', name='uq_vonovia_delivery_filter_listing'),
    )

    id = Column(INTEGER, primary_key=True)
    filter_id = Column(INTEGER, nullable=False, index=True)
    listing_key = Column(TEXT, nullable=False, index=True)
    sent_at = Column(DATETIME, nullable=False)


class InberlinListing(Base):
    """Квартири міських компаній Берліна з inberlinwohnen.de (етап 8, 02.11.2026).

    Обидві ціни відомі одразу: Kaltmiete і Gesamtmiete (з опаленням) — з
    картки «Wohnungsfinder». `wbs` — як на порталі («nicht erforderlich»,
    «WBS ab 160 erforderlich»); більшість цих квартир — соціальні.
    """

    __tablename__ = 'inberlin_listing'

    listing_key = Column(TEXT, primary_key=True)
    title = Column(TEXT, nullable=False)
    address = Column(TEXT)
    plz = Column(TEXT)
    company = Column(TEXT)
    wbs = Column(TEXT)
    available_from = Column(TEXT)
    rooms = Column(FLOAT)
    area_m2 = Column(FLOAT)
    price_eur = Column(FLOAT)
    price_warm_eur = Column(FLOAT)
    gallery_urls = Column(TEXT)
    detail_url = Column(TEXT)
    cover_image_url = Column(TEXT)
    first_seen_at = Column(DATETIME, nullable=False)
    last_seen_at = Column(DATETIME, nullable=False)
    is_active = Column(BOOLEAN, nullable=False, default=True)


class InberlinFilter(Base):
    __tablename__ = 'inberlin_filter'

    filter_id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    title = Column(TEXT, nullable=False)
    min_rooms = Column(FLOAT)
    max_rooms = Column(FLOAT)
    min_area_m2 = Column(FLOAT)
    max_area_m2 = Column(FLOAT)
    min_price_eur = Column(FLOAT)
    max_price_eur = Column(FLOAT)
    min_price_warm_eur = Column(FLOAT)
    max_price_warm_eur = Column(FLOAT)
    active = Column(BOOLEAN, nullable=False, default=True)
    created_at = Column(DATETIME, nullable=False)
    # WBS людини (housing_wbs): порожньо — не важливо.
    wbs = Column(TEXT)
    # Місце (JSON, housing_area); без місця (лише Потсдам) квартир звідси не буде.
    area = Column(TEXT)


class InberlinStatus(Base):
    __tablename__ = 'inberlin_status'

    key = Column(TEXT, primary_key=True)
    last_checked_at = Column(DATETIME)
    last_status = Column(TEXT)
    last_error = Column(TEXT)
    listings_count = Column(INTEGER)


class InberlinDelivery(Base):
    __tablename__ = 'inberlin_delivery'
    __table_args__ = (
        UniqueConstraint('filter_id', 'listing_key', name='uq_inberlin_delivery_filter_listing'),
    )

    id = Column(INTEGER, primary_key=True)
    filter_id = Column(INTEGER, nullable=False, index=True)
    listing_key = Column(TEXT, nullable=False, index=True)
    sent_at = Column(DATETIME, nullable=False)


class OhnemaklerListing(Base):
    """ohne-makler.net (етап 6, 02.11.2026): приватні оголошення без комісії.

    У картці лише Kaltmiete; у місце фільтра — за індексом."""

    __tablename__ = 'ohnemakler_listing'

    listing_key = Column(TEXT, primary_key=True)
    title = Column(TEXT, nullable=False)
    address = Column(TEXT)
    plz = Column(TEXT)
    # «berlin» або «brandenburg» — яким пошуком знайдено.
    region = Column(TEXT)
    rooms = Column(FLOAT)
    area_m2 = Column(FLOAT)
    price_eur = Column(FLOAT)
    price_warm_eur = Column(FLOAT)
    gallery_urls = Column(TEXT)
    detail_url = Column(TEXT)
    cover_image_url = Column(TEXT)
    first_seen_at = Column(DATETIME, nullable=False)
    last_seen_at = Column(DATETIME, nullable=False)
    is_active = Column(BOOLEAN, nullable=False, default=True)


class OhnemaklerFilter(Base):
    __tablename__ = 'ohnemakler_filter'

    filter_id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    title = Column(TEXT, nullable=False)
    min_rooms = Column(FLOAT)
    max_rooms = Column(FLOAT)
    min_area_m2 = Column(FLOAT)
    max_area_m2 = Column(FLOAT)
    min_price_eur = Column(FLOAT)
    max_price_eur = Column(FLOAT)
    min_price_warm_eur = Column(FLOAT)
    max_price_warm_eur = Column(FLOAT)
    active = Column(BOOLEAN, nullable=False, default=True)
    created_at = Column(DATETIME, nullable=False)
    # WBS людини (housing_wbs): порожньо — не важливо.
    wbs = Column(TEXT)
    # Місце (JSON, housing_area); без місця (лише Потсдам) квартир звідси не буде.
    area = Column(TEXT)


class OhnemaklerStatus(Base):
    __tablename__ = 'ohnemakler_status'

    key = Column(TEXT, primary_key=True)
    last_checked_at = Column(DATETIME)
    last_status = Column(TEXT)
    last_error = Column(TEXT)
    listings_count = Column(INTEGER)


class OhnemaklerDelivery(Base):
    __tablename__ = 'ohnemakler_delivery'
    __table_args__ = (
        UniqueConstraint('filter_id', 'listing_key', name='uq_ohnemakler_delivery_filter_listing'),
    )

    id = Column(INTEGER, primary_key=True)
    filter_id = Column(INTEGER, nullable=False, index=True)
    listing_key = Column(TEXT, nullable=False, index=True)
    sent_at = Column(DATETIME, nullable=False)


class CoopOfferLink(Base):
    """Посилання на сторінках пропозицій кооперативів Берліна (етап 9, 02.11.2026).

    Нове посилання стає `confirmed`, коли його видно другий обхід поспіль;
    `notified` — людям про нього вже написали (у базі першого обходу — одразу)."""

    __tablename__ = 'coop_offer_link'
    __table_args__ = (UniqueConstraint('coop_key', 'url', name='uq_coop_offer_link'),)

    id = Column(INTEGER, primary_key=True)
    coop_key = Column(TEXT, nullable=False, index=True)
    url = Column(TEXT, nullable=False)
    title = Column(TEXT)
    first_seen_at = Column(DATETIME, nullable=False)
    last_seen_at = Column(DATETIME, nullable=False)
    confirmed = Column(BOOLEAN, nullable=False, default=False)
    notified = Column(BOOLEAN, nullable=False, default=False)


class HousingWebToken(Base):
    """Одноразове посилання входу на сайт підписника (етап 10, 02.11.2026).

    У базі — лише SHA-256 токена: витік бази не дає входу."""

    __tablename__ = 'housing_web_token'

    token_hash = Column(TEXT, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    created_at = Column(DATETIME, nullable=False)
    expires_at = Column(DATETIME, nullable=False)
    used_at = Column(DATETIME)


class HousingLetterLog(Base):
    """Листи орендодавцям, які бот склав людині («✍️ Лист»), — для історії на сайті."""

    __tablename__ = 'housing_letter_log'

    id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    source = Column(TEXT, nullable=False)
    listing_key = Column(TEXT, nullable=False)
    title = Column(TEXT)
    url = Column(TEXT)
    letter = Column(TEXT)
    created_at = Column(DATETIME, nullable=False)


class HousingMappeProfile(Base):
    """«📁 Папка заявника» (25.11.2026): що людина відповіла для Mieterselbstauskunft
    (JSON; ключ є - питання було, навіть якщо відповідь порожня). Скани документів не зберігаємо."""

    __tablename__ = 'housing_mappe_profile'

    user_id = Column(INTEGER, primary_key=True)
    data = Column(TEXT, nullable=False)
    updated_at = Column(DATETIME)


class HousingMappeLog(Base):
    """Скільки папок бот склав людині — лише для денного ліміту; самих PDF не зберігаємо."""

    __tablename__ = 'housing_mappe_log'

    id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    source = Column(TEXT)
    listing_key = Column(TEXT)
    created_at = Column(DATETIME, nullable=False, index=True)


class ImmoscoutListing(Base):
    """Квартири ImmoScout24 — з API мобільного застосунку.

    Сайт закритий капчею AWS WAF (картинки «оберіть штори»), а застосунок
    отримує ту саму видачу звичайним JSON. Ціна в списку — Kaltmiete; повна
    оренда, район з повної адреси й галерея — з картки оголошення (`detail_fetched_at`).

    З 02.11.2026 — не лише Потсдам, а й Берлін і Бранденбург: `region` — яким
    пошуком знайдено (порожньо = «potsdam», усі старі записи), `plz` — індекс,
    за яким квартира потрапляє в місце фільтра (`housing_area`).
    """

    __tablename__ = 'immoscout_listing'

    listing_key = Column(TEXT, primary_key=True)
    title = Column(TEXT, nullable=False)
    address = Column(TEXT)
    district = Column(TEXT)
    rooms = Column(FLOAT)
    area_m2 = Column(FLOAT)
    price_eur = Column(FLOAT)
    price_warm_eur = Column(FLOAT)
    gallery_urls = Column(TEXT)
    detail_url = Column(TEXT)
    cover_image_url = Column(TEXT)
    # «Noch exklusiv für Suchen+»: до цього часу написати можуть лише Plus-учасники.
    plus_until = Column(TEXT)
    detail_fetched_at = Column(DATETIME)
    first_seen_at = Column(DATETIME, nullable=False)
    last_seen_at = Column(DATETIME, nullable=False)
    is_active = Column(BOOLEAN, nullable=False, default=True)
    plz = Column(TEXT)
    city = Column(TEXT)
    region = Column(TEXT)


class ImmoscoutFilter(Base):
    __tablename__ = 'immoscout_filter'

    filter_id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    title = Column(TEXT, nullable=False)
    # Через кому; порожньо — усі райони. Назви як у майстрі (Immowelt/ProPotsdam).
    districts = Column(TEXT)
    min_rooms = Column(FLOAT)
    max_rooms = Column(FLOAT)
    min_area_m2 = Column(FLOAT)
    max_area_m2 = Column(FLOAT)
    min_price_eur = Column(FLOAT)
    max_price_eur = Column(FLOAT)
    min_price_warm_eur = Column(FLOAT)
    max_price_warm_eur = Column(FLOAT)
    active = Column(BOOLEAN, nullable=False, default=True)
    created_at = Column(DATETIME, nullable=False)
    # WBS людини (housing_wbs): порожньо — не важливо.
    wbs = Column(TEXT)
    # Місце (JSON, див. housing_area); порожньо — лише Потсдам, як до 02.11.2026.
    area = Column(TEXT)


class ImmoscoutStatus(Base):
    __tablename__ = 'immoscout_status'

    key = Column(TEXT, primary_key=True)
    last_checked_at = Column(DATETIME)
    last_status = Column(TEXT)
    last_error = Column(TEXT)
    listings_count = Column(INTEGER)


class ImmoscoutDelivery(Base):
    __tablename__ = 'immoscout_delivery'
    __table_args__ = (
        UniqueConstraint('filter_id', 'listing_key', name='uq_immoscout_delivery_filter_listing'),
    )

    id = Column(INTEGER, primary_key=True)
    filter_id = Column(INTEGER, nullable=False, index=True)
    listing_key = Column(TEXT, nullable=False, index=True)
    sent_at = Column(DATETIME, nullable=False)


class CoopWatchdogStatus(Base):
    """Житлові кооперативи без жодного оголошення для парсингу (Gewoba, WBG 1903):
    замість повного скрейпера — лише стеження за текстом "немає вільного житла" на
    їхніх сторінках. `was_empty` фіксує попередній стан, щоб сповіщати адміна лише
    на переході "було порожньо → стало не порожньо", а не на кожному скані."""

    __tablename__ = 'coop_watchdog_status'

    key = Column(TEXT, primary_key=True)
    was_empty = Column(BOOLEAN)
    last_checked_at = Column(DATETIME)
    last_status = Column(TEXT)
    last_error = Column(TEXT)


class CoopWatchdogFilter(Base):
    """A person's "notify me about this cooperative" subscription.

    Not a real filter — the watchdog only knows empty vs. not-empty for the
    whole page (see CoopWatchdogStatus), no per-listing rooms/price/area to
    match against yet. This just tracks who wants the ping when a
    cooperative's page stops saying "no vacancies"; real per-listing
    filtering waits until there's an actual scraper for one of these."""

    __tablename__ = 'coop_watchdog_filter'
    __table_args__ = (
        UniqueConstraint('user_id', 'coop_key', name='uq_coop_watchdog_filter_user_coop'),
    )

    filter_id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    coop_key = Column(TEXT, nullable=False)
    title = Column(TEXT, nullable=False)
    active = Column(BOOLEAN, nullable=False, default=True)
    created_at = Column(DATETIME, nullable=False)


class UserSettings(Base):
    """Per-user bot preferences. Started as just the chosen UI language
    (uk/ru/de) — a dedicated table rather than reusing `User` (shared with
    message-archival/search/AI, and only lazily created on observed group
    messages) or `HousingAccessUser` (only exists for admin-granted housing
    users), since the language switcher must work for any bot user. Also
    doubles as the "known private-chat users" registry the admin broadcast
    (housing:broadcast) sends to: a row appears here for anyone who ever
    triggers a language lookup, which happens on basically every private
    screen — `news_subscribed` defaults to True so opt-in is automatic and
    users just opt back out via the notification-settings screen."""

    __tablename__ = 'user_settings'

    user_id = Column(INTEGER, primary_key=True)
    language = Column(TEXT, nullable=False, default='uk')
    news_subscribed = Column(BOOLEAN, nullable=False, default=True)
    updated_at = Column(DATETIME, nullable=False)
    # «🌙 Тиха ніч» - функція підписки, увімкнена за замовчуванням. Тут лише
    # явне «вимкнути» від платної людини (25.10.2026: Артем).
    quiet_night_off = Column(BOOLEAN, nullable=False, default=False)


class WebappUser(Base):
    """Хто дозволив боту писати йому (сервісне повідомлення `write_access_allowed` з Mini App каталогу, 27.11.2026).
    Окремо від user_settings.news_subscribed: то згода на новини, це — Telegram-дозвіл писати першим. Для майбутньої розсилки."""

    __tablename__ = 'webapp_user'

    user_id = Column(INTEGER, primary_key=True)
    write_ok = Column(BOOLEAN, nullable=False, default=True)
    source = Column(TEXT, nullable=True)       # write_access_allowed | web_app_data
    app_name = Column(TEXT, nullable=True)     # коротке ім'я Mini App, якщо Telegram його передав
    first_at = Column(DATETIME, nullable=False)
    updated_at = Column(DATETIME, nullable=False)


class KarlmarxListing(Base):
    """Wohnungsgenossenschaft "Karl Marx": без районів, ціна — Warmmiete
    (тепла оренда), а не Kaltmiete, як у решти маклерів."""

    __tablename__ = 'karlmarx_listing'

    listing_key = Column(TEXT, primary_key=True)
    title = Column(TEXT, nullable=False)
    address = Column(TEXT)
    rooms = Column(FLOAT)
    area_m2 = Column(FLOAT)
    price_eur = Column(FLOAT)
    # Картка друкує Warmmiete; холодна є лише всередині оголошення, тож
    # здебільшого порожня — доки її звідти не забираємо.
    price_warm_eur = Column(FLOAT)
    detail_url = Column(TEXT)
    cover_image_url = Column(TEXT)
    first_seen_at = Column(DATETIME, nullable=False)
    last_seen_at = Column(DATETIME, nullable=False)
    is_active = Column(BOOLEAN, nullable=False, default=True)


class KarlmarxFilter(Base):
    __tablename__ = 'karlmarx_filter'

    filter_id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    title = Column(TEXT, nullable=False)
    min_rooms = Column(FLOAT)
    max_rooms = Column(FLOAT)
    min_area_m2 = Column(FLOAT)
    max_area_m2 = Column(FLOAT)
    min_price_eur = Column(FLOAT)
    max_price_eur = Column(FLOAT)
    # Тепла оренда (з комуналкою) — друга межа ціни поруч із холодною.
    # Джерело застосовує ту, для якої в нього є число: у частини порталів
    # є обидві, у частини — лише одна.
    min_price_warm_eur = Column(FLOAT)
    max_price_warm_eur = Column(FLOAT)
    active = Column(BOOLEAN, nullable=False, default=True)
    created_at = Column(DATETIME, nullable=False)
    # WBS людини (housing_wbs): порожньо — не важливо.
    wbs = Column(TEXT)
    # Місце (JSON, housing_area); порожньо — лише Потсдам.
    area = Column(TEXT)


class KarlmarxStatus(Base):
    __tablename__ = 'karlmarx_status'

    key = Column(TEXT, primary_key=True)
    last_checked_at = Column(DATETIME)
    last_status = Column(TEXT)
    last_error = Column(TEXT)
    listings_count = Column(INTEGER)


class KarlmarxDelivery(Base):
    __tablename__ = 'karlmarx_delivery'
    __table_args__ = (
        UniqueConstraint('filter_id', 'listing_key', name='uq_karlmarx_delivery_filter_listing'),
    )

    id = Column(INTEGER, primary_key=True)
    filter_id = Column(INTEGER, nullable=False, index=True)
    listing_key = Column(TEXT, nullable=False, index=True)
    sent_at = Column(DATETIME, nullable=False)


class HousingDelivery(Base):
    """Immowelt-объявления, уже отправленные конкретному человеку.

    Сеть до Telegram на этой машине рвётся так, что ответ теряется уже после
    доставки сообщения. Отправитель видит ошибку и присылает то же объявление
    снова — без этой записи человек получал бы одну квартиру по несколько раз.
    """

    __tablename__ = 'housing_delivery'
    __table_args__ = (
        UniqueConstraint('user_id', 'listing_id', name='uq_housing_delivery_user_listing'),
    )

    id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    listing_id = Column(TEXT, nullable=False, index=True)
    sent_at = Column(DATETIME, nullable=False)


class HousingSendLog(Base):
    """Every flat actually sent to a person, from every source, kept for good.

    The per-source `*_delivery` tables can't answer "how many flats did this
    person get": they also hold the silent baseline written when a filter is
    created, and they are deleted together with the filter. This one is
    written only on a real send and never deleted.
    """

    __tablename__ = 'housing_send_log'

    id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    source = Column(TEXT, nullable=False)
    listing_key = Column(TEXT, nullable=False)
    filter_id = Column(INTEGER)
    # True when the person is on the free tier and got it after the delay.
    delayed = Column(BOOLEAN, nullable=False, default=False)
    sent_at = Column(DATETIME, nullable=False, index=True)
    # JSON with the flat's numbers as they were when sent (rooms, area,
    # prices, district). Landlords raise prices after publishing, so the
    # evening self-check must judge the send by these, not by today's row.
    snapshot = Column(TEXT)


class HousingPendingDelivery(Base):
    """Immowelt flats held back for a free-tier person until `due_at`.

    The other sources are polled by the bot itself and simply wait until a
    listing is old enough (see housing_tier.DeliveryGate). Immowelt is
    pushed in by check-Wohnung the moment it is found, so the bot has to
    keep the payload itself and send it later.
    """

    __tablename__ = 'housing_pending_delivery'
    __table_args__ = (
        UniqueConstraint('user_id', 'listing_id', name='uq_housing_pending_user_listing'),
    )

    id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    listing_id = Column(TEXT, nullable=False)
    payload = Column(TEXT, nullable=False)
    due_at = Column(DATETIME, nullable=False, index=True)
    attempts = Column(INTEGER, nullable=False, default=0)
    created_at = Column(DATETIME, nullable=False)


class HousingLetterProfile(Base):
    """What a subscriber told the bot once about themselves, for «✍️ Лист
    орендодавцю» - the German cover letter written per flat (housing_letter).
    Free text in any language; the letter itself is German."""

    __tablename__ = 'housing_letter_profile'

    user_id = Column(INTEGER, primary_key=True)
    full_name = Column(TEXT)
    household = Column(TEXT)
    income = Column(TEXT)
    move_in = Column(TEXT)
    contact = Column(TEXT)
    about = Column(TEXT)
    updated_at = Column(DATETIME)


class HousingLetterRef(Base):
    """Short number for a flat in the «✍️ Лист» deep link: a Telegram start
    parameter is at most 64 characters, listing keys can be longer."""

    __tablename__ = 'housing_letter_ref'
    __table_args__ = (
        UniqueConstraint('source', 'listing_key', name='uq_housing_letter_ref'),
    )

    id = Column(INTEGER, primary_key=True)
    source = Column(TEXT, nullable=False)
    listing_key = Column(TEXT, nullable=False)
    created_at = Column(DATETIME, nullable=False)


class HousingLinkRef(Base):
    """Our own redirect link for one flat sent to one person:
    <HOUSING_WEB_URL>/o/<token> -> `url` (the portal address saved here at
    send time, never taken from the request)."""

    __tablename__ = 'housing_link_ref'
    __table_args__ = (
        UniqueConstraint('user_id', 'source', 'listing_key', name='uq_housing_link_ref'),
    )

    id = Column(INTEGER, primary_key=True)
    token = Column(TEXT, nullable=False, unique=True, index=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    source = Column(TEXT, nullable=False)
    listing_key = Column(TEXT, nullable=False, index=True)
    url = Column(TEXT, nullable=False)
    created_at = Column(DATETIME, nullable=False)


class HousingLinkOpen(Base):
    """One visit of a /o/<token> link. Robots and link previews are written
    with is_human=False and never counted."""

    __tablename__ = 'housing_link_open'

    id = Column(INTEGER, primary_key=True)
    token = Column(TEXT, nullable=False, index=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    source = Column(TEXT, nullable=False)
    listing_key = Column(TEXT, nullable=False, index=True)
    opened_at = Column(DATETIME, nullable=False)
    is_human = Column(BOOLEAN, nullable=False, default=True)


class HousingApplication(Base):
    """«📋 Мої заявки»: a flat the person says they applied to. The flat's
    title/address/price/link are copied here, so the record outlives the
    listing. `hidden` rows stay (they still count in «подались»)."""

    __tablename__ = 'housing_application'
    __table_args__ = (
        UniqueConstraint('user_id', 'source', 'listing_key', name='uq_housing_application'),
    )

    id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    source = Column(TEXT, nullable=False)
    listing_key = Column(TEXT, nullable=False, index=True)
    title = Column(TEXT)
    address = Column(TEXT)
    price_text = Column(TEXT)
    url = Column(TEXT)
    status = Column(TEXT, nullable=False, default='applied')
    viewing_at = Column(DATETIME)
    remind_eve_sent = Column(BOOLEAN, nullable=False, default=False)
    remind_2h_sent = Column(BOOLEAN, nullable=False, default=False)
    hidden = Column(BOOLEAN, nullable=False, default=False)
    created_at = Column(DATETIME, nullable=False)
    updated_at = Column(DATETIME, nullable=False)


class HousingHeldMatch(Base):
    """A flat that matched a free-tier person's filter but is still waiting
    out the delay (or the night) - polled sources only, Immowelt keeps its
    own queue above. Removed when the flat goes out; if the flat disappears
    from the site first, housing_missed tells the person it was taken down
    while they waited, instead of it vanishing without a word."""

    __tablename__ = 'housing_held_match'
    __table_args__ = (
        UniqueConstraint('user_id', 'source', 'listing_key', name='uq_housing_held_user_listing'),
    )

    id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    source = Column(TEXT, nullable=False)
    listing_key = Column(TEXT, nullable=False)
    summary = Column(TEXT)
    held_at = Column(DATETIME, nullable=False)


class HousingUserJourney(Base):
    """One row per person who touched housing monitoring: the moments the
    one-off follow-ups hang off (the no-filter nudge, the two-week survey)
    and their Jobcenter household size if they gave one."""

    __tablename__ = 'housing_user_journey'

    user_id = Column(INTEGER, primary_key=True)
    first_menu_at = Column(DATETIME)
    first_filter_at = Column(DATETIME)
    no_filter_nudge_sent_at = Column(DATETIME)
    survey_sent_at = Column(DATETIME)
    survey_answer = Column(TEXT)
    jobcenter_household = Column(INTEGER)
    # Pressed "don't send statistics" under the weekly digest.
    digest_off = Column(BOOLEAN, nullable=False, default=False)
    # Last "your filter has been quiet for a week" message (housing_relax).
    quiet_nudge_at = Column(DATETIME)
    # Last "slightly over your cold-rent limit, but may fit" Kleinanzeigen flat.
    near_miss_at = Column(DATETIME)


class HousingSearch(Base):
    """Один фільтр житла так, як його бачить людина.

    Майстер заводить окремий запис у сховищі кожної площадки (Immowelt живе
    взагалі в іншому сервісі), і «Мої фільтри» показували дев'ять карток на
    один пошук. Тут — сам пошук: умови, як людина їх обрала, і перелік записів
    площадок, які під нього заведено. Редагування й видалення йдуть звідси.
    """

    __tablename__ = 'housing_search'

    search_id = Column(INTEGER, primary_key=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    # JSON: райони, кімнати, площа, холодна й повна оренда.
    criteria = Column(TEXT, nullable=False)
    # JSON: [[джерело, filter_id], ...] — записи площадок цього пошуку.
    members = Column(TEXT, nullable=False)
    # JSON: ключі кооперативів, на які підписує цей пошук.
    coops = Column(TEXT, nullable=False, default='[]')
    created_at = Column(DATETIME, nullable=False)


class HousingPayment(Base):
    """One «⚡ subscribe» attempt (27.10.2026, housing_payment): the person
    picks 1-6 months, sees the sum in hryvnias and the card, sends a receipt,
    and the admin approves or rejects it with one tap.

    status: awaiting_receipt -> sent -> approved | rejected (or cancelled).
    The amount and rate are frozen at the moment the months were picked, so
    the admin checks the receipt against what the person was actually shown.
    """

    __tablename__ = 'housing_payment'

    id = Column(INTEGER, primary_key=True, autoincrement=True)
    user_id = Column(INTEGER, nullable=False, index=True)
    display_name = Column(TEXT, nullable=False, default='')
    months = Column(INTEGER, nullable=False)
    amount_eur = Column(FLOAT, nullable=False)
    amount_uah = Column(INTEGER, nullable=False)
    eur_uah_rate = Column(FLOAT, nullable=False)
    status = Column(TEXT, nullable=False, default='awaiting_receipt')
    created_at = Column(DATETIME, nullable=False)
    receipt_at = Column(DATETIME)
    decided_at = Column(DATETIME)
    expires_at = Column(DATETIME)
    # До кінця якого дня діяли миттєві сповіщення, видані одразу після
    # квитанції, поки адмін перевіряє оплату. None - не видавались.
    provisional_until = Column(DATETIME)
    # Який пакет куплено: m1 / m3 / until_found («Поки не знайду житло»).
    # None - старі записи 1-6 місяців до пакетів (рахуються за months).
    package = Column(TEXT)
    # Тариф оплаты (bot / plus / max) при HOUSING_TIERS=1; None - старые пакеты.
    tier = Column(TEXT)


class SlowSearch(Base):
    """Пошук у чаті, що йшов довше за SLOW_SEARCH_FALLBACK_SECONDS.

    З 01.11.2026 адмін не отримує повідомлення на кожен такий пошук - вони
    збираються тут і приходять одним зведенням увечері (msg_ai).
    """

    __tablename__ = 'slow_search'

    id = Column(INTEGER, primary_key=True)
    query = Column(TEXT, nullable=False)
    # Скільки всього тривав пошук; None - ще йде або впав разом з ботом.
    seconds = Column(INTEGER)
    created_at = Column(DATETIME, nullable=False, index=True)


class HousingGuest(Base):
    """Второй аккаунт подписки тарифа «max» (подписка на двоих, housing_guest).

    Владелец создаёт приглашение (code), второй человек открывает ссылку start=gs<code>.
    status: invited -> active -> revoked. У владельца одно приглашение за раз."""

    __tablename__ = 'housing_guest'

    id = Column(INTEGER, primary_key=True, autoincrement=True)
    owner_id = Column(INTEGER, nullable=False, index=True)
    guest_id = Column(INTEGER, index=True)
    code = Column(TEXT, nullable=False, unique=True)
    status = Column(TEXT, nullable=False, default='invited')
    created_at = Column(DATETIME, nullable=False)
    accepted_at = Column(DATETIME)


class HousingFreeDaily(Base):
    """Когда бесплатному после конца бесплатной версии в последний раз отправили суточное сообщение
    «за сутки вышло N квартир» (одно в сутки, housing_free_daily)."""

    __tablename__ = 'housing_free_daily'

    user_id = Column(INTEGER, primary_key=True)
    last_sent_at = Column(DATETIME, nullable=False)


class HousingEndHint(Base):
    """Когда бесплатному до HOUSING_FREE_END в последний раз показали строку «с 1 января бесплатной
    версии не будет» (не чаще раза в 3 дня, housing_end_hint)."""

    __tablename__ = 'housing_end_hint'

    user_id = Column(INTEGER, primary_key=True)
    last_shown_at = Column(DATETIME, nullable=False)


Base.metadata.create_all(engine)


def _ensure_column(table_name: str, column_name: str, column_type: str) -> None:
    fairy = engine.raw_connection()
    try:
        dbapi_con = getattr(fairy, "driver_connection", None) or fairy.connection
        cur = dbapi_con.cursor()
        cols = [row[1] for row in cur.execute(f"PRAGMA table_info({table_name})").fetchall()]
        if column_name not in cols:
            cur.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}")
            dbapi_con.commit()
    finally:
        fairy.close()


_ensure_column('propotsdam_filter', 'min_total_rent_eur', 'FLOAT')
_ensure_column('user_settings', 'quiet_night_off', 'BOOLEAN NOT NULL DEFAULT 0')
_ensure_column('semmelhaack_listing', 'price_warm_eur', 'FLOAT')
_ensure_column('propotsdam_listing', 'price_eur', 'FLOAT')
_ensure_column('propotsdam_listing', 'nebenkosten_eur', 'FLOAT')
_ensure_column('propotsdam_listing', 'heizkosten_eur', 'FLOAT')
_ensure_column('propotsdam_filter', 'min_price_eur', 'FLOAT')
_ensure_column('propotsdam_filter', 'max_price_eur', 'FLOAT')
_ensure_column('semmelhaack_filter', 'min_price_warm_eur', 'FLOAT')
_ensure_column('semmelhaack_filter', 'max_price_warm_eur', 'FLOAT')
_ensure_column('schoba_filter', 'min_price_warm_eur', 'FLOAT')
_ensure_column('schoba_filter', 'max_price_warm_eur', 'FLOAT')
_ensure_column('regiomakler_filter', 'min_price_warm_eur', 'FLOAT')
_ensure_column('regiomakler_filter', 'max_price_warm_eur', 'FLOAT')
_ensure_column('kleinanzeigen_filter', 'min_price_warm_eur', 'FLOAT')
_ensure_column('kleinanzeigen_filter', 'max_price_warm_eur', 'FLOAT')
_ensure_column('locals_filter', 'min_price_warm_eur', 'FLOAT')
_ensure_column('locals_filter', 'max_price_warm_eur', 'FLOAT')
_ensure_column('karlmarx_filter', 'min_price_warm_eur', 'FLOAT')
_ensure_column('karlmarx_filter', 'max_price_warm_eur', 'FLOAT')
_ensure_column('regiomakler_listing', 'price_warm_eur', 'FLOAT')
_ensure_column('karlmarx_listing', 'price_warm_eur', 'FLOAT')
_ensure_column('schoba_listing', 'price_warm_eur', 'FLOAT')
_ensure_column('locals_listing', 'price_warm_eur', 'FLOAT')
_ensure_column('kleinanzeigen_listing', 'price_warm_eur', 'FLOAT')
_ensure_column('kleinanzeigen_listing', 'gallery_urls', 'TEXT')


# Тут була разова міграція 01.09.2026 (e2963b7): межу ціни Karl Marx з
# price_eur переносили в колонку повної оренди. Вона запускалась при кожному
# старті й будь-якому імпорті database, тож із 13.10.2026, коли фільтри Karl
# Marx знову зберігають і холодну межу (rent_bounds), перетворювала «до 640 €
# холодна» на «до 640 € повна». Старі записи вона давно перенесла — прибрано.
_ensure_column('kleinanzeigen_listing', 'cover_image_url', 'TEXT')
_ensure_column('locals_listing', 'cover_image_url', 'TEXT')
_ensure_column('karlmarx_listing', 'cover_image_url', 'TEXT')
_ensure_column('housing_access_user', 'expires_at', 'DATETIME')
_ensure_column('housing_access_user', 'expiry_notice_sent', 'BOOLEAN')
_ensure_column('housing_access_user', 'is_trial', 'BOOLEAN NOT NULL DEFAULT 0')
_ensure_column('housing_access_user', 'trial_grace_ends_at', 'DATETIME')
_ensure_column('equeue_status', 'last_admin_alert_at', 'DATETIME')
_ensure_column('equeue_status', 'last_stale_alert_at', 'DATETIME')
_ensure_column('user_settings', 'news_subscribed', 'BOOLEAN NOT NULL DEFAULT 1')
_ensure_column('housing_user_journey', 'digest_off', 'BOOLEAN NOT NULL DEFAULT 0')
_ensure_column('housing_user_journey', 'quiet_nudge_at', 'DATETIME')
_ensure_column('housing_user_journey', 'near_miss_at', 'DATETIME')
_ensure_column('econsul_state', 'token_reminded_for', 'DATETIME')
_ensure_column('econsul_state', 'login_id', 'TEXT')
_ensure_column('econsul_state', 'login_message_id', 'INTEGER')
_ensure_column('housing_payment', 'provisional_until', 'DATETIME')
_ensure_column('housing_payment', 'package', 'TEXT')
_ensure_column('housing_payment', 'tier', 'TEXT')
_ensure_column('housing_access_user', 'tier', 'TEXT')
_ensure_column('housing_access_user', 'tier_next', 'TEXT')
_ensure_column('housing_access_user', 'tier_switch_at', 'DATETIME')
_ensure_column('housing_send_log', 'snapshot', 'TEXT')
# Етап 1 «Берлін і Бранденбург» (02.11.2026): індекс і регіон квартири, місце фільтра.
_ensure_column('immoscout_listing', 'plz', 'TEXT')
_ensure_column('immoscout_listing', 'city', 'TEXT')
_ensure_column('immoscout_listing', 'region', 'TEXT')
_ensure_column('immoscout_filter', 'area', 'TEXT')
# Етап 2: місце в записах усіх площадок, регіон оголошень Kleinanzeigen.
_ensure_column('kleinanzeigen_filter', 'area', 'TEXT')
_ensure_column('semmelhaack_filter', 'area', 'TEXT')
_ensure_column('schoba_filter', 'area', 'TEXT')
_ensure_column('regiomakler_filter', 'area', 'TEXT')
_ensure_column('locals_filter', 'area', 'TEXT')
_ensure_column('karlmarx_filter', 'area', 'TEXT')
_ensure_column('vonovia_filter', 'area', 'TEXT')
_ensure_column('propotsdam_filter', 'area', 'TEXT')
_ensure_column('kleinanzeigen_listing', 'region', 'TEXT')
_ensure_column('vonovia_listing', 'region', 'TEXT')
# WBS у фільтрі (02.11.2026).
_ensure_column('kleinanzeigen_filter', 'wbs', 'TEXT')
_ensure_column('semmelhaack_filter', 'wbs', 'TEXT')
_ensure_column('schoba_filter', 'wbs', 'TEXT')
_ensure_column('regiomakler_filter', 'wbs', 'TEXT')
_ensure_column('locals_filter', 'wbs', 'TEXT')
_ensure_column('karlmarx_filter', 'wbs', 'TEXT')
_ensure_column('vonovia_filter', 'wbs', 'TEXT')
_ensure_column('propotsdam_filter', 'wbs', 'TEXT')
_ensure_column('immoscout_filter', 'wbs', 'TEXT')
_ensure_column('inberlin_filter', 'wbs', 'TEXT')

# Keyword search (msg_ai._search_keyword_ids) runs up to ~30 per-keyword
# `text_lower LIKE '%word%'` queries per user message, each filtered by
# from_chat and sorted by date. Without this index SQLite full-scans the
# whole message table and materializes a temp B-tree for every one of
# those queries, which under concurrent scheduler load was hanging the
# whole process (query pipeline and cron jobs share one StaticPool
# connection) for minutes at a time.
engine.execute('CREATE INDEX IF NOT EXISTS idx_message_chat_date ON message(from_chat, date)')



def _migrate_text_lower(retries=5, delay=1):
    """Add and backfill the text_lower column on existing databases.

    Backfill must happen in Python because SQLite's lower() cannot fold
    Cyrillic. Runs on every startup; the WHERE clause makes repeat runs cheap.
    Retries with delay to handle concurrent startup (robot.py + json_receive.py).
    """
    import time
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            fairy = engine.raw_connection()
            try:
                dbapi_con = getattr(fairy, "driver_connection", None) or fairy.connection
                dbapi_con.execute("PRAGMA busy_timeout=5000")
                cur = dbapi_con.cursor()
                cols = [row[1] for row in cur.execute("PRAGMA table_info(message)").fetchall()]
                if "text_lower" not in cols:
                    cur.execute("ALTER TABLE message ADD COLUMN text_lower TEXT")
                if "reply_to_msg_id" not in cols:
                    cur.execute("ALTER TABLE message ADD COLUMN reply_to_msg_id INTEGER")
                dbapi_con.create_function(
                    "py_lower", 1,
                    lambda s: s.lower() if isinstance(s, str) else s,
                )
                cur.execute(
                    "UPDATE message SET text_lower = py_lower(text) "
                    "WHERE text_lower IS NULL AND text IS NOT NULL AND text != ''"
                )
                dbapi_con.commit()
            finally:
                fairy.close()
            return
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(delay)
    raise RuntimeError(f"Migration failed after {retries} retries: {last_err}")


_migrate_text_lower()

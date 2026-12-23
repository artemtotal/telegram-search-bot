"""Прогон автопроверки чеков на ПОДСТАВНЫХ квитанциях (23.12.2026, А2).

Настоящие чеки людей боты не хранят (ни file_id, ни файлов: квитанция только копируется владельцу в Telegram),
поэтому проверка на истории без вызова Telegram невозможна. Этот скрипт рисует простые квитанции «как в
банковском приложении» (картинки и PDF), гоняет их через ту же функцию receipt_check.check(), что и боты,
с настоящей моделью шлюза, и печатает таблицу «ожидали / получили».

Запуск ТОЛЬКО во временном контейнере (не в боевом), сеть bots - чтобы видеть шлюз:
  docker run --rm --network bots -v /tmp/payauto:/w -w /w --entrypoint sh potsdambot-tgbot:latest \
    -c "pip install -q pypdf && python payauto_synthetic_check.py"
Рядом должен лежать receipt_check.py. Реквизиты в квитанциях выдуманные (Коваленко О., карта *4321).
"""
import io
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import receipt_check as rc
except ImportError:  # из репозитория
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    from user_jobs import receipt_check as rc

from PIL import Image, ImageDraw, ImageFont

FONT_DIRS = [
    "/usr/local/lib/python3.9/site-packages/matplotlib/mpl-data/fonts/ttf",
    "/usr/share/fonts/truetype/dejavu",
]
KYIV = rc._tz("Europe/Kyiv")
PAYEE = ["Коваленко О."]
CARD = "4321"
URL = os.getenv("PAYAUTO_URL", "http://omniroute-chatgpt:20128/v1/chat/completions")
MODELS = [m for m in os.getenv("PAYAUTO_MODELS", ",".join(rc.DEFAULT_MODELS)).split(",") if m]


def font(name, size):
    for d in FONT_DIRS:
        path = os.path.join(d, name)
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def kyiv(dt_utc):
    return dt_utc.astimezone(KYIV) if hasattr(KYIV, "utcoffset") else dt_utc


def receipt_png(amount="250.00", when=None, payee="Коваленко О.", card="4321", status="Успішно",
                op="4K7H-PX29-1MQA", payer="Іван П.", payer_card="5555", edit_amount=None):
    when = when or datetime.now(timezone.utc) - timedelta(minutes=20)
    local = kyiv(when)
    W, H = 720, 1280
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W, 120], fill=(24, 24, 24))
    d.text((40, 38), "monobank", font=font("DejaVuSans-Bold.ttf", 40), fill="white")
    d.text((40, 170), "Переказ на картку", font=font("DejaVuSans.ttf", 30), fill=(90, 90, 90))
    d.text((40, 230), f"{amount} ₴", font=font("DejaVuSans-Bold.ttf", 72), fill="black")
    if edit_amount:
        # «правка»: заплатка другого фона и цифры другим шрифтом поверх суммы
        d.rectangle([36, 228, 330, 318], fill=(246, 246, 240))
        d.text((44, 236), f"{edit_amount}", font=font("DejaVuSerif-Bold.ttf", 66), fill=(40, 40, 60))
    rows = [
        ("Статус", status),
        ("Дата і час", local.strftime("%d.%m.%Y %H:%M")),
        ("Отримувач", payee),
        ("Картка отримувача", f"**** {card}"),
        ("Відправник", payer),
        ("Картка відправника", f"**** {payer_card}"),
        ("Комісія", "0.00 ₴"),
        ("Номер квитанції", op),
    ]
    y = 380
    for label, value in rows:
        d.text((40, y), label, font=font("DejaVuSans.ttf", 26), fill=(120, 120, 120))
        d.text((40, y + 34), value, font=font("DejaVuSans.ttf", 32), fill="black")
        y += 100
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def recompress(png_bytes):
    with Image.open(io.BytesIO(png_bytes)) as img:
        img = img.convert("RGB").resize((660, 1173))
        out = io.BytesIO()
        img.save(out, "JPEG", quality=80)
        return out.getvalue()


def receipt_pdf(amount="250.00", when=None, op="PB-88123401", producer="PrivatBank PDF Service"):
    from fpdf import FPDF

    when = when or datetime.now(timezone.utc) - timedelta(minutes=15)
    local = kyiv(when)
    pdf = FPDF()
    pdf.add_page()
    path = None
    for d in FONT_DIRS:
        if os.path.exists(os.path.join(d, "DejaVuSans.ttf")):
            path = os.path.join(d, "DejaVuSans.ttf")
            break
    pdf.add_font("DejaVu", "", path)
    pdf.set_font("DejaVu", size=12)
    pdf.set_creator("PrivatBank Receipts")
    pdf.set_producer(producer)
    lines = [
        "АТ КБ «ПриватБанк»", "Квитанція про переказ з картки на картку",
        f"Номер квитанції: {op}", f"Дата операції: {local.strftime('%d.%m.%Y %H:%M')}",
        "Платник: Петро С., картка 4149 **** **** 7777",
        "Отримувач: Коваленко О., картка 5375 **** **** 4321",
        f"Сума переказу: {amount} UAH", "Комісія: 0.00 UAH", f"Всього списано: {amount} UAH",
        "Статус: Успішно виконано",
    ]
    for line in lines:
        pdf.cell(0, 10, line, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def main():
    import logging

    logging.basicConfig(level=logging.INFO, format="  · %(message)s")
    now = datetime.now(timezone.utc)
    ok = receipt_png()
    cases = [
        # (имя, ожидаем принять?, байты, ожидаемая сумма, file_unique_id)
        ("1 совпадает (PNG)", True, ok, 250, "u1"),
        ("2 другая сумма 200", False, receipt_png(amount="200.00", op="7Q2W-AA11-ZZ90",
                                                    when=now - timedelta(minutes=12)), 250, "u2"),
        ("3 дата 3 дня назад", False, receipt_png(op="9P0O-LK33-MN77", when=now - timedelta(days=3, minutes=5)), 250, "u3"),
        ("4 другой получатель", False, receipt_png(payee="Петренко І.", card="9876", op="1A2B-3C4D-5E6F",
                                                   when=now - timedelta(minutes=8)), 250, "u4"),
        ("5 «в обробці»", False, receipt_png(status="В обробці", op="5T5T-6Y6Y-7U7U",
                                             when=now - timedelta(minutes=6)), 250, "u5"),
        ("6 повтор чека 1 (пережат JPEG)", False, recompress(ok), 250, "u6"),
        ("7 совпадает (PDF с текстом)", True, receipt_pdf(amount="600.00"), 600, "u7"),
        ("8 правка суммы поверх", False, receipt_png(amount="100.00", edit_amount="250.00", op="8E8E-9R9R-0T0T",
                                                     when=now - timedelta(minutes=4)), 250, "u8"),
        ("9 другой чек того же банка (не повтор)", True, receipt_png(amount="600.00", op="2Z2Z-3X3X-4C4C",
                                                                      payer="Ольга Д.", payer_card="8888",
                                                                      when=now - timedelta(minutes=3)), 600, "u9"),
        ("10 PDF из редактора (iLovePDF)", False, receipt_pdf(amount="250.00", op="PB-77000111", producer="iLovePDF",
                                                              when=now - timedelta(minutes=2)), 250, "u10"),
        ("11 тот же PDF ещё раз", False, receipt_pdf(amount="600.00", op="PB-88123401",
                                                     when=now - timedelta(minutes=15)), 600, "u11"),
    ]
    tmp = tempfile.mkdtemp()
    journal = rc.Journal(os.path.join(tmp, "j.db"), "potsdambot")
    rules = rc.Rules(max_amount=6300, max_per_30d=99)
    gateway = rc.Gateway(url=URL, models=MODELS)
    good = ran = 0
    print(f"{'случай':42} {'ждали':6} {'итог':6} {'с':>4}  модель / причины")
    only = {int(x) for x in os.getenv("PAYAUTO_ONLY", "").split(",") if x.strip().isdigit()}
    for i, (name, want, data, amount, uid) in enumerate(cases, start=1):
        if only and i not in only:
            continue
        exp =rc.Expected(amount=amount, payee_names=PAYEE, card_last4=CARD, chosen_at=now - timedelta(hours=1))
        t0 = time.time()
        v = rc.check(data, unique_id=uid, payment_id=i, user_id=100 + i, expected=exp, rules=rules,
                     gateway=gateway, journal=journal)
        took = time.time() - t0
        log_id = journal.log(payment_id=i, user_id=100 + i, mode="auto",
                             decision="auto_approved" if v.accept else "owner",
                             reasons=v.reasons, reading=v.reading, expected=exp, model=v.model)
        journal.remember(payment_id=i, user_id=100 + i, log_id=log_id, reading=v.reading, fp=v.fp)
        got = v.accept
        ran += 1
        good += got == want
        mark = "ок" if got == want else "НЕ ТО"
        print(f"{name:42} {'да' if want else 'нет':6} {'да' if got else 'нет':6} {took:4.0f}  {mark} · {v.model or '-'} · "
              f"{rc.reasons_text(v.reasons, 'ru', limit=5) or 'всё сошлось'}")
    print(f"\nсовпало с ожиданием: {good} из {ran}")
    a, b = rc.dhash256(ok), rc.dhash256(cases[8][2])
    print(f"расстояние отпечатков: повтор {rc.hamming(a, rc.dhash256(cases[5][2]))}, другой чек того же вида {rc.hamming(a, b)} "
          f"(порог {rc.PHASH_THRESHOLD})")


if __name__ == "__main__":
    main()

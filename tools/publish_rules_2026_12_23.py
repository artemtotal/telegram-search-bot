"""23.12.2026: правила чату «Потсдам» на telegra.ph — точкова правка тієї самої сторінки (посилання не змінюється).

Що міняє (рішення власника 23.12: «по барахолці раз на 2 тижні», «усі платять лише через бота»):
  * у «Корисне в чаті» платна реклама — лише через @AdvertisingPotsdam_bot;
  * 1.2 — замість старих цін (3 € / 2,5 €) «актуальні ціни й пакети — у боті»: ціни живуть у боті й міняються там;
  * 1.5 — платну рекламу розміщують і оплачують лише через бота;
  * новий пункт 4.3 «Барахолка»: те саме безкоштовне оголошення не частіше ніж раз на два тижні.
Усе інше на сторінці залишається дослівно: скрипт бере НИНІШНІЙ вміст сторінки й міняє лише ці вузли,
а якщо текст сторінки не той, якого чекає, — нічого не відправляє.

Запуск на хості VPS (не в бойовому контейнері; потрібен лише python3, без сторонніх пакетів):
    python3 publish_rules_2026_12_23.py --dry                 # що буде відправлено + різниця з нинішньою сторінкою
    python3 publish_rules_2026_12_23.py --apply               # копія нинішньої сторінки поруч із токеном, потім editPage
    python3 publish_rules_2026_12_23.py --restore <копія.json> # повернути сторінку з копії
Токен Telegraph читається з файла (за замовчуванням том бота tgbot: telegraph.json) і ніде не друкується.
--dry токена не потребує: сторінку читає відкритим методом getPage.
"""
import argparse
import difflib
import json
import os
import sys
import time
import urllib.parse
import urllib.request

API = "https://api.telegra.ph/"
DEFAULT_PATH = "Pravila-chatu-Potsdam-11-07"
TOKEN_FILES = (
    "/var/lib/docker/volumes/tgbot_tgbot_data/_data/telegraph.json",  # хост VPS: том tgbot (/app/config)
    "/app/config/telegraph.json",                                    # усередині контейнера з цим томом
)
ADBOT = "https://t.me/AdvertisingPotsdam_bot"
ALLOWED_ATTRS = ("href", "src")


# ---------------------------------------------------------------- Telegraph

def api(method, **params):
    data = urllib.parse.urlencode(
        {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v) for k, v in params.items()}).encode()
    with urllib.request.urlopen(urllib.request.Request(API + method, data=data), timeout=30) as resp:
        r = json.load(resp)
    if not r.get("ok"):
        raise SystemExit(f"telegraph {method}: {r.get('error')}")
    return r["result"]


def get_page(path):
    url = API + "getPage/" + urllib.parse.quote(path) + "?return_content=true"
    with urllib.request.urlopen(url, timeout=30) as resp:
        r = json.load(resp)
    if not r.get("ok"):
        raise SystemExit(f"telegraph getPage: {r.get('error')}")
    return r["result"]


def read_token(token_file):
    files = [token_file] if token_file else [f for f in TOKEN_FILES if os.path.exists(f)]
    if not files:
        raise SystemExit("немає файла telegraph.json (вкажіть --token-file)")
    with open(files[0], encoding="utf-8") as fh:
        st = json.load(fh)
    if not st.get("token"):
        raise SystemExit(f"у {files[0]} немає token")
    return st, files[0]


# ---------------------------------------------------------------- вузли

def a(text, href):
    return {"tag": "a", "attrs": {"href": href}, "children": [text]}


def sanitize(node):
    """Те, що можна відправити назад у Telegraph: getPage додає id до заголовків і target до посилань."""
    if isinstance(node, str):
        return node
    out = {"tag": node["tag"]}
    attrs = {k: v for k, v in (node.get("attrs") or {}).items() if k in ALLOWED_ATTRS}
    if attrs:
        out["attrs"] = attrs
    if node.get("children"):
        out["children"] = [sanitize(c) for c in node["children"]]
    return out


def norm(node):
    """Для порівняння: strong == b, лише href/src."""
    if isinstance(node, str):
        return node
    out = sanitize(node)
    out["tag"] = {"strong": "b", "em": "i"}.get(out["tag"], out["tag"])
    if out.get("children"):
        out["children"] = [norm(c) for c in out["children"]]
    return out


def text_of(node):
    if isinstance(node, str):
        return node
    return "".join(text_of(c) for c in node.get("children") or [])


def li_text(node):
    return text_of(node).strip()


def links_of(node):
    if isinstance(node, str):
        return []
    found = [node["attrs"]["href"]] if node.get("tag") == "a" and (node.get("attrs") or {}).get("href") else []
    for c in node.get("children") or []:
        found += links_of(c)
    return found


# ---------------------------------------------------------------- нові пункти

# «Платна»: безкоштовна реклама благодійних і волонтерських організацій (п. 1.4) іде в чат без бота.
NEW_USEFUL = ["📢 Платна реклама в чаті — лише через ", a("@AdvertisingPotsdam_bot", ADBOT), " (див. п. 1)."]
NEW_1_2 = ["1.2 З 1 червня безкоштовна реклама в нашому чаті більше не доступна. Актуальні ціни й пакети — у ",
           a("@AdvertisingPotsdam_bot", ADBOT), "."]
NEW_1_5 = ["1.5 Платну рекламу розміщують і оплачують лише через бота ", a("@AdvertisingPotsdam_bot", ADBOT),
           ". Реклама, яка не була погоджена з адмінами чату, видаляється."]
NEW_4_3 = ["4.3 Тема «Барахолка» — для приватних оголошень: продам свої речі, віддам, шукаю. Це безкоштовно, але одне й те "
           "саме оголошення можна публікувати не частіше ніж раз на два тижні. Частіше, а також бізнес і послуги — лише "
           "платно через ", a("@AdvertisingPotsdam_bot", ADBOT), " (для продажу своїх речей там є пакет «Продавець на місяць»). "
           "Бот може нагадати про це правило; якщо він помилився, натисніть кнопку під його нагадуванням."]

# Старий текст, який міняємо. Ніки людей тут не пишемо: пункт впізнаємо за початком, кінцем і посиланням на бота.
OLD_USEFUL = ("📢 Реклама в чаті — через ", " (див. п. 1).")
OLD_1_2 = ("1.2 З 1 червня безкоштовна реклама в нашому чаті більше не доступна. Вартість одного поста — 3 євро. "
           "При покупці комплексного пакета від 10 постів вартість одного поста — 2,5 євро.")
OLD_1_5 = ("1.5 Щодо розміщення реклами звертайтесь до ", ". Реклама, яка не була погоджена з адмінами чату, видаляється.")
ANCHOR_4_2 = "4.2 Тема «Болталка»"


class PageChanged(Exception):
    pass


def _li(children):
    return {"tag": "li", "children": list(children)}


def _find_li(content, pred):
    hits = []
    for i, node in enumerate(content):
        if isinstance(node, dict) and node.get("tag") in ("ul", "ol"):
            for j, li in enumerate(node.get("children") or []):
                if isinstance(li, dict) and li.get("tag") == "li" and pred(li):
                    hits.append((i, j))
    return hits


def _one(hits, what):
    if len(hits) != 1:
        raise PageChanged(f"{what}: знайдено {len(hits)} разів, чекали 1")
    return hits[0]


def patch(content):
    """Повертає (новий вміст, список змін). Без змін, якщо сторінку вже оновлено. PageChanged, якщо текст не той."""
    new = [sanitize(n) for n in content]
    done = []
    new_texts = {li_text(_li(x)) for x in (NEW_USEFUL, NEW_1_2, NEW_1_5, NEW_4_3)}
    have = {li_text(li) for li in (li for n in new if isinstance(n, dict) and n.get("tag") in ("ul", "ol")
                                   for li in n.get("children") or [] if isinstance(li, dict))}
    if new_texts <= have:
        return new, []

    def replace(pred, children, what):
        i, j = _one(_find_li(new, pred), what)
        new[i]["children"][j] = _li(children)
        done.append(what)

    replace(lambda li: li_text(li).startswith(OLD_USEFUL[0].strip()) and li_text(li).endswith(OLD_USEFUL[1])
            and ADBOT in links_of(li), NEW_USEFUL, "Корисне: реклама")
    replace(lambda li: li_text(li) == OLD_1_2, NEW_1_2, "1.2 ціни")
    replace(lambda li: li_text(li).startswith(OLD_1_5[0]) and li_text(li).endswith(OLD_1_5[1])
            and ADBOT in links_of(li), NEW_1_5, "1.5 оплата")
    i, j = _one(_find_li(new, lambda li: li_text(li).startswith(ANCHOR_4_2)), "4.2 Болталка")
    if any(li_text(li).startswith("4.3") for li in new[i]["children"]):
        raise PageChanged("пункт 4.3 уже є — перевірте сторінку вручну")
    new[i]["children"].insert(j + 1, _li(NEW_4_3))
    done.append("4.3 Барахолка")
    return new, done


# ---------------------------------------------------------------- показ

def render(content):
    """Сторінка рядками: заголовок, абзац, пункт списку — кожен в один рядок."""
    lines = []
    for node in content:
        if isinstance(node, str):
            lines.append(node)
        elif node.get("tag") in ("ul", "ol"):
            lines += ["• " + li_text(li) for li in node.get("children") or [] if isinstance(li, dict)]
        elif node.get("tag") in ("h3", "h4"):
            lines.append("## " + text_of(node))
        else:
            lines.append(text_of(node))
    return lines


def diff(old, new):
    return list(difflib.unified_diff(render(old), render(new), "зараз", "буде", n=0, lineterm=""))


def same(x, y):
    return [norm(n) for n in x] == [norm(n) for n in y]


# ---------------------------------------------------------------- дії

def edit(st, page, content):
    params = dict(access_token=st["token"], path=page["path"], title=page["title"], content=content, return_content="false")
    for k in ("author_name", "author_url"):
        if page.get(k):
            params[k] = page[k]
    return api("editPage", **params)


def verify(path, expected):
    time.sleep(1)
    live = get_page(path)
    if not same(live["content"], expected):
        print("ПОМИЛКА: сторінка після правки не збігається з очікуваною:")
        print("\n".join(diff(expected, live["content"])))
        return False
    print("OK: сторінка збігається з очікуваною:", live["url"])
    return True


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry", action="store_true", help="показати, що буде відправлено, і різницю; нічого не міняє")
    mode.add_argument("--apply", action="store_true", help="зберегти копію нинішньої сторінки й відправити editPage")
    mode.add_argument("--restore", metavar="FILE", help="повернути сторінку з копії, яку зробив --apply")
    ap.add_argument("--path", default=None, help=f"сторінка Telegraph (за замовчуванням з telegraph.json або {DEFAULT_PATH})")
    ap.add_argument("--token-file", default=None, help="telegraph.json з токеном (за замовчуванням том бота tgbot)")
    ap.add_argument("--backup-dir", default=None, help="куди класти копію (за замовчуванням поруч із telegraph.json)")
    ap.add_argument("--from-json", default=None, help="для перевірки без мережі: збережена відповідь getPage")
    ap.add_argument("--full", action="store_true", help="у --dry показати весь новий текст сторінки")
    args = ap.parse_args(argv)

    if args.restore:
        st, tfile = read_token(args.token_file)
        with open(args.restore, encoding="utf-8") as fh:
            saved = json.load(fh)
        saved = saved.get("result", saved)  # приймає й збережену відповідь getPage цілком ({"ok":…, "result":…})
        page = {k: saved.get(k) for k in ("path", "title", "author_name", "author_url")}
        page["path"] = args.path or page["path"] or st.get("path") or DEFAULT_PATH
        content = [sanitize(n) for n in saved["content"]]
        now = get_page(page["path"])
        print("\n".join(diff(now["content"], content)) or "(сторінка вже така, як у копії)")
        edit(st, page, content)
        return 0 if verify(page["path"], content) else 1

    if args.from_json:
        with open(args.from_json, encoding="utf-8") as fh:
            page = json.load(fh)
        page = page.get("result", page)
        st, tfile = {}, None
    else:
        st, tfile = read_token(args.token_file) if args.apply else ({}, None)
        path = args.path or st.get("path") or DEFAULT_PATH
        page = get_page(path)

    try:
        new, done = patch(page["content"])
    except PageChanged as exc:
        print("СТОП: текст сторінки не той, якого чекали —", exc)
        print("Нічого не відправлено. Порівняйте сторінку з копією «як було» й оновіть скрипт.")
        return 2

    if not done:
        print("Сторінку вже оновлено, змін немає:", page.get("url"))
        return 0
    print("Сторінка:", page.get("url"), "| заголовок:", page.get("title"))
    print("Зміни:", ", ".join(done))
    print("\n".join(diff(page["content"], new)))
    if args.full:
        print("\n----- новий текст сторінки -----")
        print("\n".join(render(new)))

    if args.dry or args.from_json:
        print("\n(--dry: нічого не відправлено)")
        return 0

    backup_dir = args.backup_dir or os.path.dirname(os.path.abspath(tfile))
    backup = os.path.join(backup_dir, "rules_page.bak-" + time.strftime("%Y%m%d-%H%M%S") + ".json")
    saved = {k: page.get(k) for k in ("path", "url", "title", "author_name", "author_url")}
    saved.update(saved_at=time.strftime("%Y-%m-%d %H:%M:%S %z"), content=page["content"])
    with open(backup, "w", encoding="utf-8") as fh:
        json.dump(saved, fh, ensure_ascii=False, indent=1)
    print("Копія нинішньої сторінки:", backup)
    print("Відкат: python3", os.path.basename(__file__), "--restore", backup)
    edit(st, page, new)
    return 0 if verify(page["path"], new) else 1


if __name__ == "__main__":
    sys.exit(main())

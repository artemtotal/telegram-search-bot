# coding: utf-8
"""Minimal per-user i18n: keyed JSON translation files (translations/<lang>.json),
resolved per-request via t(key, lang). Ukrainian is the source of truth — a
missing key/lang falls back to it rather than raising, so a translation gap
shows up as Ukrainian text (or the raw key, as a last resort) instead of a
crashed handler. See tests/test_i18n.py for the coverage guarantee that keeps
ru/de from silently drifting out of sync with uk.
"""

import glob
import json
import os

from user_jobs import user_settings_store

SUPPORTED_LANGS = ("uk", "ru", "de")
DEFAULT_LANG = "uk"
LANG_LABELS = {"uk": "🇺🇦 Українська", "ru": "🇷🇺 Русский", "de": "🇩🇪 Deutsch"}

_TRANSLATIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "translations")


def _load_translations():
    translations = {}
    for lang in SUPPORTED_LANGS:
        path = os.path.join(_TRANSLATIONS_DIR, f"{lang}.json")
        with open(path, "r", encoding="utf-8") as fh:
            translations[lang] = json.load(fh)
        # Додаткові файли функцій: translations/<функція>.<lang>.json (pay.uk.json
        # тощо) - щоб нові рядки не жили в одному файлі з усіма й не конфліктували.
        for extra in sorted(glob.glob(os.path.join(_TRANSLATIONS_DIR, f"*.{lang}.json"))):
            with open(extra, "r", encoding="utf-8") as fh:
                translations[lang].update(json.load(fh))
    return translations


_TRANSLATIONS = _load_translations()


def get_lang(user_id: int) -> str:
    lang = user_settings_store.get_language(user_id)
    return lang if lang in SUPPORTED_LANGS else DEFAULT_LANG


def _free_ended() -> bool:
    try:
        from user_jobs import housing_tiers

        return housing_tiers.free_over()
    except Exception:  # noqa: BLE001 - перевод не должен падать из-за тарифов
        return False


def t(key: str, lang: str = DEFAULT_LANG, **kwargs) -> str:
    # HOUSING_TIERS=1 после HOUSING_FREE_END: у строки про бесплатную версию есть вариант «<ключ>.ended»
    # (translations/tiers.*.json), он подменяет её сам, во всех местах вызова сразу.
    if (key + ".ended") in _TRANSLATIONS[DEFAULT_LANG] and _free_ended():
        key = key + ".ended"
    table = _TRANSLATIONS.get(lang) or _TRANSLATIONS[DEFAULT_LANG]
    text = table.get(key) or _TRANSLATIONS[DEFAULT_LANG].get(key) or f"[[{key}]]"
    if kwargs:
        try:
            return text.format(**kwargs)
        except (KeyError, IndexError):
            return text
    return text

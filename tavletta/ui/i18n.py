"""Translation helpers: the catalogue, plurals, lists, RTL and documentation links."""

from __future__ import annotations

import contextlib
import gettext
import sys
from collections.abc import Iterable, Iterator
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path


def _locale_dir() -> Path:
    """Translations: <prefix>/share/locale (pip, install.sh, Flatpak) or a checkout's tavletta/locale."""
    for candidate in (
        Path(__file__).parent.parent / "locale",
        Path(sys.prefix) / "share" / "locale",
        Path("/app/share/locale"),
    ):
        if any(candidate.glob("*/LC_MESSAGES/tavletta.mo")):
            return candidate
    return Path(__file__).parent.parent / "locale"


LOCALE_DIR = _locale_dir()
TRANSLATION = gettext.translation("tavletta", LOCALE_DIR, fallback=True)
# the server answers each request in the language it asks for (see
# language()); everywhere else this stays None: the system language
_ACTIVE: ContextVar[gettext.NullTranslations | None] = ContextVar("translation", default=None)


def _catalog():
    return _ACTIVE.get() or TRANSLATION


def _(message: str) -> str:
    return _catalog().gettext(message)


def N_(message: str) -> str:  # noqa: N802 (the gettext name)
    """A text marked for xgettext (--keyword=N_) where it is defined, and
    translated with _() where it is used."""
    return message


def pgettext(context: str, message: str) -> str:
    """A translation with context, for words with several meanings ("May")."""
    return _catalog().pgettext(context, message)


def ngettext(singular: str, plural: str, n: int) -> str:
    """The form for the number n: languages have one to six of them."""
    return _catalog().ngettext(singular, plural, n)


def _quality(params: str) -> float:
    """The weight of a language range: "q=0.8" -> 0.8, none -> 1."""
    params = params.strip()
    if not params.startswith("q="):
        return 1.0
    try:
        return float(params[2:])
    except ValueError:
        return 0.0


def accepted_languages(header: str) -> list[str]:
    """The languages of an HTTP Accept-Language header as gettext names
    ("de-CH;q=0.9" -> "de_CH"), the preferred first. English is the
    language of the texts themselves: the list ends there, so "en, de"
    gives English and not the German catalog that exists."""
    ranked = []
    for position, part in enumerate(header.split(",")[:20]):
        tag, _sep, params = part.strip().partition(";")
        tag, quality = tag.strip(), _quality(params)
        if tag and tag != "*" and quality > 0 and tag.replace("-", "").isalnum():
            ranked.append((-quality, position, tag.split("-")))
    languages = []
    for *_order, parts in sorted(ranked):
        if parts[0].lower() == "en":
            break
        region = [p.upper() for p in parts[1:] if len(p) == 2][:1]
        languages.append("_".join([parts[0].lower()] + region))
    return languages


@lru_cache(maxsize=64)
def translation_for(languages: tuple[str, ...]) -> gettext.NullTranslations:
    """The catalog for the first of these languages there is one for."""
    if not languages:
        return gettext.NullTranslations()
    return gettext.translation("tavletta", LOCALE_DIR, languages=list(languages), fallback=True)


@contextlib.contextmanager
def language(header: str | None) -> Iterator[None]:
    """Translate into the languages of an Accept-Language header while
    the block runs, in this thread only; None: the system language."""
    if header is None:
        yield
        return
    token = _ACTIVE.set(translation_for(tuple(accepted_languages(header))))
    try:
        yield
    finally:
        _ACTIVE.reset(token)


RTL_LANGUAGES = {"ar", "he", "fa", "ur"}


def _language(translation) -> str:
    """The catalog's language without region: "pt" for "pt_BR"; "" if unknown."""
    language = translation.info().get("language", "") if hasattr(translation, "info") else ""
    return language.split("_")[0].split("-")[0].lower()


def translation_is_rtl(translation=TRANSLATION) -> bool:
    """True if the loaded catalog is a right-to-left language. GTK only takes
    the direction from the system locale, not from LANGUAGE."""
    return _language(translation) in RTL_LANGUAGES


def isolate(text: str) -> str:
    """Wrap left-to-right content (links, codes) so it stays intact in RTL text."""
    return "\u2068" + text + "\u2069"


def plain(text: str) -> str:
    """Without the marks of isolate(): a terminal may show them as boxes."""
    return text.replace("\u2068", "").replace("\u2069", "")


def list_text(items: Iterable[object]) -> str:
    """Names or numbers as a list: "1, 2, 5". Each keeps its own direction,
    the order of the list is the text's (right to left in Arabic)."""
    # translators: between the items of a list, e.g. "1, 2, 5"
    return pgettext("list separator", ", ").join(isolate(str(item)) for item in items)


DOCS_URL = "https://tavletta.joshuahirsig.xyz"
# languages of the documentation, one directory each on the website: English
# and every catalog in site/po (the installed package has no site/po; a test
# keeps both in step)
DOCS_LANGUAGES = frozenset(
    {
        "en",
        "ar",
        "de",
        "es",
        "et",
        "fi",
        "fr",
        "hi",
        "hu",
        "id",
        "it",
        "ja",
        "ko",
        "ms",
        "nl",
        "pl",
        "pt",
        "pt_BR",
        "ru",
        "sv",
        "th",
        "tr",
        "uk",
        "vi",
        "zh_CN",
        "zh_HK",
        "zh_TW",
    }
)
# languages, regions and scripts that read the documentation of another one
_DOCS_ALIASES = {
    "zh": "zh_CN",
    "zh_SG": "zh_CN",
    "zh_MO": "zh_HK",
    "zh_Hans": "zh_CN",
    "zh_Hant": "zh_TW",
}


def docs_language(language: str) -> str:
    """The documentation's language for a gettext or BCP 47 language name:
    the one of the region ("pt_BR", "zh_TW") if there is one, else of the
    script without a region ("zh-Hant" -> "zh_TW"), then the language
    ("de_CH" -> "de", "pt_PT" -> "pt"), English otherwise."""
    base, *rest = language.split(".")[0].split("@")[0].replace("-", "_").split("_")
    base = base.lower()
    region = [part.upper() for part in rest if len(part) == 2][:1]
    script = [part.title() for part in rest if len(part) == 4 and part.isalpha()][:1]
    regional = "_".join([base] + (region or script))
    for name in (regional, base):
        name = _DOCS_ALIASES.get(name, name)
        if name in DOCS_LANGUAGES:
            return name
    return "en"


def docs_url(translation=TRANSLATION) -> str:
    """The documentation in the interface language, English otherwise."""
    language = translation.info().get("language", "") if hasattr(translation, "info") else ""
    return "%s/%s/" % (DOCS_URL, docs_language(language))


def month_year(month: int, year: int) -> str:
    # translators: a month and a year, e.g. "May 2018"; reorder as your language needs
    return _("%(month)s %(year)d") % {"month": month_name(month), "year": year}


def month_name(month: int) -> str:
    return (
        pgettext("month name", "January"),
        pgettext("month name", "February"),
        pgettext("month name", "March"),
        pgettext("month name", "April"),
        pgettext("month name", "May"),
        pgettext("month name", "June"),
        pgettext("month name", "July"),
        pgettext("month name", "August"),
        pgettext("month name", "September"),
        pgettext("month name", "October"),
        pgettext("month name", "November"),
        pgettext("month name", "December"),
    )[month - 1]

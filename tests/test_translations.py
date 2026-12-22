"""The word lists of tools/strings_<lang>.py hold no strings the app does
not use any more (po/tavletta.pot), so translators work on what counts;
plural forms and lists in the languages."""

from __future__ import annotations

import gettext
import importlib.util
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tavletta.backends.base import PrinterError
from tavletta.ui import i18n
from tavletta.ui.texts import (
    printer_error_text,
    too_many_labels_text,
    unknown_columns_text,
    unprintable_rows_text,
)
from tavletta.units import MILLIMETRES

ROOT = Path(__file__).resolve().parent.parent
LISTS = sorted((ROOT / "tools").glob("strings_*.py"))


def _fill_po():
    spec = importlib.util.spec_from_file_location("fill_po", ROOT / "tools" / "fill_po.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pot_keys() -> set[str]:
    pot = (ROOT / "po" / "tavletta.pot").read_text(encoding="utf-8")
    return {"translator-credits"} | {key for key, *_rest in _fill_po().entries(pot)}


@pytest.mark.parametrize("path", LISTS, ids=[p.stem for p in LISTS])
def test_no_unused_strings(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    unused = sorted(set(module.TRANSLATIONS) - _pot_keys())
    assert not unused, "%s: %s" % (path.name, unused[:5])


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    """catalog(lang): the app speaks the language, from its po file."""
    if not shutil.which("msgfmt"):
        pytest.skip("msgfmt is not installed")

    def use(lang):
        mo = tmp_path / ("%s.mo" % lang)
        subprocess.run(["msgfmt", "-o", mo, ROOT / "po" / ("%s.po" % lang)], check=True)
        with open(mo, "rb") as file:
            monkeypatch.setattr(i18n, "TRANSLATION", gettext.GNUTranslations(file))

    return use


@pytest.mark.parametrize(
    "lang, expected",
    [
        ("de", {1: "1 Etikett ", 2: "2 Etiketten ", 21: "21 Etiketten "}),
        ("ru", {1: "1 этикетки ", 5: "5 этикеток ", 21: "21 этикетки "}),
        ("pl", {1: "1 etykieta ", 3: "3 etykiety ", 5: "5 etykiet ", 21: "21 etykiet "}),
        ("ar", {1: "1 ملصق ", 3: "3 ملصقات ", 11: "11 ملصقًا ", 100: "100 ملصق "}),
        ("ja", {1: "最大 1 枚", 2: "最大 2 枚"}),
    ],
)
def test_a_text_for_a_number_has_the_form_for_it(catalog, lang, expected):
    catalog(lang)
    for number, part in expected.items():
        assert part in too_many_labels_text(number)


def test_the_outcome_of_a_single_label_is_not_in_the_plural():
    error = PrinterError("lost", printed=0, printed_max=1, copies=1)
    assert "up to 1 of 1 label may have printed" in printer_error_text(error, MILLIMETRES)


@pytest.mark.parametrize(
    "lang, columns, rows",
    [
        ("de", "{A}, {B}", "2, 3"),
        ("ar", "{A}، {B}", "2، 3"),
        ("zh_HK", "{A}、{B}", "2、3"),
    ],
)
def test_lists_are_separated_as_in_the_language(catalog, lang, columns, rows):
    catalog(lang)
    text = unknown_columns_text(["A", "B"])
    assert "\u2068{A}\u2069" in text  # not reordered in a right-to-left text
    assert i18n.plain(text).endswith(columns)
    assert i18n.plain(unprintable_rows_text([2, 3], " ")).endswith(rows)


def test_plural_forms_of_another_number_count_as_missing():
    """A tuple with a form too few would be a broken po file."""
    msgstr = _fill_po().msgstr
    assert msgstr(("a", "b"), True, 2) == 'msgstr[0] "a"\nmsgstr[1] "b"\n'
    for wrong in (("a",), "ab", None):
        assert msgstr(wrong, True, 2) is None
    assert msgstr('"a"\n', False, 2) == 'msgstr "\\"a\\"\\n"\n'
    assert msgstr(("a",), False, 2) is None


def _site_check():
    path = ROOT / "site" / "check_translations.py"
    spec = importlib.util.spec_from_file_location("check_translations", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_fuzzy_or_changed_code_block_of_the_documentation_is_an_error(capsys):
    """A code block translated with a line missing (or left fuzzy after the
    English changed) would show other commands than the English page."""
    check = _site_check()
    block = "Fenced code block (sh)"
    english = "tavletta print @@ a @@\ntavletta print @@ a @@ --data @@ b @@\n"
    entries = [
        {"msgid": english, "msgstr": english, "flags": set(), "comment": block},
        {"msgid": english, "msgstr": "tavletta print @@ a @@\n", "flags": set(), "comment": block},
        {"msgid": english, "msgstr": english, "flags": {"fuzzy"}, "comment": block},
        {"msgid": "Text", "msgstr": "", "flags": {"fuzzy"}, "comment": "Plain text"},
    ]
    assert check.code_block_errors("de", entries) == 2
    out = capsys.readouterr().out
    assert "other lines than the English" in out and "fuzzy code block" in out


def test_the_documentation_catalogs_have_nothing_fuzzy():
    """tools/check.sh and the CI catch it too (msgfmt --statistics)."""
    for path in sorted((ROOT / "site" / "po").glob("*.po")):
        flags = re.findall(r"^#, (.*)$", path.read_text(encoding="utf-8"), re.MULTILINE)
        assert not [f for f in flags if "fuzzy" in f], path.name

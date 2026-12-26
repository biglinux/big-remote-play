from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[1] / "tools" / "i18n" / "validate_catalogs.py"
spec = importlib.util.spec_from_file_location("validate_catalogs", MODULE)
assert spec and spec.loader
validator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validator)


def test_shell_variable_is_counted_once() -> None:
    assert validator._signature("${script_name}") == {"${script_name}": 1}


def test_command_metavariable_may_be_translated() -> None:
    source = "Usage: ${script_name} <IP address>"
    translated = "Utilização: ${script_name} <endereço IP>"
    assert validator._signature(source) == validator._signature(translated)


def test_supported_inline_markup_must_be_preserved() -> None:
    assert validator._signature("Use <b>{name}</b>") == {
        "{name}": 1,
        "<b>": 1,
        "</b>": 1,
    }


def test_shell_yes_no_prompt_marker_is_a_protocol_token() -> None:
    assert validator._signature("Continue? (y/N): ") == {"(y/N)": 1}
    assert validator._signature("Fortfahren? (j/N): ") == {}


def _small_tree(root: Path, monkeypatch) -> Path:
    """One language and two messages, valid as they are."""
    header = 'msgid ""\nmsgstr ""\n"Language: {}\\n"\n"Content-Type: text/plain; charset=UTF-8\\n"\n"Plural-Forms: nplurals=2; plural=(n != 1);\\n"\n\n'
    (root / "locale").mkdir()
    (root / "locale/LINGUAS").write_text("de\n", encoding="utf-8")
    (root / "locale/big-remote-play.pot").write_text(header.format("") + 'msgid "Stop {name}"\nmsgstr ""\n\nmsgid "Share"\nmsgstr ""\n', encoding="utf-8")
    catalog = root / "locale/de.po"
    catalog.write_text(header.format("de") + 'msgid "Stop {name}"\nmsgstr "{name} beenden"\n\nmsgid "Share"\nmsgstr "Teilen"\n', encoding="utf-8")
    for name, value in (
        ("ROOT", root),
        ("LOCALE_DIR", root / "locale"),
        ("LINGUAS_FILE", root / "locale/LINGUAS"),
        ("TEMPLATE", root / "locale/big-remote-play.pot"),
        ("EXPECTED_PLURAL_COUNTS", {"de": 2}),
    ):
        monkeypatch.setattr(validator, name, value)
    monkeypatch.setattr(validator, "_validate_generated_metadata", lambda *_args: None)
    return catalog


def _compile(catalog: Path) -> None:
    folder = catalog.parents[1] / "usr/share/locale/de/LC_MESSAGES"
    folder.mkdir(parents=True, exist_ok=True)
    subprocess.run(["msgfmt", "-o", str(folder / "big-remote-play.mo"), str(catalog)], check=True)


@pytest.mark.skipif(shutil.which("msgfmt") is None, reason="needs gettext")
@pytest.mark.parametrize(
    "old,new,compiled,refusal",
    [
        ("Teilen", "Freigeben", True, ""),
        ("{name} beenden", "{nome} beenden", True, "placeholder mismatch"),
        ('msgid "Share"', '#, fuzzy\nmsgid "Share"', True, "fuzzy entry"),
        ('"Teilen"', '""', True, "untranslated entry"),
        ('"Teilen"', '"Freigeben"', False, "checked-in MO differs"),
    ],
)
def test_catalog_error_is_refused(tmp_path: Path, monkeypatch, capsys, old: str, new: str, compiled: bool, refusal: str) -> None:
    catalog = _small_tree(tmp_path, monkeypatch)
    _compile(catalog)
    text = catalog.read_text(encoding="utf-8")
    assert old in text
    catalog.write_text(text.replace(old, new), encoding="utf-8")
    if compiled:
        _compile(catalog)

    assert validator.main() == (1 if refusal else 0)
    assert refusal in capsys.readouterr().err


def test_stale_translated_metadata_is_refused(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.syspath_prepend(str(MODULE.parent))
    import update_catalogs

    fresh, stale = tmp_path / "fresh.desktop", tmp_path / "app.desktop"
    fresh.write_text("Name[de]=Neu\n", encoding="utf-8")
    monkeypatch.setattr(validator, "ROOT", tmp_path)
    monkeypatch.setattr(update_catalogs, "generate_metadata", lambda *_args: {stale: fresh})
    for content, refused in (("Name[de]=Alt\n", True), ("Name[de]=Neu\n", False)):
        stale.write_text(content, encoding="utf-8")
        errors: list[str] = []
        folder = tmp_path / str(refused)
        folder.mkdir()
        validator._validate_generated_metadata([], folder, errors)
        assert bool(errors) is refused

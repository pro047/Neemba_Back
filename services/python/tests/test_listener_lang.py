"""Listener language resolver (listener-target-lang DESIGN §4-1, AC-12).

The `lang` query of the caption socket picks the listener's language channel.
`resolve_listener_lang` is the single pure function that turns whatever the
app sends into one canonical DeepL target code, or falls back to en-US.
"""
import pytest

from src.ws.listener_lang import (
    DEFAULT_LISTENER_LANG,
    LISTENER_LANGS,
    resolve_listener_lang,
)


# AC-12: the resolver table from DESIGN §6-1 (order of rules §4-1 1..6)
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ("en-US", False)),
        ("", ("en-US", False)),
        ("  ", ("en-US", False)),
        ("EN-us", ("en-US", False)),
        ("ja-JP", ("ja", False)),
        ("sw-KE", ("sw", False)),
        ("en", ("en-US", False)),
        ("pt", ("pt-BR", False)),
        ("en-GB", ("en-GB", False)),
        ("xx-YY", ("en-US", True)),
        ("ko-KR", ("en-US", True)),
        ("en_US!!", ("en-US", True)),
    ],
)
def test_ac12_resolver_maps_raw_lang_to_canonical_code(raw, expected):
    # Arrange: raw / expected come from the parametrize table

    # Act
    result = resolve_listener_lang(raw)

    # Assert
    assert result == expected


# AC-12: the allow-list is closed at 32 entries
def test_ac12_allow_list_has_exactly_32_codes():
    # Arrange + Act
    size = len(LISTENER_LANGS)

    # Assert
    assert size == 32


# Boundary (§4-1 rules 3·4·5·6): the cases DESIGN lists beside the AC-12 table
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("en-AU", ("en-US", False)),   # rule 4: base default
        ("zh-CN", ("zh", False)),      # rule 5: listed base
        ("pt-PT", ("pt-PT", False)),   # rule 3: exact listed tag wins over base default
        ("PT-br", ("pt-BR", False)),   # rule 3: case-insensitive exact match
        ("no", ("nb", False)),         # rule 4: _BASE_DEFAULTS["no"]
        ("sw", ("sw", False)),         # round 2 decision: Swahili allowed
        ("ko", ("en-US", True)),       # rule 6: source language is not a target
        ("tlh", ("en-US", True)),      # rule 6: well-formed but unsupported
    ],
)
def test_resolver_boundary_tags_follow_rule_order(raw, expected):
    # Act
    result = resolve_listener_lang(raw)

    # Assert
    assert result == expected


def test_every_listed_code_resolves_to_itself_in_any_case():
    # Arrange
    codes = sorted(LISTENER_LANGS)

    # Act
    resolved = {
        code: (resolve_listener_lang(code), resolve_listener_lang(code.upper()))
        for code in codes
    }

    # Assert: a listed code is its own canonical form, casing does not matter
    for code, (as_is, upper) in resolved.items():
        assert as_is == (code, False), code
        assert upper == (code, False), code


def test_allow_list_contents_and_default():
    # Arrange + Act
    langs = LISTENER_LANGS

    # Assert
    assert DEFAULT_LISTENER_LANG == "en-US"
    assert DEFAULT_LISTENER_LANG in langs
    assert {"sw", "en-US", "en-GB", "pt-BR", "pt-PT", "nb", "zh", "ja"} <= langs
    # source language and the deprecated bare tags are not targets
    assert "ko" not in langs
    assert "en" not in langs
    assert "pt" not in langs

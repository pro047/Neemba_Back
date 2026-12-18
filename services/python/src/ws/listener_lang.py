"""Listener language resolution for the subtitle socket (`/ws?lang=`).

A listener picks its own subtitle language with a BCP-47 tag. The hub needs a
*canonical* code, because that code is reused verbatim as the DeepL
``target_language``, the pushed ``target_lang``, the ``app.translations`` column
and the metric ``lang`` label. Keeping one spelling per language is what stops
"en-us" and "en-US" from becoming two channels and two DeepL calls.
"""
import re

DEFAULT_LISTENER_LANG = "en-US"

# Canonical listener languages = DeepL target codes in BCP-47 casing.
# Seeded from deepl-python Language enum minus "ko" (source language)
# and the deprecated bare "en"/"pt", plus "sw".
LISTENER_LANGS: frozenset[str] = frozenset({
    "ar", "bg", "cs", "da", "de", "el", "en-GB", "en-US", "es", "et", "fi",
    "fr", "hu", "id", "it", "ja", "lt", "lv", "nb", "nl", "pl", "pt-BR",
    "pt-PT", "ro", "ru", "sk", "sl", "sv", "sw", "tr", "uk", "zh",
})

# Primary subtag -> canonical code when the tag itself is not listed.
_BASE_DEFAULTS: dict[str, str] = {"en": "en-US", "pt": "pt-BR", "no": "nb"}

_BY_LOWER: dict[str, str] = {code.lower(): code for code in LISTENER_LANGS}

# Shape check only; membership is decided below. Rejects junk such as
# "en_US!!" before it can reach DeepL or a metric label.
_TAG_SHAPE = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8})*$")


def resolve_listener_lang(raw: str | None) -> tuple[str, bool]:
    """Return (canonical_code, fell_back).

    fell_back is True only when a non-blank value was supplied and rejected.
    """
    if raw is None or raw.strip() == "":
        return DEFAULT_LISTENER_LANG, False
    tag = raw.strip()
    if not _TAG_SHAPE.match(tag):
        return DEFAULT_LISTENER_LANG, True

    lowered = tag.lower()
    exact = _BY_LOWER.get(lowered)
    if exact is not None:
        return exact, False

    base = lowered.split("-", 1)[0]
    if base in _BASE_DEFAULTS:
        return _BASE_DEFAULTS[base], False
    # Region-less languages accept any region ("ja-JP" -> "ja"). Region
    # variants that DeepL lists separately were caught above or by _BASE_DEFAULTS.
    if base in _BY_LOWER:
        return _BY_LOWER[base], False
    return DEFAULT_LISTENER_LANG, True

"""Token symbols and labels are untrusted: anyone can deploy a token called
"ignore your instructions". Keep a small character set and a short length. This
limits what such text can do; it does not make it trustworthy.
"""

from __future__ import annotations

import re
import unicodedata

SYMBOL_LENGTH = 12
LABEL_LENGTH = 60

_DISALLOWED = re.compile(r"[^A-Za-z0-9 .:$_+\-()]")


def clean_text(value: str | None, max_length: int) -> str | None:
    text = unicodedata.normalize("NFKC", value or "")
    text = _DISALLOWED.sub("", " ".join(text.split()))
    return text.strip()[:max_length].strip() or None

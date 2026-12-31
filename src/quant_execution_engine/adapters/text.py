"""Making broker and transport text safe to return or log."""

from __future__ import annotations

import re

_LONG_DIGITS = re.compile(r"\d{6,}")  # account numbers and long venue ids


def safe_text(value: object) -> str:
    """A bridge or venue message with long digit runs masked and its length capped.

    Transport errors carry the request path, and the account-read paths carry the account
    number, so their text must pass through here before it reaches a response body or a log.
    """
    return _LONG_DIGITS.sub("****", str(value))[:200]

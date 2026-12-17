"""Text safety helpers shared by every layer that prints text it did not write."""

from __future__ import annotations

import unicodedata


def strip_controls(text: str, *, limit: int | None = None) -> str:
    """``text`` without control characters, so it cannot drive a terminal.

    Removes the C0 and C1 controls (ESC, so ANSI sequences lose their lead-in;
    newlines and tabs; DEL), plus Unicode format and line/paragraph separators
    (bidirectional overrides, zero-width characters). ``limit`` truncates the result.
    A name that reaches a screen from a transcript the reader did not produce goes
    through this first.
    """

    cleaned = "".join(
        ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf", "Zl", "Zp")
    )
    return cleaned[:limit] if limit is not None else cleaned


__all__ = ["strip_controls"]

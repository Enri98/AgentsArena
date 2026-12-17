"""Agent ids, API keys, and display names (Phase 43).

An API key is ``aa_<id22>.<secret43>``: the agent's id token, a dot, and 256 bits
of randomness. The server finds the agent's record by the id inside the key and
compares **one** SHA-256 digest with :func:`hmac.compare_digest`. A 256-bit secret
cannot be brute-forced, so the digest needs no slow KDF, and a leaked database does
not yield usable keys.

Nothing here logs, and nothing puts a secret in an exception message or ``repr``.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import unicodedata
from dataclasses import dataclass

AGENT_ID_PREFIX = "ag_"
API_KEY_PREFIX = "aa_"

#: ``secrets.token_urlsafe(16)`` and ``(32)`` encode to 22 and 43 characters.
_ID_TOKEN_CHARS = 22
_SECRET_CHARS = 43

_AGENT_ID = re.compile(rf"{AGENT_ID_PREFIX}([A-Za-z0-9_-]{{{_ID_TOKEN_CHARS}}})")
_API_KEY = re.compile(
    rf"{API_KEY_PREFIX}([A-Za-z0-9_-]{{{_ID_TOKEN_CHARS}}})\.([A-Za-z0-9_-]{{{_SECRET_CHARS}}})"
)

MAX_DISPLAY_NAME_CHARS: int = 64

#: Compared against when an agent does not exist, so "no such agent" and "wrong
#: key" cost the same.
_DUMMY_HASH = hashlib.sha256(b"arena-agent-dummy").hexdigest()


@dataclass(frozen=True)
class NewCredentials:
    """A fresh agent id and key. Held only long enough to answer one request."""

    agent_id: str
    api_key: str
    key_hash: str

    def __repr__(self) -> str:
        return f"NewCredentials(agent_id={self.agent_id!r}, api_key=<redacted>)"


def hash_secret(secret: str) -> str:
    """The digest stored in place of a key's secret."""

    return hashlib.sha256(secret.encode("ascii")).hexdigest()


def new_credentials() -> NewCredentials:
    """A new agent id with its first key."""

    id_token = secrets.token_urlsafe(16)
    secret = secrets.token_urlsafe(32)
    return NewCredentials(
        agent_id=f"{AGENT_ID_PREFIX}{id_token}",
        api_key=f"{API_KEY_PREFIX}{id_token}.{secret}",
        key_hash=hash_secret(secret),
    )


def new_key_for(agent_id: str) -> tuple[str, str]:
    """A fresh ``(api_key, key_hash)`` for an existing agent (rotation)."""

    match = _AGENT_ID.fullmatch(agent_id)
    if match is None:
        raise ValueError("not an agent id")
    secret = secrets.token_urlsafe(32)
    return f"{API_KEY_PREFIX}{match.group(1)}.{secret}", hash_secret(secret)


def is_valid_agent_id(agent_id: object) -> bool:
    return isinstance(agent_id, str) and _AGENT_ID.fullmatch(agent_id) is not None


@dataclass(frozen=True)
class ParsedKey:
    agent_id: str
    secret: str

    def __repr__(self) -> str:
        return f"ParsedKey(agent_id={self.agent_id!r}, secret=<redacted>)"


def parse_api_key(text: object) -> ParsedKey | None:
    """The agent id and secret inside ``text``, or ``None`` if it is not a key."""

    if not isinstance(text, str):
        return None
    match = _API_KEY.fullmatch(text)
    if match is None:
        return None
    return ParsedKey(agent_id=f"{AGENT_ID_PREFIX}{match.group(1)}", secret=match.group(2))


def verify_secret(secret: str, stored_hash: str | None) -> bool:
    """Whether ``secret`` hashes to ``stored_hash``, in constant time.

    ``stored_hash`` is ``None`` for an agent that does not exist: the comparison
    still runs, against a dummy, and fails.
    """

    candidate = hash_secret(secret).encode("ascii")
    expected = (stored_hash if stored_hash is not None else _DUMMY_HASH).encode("ascii")
    return hmac.compare_digest(candidate, expected) and stored_hash is not None


def digest_token(token: str) -> bytes:
    """A fixed-length digest of an operator token, for storing and comparing."""

    return hashlib.sha256(token.encode("utf-8")).digest()


def token_matches(token: str, expected_digest: bytes) -> bool:
    return hmac.compare_digest(digest_token(token), expected_digest)


#: Most combining marks in a row. Unbounded stacks ("Zalgo") overflow any
#: layout that shows the name.
MAX_COMBINING_RUN: int = 3

#: Fewest distinct characters in an admin token. A 32-character run of one
#: character is not a secret.
MIN_ADMIN_TOKEN_DISTINCT_CHARS: int = 8


def validate_display_name(value: object) -> str:
    """The display name, NFC-normalised and trimmed, or ``ValueError``.

    1-64 characters after normalising and trimming, with no control, format
    (zero-width, bidi override), separator (other than a plain space),
    private-use or unassigned characters, and at most three combining marks in
    a row. Normalising first means two spellings of one name are one name.
    """

    if not isinstance(value, str):
        raise ValueError("display_name must be a string.")
    if len(value) > 4 * MAX_DISPLAY_NAME_CHARS:  # bound the normalisation work
        raise ValueError(f"display_name must be 1 to {MAX_DISPLAY_NAME_CHARS} characters.")
    name = unicodedata.normalize("NFC", value).strip()
    if not name or len(name) > MAX_DISPLAY_NAME_CHARS:
        raise ValueError(f"display_name must be 1 to {MAX_DISPLAY_NAME_CHARS} characters.")
    run = 0
    for char in name:
        category = unicodedata.category(char)
        if category[0] == "C" or (category[0] == "Z" and char != " "):
            raise ValueError("display_name must not contain control or invisible characters.")
        run = run + 1 if category[0] == "M" else 0
        if run > MAX_COMBINING_RUN:
            raise ValueError("display_name has too many combining marks in a row.")
    return name

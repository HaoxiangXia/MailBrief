"""RFC 2047 header decoding with a rescue fallback (PRD §3.2 F2.2.1).

Worker-side MIME rescue can preserve raw, un-decoded headers. `decode_header`
handles normal encoded words; this module additionally repairs raw
Base64/Quoted-Printable values and joins adjacent encoded words without
inserting a space between them.
"""

from __future__ import annotations

import base64
import binascii
import quopri
import re
from email.header import decode_header

_ENCODED_WORD_RE = re.compile(r"=\?[^?\s]+\?[bBqQ]\?[^?]*\?=")
_QP_ESCAPE_RE = re.compile(r"=[0-9A-Fa-f]{2}")
_QP_ESCAPE_BYTES_RE = re.compile(rb"=[0-9A-Fa-f]{2}")
_B64_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_WS_RE = re.compile(r"[ \t\r\n\f\v]+")

_CHARSET_FALLBACKS = ("utf-8", "gb18030", "big5", "iso-8859-1")


def _decode_bytes(data: bytes, charset: str | None) -> str:
    candidates: list[str] = []
    if charset:
        candidates.append(charset)
    candidates.extend(_CHARSET_FALLBACKS)
    for name in candidates:
        try:
            return data.decode(name)
        except (LookupError, UnicodeDecodeError):
            continue
    # Last resort: never raise on a hostile header.
    return data.decode("utf-8", errors="replace")


def _raw_rescue_bytes(data: bytes) -> str | None:
    """Decode a raw Base64/QP rescued header value, or return None.

    Only values that provably decode to non-ASCII UTF-8 are treated as Base64;
    this avoids mangling ordinary ASCII words that merely look base64-ish.
    """
    compact = b"".join(data.split())
    if len(compact) >= 8 and _B64_RE.fullmatch(compact.decode("ascii", "ignore")):
        try:
            decoded = base64.b64decode(compact, validate=True)
        except (binascii.Error, ValueError):
            decoded = b""
        if decoded:
            try:
                text = decoded.decode("utf-8")
            except UnicodeDecodeError:
                text = ""
            if text and any(ord(char) > 127 for char in text):
                return text

    if _QP_ESCAPE_BYTES_RE.search(data) and b"=?" not in data:
        decoded = quopri.decodestring(data)
        if decoded != data:
            return _decode_bytes(decoded, "utf-8")

    return None


def _decode_part(chunk: str | bytes, charset: str | None) -> tuple[str, bool]:
    """Return (text, was_encoded_word)."""
    if isinstance(chunk, str):
        return chunk, False
    if charset:
        return _decode_bytes(chunk, charset), True
    rescued = _raw_rescue_bytes(chunk)
    if rescued is not None:
        return rescued, True
    return _decode_bytes(chunk, None), False


def _join_parts(parts: list[tuple[str, bool]]) -> str:
    output = ""
    previous_encoded: bool | None = None
    for text, encoded in parts:
        if not text:
            continue
        if not output:
            output = text
            previous_encoded = encoded
            continue
        # Join adjacent encoded words with no space (RFC 2047 says the
        # whitespace between them is insignificant). Preserve a space when
        # either side is literal text, unless one side already carries it.
        if output[-1].isspace() or text[0].isspace():
            output += text
        elif previous_encoded and encoded:
            output += text
        else:
            output += " " + text
        previous_encoded = encoded
    return output


def decode_header_value(value: str | bytes | None) -> str:
    """Decode one Subject/from_name/display header value.

    Never raises: hostile or truncated headers degrade to a readable string.
    """
    if value is None:
        return ""
    raw = value if isinstance(value, str) else value.decode("utf-8", errors="replace")
    raw = raw.replace("\r", " ").replace("\n", " ").strip()
    if not raw:
        return ""

    text = raw
    try:
        for _ in range(3):
            if not _ENCODED_WORD_RE.search(text):
                break
            chunks = decode_header(text)
            parts = [_decode_part(chunk, charset) for chunk, charset in chunks]
            joined = _join_parts(parts)
            if joined == text:
                break
            text = joined
    except Exception:
        # decode_header has several historical failure modes on malformed
        # folding. The raw rescue still gets a chance below.
        text = raw

    if _ENCODED_WORD_RE.search(text):
        text = _ENCODED_WORD_RE.sub("", text)
    if "=?" not in text:
        rescued = _raw_rescue_bytes(text.encode("utf-8"))
        if rescued is not None:
            text = rescued
    return _WS_RE.sub(" ", text).strip()


def decode_from_name(from_name: str | None, from_addr: str | None = None) -> str:
    """Decode the display name, falling back to the address local part."""
    name = decode_header_value(from_name)
    if name:
        return name
    if from_addr:
        return decode_header_value(from_addr)
    return ""

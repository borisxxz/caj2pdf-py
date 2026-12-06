"""Original, measured TTKN server-response PDF decoding (no network access).

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/ttkn/mod.rs`
(MIT licence).
"""

from __future__ import annotations

from ....error import invalid
from .crypto import zeroize
from .source import convert_ttkn

_HEX_BYTES = frozenset(b"0123456789abcdefABCDEF")


class TtknResponse:
    """Explicit 32-byte ASCII hex response for the measured TTKN profile (`ttkn/mod.rs:18-31`).

    Preserves exact ASCII case, never exposes its secret in `repr`/`str`, and
    clears its mutable byte buffer on `clear()` or finalization.
    """

    __slots__ = ("_bytes",)

    def __init__(self, ascii_bytes: bytes | bytearray | memoryview) -> None:
        buf = bytearray(ascii_bytes)
        if len(buf) != 32 or not all(byte in _HEX_BYTES for byte in buf):
            zeroize(buf)
            raise invalid("TTKN response must contain exactly 32 hexadecimal ASCII bytes")
        self._bytes = buf

    def raw_bytes(self) -> bytearray:
        """Return the internal 32-byte buffer for key unwrapping."""
        return self._bytes

    def clear(self) -> None:
        """Overwrite the stored response bytes with zeros."""
        zeroize(self._bytes)

    def __repr__(self) -> str:
        return "<TtknResponse [redacted]>"

    def __str__(self) -> str:
        return "<TtknResponse [redacted]>"

    def __del__(self) -> None:
        buf = getattr(self, "_bytes", None)
        if isinstance(buf, bytearray):
            zeroize(buf)


__all__ = ["TtknResponse", "convert_ttkn"]

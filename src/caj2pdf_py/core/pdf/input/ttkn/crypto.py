"""Measured TTKN wrapping CBC mode and standard PDF AESV2 object keys.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/ttkn/crypto.rs`
(MIT licence).
"""

from __future__ import annotations

import hashlib

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from ....error import EncryptedError
from ...types import PdfRef

WRAPPING_IV = b"200CFC8299B84aa9"
"""Format initializer for the measured TTKN wrapping layer (`crypto.rs:15`)."""


def rejected() -> EncryptedError:
    """Generic credential/ciphertext rejection error (never leaks secrets)."""
    return EncryptedError(reason="TTKN response or encrypted data is invalid")


def object_key(file_key: bytes | bytearray | memoryview, reference: PdfRef) -> bytearray:
    """Derive 16-byte PDF AESV2 per-object key (`crypto.rs:21-28`)."""
    digest = hashlib.md5()
    digest.update(file_key)
    digest.update(reference.number.to_bytes(4, "little")[:3])
    digest.update(reference.generation.to_bytes(2, "little"))
    digest.update(b"sAlT")
    return bytearray(digest.digest())


def decrypt_aes128_cbc(
    key: bytes | bytearray | memoryview,
    iv: bytes | bytearray | memoryview,
    ciphertext: bytes | bytearray | memoryview,
) -> bytes:
    """Decrypt AES-128-CBC ciphertext blocks without unpadding."""
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return decryptor.update(ciphertext) + decryptor.finalize()


def unwrap_aes256_cbc(
    key: bytes | bytearray | memoryview,
    iv: bytes | bytearray | memoryview,
    ciphertext: bytes | bytearray | memoryview,
) -> bytearray:
    """Decrypt AES-256-CBC wrapping blocks without unpadding (`crypto.rs:39-55`)."""
    if not ciphertext or len(ciphertext) % 16 != 0:
        raise rejected()
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    out = bytearray(decryptor.update(ciphertext))
    out.extend(decryptor.finalize())
    return out


def padding_length(last_block: bytes) -> int:
    """Validate PKCS#7 padding on a 16-byte plaintext block (`crypto.rs:57-63`)."""
    count = last_block[15]
    if not (1 <= count <= 16) or any(byte != count for byte in last_block[16 - count :]):
        raise rejected()
    return count


def decrypt_string(key: bytes | bytearray, data: bytes) -> bytes:
    """Decrypt one PDF AESV2 string; empty strings stay empty (`crypto.rs:65-87`)."""
    if not data:
        return b""
    if len(data) < 32 or len(data) % 16 != 0:
        raise rejected()
    plain = decrypt_aes128_cbc(key, data[:16], data[16:])
    pad = padding_length(plain[-16:])
    return plain[: len(plain) - pad]


def zeroize(buf: bytearray) -> None:
    """Overwrite a mutable byte buffer with zeros in place."""
    for idx in range(len(buf)):
        buf[idx] = 0


__all__ = [
    "WRAPPING_IV",
    "decrypt_aes128_cbc",
    "decrypt_string",
    "object_key",
    "padding_length",
    "rejected",
    "unwrap_aes256_cbc",
    "zeroize",
]

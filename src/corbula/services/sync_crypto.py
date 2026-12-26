"""Authenticated encryption (AES-256-GCM) and gzip compression for sync segments.

Implements ``corbula_sync: 2`` (AES-256-GCM), ``corbula_sync: 3`` (gzip
plaintext), and ``corbula_sync: 4`` (compress-then-encrypt gzip + AES-256-GCM):

- Key derivation uses ``scrypt`` (bounded parameters, cached per salt/passphrase
  in RAM) to obtain a 256-bit master key, then derives a unique per-segment
  256-bit AEAD key via domain-separated ``HMAC-SHA256``.
- Associated Authenticated Data (AAD) binds routing headers (including
  ``corbula_sync`` and ``comp`` on v4) so tampering invalidates the GCM tag.
"""

from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import hmac
import json
import secrets
import threading
import zlib
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, TypeGuard

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

SEGMENT_VERSION_V2 = 2
SEGMENT_VERSION_V3_PLAIN = 3
SEGMENT_VERSION_V3_ENC = 4
COMP_GZIP = "gzip"
MAX_DECOMPRESSED_BYTES = 32 * 1024 * 1024
_GZIP_COMPRESS_LEVEL = 6
_GZIP_WBITS = 16 + zlib.MAX_WBITS
_DECOMPRESS_CHUNK_BYTES = 64 * 1024
_GCM_TAG_BYTES = 16
_MAX_COMP_LEN = 32

KDF_NAME = "scrypt"
DEFAULT_SCRYPT_N = 16384
DEFAULT_SCRYPT_R = 8
DEFAULT_SCRYPT_P = 1
_SCRYPT_MAXMEM = 32 * 1024 * 1024
_MIN_SCRYPT_N = 1024
_MAX_SCRYPT_N = 65536
_MAX_SCRYPT_R = 16
_MAX_SCRYPT_P = 4

SALT_BYTES = 16
NONCE_BYTES = 12
KEY_BYTES = 32
_SUBKEY_DOMAIN = b"corbula-sync-v2:"
_SUBKEY_DOMAIN_V4 = b"corbula-sync-v4:"
_KEY_CACHE_MAX = 16

_cache_lock = threading.Lock()
_master_key_cache: OrderedDict[tuple[bytes, bytes, int, int, int], bytes] = OrderedDict()


class SyncEnvelopeError(ValueError):
    """Malformed sync envelope structure, compression, or KDF parameters."""


class SyncDecryptionError(RuntimeError):
    """Missing passphrase or AEAD authentication failure on an encrypted sync segment."""


class SyncEncryptionKeyMissingError(RuntimeError):
    """Sync encryption is enabled in DB, but no passphrase is in the keyring."""


def generate_salt() -> bytes:
    """Return a fresh random KDF salt."""
    return secrets.token_bytes(SALT_BYTES)


def clear_key_cache() -> None:
    """Evict cached derived master keys from memory."""
    with _cache_lock:
        _master_key_cache.clear()


def _is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_scrypt_params(params: Any) -> tuple[int, int, int]:
    if not isinstance(params, dict):
        raise SyncEnvelopeError("invalid kdf_params")
    n = params.get("n")
    r = params.get("r")
    p = params.get("p")
    if not (_is_int(n) and _is_int(r) and _is_int(p)):
        raise SyncEnvelopeError("invalid kdf_params types")
    if n < _MIN_SCRYPT_N or n > _MAX_SCRYPT_N or (n & (n - 1)) != 0:
        raise SyncEnvelopeError("kdf_params.n out of bounds")
    if r < 1 or r > _MAX_SCRYPT_R:
        raise SyncEnvelopeError("kdf_params.r out of bounds")
    if p < 1 or p > _MAX_SCRYPT_P:
        raise SyncEnvelopeError("kdf_params.p out of bounds")
    if 128 * r * (n + p + 2) > _SCRYPT_MAXMEM:
        raise SyncEnvelopeError("kdf_params memory exceeds limit")
    return int(n), int(r), int(p)


def _b64decode_exact(raw: Any, expected_len: int | None, field: str) -> bytes:
    if not isinstance(raw, str) or not raw:
        raise SyncEnvelopeError(f"missing {field}")
    try:
        decoded = base64.b64decode(raw.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise SyncEnvelopeError(f"invalid base64 in {field}") from exc
    if expected_len is not None and len(decoded) != expected_len:
        raise SyncEnvelopeError(f"invalid {field} length")
    return decoded


def _aad(epoch: int, device_id: str) -> bytes:
    return json.dumps(
        {"corbula_sync": SEGMENT_VERSION_V2, "device_id": device_id, "epoch": epoch},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _aad_v4(
    epoch: int,
    device_id: str,
    *,
    version: int = SEGMENT_VERSION_V3_ENC,
    comp: str = COMP_GZIP,
) -> bytes:
    return json.dumps(
        {
            "comp": comp,
            "corbula_sync": version,
            "device_id": device_id,
            "epoch": epoch,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _derive_master_key(passphrase: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    pw_bytes = passphrase.encode("utf-8")
    pw_digest = hashlib.sha256(pw_bytes).digest()
    cache_key = (pw_digest, salt, n, r, p)
    with _cache_lock:
        cached = _master_key_cache.get(cache_key)
        if cached is not None:
            _master_key_cache.move_to_end(cache_key)
            return cached
    derived = hashlib.scrypt(
        pw_bytes,
        salt=salt,
        n=n,
        r=r,
        p=p,
        maxmem=_SCRYPT_MAXMEM,
        dklen=KEY_BYTES,
    )
    with _cache_lock:
        _master_key_cache[cache_key] = derived
        _master_key_cache.move_to_end(cache_key)
        while len(_master_key_cache) > _KEY_CACHE_MAX:
            _master_key_cache.popitem(last=False)
    return derived


def _derive_segment_key(
    master_key: bytes, nonce: bytes, *, domain: bytes = _SUBKEY_DOMAIN
) -> bytes:
    return hmac.new(master_key, domain + nonce, hashlib.sha256).digest()


def _validate_max_bytes(max_bytes: int) -> None:
    if not _is_int(max_bytes) or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer")


def compress_json_body(body: dict[str, Any]) -> bytes:
    """Serialize ``body`` as compact JSON and gzip-compress it."""
    if not isinstance(body, dict):
        raise ValueError("body must be a dict")
    raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
    return gzip.compress(raw, compresslevel=_GZIP_COMPRESS_LEVEL, mtime=0)


def _decompress_gzip_bounded(raw: bytes, max_bytes: int) -> bytes:
    if not raw:
        raise SyncEnvelopeError("empty compressed sync payload")
    decomp = zlib.decompressobj(_GZIP_WBITS)
    chunks: list[bytes] = []
    total = 0
    view = memoryview(raw)
    pos = 0
    try:
        while pos < len(view):
            if decomp.eof:
                raise SyncEnvelopeError("trailing data after gzip sync payload")
            pending: bytes | memoryview = view[pos : pos + _DECOMPRESS_CHUNK_BYTES]
            pos += len(pending)
            while True:
                step = min(_DECOMPRESS_CHUNK_BYTES, (max_bytes - total) + 1)
                out = decomp.decompress(pending, step)
                if out:
                    total += len(out)
                    if total > max_bytes:
                        raise SyncEnvelopeError("decompressed sync payload exceeds size limit")
                    chunks.append(out)
                if not decomp.unconsumed_tail or not out:
                    break
                pending = decomp.unconsumed_tail
    except zlib.error as exc:
        raise SyncEnvelopeError("invalid gzip sync payload") from exc

    if not decomp.eof:
        raise SyncEnvelopeError("truncated gzip sync payload")
    if decomp.unused_data:
        raise SyncEnvelopeError("trailing data after gzip sync payload")
    return b"".join(chunks)


def decompress_json_body(raw: bytes, *, max_bytes: int = MAX_DECOMPRESSED_BYTES) -> dict[str, Any]:
    """Incrementally decompress a gzip-encoded JSON object with a hard byte cap."""
    _validate_max_bytes(max_bytes)
    decompressed = _decompress_gzip_bounded(raw, max_bytes)
    try:
        inner = json.loads(decompressed.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError) as exc:
        raise SyncEnvelopeError("decompressed sync payload is not valid JSON") from exc
    if not isinstance(inner, dict):
        raise SyncEnvelopeError("decompressed sync payload is not an object")
    return inner


def encode_plain_v3(*, epoch: int, device_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """Encode ``body`` into a gzip-compressed plaintext ``corbula_sync: 3`` envelope."""
    if not _is_int(epoch) or epoch < 0:
        raise ValueError("epoch must be a non-negative integer")
    if not isinstance(device_id, str) or not device_id:
        raise ValueError("device_id must be a non-empty string")
    compressed = compress_json_body(body)
    return {
        "corbula_sync": SEGMENT_VERSION_V3_PLAIN,
        "epoch": epoch,
        "device_id": device_id,
        "comp": COMP_GZIP,
        "body_gz": base64.b64encode(compressed).decode("ascii"),
    }


def decode_plain_v3(
    envelope: dict[str, Any], *, max_bytes: int = MAX_DECOMPRESSED_BYTES
) -> dict[str, Any]:
    """Validate and decompress a ``corbula_sync: 3`` plaintext envelope."""
    _validate_max_bytes(max_bytes)
    if not isinstance(envelope, dict):
        raise SyncEnvelopeError("invalid envelope")
    version = envelope.get("corbula_sync")
    if not _is_int(version) or version != SEGMENT_VERSION_V3_PLAIN:
        raise SyncEnvelopeError("invalid corbula_sync version")
    epoch = envelope.get("epoch")
    if not _is_int(epoch) or epoch < 0:
        raise SyncEnvelopeError("invalid epoch")
    device_id = envelope.get("device_id")
    if not isinstance(device_id, str) or not device_id:
        raise SyncEnvelopeError("invalid device_id")
    if envelope.get("comp") != COMP_GZIP:
        raise SyncEnvelopeError("unsupported compression")
    compressed = _b64decode_exact(envelope.get("body_gz"), None, "body_gz")
    return decompress_json_body(compressed, max_bytes=max_bytes)


def encrypt_segment(
    *,
    epoch: int,
    device_id: str,
    body: dict[str, Any],
    passphrase: str,
    salt: bytes,
) -> dict[str, Any]:
    """Encrypt ``body`` into a ``corbula_sync: 2`` AEAD envelope."""
    if len(salt) != SALT_BYTES:
        raise ValueError("salt must be 16 bytes")
    nonce = secrets.token_bytes(NONCE_BYTES)
    master_key = _derive_master_key(
        passphrase, salt, DEFAULT_SCRYPT_N, DEFAULT_SCRYPT_R, DEFAULT_SCRYPT_P
    )
    seg_key = _derive_segment_key(master_key, nonce)
    plaintext = json.dumps(body, separators=(",", ":")).encode("utf-8")
    ciphertext = AESGCM(seg_key).encrypt(nonce, plaintext, _aad(epoch, device_id))
    return {
        "corbula_sync": SEGMENT_VERSION_V2,
        "epoch": epoch,
        "device_id": device_id,
        "kdf": KDF_NAME,
        "kdf_params": {
            "n": DEFAULT_SCRYPT_N,
            "r": DEFAULT_SCRYPT_R,
            "p": DEFAULT_SCRYPT_P,
        },
        "salt": base64.b64encode(salt).decode("ascii"),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ct": base64.b64encode(ciphertext).decode("ascii"),
    }


def decrypt_segment(envelope: dict[str, Any], passphrase: str | None) -> dict[str, Any]:
    """Validate and decrypt a ``corbula_sync: 2`` envelope.

    Raises :class:`SyncEnvelopeError` for structurally malformed envelopes and
    :class:`SyncDecryptionError` when the passphrase is missing or authentication
    fails.
    """
    epoch = envelope.get("epoch")
    if not _is_int(epoch) or epoch < 0:
        raise SyncEnvelopeError("invalid epoch")
    device_id = envelope.get("device_id")
    if not isinstance(device_id, str) or not device_id:
        raise SyncEnvelopeError("invalid device_id")
    if envelope.get("kdf") != KDF_NAME:
        raise SyncEnvelopeError("unsupported kdf")
    n, r, p = _validate_scrypt_params(envelope.get("kdf_params"))
    salt = _b64decode_exact(envelope.get("salt"), SALT_BYTES, "salt")
    nonce = _b64decode_exact(envelope.get("nonce"), NONCE_BYTES, "nonce")
    ciphertext = _b64decode_exact(envelope.get("ct"), None, "ct")
    if len(ciphertext) < 16:  # noqa: PLR2004 (AES-GCM tag length)
        raise SyncEnvelopeError("ciphertext shorter than GCM tag")

    if not passphrase:
        raise SyncDecryptionError(
            "Encrypted sync segment requires a sync passphrase "
            "(configure it in Settings → Security)."
        )

    try:
        master_key = _derive_master_key(passphrase, salt, n, r, p)
    except ValueError as exc:
        raise SyncEnvelopeError("kdf_params rejected by scrypt") from exc
    seg_key = _derive_segment_key(master_key, nonce)
    try:
        plaintext = AESGCM(seg_key).decrypt(nonce, ciphertext, _aad(int(epoch), device_id))
    except InvalidTag as exc:
        raise SyncDecryptionError(
            "Could not decrypt sync segment — check that the sync passphrase "
            "matches your other devices."
        ) from exc

    try:
        inner = json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError) as exc:
        raise SyncEnvelopeError("decrypted sync payload is not valid JSON") from exc
    if not isinstance(inner, dict):
        raise SyncEnvelopeError("decrypted sync payload is not an object")
    return inner


@dataclass(slots=True, frozen=True)
class _V4EnvelopeFields:
    version: int
    epoch: int
    device_id: str
    comp: str
    n: int
    r: int
    p: int
    salt: bytes
    nonce: bytes
    ciphertext: bytes


def _parse_v4_fields(envelope: dict[str, Any]) -> _V4EnvelopeFields:
    if not isinstance(envelope, dict):
        raise SyncEnvelopeError("invalid envelope")
    version = envelope.get("corbula_sync")
    if not _is_int(version) or version < 0:
        raise SyncEnvelopeError("invalid corbula_sync version")
    epoch = envelope.get("epoch")
    if not _is_int(epoch) or epoch < 0:
        raise SyncEnvelopeError("invalid epoch")
    device_id = envelope.get("device_id")
    if not isinstance(device_id, str) or not device_id:
        raise SyncEnvelopeError("invalid device_id")
    comp = envelope.get("comp")
    if not isinstance(comp, str) or not comp or len(comp) > _MAX_COMP_LEN:
        raise SyncEnvelopeError("invalid compression")
    if envelope.get("kdf") != KDF_NAME:
        raise SyncEnvelopeError("unsupported kdf")
    n, r, p = _validate_scrypt_params(envelope.get("kdf_params"))
    salt = _b64decode_exact(envelope.get("salt"), SALT_BYTES, "salt")
    nonce = _b64decode_exact(envelope.get("nonce"), NONCE_BYTES, "nonce")
    ciphertext = _b64decode_exact(envelope.get("ct"), None, "ct")
    if len(ciphertext) < _GCM_TAG_BYTES:
        raise SyncEnvelopeError("ciphertext shorter than GCM tag")
    return _V4EnvelopeFields(
        version=int(version),
        epoch=int(epoch),
        device_id=device_id,
        comp=comp,
        n=n,
        r=r,
        p=p,
        salt=salt,
        nonce=nonce,
        ciphertext=ciphertext,
    )


def encrypt_segment_v4(
    *,
    epoch: int,
    device_id: str,
    body: dict[str, Any],
    passphrase: str,
    salt: bytes,
) -> dict[str, Any]:
    """Compress and encrypt ``body`` into a ``corbula_sync: 4`` AEAD envelope."""
    if not _is_int(epoch) or epoch < 0:
        raise ValueError("epoch must be a non-negative integer")
    if not isinstance(device_id, str) or not device_id:
        raise ValueError("device_id must be a non-empty string")
    if not isinstance(passphrase, str) or not passphrase:
        raise ValueError("passphrase must be a non-empty string")
    if len(salt) != SALT_BYTES:
        raise ValueError("salt must be 16 bytes")
    nonce = secrets.token_bytes(NONCE_BYTES)
    master_key = _derive_master_key(
        passphrase, salt, DEFAULT_SCRYPT_N, DEFAULT_SCRYPT_R, DEFAULT_SCRYPT_P
    )
    seg_key = _derive_segment_key(master_key, nonce, domain=_SUBKEY_DOMAIN_V4)
    compressed = compress_json_body(body)
    ciphertext = AESGCM(seg_key).encrypt(nonce, compressed, _aad_v4(epoch, device_id))
    return {
        "corbula_sync": SEGMENT_VERSION_V3_ENC,
        "epoch": epoch,
        "device_id": device_id,
        "comp": COMP_GZIP,
        "kdf": KDF_NAME,
        "kdf_params": {
            "n": DEFAULT_SCRYPT_N,
            "r": DEFAULT_SCRYPT_R,
            "p": DEFAULT_SCRYPT_P,
        },
        "salt": base64.b64encode(salt).decode("ascii"),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ct": base64.b64encode(ciphertext).decode("ascii"),
    }


def decrypt_segment_v4(
    envelope: dict[str, Any],
    passphrase: str | None,
    *,
    max_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> dict[str, Any]:
    """Validate, decrypt, and bounded-decompress a ``corbula_sync: 4`` envelope."""
    _validate_max_bytes(max_bytes)
    fields = _parse_v4_fields(envelope)
    if not passphrase:
        raise SyncDecryptionError(
            "Encrypted sync segment requires a sync passphrase "
            "(configure it in Settings → Security)."
        )

    try:
        master_key = _derive_master_key(passphrase, fields.salt, fields.n, fields.r, fields.p)
    except ValueError as exc:
        raise SyncEnvelopeError("kdf_params rejected by scrypt") from exc
    seg_key = _derive_segment_key(master_key, fields.nonce, domain=_SUBKEY_DOMAIN_V4)
    aad = _aad_v4(
        fields.epoch,
        fields.device_id,
        version=fields.version,
        comp=fields.comp,
    )
    try:
        compressed = AESGCM(seg_key).decrypt(fields.nonce, fields.ciphertext, aad)
    except InvalidTag as exc:
        raise SyncDecryptionError(
            "Could not decrypt sync segment — check that the sync passphrase "
            "matches your other devices."
        ) from exc

    if fields.version != SEGMENT_VERSION_V3_ENC:
        raise SyncEnvelopeError("invalid corbula_sync version")
    if fields.comp != COMP_GZIP:
        raise SyncEnvelopeError("unsupported compression")
    return decompress_json_body(compressed, max_bytes=max_bytes)

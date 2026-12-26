"""Tests for sync segment compression & AEAD encryption (v2/v3/v4) and keyring store."""

from __future__ import annotations

import base64
import gzip
import json
import secrets
import tracemalloc
from typing import Any

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from corbula import config as cfg
from corbula.services import sync_crypto
from corbula.services.sync_crypto import (
    COMP_GZIP,
    SEGMENT_VERSION_V2,
    SEGMENT_VERSION_V3_ENC,
    SEGMENT_VERSION_V3_PLAIN,
    SyncDecryptionError,
    SyncEnvelopeError,
    clear_key_cache,
    compress_json_body,
    decode_plain_v3,
    decompress_json_body,
    decrypt_segment,
    decrypt_segment_v4,
    encode_plain_v3,
    encrypt_segment,
    encrypt_segment_v4,
    generate_salt,
)


def test_encrypt_decrypt_roundtrip_and_unique_nonces() -> None:
    clear_key_cache()
    salt = generate_salt()
    body = {
        "kind": "ops",
        "ops": [{"t": "upsert_folder", "uid": "u1", "name": "Secret Tax Docs"}],
    }
    env1 = encrypt_segment(
        epoch=2, device_id="dev-a", body=body, passphrase="correct-horse-battery", salt=salt
    )
    env2 = encrypt_segment(
        epoch=2, device_id="dev-a", body=body, passphrase="correct-horse-battery", salt=salt
    )

    assert env1["corbula_sync"] == SEGMENT_VERSION_V2
    assert env1["epoch"] == 2
    assert env1["device_id"] == "dev-a"
    assert env1["nonce"] != env2["nonce"]
    assert env1["ct"] != env2["ct"]
    assert "Secret Tax Docs" not in str(env1)

    assert decrypt_segment(env1, "correct-horse-battery") == body
    assert decrypt_segment(env2, "correct-horse-battery") == body


def test_aad_and_ciphertext_tampering_fail_authentication() -> None:
    salt = generate_salt()
    body = {"kind": "ops", "ops": []}
    env = encrypt_segment(
        epoch=1, device_id="dev-a", body=body, passphrase="my-sync-passphrase", salt=salt
    )

    # Wrong or missing passphrase fails authentication.
    with pytest.raises(SyncDecryptionError):
        decrypt_segment(env, None)
    with pytest.raises(SyncDecryptionError):
        decrypt_segment(env, "wrong-passphrase")

    # Tampering with AAD-bound outer headers invalidates the GCM tag.
    tampered_epoch = dict(env, epoch=99)
    with pytest.raises(SyncDecryptionError):
        decrypt_segment(tampered_epoch, "my-sync-passphrase")

    tampered_dev = dict(env, device_id="dev-evil")
    with pytest.raises(SyncDecryptionError):
        decrypt_segment(tampered_dev, "my-sync-passphrase")

    # Flipping a bit in the ciphertext fails GCM verification.
    raw_ct = bytearray(base64.b64decode(env["ct"]))
    raw_ct[0] ^= 0x01
    tampered_ct = dict(env, ct=base64.b64encode(bytes(raw_ct)).decode("ascii"))
    with pytest.raises(SyncDecryptionError):
        decrypt_segment(tampered_ct, "my-sync-passphrase")


@pytest.mark.parametrize(
    "mutator",
    [
        lambda e: {**e, "epoch": -1},
        lambda e: {**e, "epoch": True},
        lambda e: {**e, "device_id": ""},
        lambda e: {**e, "kdf": "pbkdf2"},
        lambda e: {**e, "kdf_params": "bad"},
        lambda e: {**e, "kdf_params": {"n": 1 << 20, "r": 8, "p": 1}},  # DoS n
        lambda e: {**e, "kdf_params": {"n": 10000, "r": 8, "p": 1}},  # non power-of-2
        lambda e: {**e, "kdf_params": {"n": 16384, "r": 0, "p": 1}},
        lambda e: {**e, "kdf_params": {"n": 16384, "r": 8, "p": 99}},
        lambda e: {**e, "kdf_params": {"n": 65536, "r": 16, "p": 1}},  # > 32 MiB maxmem
        lambda e: {**e, "kdf_params": {"n": 32768, "r": 8, "p": 1}},  # OpenSSL maxmem overflow
        lambda e: {**e, "salt": "not-base64!"},
        lambda e: {**e, "salt": base64.b64encode(b"short").decode("ascii")},
        lambda e: {**e, "nonce": base64.b64encode(b"short").decode("ascii")},
        lambda e: {**e, "ct": base64.b64encode(b"too-short").decode("ascii")},
    ],
)
def test_malformed_envelopes_raise_sync_envelope_error(mutator: object) -> None:
    env = encrypt_segment(
        epoch=0,
        device_id="dev-a",
        body={"kind": "ops", "ops": []},
        passphrase="valid-passphrase",
        salt=generate_salt(),
    )
    bad = mutator(env)  # type: ignore[operator]
    with pytest.raises(SyncEnvelopeError):
        decrypt_segment(bad, "valid-passphrase")


def test_encrypt_rejects_bad_salt_and_cache_evicts_lru() -> None:
    with pytest.raises(ValueError, match="16 bytes"):
        encrypt_segment(
            epoch=0, device_id="dev-a", body={}, passphrase="valid-passphrase", salt=b"short"
        )

    clear_key_cache()
    for i in range(sync_crypto._KEY_CACHE_MAX + 2):
        salt = bytes([i]) * 16
        sync_crypto._derive_master_key("valid-passphrase", salt, 1024, 8, 1)
    assert len(sync_crypto._master_key_cache) == sync_crypto._KEY_CACHE_MAX
    clear_key_cache()
    assert len(sync_crypto._master_key_cache) == 0


def test_sync_passphrase_store_roundtrip_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    store: dict[tuple[str, str], str] = {}

    class _MissingError(Exception):
        pass

    monkeypatch.setattr(cfg.keyring.errors, "PasswordDeleteError", _MissingError)
    monkeypatch.setattr(cfg.keyring, "get_password", lambda s, k: store.get((s, k)))
    monkeypatch.setattr(cfg.keyring, "set_password", lambda s, k, v: store.__setitem__((s, k), v))

    def _delete(s: str, k: str) -> None:
        if (s, k) not in store:
            raise _MissingError
        del store[(s, k)]

    monkeypatch.setattr(cfg.keyring, "delete_password", _delete)

    assert cfg.SyncPassphraseStore.load() is None
    cfg.SyncPassphraseStore.clear()  # absent entry is a no-op

    with pytest.raises(ValueError, match="at least 8"):
        cfg.SyncPassphraseStore.store("short")
    with pytest.raises(ValueError, match="at most 256"):
        cfg.SyncPassphraseStore.store("x" * 300)

    cfg.SyncPassphraseStore.store("  strong-sync-pass  ")
    assert cfg.SyncPassphraseStore.load() == "strong-sync-pass"

    cfg.SyncPassphraseStore.clear()
    assert cfg.SyncPassphraseStore.load() is None


def _realistic_snapshot_body(item_count: int = 500) -> dict[str, Any]:
    ops: list[dict[str, Any]] = [
        {
            "t": "upsert_folder",
            "uid": f"fld{i:04d}",
            "parent_uid": None if i == 0 else f"fld{i - 1:04d}",
            "name": f"Archive Folder {i}",
            "sort_order": i,
            "color": "#4f8cff",
            "hlc": f"1735140000{i:03d}.000001.dev-a",
        }
        for i in range(25)
    ]
    ops.extend(
        {
            "t": "link_item",
            "folder_uid": f"fld{i % 25:04d}",
            "chat_id": -1001234567890,
            "message_id": 1000 + i,
            "hlc": f"1735140001{i % 1000:03d}.{i:06d}.dev-a",
        }
        for i in range(item_count)
    )
    return {
        "kind": "snapshot",
        "compacted_up_to_msg_id": 4200,
        "ops": ops,
        "tombstones": [],
    }


def test_plain_v3_roundtrip_and_compression_ratio() -> None:
    body = _realistic_snapshot_body(500)
    raw_size = len(json.dumps(body, separators=(",", ":")).encode("utf-8"))
    env = encode_plain_v3(epoch=3, device_id="dev-a", body=body)

    assert env["corbula_sync"] == SEGMENT_VERSION_V3_PLAIN
    assert env["epoch"] == 3
    assert env["device_id"] == "dev-a"
    assert env["comp"] == COMP_GZIP
    encoded_size = len(json.dumps(env, separators=(",", ":")).encode("utf-8"))
    assert encoded_size < raw_size // 4
    assert decode_plain_v3(env) == body


def test_encrypt_decrypt_v4_roundtrip_compression_and_domain_separation() -> None:
    clear_key_cache()
    salt = generate_salt()
    body = _realistic_snapshot_body(500)
    raw_size = len(json.dumps(body, separators=(",", ":")).encode("utf-8"))

    env1 = encrypt_segment_v4(
        epoch=4, device_id="dev-a", body=body, passphrase="correct-horse-battery", salt=salt
    )
    env2 = encrypt_segment_v4(
        epoch=4, device_id="dev-a", body=body, passphrase="correct-horse-battery", salt=salt
    )

    assert env1["corbula_sync"] == SEGMENT_VERSION_V3_ENC
    assert env1["epoch"] == 4
    assert env1["device_id"] == "dev-a"
    assert env1["comp"] == COMP_GZIP
    assert env1["nonce"] != env2["nonce"]
    assert env1["ct"] != env2["ct"]
    assert "Archive Folder" not in str(env1)
    encoded_size = len(json.dumps(env1, separators=(",", ":")).encode("utf-8"))
    assert encoded_size < raw_size // 4

    assert decrypt_segment_v4(env1, "correct-horse-battery") == body
    assert decrypt_segment_v4(env2, "correct-horse-battery") == body

    # Cross-version replay between v2 and v4 fails authentication (domain + AAD separation).
    v2_env = encrypt_segment(
        epoch=4, device_id="dev-a", body=body, passphrase="correct-horse-battery", salt=salt
    )
    with pytest.raises(SyncDecryptionError):
        decrypt_segment_v4(
            {**v2_env, "corbula_sync": 4, "comp": COMP_GZIP},
            "correct-horse-battery",
        )
    with pytest.raises(SyncDecryptionError):
        decrypt_segment({**env1, "corbula_sync": 2}, "correct-horse-battery")


def test_v4_aad_and_passphrase_tampering_raise_decryption_error() -> None:
    salt = generate_salt()
    body = {"kind": "snapshot", "ops": []}
    env = encrypt_segment_v4(
        epoch=5, device_id="dev-a", body=body, passphrase="my-sync-passphrase", salt=salt
    )

    with pytest.raises(SyncDecryptionError):
        decrypt_segment_v4(env, None)
    with pytest.raises(SyncDecryptionError):
        decrypt_segment_v4(env, "wrong-passphrase")

    for tampered in (
        dict(env, epoch=99),
        dict(env, device_id="dev-evil"),
        dict(env, corbula_sync=2),
        dict(env, comp="none"),
    ):
        with pytest.raises(SyncDecryptionError):
            decrypt_segment_v4(tampered, "my-sync-passphrase")

    raw_ct = bytearray(base64.b64decode(env["ct"]))
    raw_ct[0] ^= 0x01
    tampered_ct = dict(env, ct=base64.b64encode(bytes(raw_ct)).decode("ascii"))
    with pytest.raises(SyncDecryptionError):
        decrypt_segment_v4(tampered_ct, "my-sync-passphrase")


def test_v4_valid_gcm_with_corrupt_gzip_or_non_dict_raises_envelope_error() -> None:
    salt = generate_salt()
    passphrase = "my-sync-passphrase"
    nonce = b"\x01" * sync_crypto.NONCE_BYTES
    master = sync_crypto._derive_master_key(
        passphrase,
        salt,
        sync_crypto.DEFAULT_SCRYPT_N,
        sync_crypto.DEFAULT_SCRYPT_R,
        sync_crypto.DEFAULT_SCRYPT_P,
    )
    seg_key = sync_crypto._derive_segment_key(master, nonce, domain=sync_crypto._SUBKEY_DOMAIN_V4)

    def _wrap(plaintext: bytes, *, version: int = 4, comp: str = COMP_GZIP) -> dict[str, Any]:
        ct = AESGCM(seg_key).encrypt(
            nonce,
            plaintext,
            sync_crypto._aad_v4(1, "dev-a", version=version, comp=comp),
        )
        return {
            "corbula_sync": version,
            "epoch": 1,
            "device_id": "dev-a",
            "comp": comp,
            "kdf": sync_crypto.KDF_NAME,
            "kdf_params": {
                "n": sync_crypto.DEFAULT_SCRYPT_N,
                "r": sync_crypto.DEFAULT_SCRYPT_R,
                "p": sync_crypto.DEFAULT_SCRYPT_P,
            },
            "salt": base64.b64encode(salt).decode("ascii"),
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ct": base64.b64encode(ct).decode("ascii"),
        }

    # Corrupted gzip, non-UTF-8, invalid JSON, and non-object JSON map to SyncEnvelopeError.
    for payload in (
        b"not-a-gzip-stream",
        gzip.compress(b"\xff\xfe", mtime=0),
        gzip.compress(b"{not-json", mtime=0),
        gzip.compress(b"[1,2,3]", mtime=0),
    ):
        with pytest.raises(SyncEnvelopeError):
            decrypt_segment_v4(_wrap(payload), passphrase)

    # Even with a validly authenticated GCM tag, wrong version/comp is rejected.
    valid_gz = compress_json_body({"kind": "ops", "ops": []})
    with pytest.raises(SyncEnvelopeError):
        decrypt_segment_v4(_wrap(valid_gz, version=3), passphrase)
    with pytest.raises(SyncEnvelopeError):
        decrypt_segment_v4(_wrap(valid_gz, comp="zstd"), passphrase)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda _e: "not-a-dict",
        lambda e: {**e, "corbula_sync": 2},
        lambda e: {**e, "corbula_sync": 3.0},
        lambda e: {**e, "corbula_sync": True},
        lambda e: {**e, "epoch": -1},
        lambda e: {**e, "epoch": True},
        lambda e: {**e, "device_id": ""},
        lambda e: {**e, "comp": "deflate"},
        lambda e: {**e, "body_gz": ""},
        lambda e: {**e, "body_gz": "not-base64!"},
        lambda e: {**e, "body_gz": base64.b64encode(b"not-gzip").decode("ascii")},
    ],
)
def test_malformed_v3_envelopes_raise_sync_envelope_error(mutator: object) -> None:
    env = encode_plain_v3(epoch=0, device_id="dev-a", body={"kind": "ops", "ops": []})
    bad = mutator(env)  # type: ignore[operator]
    with pytest.raises(SyncEnvelopeError):
        decode_plain_v3(bad)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda _e: "not-a-dict",
        lambda e: {**e, "corbula_sync": "4"},
        lambda e: {**e, "corbula_sync": True},
        lambda e: {**e, "epoch": -1},
        lambda e: {**e, "epoch": True},
        lambda e: {**e, "device_id": ""},
        lambda e: {**e, "comp": ""},
        lambda e: {**e, "comp": 123},
        lambda e: {**e, "comp": "x" * 64},
        lambda e: {**e, "kdf": "pbkdf2"},
        lambda e: {**e, "kdf_params": "bad"},
        lambda e: {**e, "kdf_params": {"n": 1 << 20, "r": 8, "p": 1}},
        lambda e: {**e, "kdf_params": {"n": 32768, "r": 8, "p": 1}},
        lambda e: {**e, "salt": "not-base64!"},
        lambda e: {**e, "salt": base64.b64encode(b"short").decode("ascii")},
        lambda e: {**e, "nonce": base64.b64encode(b"short").decode("ascii")},
        lambda e: {**e, "ct": base64.b64encode(b"too-short").decode("ascii")},
    ],
)
def test_malformed_v4_envelopes_raise_sync_envelope_error(mutator: object) -> None:
    env = encrypt_segment_v4(
        epoch=0,
        device_id="dev-a",
        body={"kind": "ops", "ops": []},
        passphrase="valid-passphrase",
        salt=generate_salt(),
    )
    bad = mutator(env)  # type: ignore[operator]
    with pytest.raises(SyncEnvelopeError):
        decrypt_segment_v4(bad, "valid-passphrase")


def test_decompress_json_body_anti_zip_bomb() -> None:
    # 16 MiB repetitive JSON compresses to ~16 KiB; decompression must abort
    # immediately once max_bytes is crossed without allocating the full buffer.
    bomb_json = b'{"pad":"' + (b"a" * (16 * 1024 * 1024)) + b'"}'
    bomb_gz = gzip.compress(bomb_json, compresslevel=6, mtime=0)
    assert len(bomb_gz) < 64 * 1024

    tracemalloc.start()
    try:
        before_current, _ = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        with pytest.raises(SyncEnvelopeError, match="exceeds size limit"):
            decompress_json_body(bomb_gz, max_bytes=4096)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak - before_current < 2 * 1024 * 1024

    # End-to-end anti-zip-bomb enforcement on decode_plain_v3 and decrypt_segment_v4.
    bomb_v3 = {
        "corbula_sync": SEGMENT_VERSION_V3_PLAIN,
        "epoch": 1,
        "device_id": "dev-a",
        "comp": COMP_GZIP,
        "body_gz": base64.b64encode(bomb_gz).decode("ascii"),
    }
    with pytest.raises(SyncEnvelopeError, match="exceeds size limit"):
        decode_plain_v3(bomb_v3, max_bytes=4096)

    exact_body = {"k": "x" * sync_crypto._DECOMPRESS_CHUNK_BYTES}
    big_v4 = encrypt_segment_v4(
        epoch=1,
        device_id="dev-a",
        body=exact_body,
        passphrase="valid-passphrase",
        salt=generate_salt(),
    )
    with pytest.raises(SyncEnvelopeError, match="exceeds size limit"):
        decrypt_segment_v4(big_v4, "valid-passphrase", max_bytes=4096)


def test_decompress_json_body_boundaries_and_encoder_validation() -> None:
    # Exact boundary (including multi-chunk output at _DECOMPRESS_CHUNK_BYTES) succeeds,
    # while max_bytes - 1 aborts.
    prefix = '{"k":"'
    suffix = '"}'
    exact_size = sync_crypto._DECOMPRESS_CHUNK_BYTES
    exact_body = {"k": "x" * (exact_size - len(prefix) - len(suffix))}
    exact_gz = compress_json_body(exact_body)
    assert decompress_json_body(exact_gz, max_bytes=exact_size) == exact_body
    with pytest.raises(SyncEnvelopeError, match="exceeds size limit"):
        decompress_json_body(exact_gz, max_bytes=exact_size - 1)

    # Multi-chunk compressed input (> 64 KiB compressed) round-trips cleanly,
    # including when the final chunk contains only gzip trailer bytes (0 output bytes).
    incompressible = {"blob": base64.b64encode(secrets.token_bytes(72 * 1024)).decode("ascii")}
    large_gz = compress_json_body(incompressible)
    assert len(large_gz) > sync_crypto._DECOMPRESS_CHUNK_BYTES
    assert decompress_json_body(large_gz) == incompressible

    trailer_only_chunk = gzip.compress(b'{"ok":1}', compresslevel=6, mtime=0)
    # Pad an extra FEXTRA gzip header so the compressed length crosses 64 KiB
    # and the final input chunk carries only the 8-byte trailer.
    extra_len = sync_crypto._DECOMPRESS_CHUNK_BYTES - len(trailer_only_chunk) + 4
    padded_gz = bytearray(trailer_only_chunk[:10])
    padded_gz[3] |= 0x04  # FEXTRA flag
    padded_gz.extend(extra_len.to_bytes(2, "little"))
    padded_gz.extend(b"\x00" * extra_len)
    padded_gz.extend(trailer_only_chunk[10:])
    assert decompress_json_body(bytes(padded_gz)) == {"ok": 1}

    # Empty, truncated, and trailing-data streams are rejected.
    with pytest.raises(SyncEnvelopeError, match="empty"):
        decompress_json_body(b"")
    with pytest.raises(SyncEnvelopeError, match="truncated"):
        decompress_json_body(exact_gz[:-4])
    with pytest.raises(SyncEnvelopeError, match="trailing"):
        decompress_json_body(exact_gz + b"junk")
    with pytest.raises(SyncEnvelopeError, match="trailing"):
        decompress_json_body(exact_gz + exact_gz)
    # Trailing data in a subsequent input chunk past _DECOMPRESS_CHUNK_BYTES.
    with pytest.raises(SyncEnvelopeError, match="trailing"):
        decompress_json_body(large_gz + (b"x" * sync_crypto._DECOMPRESS_CHUNK_BYTES))


def test_v3_v4_encoder_and_decoder_input_validation() -> None:
    sample_gz = compress_json_body({"ok": 1})
    with pytest.raises(ValueError, match="max_bytes"):
        decompress_json_body(sample_gz, max_bytes=0)
    with pytest.raises(ValueError, match="max_bytes"):
        decompress_json_body(sample_gz, max_bytes=True)
    with pytest.raises(ValueError, match="max_bytes"):
        decode_plain_v3({}, max_bytes=0)
    with pytest.raises(ValueError, match="max_bytes"):
        decrypt_segment_v4({}, None, max_bytes=0)
    with pytest.raises(ValueError, match="body must be a dict"):
        compress_json_body([1, 2, 3])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="epoch"):
        encode_plain_v3(epoch=-1, device_id="dev-a", body={})
    with pytest.raises(ValueError, match="device_id"):
        encode_plain_v3(epoch=0, device_id="", body={})
    with pytest.raises(ValueError, match="epoch"):
        encrypt_segment_v4(
            epoch=-1, device_id="dev-a", body={}, passphrase="valid-passphrase", salt=b"0" * 16
        )
    with pytest.raises(ValueError, match="device_id"):
        encrypt_segment_v4(
            epoch=0, device_id="", body={}, passphrase="valid-passphrase", salt=b"0" * 16
        )
    with pytest.raises(ValueError, match="passphrase"):
        encrypt_segment_v4(epoch=0, device_id="dev-a", body={}, passphrase="", salt=b"0" * 16)
    with pytest.raises(ValueError, match="16 bytes"):
        encrypt_segment_v4(
            epoch=0, device_id="dev-a", body={}, passphrase="valid-passphrase", salt=b"short"
        )

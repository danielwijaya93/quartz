"""Self-contained WebAuthn (Passkey) registration and assertion verification.

Uses Python standard library + ``cryptography`` (installed as system package
``python3-cryptography`` on Debian/Ubuntu) with a minimal RFC 8949 CBOR decoder
so no extra pip packages are required as root.

Supports:
- ES256 (ECDSA P-256 + SHA-256, COSE alg -7)
- EdDSA (Ed25519, COSE alg -8)
- RS256 (RSASSA-PKCS1-v1_5 + SHA-256, COSE alg -257)
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa

COSE_ALG_ES256 = -7
COSE_ALG_EDDSA = -8
COSE_ALG_RS256 = -257

SUPPORTED_COSE_ALGS: tuple[int, ...] = (COSE_ALG_EDDSA, COSE_ALG_ES256, COSE_ALG_RS256)

# Authenticator data flags
FLAG_UP = 0x01  # User Present
FLAG_UV = 0x04  # User Verified (biometrics / PIN)
FLAG_BE = 0x08  # Backup Eligibility
FLAG_BS = 0x10  # Backup State
FLAG_AT = 0x40  # Attested Credential Data included


class WebAuthnError(ValueError):
    """Raised when WebAuthn registration or assertion verification fails."""


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    if not isinstance(text, str) or not text:
        raise WebAuthnError("Expected non-empty base64url string")
    pad = "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode(text + pad)
    except Exception as exc:
        raise WebAuthnError(f"Invalid base64url encoding: {exc}") from exc


# ---------------------------------------------------------------------------
# Minimal RFC 8949 CBOR decoder (subset needed for WebAuthn attestation & COSE)
# ---------------------------------------------------------------------------


def _cbor_read_uint(data: bytes, pos: int, ai: int) -> tuple[int, int]:
    if ai < 24:
        return ai, pos
    if ai == 24:
        return data[pos], pos + 1
    if ai == 25:
        return struct.unpack_from(">H", data, pos)[0], pos + 2
    if ai == 26:
        return struct.unpack_from(">I", data, pos)[0], pos + 4
    if ai == 27:
        return struct.unpack_from(">Q", data, pos)[0], pos + 8
    raise WebAuthnError(f"Unsupported CBOR additional info: {ai}")


_MAX_CBOR_DEPTH = 32


def _cbor_decode_one(data: bytes, pos: int, depth: int = 0) -> tuple[Any, int]:
    if depth > _MAX_CBOR_DEPTH:
        raise WebAuthnError("CBOR nesting depth exceeded")
    if pos >= len(data):
        raise WebAuthnError("Truncated CBOR input")
    initial = data[pos]
    pos += 1
    major = initial >> 5
    ai = initial & 0x1F

    if major == 0:  # unsigned int
        val, pos = _cbor_read_uint(data, pos, ai)
        return val, pos
    if major == 1:  # negative int
        val, pos = _cbor_read_uint(data, pos, ai)
        return -1 - val, pos
    if major == 2:  # byte string
        length, pos = _cbor_read_uint(data, pos, ai)
        end = pos + length
        if end > len(data):
            raise WebAuthnError("Truncated CBOR byte string")
        return data[pos:end], end
    if major == 3:  # text string
        length, pos = _cbor_read_uint(data, pos, ai)
        end = pos + length
        if end > len(data):
            raise WebAuthnError("Truncated CBOR text string")
        return data[pos:end].decode("utf-8"), end
    if major == 4:  # array
        length, pos = _cbor_read_uint(data, pos, ai)
        arr = []
        for _ in range(length):
            item, pos = _cbor_decode_one(data, pos, depth + 1)
            arr.append(item)
        return arr, pos
    if major == 5:  # map
        length, pos = _cbor_read_uint(data, pos, ai)
        mp: dict[Any, Any] = {}
        for _ in range(length):
            k, pos = _cbor_decode_one(data, pos, depth + 1)
            if not isinstance(k, (int, str, bytes)):
                raise WebAuthnError("CBOR map key must be int, str, or bytes")
            v, pos = _cbor_decode_one(data, pos, depth + 1)
            mp[k] = v
        return mp, pos
    if major == 6:  # tag (skip tag number, decode inner value)
        _, pos = _cbor_read_uint(data, pos, ai)
        return _cbor_decode_one(data, pos, depth + 1)
    if major == 7:  # simple values
        if ai == 20:
            return False, pos
        if ai == 21:
            return True, pos
        if ai in (22, 23):
            return None, pos
        raise WebAuthnError(f"Unsupported CBOR simple value: {ai}")
    raise WebAuthnError(f"Unsupported CBOR major type: {major}")


def cbor_decode(data: bytes) -> Any:
    """Decode the first CBOR item from ``data``."""
    try:
        value, _ = _cbor_decode_one(data, 0)
        return value
    except WebAuthnError:
        raise
    except (IndexError, struct.error, UnicodeDecodeError, TypeError, RecursionError) as exc:
        raise WebAuthnError(f"Malformed CBOR data: {exc}") from exc


# ---------------------------------------------------------------------------
# COSE key parsing & signature verification
# ---------------------------------------------------------------------------


def cose_key_to_pem(cose: dict[Any, Any]) -> tuple[int, str]:
    """Convert a decoded COSE public key map to ``(alg, pem_str)``."""
    if not isinstance(cose, dict):
        raise WebAuthnError("COSE public key must be a CBOR map")
    kty = cose.get(1)
    alg = cose.get(3)

    if alg == COSE_ALG_ES256 and kty == 2:
        crv = cose.get(-1)
        x = cose.get(-2)
        y = cose.get(-3)
        if crv != 1 or not isinstance(x, bytes) or not isinstance(y, bytes) or len(x) != 32 or len(y) != 32:
            raise WebAuthnError("Invalid ES256 (P-256) COSE key parameters")
        try:
            pub = ec.EllipticCurvePublicNumbers(
                int.from_bytes(x, "big"),
                int.from_bytes(y, "big"),
                ec.SECP256R1(),
            ).public_key()
        except ValueError as exc:
            raise WebAuthnError(f"Invalid ES256 (P-256) public key point: {exc}") from exc
        pem = pub.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii")
        return COSE_ALG_ES256, pem

    if alg == COSE_ALG_EDDSA and kty == 1:
        crv = cose.get(-1)
        x = cose.get(-2)
        if crv != 6 or not isinstance(x, bytes) or len(x) != 32:
            raise WebAuthnError("Invalid EdDSA (Ed25519) COSE key parameters")
        try:
            pub_ed = ed25519.Ed25519PublicKey.from_public_bytes(x)
        except ValueError as exc:
            raise WebAuthnError(f"Invalid EdDSA (Ed25519) public key: {exc}") from exc
        pem = pub_ed.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii")
        return COSE_ALG_EDDSA, pem

    if alg == COSE_ALG_RS256 and kty == 3:
        n = cose.get(-1)
        e = cose.get(-2)
        if not isinstance(n, bytes) or not isinstance(e, bytes):
            raise WebAuthnError("Invalid RS256 COSE key parameters")
        n_int = int.from_bytes(n, "big")
        e_int = int.from_bytes(e, "big")
        if n_int.bit_length() < 2048 or e_int < 3 or e_int % 2 == 0:
            raise WebAuthnError("Invalid RS256 modulus/exponent")
        try:
            pub_rsa = rsa.RSAPublicNumbers(e_int, n_int).public_key()
        except ValueError as exc:
            raise WebAuthnError(f"Invalid RS256 public key: {exc}") from exc
        pem = pub_rsa.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii")
        return COSE_ALG_RS256, pem

    raise WebAuthnError(f"Unsupported COSE key type/algorithm: kty={kty}, alg={alg}")


def verify_cose_signature(alg: int, public_key_pem: str, signed_data: bytes, signature: bytes) -> None:
    """Verify a WebAuthn signature using the stored PEM public key."""
    pub = serialization.load_pem_public_key(public_key_pem.encode("ascii"))
    try:
        if alg == COSE_ALG_ES256:
            if not isinstance(pub, ec.EllipticCurvePublicKey):
                raise WebAuthnError("Stored key is not an EC public key")
            pub.verify(signature, signed_data, ec.ECDSA(hashes.SHA256()))
        elif alg == COSE_ALG_EDDSA:
            if not isinstance(pub, ed25519.Ed25519PublicKey):
                raise WebAuthnError("Stored key is not an Ed25519 public key")
            pub.verify(signature, signed_data)
        elif alg == COSE_ALG_RS256:
            if not isinstance(pub, rsa.RSAPublicKey):
                raise WebAuthnError("Stored key is not an RSA public key")
            pub.verify(signature, signed_data, padding.PKCS1v15(), hashes.SHA256())
        else:
            raise WebAuthnError(f"Unsupported COSE algorithm: {alg}")
    except InvalidSignature as exc:
        raise WebAuthnError("Invalid WebAuthn cryptographic signature") from exc


# ---------------------------------------------------------------------------
# Credential record & atomic store
# ---------------------------------------------------------------------------


@dataclass
class StoredCredential:
    credential_id: str  # base64url
    alg: int
    public_key_pem: str
    sign_count: int
    label: str
    transports: list[str]
    aaguid: str
    backed_up: bool
    registered_at: float
    last_used_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "credential_id": self.credential_id,
            "alg": self.alg,
            "public_key_pem": self.public_key_pem,
            "sign_count": self.sign_count,
            "label": self.label,
            "transports": self.transports,
            "aaguid": self.aaguid,
            "backed_up": self.backed_up,
            "registered_at": self.registered_at,
            "last_used_at": self.last_used_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StoredCredential:
        return cls(
            credential_id=str(data["credential_id"]),
            alg=int(data["alg"]),
            public_key_pem=str(data["public_key_pem"]),
            sign_count=int(data.get("sign_count", 0)),
            label=str(data.get("label", "Phone Passkey")),
            transports=list(data.get("transports", ["internal", "hybrid"])),
            aaguid=str(data.get("aaguid", "")),
            backed_up=bool(data.get("backed_up", False)),
            registered_at=float(data.get("registered_at", 0.0)),
            last_used_at=float(data["last_used_at"]) if data.get("last_used_at") is not None else None,
        )


def load_credentials(path: Path) -> list[StoredCredential]:
    """Load stored WebAuthn credentials. Fails closed if file is corrupt."""
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("credentials"), list):
        raise WebAuthnError(f"Corrupt credentials file: {path}")
    return [StoredCredential.from_dict(item) for item in raw["credentials"]]


def save_credentials(path: Path, creds: list[StoredCredential]) -> None:
    """Atomically write + fsync + rename + fsync credentials file (mode 0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    payload = json.dumps({"version": 1, "credentials": [c.to_dict() for c in creds]}, indent=2).encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    os.chmod(path, 0o600)
    dir_fd = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


# ---------------------------------------------------------------------------
# Registration & assertion verification
# ---------------------------------------------------------------------------


def _verify_client_data(
    client_data_b64: str,
    *,
    expected_type: str,
    expected_challenge_b64: str,
    expected_origin: str,
) -> bytes:
    raw = b64url_decode(client_data_b64)
    try:
        client_data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise WebAuthnError(f"Malformed clientDataJSON: {exc}") from exc
    if not isinstance(client_data, dict):
        raise WebAuthnError("clientDataJSON must be a JSON object")
    if client_data.get("type") != expected_type:
        raise WebAuthnError(f"Unexpected clientData type: {client_data.get('type')!r}")
    if client_data.get("challenge") != expected_challenge_b64:
        raise WebAuthnError("WebAuthn challenge mismatch")
    if client_data.get("origin") != expected_origin:
        raise WebAuthnError(
            f"WebAuthn origin mismatch: got {client_data.get('origin')!r}, expected {expected_origin!r}"
        )
    if client_data.get("crossOrigin") is True:
        raise WebAuthnError("Cross-origin WebAuthn ceremonies are forbidden")
    return raw


def verify_registration(
    *,
    response_json: dict[str, Any],
    expected_challenge_b64: str,
    expected_rp_id: str,
    expected_origin: str,
    label: str = "Phone Passkey",
) -> StoredCredential:
    """Verify a WebAuthn ``navigator.credentials.create`` response and return a ``StoredCredential``."""
    resp = response_json.get("response")
    if not isinstance(resp, dict):
        raise WebAuthnError("Missing WebAuthn response object")

    _verify_client_data(
        resp.get("clientDataJSON", ""),
        expected_type="webauthn.create",
        expected_challenge_b64=expected_challenge_b64,
        expected_origin=expected_origin,
    )

    att_raw = b64url_decode(resp.get("attestationObject", ""))
    att = cbor_decode(att_raw)
    if not isinstance(att, dict) or not isinstance(att.get("authData"), bytes):
        raise WebAuthnError("Malformed attestationObject")

    auth_data: bytes = att["authData"]
    if len(auth_data) < 55:
        raise WebAuthnError("authData too short for attested credential data")

    rp_id_hash = auth_data[:32]
    expected_rp_hash = hashlib.sha256(expected_rp_id.encode("utf-8")).digest()
    if rp_id_hash != expected_rp_hash:
        raise WebAuthnError("rpIdHash mismatch")

    flags = auth_data[32]
    if not (flags & FLAG_UP):
        raise WebAuthnError("User Present (UP) flag not set")
    if not (flags & FLAG_UV):
        raise WebAuthnError("User Verified (UV) biometric flag not set")
    if not (flags & FLAG_AT):
        raise WebAuthnError("Attested credential data (AT) flag not set")

    sign_count = struct.unpack_from(">I", auth_data, 33)[0]
    aaguid_bytes = auth_data[37:53]
    aaguid = (
        f"{aaguid_bytes[0:4].hex()}-{aaguid_bytes[4:6].hex()}-{aaguid_bytes[6:8].hex()}-"
        f"{aaguid_bytes[8:10].hex()}-{aaguid_bytes[10:16].hex()}"
    )
    cred_id_len = struct.unpack_from(">H", auth_data, 53)[0]
    if cred_id_len == 0 or cred_id_len > 1023:
        raise WebAuthnError(f"Invalid credential ID length: {cred_id_len}")
    cred_id_end = 55 + cred_id_len
    if cred_id_end >= len(auth_data):
        raise WebAuthnError("Truncated credential ID in authData")

    cred_id_bytes = auth_data[55:cred_id_end]
    cred_id_b64 = b64url_encode(cred_id_bytes)
    cose_map = cbor_decode(auth_data[cred_id_end:])
    alg, pem = cose_key_to_pem(cose_map)

    transports = resp.get("transports")
    if not isinstance(transports, list) or not all(isinstance(t, str) for t in transports):
        transports = ["internal", "hybrid"]

    return StoredCredential(
        credential_id=cred_id_b64,
        alg=alg,
        public_key_pem=pem,
        sign_count=sign_count,
        label=label,
        transports=transports,
        aaguid=aaguid,
        backed_up=bool(flags & FLAG_BS),
        registered_at=time.time(),
    )


def verify_assertion(
    *,
    response_json: dict[str, Any],
    credentials: list[StoredCredential],
    expected_challenge_b64: str,
    expected_rp_id: str,
    expected_origin: str,
) -> StoredCredential:
    """Verify a WebAuthn ``navigator.credentials.get`` assertion against stored credentials.

    Updates ``sign_count`` and ``last_used_at`` on the matched ``StoredCredential`` in place
    and returns it.
    """
    cred_id = response_json.get("id")
    if not isinstance(cred_id, str) or not cred_id:
        raise WebAuthnError("Missing credential id")

    matched = next((c for c in credentials if c.credential_id == cred_id), None)
    if matched is None:
        raise WebAuthnError("Unknown credential id")

    resp = response_json.get("response")
    if not isinstance(resp, dict):
        raise WebAuthnError("Missing WebAuthn assertion response")

    client_data_raw = _verify_client_data(
        resp.get("clientDataJSON", ""),
        expected_type="webauthn.get",
        expected_challenge_b64=expected_challenge_b64,
        expected_origin=expected_origin,
    )

    auth_data = b64url_decode(resp.get("authenticatorData", ""))
    signature = b64url_decode(resp.get("signature", ""))
    if len(auth_data) < 37:
        raise WebAuthnError("authenticatorData too short")

    rp_id_hash = auth_data[:32]
    expected_rp_hash = hashlib.sha256(expected_rp_id.encode("utf-8")).digest()
    if rp_id_hash != expected_rp_hash:
        raise WebAuthnError("rpIdHash mismatch")

    flags = auth_data[32]
    if not (flags & FLAG_UP):
        raise WebAuthnError("User Present (UP) flag not set")
    if not (flags & FLAG_UV):
        raise WebAuthnError("User Verified (UV) biometric flag not set")

    sign_count = struct.unpack_from(">I", auth_data, 33)[0]
    # Per WebAuthn §7.2: if either stored or reported counter is non-zero, it must strictly increase.
    if (matched.sign_count > 0 or sign_count > 0) and sign_count <= matched.sign_count:
        raise WebAuthnError(f"Authenticator signCount did not increase ({sign_count} <= {matched.sign_count})")

    client_data_hash = hashlib.sha256(client_data_raw).digest()
    verify_cose_signature(matched.alg, matched.public_key_pem, auth_data + client_data_hash, signature)

    matched.sign_count = sign_count
    matched.last_used_at = time.time()
    return matched

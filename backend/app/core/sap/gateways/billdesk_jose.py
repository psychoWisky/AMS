"""BillDesk "SYM JOSE": JSON -> JWE (alg=dir, enc=A256GCM) -> JWS (HS256) and back.

Request  (docs.billdesk.io/reference/authentications-and-endpoints, steps 1-4): the JSON request is encrypted as a compact JWE
(`alg=dir`, `enc=A256GCM`, `kid`, custom `clientid` header; the key is the encryption password used as its UTF-8 bytes), and that JWE string is
the payload of a compact JWS signed with HMAC (`kid`, `clientid`; the key is the signing password as UTF-8 bytes). The JWS is the request body.
Response: verify the JWS with the signing key FIRST, then decrypt the JWE with the encryption key.

Parameters fixed by AVFU's decision (the guide leaves them open): JWS alg HS256, one Key ID for both headers.
Built on `cryptography` + `hmac` only (python-jose cannot add the custom header and has known advisories). Nothing here logs or raises with token
or key material: every failure is a `JoseError` with a fixed message."""
import base64
import hashlib
import hmac
import json
import os
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENC = "A256GCM"
JWS_ALG = "HS256"
MAX_TOKEN_BYTES = 262_144            # bounds what a response may make us decode
_IV_LEN, _TAG_LEN, _KEY_LEN = 12, 16, 32


class JoseError(Exception):
    """Any protect/verify/decrypt failure. The message is fixed text: never token or key material."""


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _b64d(s: str) -> bytes:
    if not s or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_" for c in s):
        raise JoseError("malformed token")
    try:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    except ValueError:
        raise JoseError("malformed token") from None


def _json(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


class Jose:
    """Holds the keys for one merchant integration. `enc_password` must be exactly 32 bytes (AES-256) as UTF-8; `sign_password` non-empty."""

    def __init__(self, *, key_id: str, client_id: str, enc_password: str, sign_password: str) -> None:
        enc_key, sign_key = enc_password.encode("utf-8"), sign_password.encode("utf-8")
        if len(enc_key) != _KEY_LEN:
            raise JoseError("the encryption password must be exactly 32 bytes (AES-256)")
        if not sign_key or not key_id or not client_id:
            raise JoseError("incomplete JOSE configuration")
        self._key_id, self._client_id, self._enc_key, self._sign_key = key_id, client_id, enc_key, sign_key

    # ── request: JSON -> JWE -> JWS ──────────────────────────────────────────────────────────────────────────────────────────
    def protect(self, payload: dict) -> str:
        header = _b64e(_json({"alg": "dir", "enc": ENC, "kid": self._key_id, "clientid": self._client_id}))
        iv = os.urandom(_IV_LEN)
        sealed = AESGCM(self._enc_key).encrypt(iv, _json(payload), header.encode("ascii"))      # AAD = ASCII(protected header), RFC 7516
        jwe = f"{header}..{_b64e(iv)}.{_b64e(sealed[:-_TAG_LEN])}.{_b64e(sealed[-_TAG_LEN:])}"
        jws_header = _b64e(_json({"alg": JWS_ALG, "kid": self._key_id, "clientid": self._client_id}))
        signing_input = f"{jws_header}.{_b64e(jwe.encode('ascii'))}"
        sig = hmac.new(self._sign_key, signing_input.encode("ascii"), hashlib.sha256).digest()
        return f"{signing_input}.{_b64e(sig)}"

    # ── response: verify JWS, THEN decrypt JWE ───────────────────────────────────────────────────────────────────────────────
    def unprotect(self, token: str) -> dict:
        if not isinstance(token, str) or len(token) > MAX_TOKEN_BYTES:
            raise JoseError("malformed token")
        token = token.strip()
        parts = token.split(".")
        if len(parts) != 3:
            raise JoseError("malformed token")
        try:
            header = json.loads(_b64d(parts[0]))
        except (ValueError, UnicodeDecodeError):
            raise JoseError("malformed token") from None
        if not isinstance(header, dict) or header.get("alg") != JWS_ALG:        # whitelist: never "none", never an asymmetric/other HMAC algorithm
            raise JoseError("unexpected signature algorithm")
        expected = hmac.new(self._sign_key, f"{parts[0]}.{parts[1]}".encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _b64d(parts[2])):
            raise JoseError("signature verification failed")
        try:
            jwe = _b64d(parts[1]).decode("ascii")
        except UnicodeDecodeError:
            raise JoseError("malformed token") from None
        return self._decrypt(jwe)

    def _decrypt(self, jwe: str) -> dict:
        p = jwe.split(".")
        if len(p) != 5 or p[1] != "":                                             # `dir`: the encrypted-key segment is empty
            raise JoseError("malformed token")
        try:
            header = json.loads(_b64d(p[0]))
            if not isinstance(header, dict) or header.get("alg") != "dir" or header.get("enc") != ENC:
                raise JoseError("unexpected encryption algorithm")
            iv, ct, tag = _b64d(p[2]), _b64d(p[3]), _b64d(p[4])
            if len(iv) != _IV_LEN or len(tag) != _TAG_LEN:
                raise JoseError("malformed token")
            plain = AESGCM(self._enc_key).decrypt(iv, ct + tag, p[0].encode("ascii"))
            obj = json.loads(plain)
        except JoseError:
            raise
        except (InvalidTag, ValueError, UnicodeDecodeError):
            raise JoseError("decryption failed") from None
        if not isinstance(obj, dict):
            raise JoseError("malformed payload")
        return obj

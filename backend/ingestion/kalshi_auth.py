"""Kalshi request signing: RSA-PSS (SHA256, MGF1-SHA256, salt = digest length) or Ed25519, auto-detected from the key.

Key material may be a PEM file path, PEM text (possibly with literal "\\n" escapes) or bare base64 DER (PKCS#8 / traditional RSA).
Nothing here ever logs or returns key contents."""

from __future__ import annotations

import base64
import binascii
import os
import re
import time
from functools import lru_cache
from typing import Optional

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa


def parse_private_key(text: str):
    """PEM text (real or "\\n"-escaped newlines) or bare base64 DER -> private key object. Raises ValueError if unparsable."""
    t = (text or "").strip().strip('"').strip("'").replace("\\n", "\n").strip()
    if not t:
        raise ValueError("empty key")
    if "-----BEGIN" in t:
        try:
            return serialization.load_pem_private_key(t.encode("utf-8"), password=None)
        except (ValueError, TypeError) as e:
            raise ValueError("unparsable PEM private key") from e
    b64 = re.sub(r"\s+", "", t)
    try:
        der = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError) as e:
        raise ValueError("not PEM and not base64") from e
    try:
        return serialization.load_der_private_key(der, password=None)
    except (ValueError, TypeError) as e:
        raise ValueError("unparsable DER private key") from e


@lru_cache(maxsize=8)
def load_key_material(spec: str):
    """`spec` is a path to a key file, or the key itself (see parse_private_key)."""
    try:
        is_file = os.path.isfile(spec)
    except (OSError, ValueError):
        is_file = False
    if is_file:
        with open(spec, "rb") as f:
            return parse_private_key(f.read().decode("utf-8", "ignore"))
    return parse_private_key(spec)


def key_is_loadable(spec: Optional[str]) -> bool:
    if not spec:
        return False
    try:
        load_key_material(spec)
        return True
    except (ValueError, OSError):
        return False


def sign_message(private_key, message: str) -> str:
    data = message.encode("utf-8")
    if isinstance(private_key, ed25519.Ed25519PrivateKey):
        sig = private_key.sign(data)
    elif isinstance(private_key, rsa.RSAPrivateKey):
        sig = private_key.sign(
            data, padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256()
        )
    else:
        raise ValueError(f"unsupported key type {type(private_key).__name__}")
    return base64.b64encode(sig).decode("ascii")


def sign_ws_headers(
    key_id: str,
    private_key_pem_path: str,  # path to a key file OR the key text itself
    method: str = "GET",
    path: str = "/trade-api/ws/v2",
    ts_ms: Optional[int] = None,
) -> dict[str, str]:
    """Headers for the authenticated WS handshake / REST calls.
    message = str(timestamp_ms) + METHOD + path (path without query string)."""
    ts = int(time.time() * 1000) if ts_ms is None else int(ts_ms)
    key = load_key_material(private_key_pem_path)
    sig = sign_message(key, f"{ts}{method.upper()}{path}")
    return {
        "KALSHI-ACCESS-KEY": key_id,
        "KALSHI-ACCESS-TIMESTAMP": str(ts),
        "KALSHI-ACCESS-SIGNATURE": sig,
    }

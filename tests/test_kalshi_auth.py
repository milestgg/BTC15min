"""Key loading / signing (RSA-PSS and Ed25519) and credential resolution. Uses throwaway generated keys only."""

from __future__ import annotations

import base64
import logging

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

from backend.core import config as cfg
from backend.ingestion.kalshi_auth import key_is_loadable, parse_private_key, sign_ws_headers

MSG = b"1765531200000GET/trade-api/ws/v2"
PSS = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH)


def pkcs8(key) -> bytes:
    return key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def pem(key) -> str:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()


def sign(spec):
    h = sign_ws_headers("kid", spec, "GET", "/trade-api/ws/v2", ts_ms=1765531200000)
    assert h["KALSHI-ACCESS-KEY"] == "kid" and h["KALSHI-ACCESS-TIMESTAMP"] == "1765531200000"
    return base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"])


def test_rsa_pem_inline_with_escaped_newlines_and_bare_base64():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for spec in (pem(key), pem(key).replace("\n", "\\n"), '"' + pem(key).replace("\n", "\\n") + '"', base64.b64encode(pkcs8(key)).decode()):
        key.public_key().verify(sign(spec), MSG, PSS, hashes.SHA256())


def test_ed25519_signs_message_directly(tmp_path):
    key = ed25519.Ed25519PrivateKey.generate()
    p = tmp_path / "k.pem"
    p.write_text(pem(key))
    for spec in (str(p), pem(key), pem(key).replace("\n", "\\n"), base64.b64encode(pkcs8(key)).decode()):
        sig = sign(spec)
        assert len(sig) == 64
        key.public_key().verify(sig, MSG)
        with pytest.raises(Exception):
            key.public_key().verify(sig, b"other")


def test_unparsable_keys_rejected():
    for bad in ("", "not a key", "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----", base64.b64encode(b"junk").decode()):
        with pytest.raises(ValueError):
            parse_private_key(bad)
        assert not key_is_loadable(bad)


@pytest.fixture()
def tmp_path():
    import shutil
    import tempfile
    from pathlib import Path

    d = tempfile.mkdtemp(prefix="btcauth_")
    yield Path(d)
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setattr(cfg, "_load_dotenv", lambda: None)
    for k in ("KALSHI_API_KEY_ID", "KALSHI_PRIVATE_KEY_PATH", "KALSHI_PRIVATE_KEY", "COINBASE_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def test_secrets_from_path_inline_and_misplaced_inline(env, tmp_path, caplog):
    key = ed25519.Ed25519PrivateKey.generate()
    body = base64.b64encode(pkcs8(key)).decode()
    assert not cfg.load_secrets().has_kalshi
    env.setenv("KALSHI_API_KEY_ID", "the-key-id")
    assert not cfg.load_secrets().has_kalshi  # id alone is not enough
    p = tmp_path / "k.pem"
    p.write_text(pem(key))
    env.setenv("KALSHI_PRIVATE_KEY_PATH", str(p))
    s = cfg.load_secrets()
    assert s.has_kalshi and s.kalshi_private_key is None
    env.delenv("KALSHI_PRIVATE_KEY_PATH")
    env.setenv("KALSHI_PRIVATE_KEY", body)
    assert cfg.load_secrets().has_kalshi
    # key pasted into the _PATH variable: accepted with a warning that never contains the value
    env.delenv("KALSHI_PRIVATE_KEY")
    env.setenv("KALSHI_PRIVATE_KEY_PATH", body)
    with caplog.at_level(logging.WARNING):
        s = cfg.load_secrets()
    assert s.has_kalshi and s.kalshi_private_key == body and s.kalshi_private_key_path is None
    assert "rename the variable to KALSHI_PRIVATE_KEY" in caplog.text
    assert body not in caplog.text and "the-key-id" not in caplog.text
    # nonsense in the PATH variable: not usable, no crash
    env.setenv("KALSHI_PRIVATE_KEY_PATH", "C:/does/not/exist.pem")
    assert not cfg.load_secrets().has_kalshi


def test_dotenv_local_overrides_env(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("ZZ_TEST_VAR=from_env\nZZ_ONLY_ENV=1\n")
    (tmp_path / ".env.local").write_text("ZZ_TEST_VAR=from_local\n")
    monkeypatch.setattr(cfg, "ROOT_DIR", tmp_path)
    for k in ("ZZ_TEST_VAR", "ZZ_ONLY_ENV"):
        monkeypatch.delenv(k, raising=False)
    cfg._load_dotenv()
    import os

    assert os.environ["ZZ_TEST_VAR"] == "from_local" and os.environ["ZZ_ONLY_ENV"] == "1"
    monkeypatch.delenv("ZZ_TEST_VAR")
    monkeypatch.delenv("ZZ_ONLY_ENV")


def test_ws_auth_failure_is_classified():
    from backend.ingestion.kalshi_ws import KalshiWsFeed

    class R:
        status_code = 401

    class E(Exception):
        response = R()

    assert KalshiWsFeed.auth_status(E()) == 401
    assert KalshiWsFeed.auth_status(ValueError("x")) is None

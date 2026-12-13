"""Tests for scripts/make_kalshi_pem.py. Uses only throwaway keys; never prints key material."""
import base64
import importlib.util
import shutil
import tempfile
import uuid
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa

_SPEC = importlib.util.spec_from_file_location(
    "make_kalshi_pem", Path(__file__).resolve().parent.parent / "scripts" / "make_kalshi_pem.py")
mk = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(mk)

NOENC = serialization.NoEncryption()


@pytest.fixture
def tmp():
    d = Path(tempfile.mkdtemp(prefix="kalshi_test_"))
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(autouse=True)
def no_icacls(monkeypatch):
    monkeypatch.setattr(mk, "restrict_permissions", lambda p: True)


@pytest.fixture(scope="module")
def ed():
    return ed25519.Ed25519PrivateKey.generate()


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def pkcs8_pem(key) -> str:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, NOENC).decode()


def pkcs1_pem(key) -> str:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, NOENC).decode()


def der(key) -> bytes:
    return key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, NOENC)


# ---------------------------------------------------------------- parsing

def test_parse_pem(ed, rsa_key):
    assert der(mk.parse_private_key(pkcs8_pem(ed))) == der(ed)
    assert der(mk.parse_private_key(pkcs8_pem(rsa_key))) == der(rsa_key)


def test_parse_escaped_newlines(ed):
    text = pkcs8_pem(ed).strip().replace("\n", "\\n")
    assert der(mk.parse_private_key(text)) == der(ed)


def test_parse_quoted(ed):
    for q in ('"', "'"):
        assert der(mk.parse_private_key(q + pkcs8_pem(ed).strip().replace("\n", "\\n") + q)) == der(ed)
        assert der(mk.parse_private_key(q + pkcs8_pem(ed) + q)) == der(ed)


def test_parse_pem_collapsed_to_one_line(rsa_key):
    text = " ".join(pkcs8_pem(rsa_key).split())
    assert der(mk.parse_private_key(text)) == der(rsa_key)


def test_parse_bare_base64_pkcs8_with_breaks(ed, rsa_key):
    for k in (ed, rsa_key):
        b64 = base64.b64encode(der(k)).decode()
        text = "\r\n  ".join(b64[i:i + 40] for i in range(0, len(b64), 40))
        assert der(mk.parse_private_key(text)) == der(k)


def test_parse_pkcs1_rsa_pem_and_bare(rsa_key):
    assert der(mk.parse_private_key(pkcs1_pem(rsa_key))) == der(rsa_key)
    raw = rsa_key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.TraditionalOpenSSL, NOENC)
    assert der(mk.parse_private_key(base64.b64encode(raw).decode())) == der(rsa_key)


def test_reject_openssh():
    text = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----"
    with pytest.raises(mk.UserError, match="OpenSSH"):
        mk.parse_private_key(text)


@pytest.mark.parametrize("garbage", [
    "", "   ", "hello world", "not a key at all!!!",
    "-----BEGIN PRIVATE KEY-----\nAAAAAAAA\n-----END PRIVATE KEY-----",
    base64.b64encode(b"x" * 100).decode(),
])
def test_reject_garbage(garbage):
    with pytest.raises(mk.UserError):
        mk.parse_private_key(garbage)


def test_reject_key_id_with_friendly_message_and_no_echo():
    kid = str(uuid.uuid4())
    with pytest.raises(mk.UserError) as ei:
        mk.parse_private_key(kid)
    assert "PRIVATE key" in str(ei.value)
    assert kid not in str(ei.value)


def test_key_description(ed, rsa_key):
    assert mk.key_description(ed) == "Ed25519"
    assert mk.key_description(rsa_key) == "RSA 2048-bit"


# ---------------------------------------------------------------- write_pem

def test_write_pem_roundtrip_and_format(tmp, ed, rsa_key):
    for i, k in enumerate((ed, rsa_key)):
        out = mk.write_pem(k, tmp / "sub" / f"k{i}.pem")
        raw = out.read_text()
        assert raw.startswith("-----BEGIN PRIVATE KEY-----\n")
        assert all(len(l) <= 64 for l in raw.splitlines()[1:-1])
        assert der(serialization.load_pem_private_key(raw.encode(), password=None)) == der(k)
    assert not list((tmp / "sub").glob("*.tmp"))


def test_write_pem_refuses_overwrite_then_force(tmp, ed):
    out = tmp / "k.pem"
    mk.write_pem(ed, out)
    other = ed25519.Ed25519PrivateKey.generate()
    with pytest.raises(mk.UserError, match="--force"):
        mk.write_pem(other, out)
    assert der(serialization.load_pem_private_key(out.read_bytes(), password=None)) == der(ed)
    mk.write_pem(other, out, force=True)
    assert der(serialization.load_pem_private_key(out.read_bytes(), password=None)) == der(other)


def test_refuse_out_path_in_repo():
    inside = mk.REPO_ROOT / "somewhere" / "k.pem"
    with pytest.raises(mk.UserError, match="project folder"):
        mk.ensure_outside_repo(inside)
    mk.ensure_outside_repo(inside, allow_in_repo=True)  # explicit override


def test_outside_repo_ok(tmp):
    mk.ensure_outside_repo(tmp / "k.pem")


def test_restrict_permissions_invokes_icacls(monkeypatch, tmp):
    monkeypatch.undo()  # drop the autouse stub
    calls = []

    class R:
        returncode = 0

    monkeypatch.setattr(mk.os, "name", "nt")
    monkeypatch.setenv("USERNAME", "tester")
    monkeypatch.setenv("USERDOMAIN", "BOX")
    monkeypatch.setattr(mk.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or R())
    assert mk.restrict_permissions(tmp / "x") is True
    assert calls[0][0] == "icacls" and "/inheritance:r" in calls[0] and "BOX\\tester:F" in calls[0]


# ---------------------------------------------------------------- env file

def test_update_env_preserves_and_replaces(tmp):
    env = tmp / ".env.local"
    env.write_text(
        "# comment\n"
        "FOO=bar\n"
        "KALSHI_API_KEY_ID=old\n"
        "KALSHI_PRIVATE_KEY_PATH=-----BEGIN PRIVATE KEY-----MIIabc-----END PRIVATE KEY-----\n"
        "\n"
        'KALSHI_PRIVATE_KEY="-----BEGIN PRIVATE KEY-----\\nMIIabc\\n-----END PRIVATE KEY-----"\n'
        "BAZ=1\n"
    )
    pem = tmp / "k.pem"
    mk.update_env_file(env, pem)
    lines = env.read_text().splitlines()
    assert lines == [
        "# comment", "FOO=bar", "KALSHI_API_KEY_ID=old",
        f"KALSHI_PRIVATE_KEY_PATH={pem.resolve()}", "", "BAZ=1",
    ]
    assert not list(tmp.glob("*.tmp")) and not list(tmp.glob("*.bak"))


def test_update_env_removes_multiline_quoted_key(tmp):
    env = tmp / ".env.local"
    env.write_text('A=1\nKALSHI_PRIVATE_KEY="-----BEGIN PRIVATE KEY-----\nMIIabc\n-----END PRIVATE KEY-----"\nB=2\n')
    mk.update_env_file(env, tmp / "k.pem")
    text = env.read_text()
    assert "MIIabc" not in text and "KALSHI_PRIVATE_KEY=" not in text
    assert text.splitlines()[0] == "A=1" and "B=2" in text


def test_update_env_creates_and_sets_key_id(tmp):
    env = tmp / "new" / ".env.local"
    mk.update_env_file(env, tmp / "k.pem", key_id="abc")
    assert env.read_text().splitlines() == [
        f"KALSHI_PRIVATE_KEY_PATH={(tmp / 'k.pem').resolve()}", "KALSHI_API_KEY_ID=abc"]


def test_update_env_appends_when_no_trailing_newline_and_dedupes(tmp):
    env = tmp / ".env.local"
    env.write_text("X=1\nKALSHI_PRIVATE_KEY_PATH=a\nKALSHI_PRIVATE_KEY_PATH=b\nY=2")
    mk.update_env_file(env, tmp / "k.pem", key_id="id1")
    lines = env.read_text().splitlines()
    assert lines[:2] == ["X=1", f"KALSHI_PRIVATE_KEY_PATH={(tmp / 'k.pem').resolve()}"]
    assert lines[2:] == ["Y=2", "KALSHI_API_KEY_ID=id1"]


# ---------------------------------------------------------------- main end-to-end

def test_main_clipboard_end_to_end(tmp, ed, monkeypatch, capsys):
    env, out = tmp / ".env.local", tmp / "keys" / "k.pem"
    env.write_text("KEEP=1\nKALSHI_PRIVATE_KEY=oldinline\n")
    kid = str(uuid.uuid4())
    monkeypatch.setattr(mk.getpass, "getpass", lambda prompt="": kid)
    cleared = []
    rc = mk.main(
        ["--out", str(out), "--env-file", str(env), "--key-id"],
        clipboard_reader=lambda: pkcs8_pem(ed),
        clipboard_clearer=lambda: cleared.append(1) or True,
    )
    cap = capsys.readouterr()
    assert rc == 0 and cleared
    assert der(serialization.load_pem_private_key(out.read_bytes(), password=None)) == der(ed)
    assert env.read_text().splitlines() == [
        "KEEP=1", f"KALSHI_PRIVATE_KEY_PATH={out.resolve()}", f"KALSHI_API_KEY_ID={kid}"]
    shown = cap.out + cap.err
    assert "Ed25519" in shown and "cleared" in shown and "--mode live" in shown and "OLD key" in shown
    assert "BEGIN" not in shown and kid not in shown
    assert base64.b64encode(der(ed)).decode()[:20] not in shown


def test_main_keep_clipboard_and_from_file(tmp, rsa_key):
    src, out, env = tmp / "dl.txt", tmp / "k.pem", tmp / ".env.local"
    src.write_text(pkcs1_pem(rsa_key))
    called = []
    rc = mk.main(["--from-file", str(src), "--out", str(out), "--env-file", str(env)],
                 clipboard_clearer=lambda: called.append(1) or True)
    assert rc == 0 and not called
    assert der(serialization.load_pem_private_key(out.read_bytes(), password=None)) == der(rsa_key)


def test_main_from_env(tmp, ed):
    env, out = tmp / ".env.local", tmp / "k.pem"
    env.write_text('KALSHI_PRIVATE_KEY="' + pkcs8_pem(ed).strip().replace("\n", "\\n") + '"\n')
    assert mk.main(["--from-env", "--out", str(out), "--env-file", str(env)]) == 0
    assert "KALSHI_PRIVATE_KEY=" not in env.read_text()
    assert der(serialization.load_pem_private_key(out.read_bytes(), password=None)) == der(ed)


def test_main_from_env_inline_key_in_path_var(tmp, ed):
    env, out = tmp / ".env.local", tmp / "k.pem"
    env.write_text("KALSHI_PRIVATE_KEY_PATH=" + pkcs8_pem(ed).strip().replace("\n", "\\n") + "\n")
    assert mk.main(["--from-env", "--out", str(out), "--env-file", str(env)]) == 0
    assert env.read_text().strip() == f"KALSHI_PRIVATE_KEY_PATH={out.resolve()}"


def test_main_garbage_returns_1_without_echo(tmp, capsys):
    secret = "SuperSecretGarbage123"
    rc = mk.main(["--out", str(tmp / "k.pem"), "--env-file", str(tmp / ".env")],
                 clipboard_reader=lambda: secret)
    cap = capsys.readouterr()
    assert rc == 1 and secret not in cap.out + cap.err and "PRIVATE key" in cap.err
    assert not (tmp / "k.pem").exists()


def test_main_existing_out_needs_force(tmp, ed):
    out, env = tmp / "k.pem", tmp / ".env"
    out.write_text("existing")
    args = ["--out", str(out), "--env-file", str(env)]
    cleared = []
    assert mk.main(args, clipboard_reader=lambda: pkcs8_pem(ed),
                   clipboard_clearer=lambda: cleared.append(1)) == 1
    assert out.read_text() == "existing" and not cleared and not env.exists()
    assert mk.main(args + ["--force"], clipboard_reader=lambda: pkcs8_pem(ed),
                   clipboard_clearer=lambda: True) == 0


def test_main_refuses_in_repo_out(tmp, ed):
    rc = mk.main(["--out", str(mk.REPO_ROOT / "k.pem"), "--env-file", str(tmp / ".env")],
                 clipboard_reader=lambda: pkcs8_pem(ed))
    assert rc == 1 and not (mk.REPO_ROOT / "k.pem").exists()


def test_main_unexpected_error_returns_2(tmp, ed, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(mk, "write_pem", boom)
    rc = mk.main(["--out", str(tmp / "k.pem"), "--env-file", str(tmp / ".env")],
                 clipboard_reader=lambda: pkcs8_pem(ed))
    assert rc == 2

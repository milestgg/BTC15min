"""Turn the private key Kalshi shows you into a proper .pem file and wire it into .env.local.

Run once after creating a new API key on Kalshi:

    .venv\\Scripts\\python scripts\\make_kalshi_pem.py --key-id

Key material is never printed or echoed. Only non-secret facts are reported.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import getpass
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV = REPO_ROOT / ".env.local"
DEFAULT_OUT = Path.home() / ".kalshi" / "kalshi_private_key.pem"

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
PEM_RE = re.compile(r"-----BEGIN ([A-Z0-9 ]+)-----(.*?)-----END \1-----", re.S)

NOT_A_KEY_MSG = (
    "That doesn't look like a private key. Make sure you copied the PRIVATE key "
    "Kalshi showed (a long block of text, often starting with -----BEGIN), "
    "not the key ID."
)


class UserError(Exception):
    """A problem the user can fix; message is safe to print (contains no secrets)."""


# ----------------------------------------------------------------- parsing

def _strip_quotes(text: str) -> str:
    text = text.strip()
    while len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return text


def _load(data: bytes, pem: bool):
    try:
        if pem:
            return serialization.load_pem_private_key(data, password=None)
        return serialization.load_der_private_key(data, password=None)
    except TypeError:
        raise UserError(
            "That key is password-protected (encrypted). Kalshi keys normally are not; "
            "please create a new key and copy it again."
        ) from None
    except Exception:
        raise UserError(NOT_A_KEY_MSG) from None


def parse_private_key(text: str):
    """Parse a PEM / escaped-PEM / quoted / bare-base64-DER private key. Never echoes input."""
    if not text or not text.strip():
        raise UserError("Nothing to read: the input was empty.")
    text = _strip_quotes(text)
    text = text.replace("\\r", "").replace("\\n", "\n")
    text = _strip_quotes(text)

    if "-----BEGIN" in text:
        m = PEM_RE.search(text)
        if not m:
            raise UserError(NOT_A_KEY_MSG)
        label = m.group(1).strip()
        if "OPENSSH" in label:
            raise UserError(
                "That is an OpenSSH-format key, which isn't supported. Use the key in "
                "'BEGIN PRIVATE KEY' or 'BEGIN RSA PRIVATE KEY' form that Kalshi provides."
            )
        if "PRIVATE KEY" not in label:
            raise UserError(NOT_A_KEY_MSG)
        body = re.sub(r"\s+", "", m.group(2))
        lines = [body[i:i + 64] for i in range(0, len(body), 64)]
        normalized = f"-----BEGIN {label}-----\n" + "\n".join(lines) + f"\n-----END {label}-----\n"
        key = _load(normalized.encode("ascii", "ignore"), pem=True)
    else:
        body = re.sub(r"\s+", "", text)
        try:
            der = base64.b64decode(body, validate=True)
        except (binascii.Error, ValueError):
            raise UserError(NOT_A_KEY_MSG) from None
        if len(der) < 32:
            raise UserError(NOT_A_KEY_MSG)
        key = _load(der, pem=False)

    if not isinstance(key, (ed25519.Ed25519PrivateKey, rsa.RSAPrivateKey)):
        raise UserError("Unsupported key type. Only Ed25519 and RSA keys are supported.")
    return key


def key_description(key) -> str:
    if isinstance(key, ed25519.Ed25519PrivateKey):
        return "Ed25519"
    if isinstance(key, rsa.RSAPrivateKey):
        return f"RSA {key.key_size}-bit"
    return type(key).__name__


# ----------------------------------------------------------------- output

def restrict_permissions(path: Path) -> bool:
    """Limit file access to the current user. Returns False (after warning) on failure."""
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
            return True
        except OSError as e:
            print(f"Warning: could not restrict file permissions: {e}", file=sys.stderr)
            return False
    user = os.environ.get("USERNAME", "")
    domain = os.environ.get("USERDOMAIN", "")
    account = f"{domain}\\{user}" if domain and user else user
    try:
        if not account:
            raise RuntimeError("USERNAME is not set")
        r = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{account}:F"],
            capture_output=True, text=True,
        )
        if r.returncode != 0:
            raise RuntimeError("icacls exited with an error")
        return True
    except Exception as e:  # noqa: BLE001 - never fail hard here
        print(f"Warning: could not restrict file permissions ({e}). "
              f"Check that only you can read {path}.", file=sys.stderr)
        return False


def ensure_outside_repo(out_path: Path, allow_in_repo: bool = False) -> None:
    if allow_in_repo:
        return
    resolved = Path(out_path).expanduser().resolve()
    try:
        resolved.relative_to(REPO_ROOT.resolve())
    except ValueError:
        return
    raise UserError(
        f"Refusing to write the key inside the project folder ({REPO_ROOT}) where it "
        "could be committed. Choose a path outside it, or pass --allow-in-repo."
    )


def _der(key) -> bytes:
    return key.private_bytes(
        serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def write_pem(key, out_path, force: bool = False) -> Path:
    """Write unencrypted PKCS#8 PEM, verify by reloading, return absolute path."""
    out = Path(out_path).expanduser().resolve()
    if out.exists() and not force:
        raise UserError(f"{out} already exists. Use --force to overwrite it.")
    out.parent.mkdir(parents=True, exist_ok=True)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    fd, tmp_name = tempfile.mkstemp(dir=str(out.parent), prefix=".kalshi_", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
        restrict_permissions(tmp)
        reloaded = serialization.load_pem_private_key(tmp.read_bytes(), password=None)
        if _der(reloaded) != _der(key):
            raise RuntimeError("written key did not match the original")
        os.replace(tmp, out)
    finally:
        if tmp.exists():
            tmp.unlink()
    return out


# ----------------------------------------------------------------- env file

_ASSIGN_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$", re.S)


def _unclosed_quote(value: str) -> Optional[str]:
    v = value.strip()
    if v[:1] in ("'", '"') and (len(v) < 2 or v[-1] != v[0]):
        return v[0]
    return None


def _iter_assignments(lines):
    """Yield (start, end_exclusive, name, value) for each assignment (multi-line quotes aware)."""
    i = 0
    while i < len(lines):
        m = _ASSIGN_RE.match(lines[i])
        if not m:
            i += 1
            continue
        value = m.group(2)
        q = _unclosed_quote(value)
        j = i + 1
        while q and j < len(lines):
            closed = lines[j].rstrip("\r\n").rstrip().endswith(q)
            j += 1
            if closed:
                break
        yield i, j, m.group(1), value
        i = j


def _set_vars(lines, updates: dict, removals: set):
    """Replace first occurrence of each updated var in place, drop duplicates/removals."""
    spans = list(_iter_assignments(lines))
    nl = "\r\n" if any(l.endswith("\r\n") for l in lines) else "\n"
    done = set()
    drop = set()
    replace = {}
    for start, end, name, _ in spans:
        if name in removals:
            drop.update(range(start, end))
        elif name in updates:
            if name in done:
                drop.update(range(start, end))
            else:
                done.add(name)
                replace[start] = name
                drop.update(range(start + 1, end))
    out = []
    for idx, line in enumerate(lines):
        if idx in replace:
            out.append(f"{replace[idx]}={updates[replace[idx]]}{nl}")
        elif idx not in drop:
            out.append(line)
    pending = [n for n in updates if n not in done]
    if pending and out and not out[-1].endswith(("\n", "\r")):
        out[-1] += nl
    for n in pending:
        out.append(f"{n}={updates[n]}{nl}")
    return out


def update_env_file(env_path, pem_path, key_id: Optional[str] = None) -> None:
    env = Path(env_path)
    lines = []
    if env.exists():
        with open(env, "r", encoding="utf-8", newline="") as f:
            lines = f.read().splitlines(keepends=True)
    updates = {"KALSHI_PRIVATE_KEY_PATH": str(Path(pem_path).resolve())}
    if key_id:
        updates["KALSHI_API_KEY_ID"] = key_id
    new = _set_vars(lines, updates, {"KALSHI_PRIVATE_KEY"})
    env.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(env.parent), prefix=".env_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write("".join(new))
        os.replace(tmp_name, env)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def read_key_text_from_env(env_path) -> str:
    env = Path(env_path)
    if not env.exists():
        raise UserError(f"Env file not found: {env}")
    with open(env, "r", encoding="utf-8", newline="") as f:
        lines = f.read().splitlines(keepends=True)
    values = {}
    for start, end, name, value in _iter_assignments(lines):
        if name in ("KALSHI_PRIVATE_KEY", "KALSHI_PRIVATE_KEY_PATH"):
            chunk = value + "".join(lines[start + 1:end])
            values[name] = chunk.strip()
    if values.get("KALSHI_PRIVATE_KEY"):
        return values["KALSHI_PRIVATE_KEY"]
    path_val = _strip_quotes(values.get("KALSHI_PRIVATE_KEY_PATH", ""))
    if not path_val:
        raise UserError(f"Neither KALSHI_PRIVATE_KEY nor KALSHI_PRIVATE_KEY_PATH is set in {env}.")
    try:
        p = Path(path_val).expanduser()
        if p.is_file():
            return p.read_text(encoding="utf-8", errors="ignore")
    except (OSError, ValueError):
        pass
    return path_val  # not a file: treat as an inline key


# ----------------------------------------------------------------- clipboard

def read_clipboard() -> str:
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
            capture_output=True, text=True,
        )
        if r.returncode == 0:
            return r.stdout or ""
    except (OSError, ValueError):
        pass
    try:
        import tkinter
        root = tkinter.Tk()
        root.withdraw()
        try:
            return root.clipboard_get()
        finally:
            root.destroy()
    except Exception:  # noqa: BLE001
        raise UserError("Could not read the clipboard. Use --from-file PATH instead.") from None


def clear_clipboard() -> bool:
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value ' '"],
            capture_output=True, text=True,
        )
        if r.returncode == 0:
            return True
    except (OSError, ValueError):
        pass
    try:
        import tkinter
        root = tkinter.Tk()
        root.withdraw()
        try:
            root.clipboard_clear()
            root.clipboard_append(" ")
            root.update()
        finally:
            root.destroy()
        return True
    except Exception:  # noqa: BLE001
        return False


# ----------------------------------------------------------------- CLI

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Convert the Kalshi private key into a .pem file and update .env.local.")
    src = p.add_mutually_exclusive_group()
    src.add_argument("--from-clipboard", action="store_true", help="read the key from the clipboard (default)")
    src.add_argument("--from-file", metavar="PATH", help="read the key from a downloaded file")
    src.add_argument("--from-env", action="store_true",
                     help="read KALSHI_PRIVATE_KEY (or KALSHI_PRIVATE_KEY_PATH) from the env file")
    p.add_argument("--out", metavar="PATH", default=None, help=f"output .pem path (default {DEFAULT_OUT})")
    p.add_argument("--env-file", metavar="PATH", default=None, help=f"env file to update (default {DEFAULT_ENV})")
    p.add_argument("--key-id", action="store_true", help="also prompt (hidden) for the API key ID and store it")
    p.add_argument("--force", action="store_true", help="overwrite an existing .pem")
    p.add_argument("--keep-clipboard", action="store_true", help="do not clear the clipboard afterwards")
    p.add_argument("--allow-in-repo", action="store_true", help="allow writing the .pem inside the project folder")
    return p


def _run(args, clipboard_reader, clipboard_clearer) -> int:
    env_path = Path(args.env_file) if args.env_file else DEFAULT_ENV
    out_path = Path(args.out).expanduser() if args.out else DEFAULT_OUT
    used_clipboard = False

    if args.from_file:
        try:
            text = Path(args.from_file).expanduser().read_text(encoding="utf-8", errors="ignore")
        except OSError as e:
            raise UserError(f"Could not read file {args.from_file}: {e.strerror or 'error'}") from None
    elif args.from_env:
        text = read_key_text_from_env(env_path)
    else:
        text = (clipboard_reader or read_clipboard)()
        used_clipboard = True

    key = parse_private_key(text)
    ensure_outside_repo(out_path, args.allow_in_repo)
    if out_path.expanduser().resolve().exists() and not args.force:
        raise UserError(f"{out_path} already exists. Use --force to overwrite it.")

    key_id = None
    if args.key_id:
        key_id = getpass.getpass("Kalshi API key ID (input hidden): ").strip()
        if not key_id:
            key_id = None
        elif not UUID_RE.match(key_id):
            print("Warning: that key ID doesn't look like a UUID; saving it anyway.", file=sys.stderr)

    written = write_pem(key, out_path, force=args.force)
    update_env_file(env_path, written, key_id)

    cleared = False
    if used_clipboard and not args.keep_clipboard:
        cleared = bool((clipboard_clearer or clear_clipboard)())

    print(f"Key type:         {key_description(key)}")
    print(f"Key file:         {written}")
    print(f"Env file updated: {env_path}" + (" (key ID saved)" if key_id else ""))
    if used_clipboard:
        print("Clipboard:        " + ("cleared" if cleared else
                                       "kept" if args.keep_clipboard else
                                       "could NOT be cleared - clear it yourself"))
    print("\nNext steps:")
    print("  1. Restart the app: .venv\\Scripts\\python -m backend.main --mode live")
    print("  2. Delete your OLD key in Kalshi if you haven't.")
    return 0


def main(argv=None, clipboard_reader: Optional[Callable[[], str]] = None,
         clipboard_clearer: Optional[Callable[[], bool]] = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return _run(args, clipboard_reader, clipboard_clearer)
    except UserError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001
        print(f"Unexpected error ({type(e).__name__}). No key material is shown here.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

"""Kalshi API key for the paper bots, used for reading only.

    python -m kbot.keys setup   save a downloaded key on this computer and test it
    python -m kbot.keys check   test the key the bots would use

Where a key is looked for, first match wins:
  1. KALSHI_KEY_ID plus KALSHI_PRIVATE_KEY (the key text; GitHub secrets) or
     KALSHI_PRIVATE_KEY_PATH (a file)
  2. the .kalshi folder in the home folder, shared by every bot on this computer

Safety: `ReadOnlyAuth` refuses anything but GET requests to Kalshi, so having a
key can't make a paper bot place an order. Demo and live orders use a separate
path (`kalshi.Signer`, MODE and LIVE_CONFIRM) that never reads the .kalshi folder.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .config import PROD_REST
from .kalshi import Signer

log = logging.getLogger("kbot.keys")

KALSHI_HOST = urlparse(PROD_REST).hostname
PEM = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)
KEY_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


class ReadOnlyAuth(httpx.Auth):
    """Signs GET requests to Kalshi. Other sites never see the key."""

    def __init__(self, signer: Signer) -> None:
        self._signer = signer
        self.rejected = False

    def auth_flow(self, request):
        if request.url.host != KALSHI_HOST:
            yield request
            return
        if request.method != "GET":
            raise RuntimeError(f"paper bots can't send {request.method} requests to Kalshi")
        if self.rejected:
            yield request
            return
        signed = self._signer.headers("GET", request.url.raw_path.decode())
        request.headers.update(signed)
        response = yield request
        if response.status_code == 401:  # bad or deleted key: public data still works without it
            self.rejected = True
            log.warning("Kalshi rejected the API key; continuing without it")
            for h in signed:
                del request.headers[h]
            yield request


def store() -> Path:
    return Path.home() / ".kalshi"


def pem_from(text: str) -> bytes | None:
    """The private key inside `text`, ignoring anything around it."""
    m = PEM.search(text.replace("\\n", "\n"))
    return m.group(0).replace("\r\n", "\n").encode() + b"\n" if m else None


def load_signer() -> Signer | None:
    """The configured key, or None when there isn't one. Raises ValueError if it's unusable."""
    key_id = os.environ.get("KALSHI_KEY_ID", "").strip()
    text = os.environ.get("KALSHI_PRIVATE_KEY", "")
    path = os.environ.get("KALSHI_PRIVATE_KEY_PATH", "").strip()
    try:
        if not (key_id or text.strip() or path):
            if not (store() / "key-id.txt").is_file():
                return None
            key_id = (store() / "key-id.txt").read_text().strip()
            path = str(store() / "private-key.pem")
        if not text.strip() and path:
            text = Path(path).read_text()
    except OSError as e:
        raise ValueError(f"can't read the key file ({type(e).__name__})") from None
    pem = pem_from(text)
    if not key_id:
        raise ValueError("the Key ID is missing")
    if not pem:
        raise ValueError("the private key is missing or incomplete")
    try:
        return Signer(key_id, pem)
    except Exception:  # never echo key material
        raise ValueError("the private key can't be read") from None


def read_only_auth() -> ReadOnlyAuth | None:
    """Auth for a paper bot. A missing or broken key means public access, not a crash."""
    try:
        signer = load_signer()
    except ValueError as e:
        log.warning("Kalshi API key not used: %s", e)
        return None
    return ReadOnlyAuth(signer) if signer else None


def test_key(signer: Signer, http: httpx.Client | None = None) -> tuple[bool, str]:
    """(usable, message). Usable means Kalshi accepts it and it isn't known to allow trading."""
    http = http or httpx.Client(timeout=15)

    def get(path: str) -> httpx.Response:
        url = PROD_REST + path
        return http.get(url, headers=signer.headers("GET", urlparse(url).path))

    try:
        r = get("/portfolio/balance")
        if r.status_code in (401, 403):
            return False, "Kalshi didn't accept this key. Check that the Key ID and the key file belong together."
        if r.status_code != 200:
            return False, f"Kalshi answered with error {r.status_code}. Try again in a minute."
        r = get("/api_keys")
        keys = r.json().get("api_keys") or [] if r.status_code == 200 else []
    except (httpx.HTTPError, ValueError) as e:
        return False, f"Couldn't reach Kalshi ({type(e).__name__}). Try again in a minute."
    scopes = next((k.get("scopes") or [] for k in keys if k.get("api_key_id") == signer.key_id), None)
    if scopes is None:
        return True, "The key works. Couldn't confirm whether it is read-only."
    if any(s.split("::")[0] == "write" for s in scopes):
        return False, ("This key is allowed to trade or move money, which the paper bots don't need. "
                       "Delete it on Kalshi and create one with Full access unticked.")
    return True, "The key works and is read-only."


def find_download(folder: Path) -> Path | None:
    """The newest small file in `folder` that contains a private key."""
    found = []
    for p in folder.iterdir() if folder.is_dir() else []:
        try:
            if p.suffix.lower() in (".txt", ".key", ".pem") and p.stat().st_size < 20_000 and pem_from(p.read_text(errors="ignore")):
                found.append((p.stat().st_mtime, p))
        except OSError:
            continue
    return max(found)[1] if found else None


def setup() -> int:
    print("This saves your Kalshi API key on this computer for the paper bots.\n")
    src = find_download(Path.home() / "Downloads")
    if src and input(f"Found a key file in Downloads: {src.name}\nUse it? Press Enter for yes, or type n: ").strip().lower() in ("n", "no"):
        src = None
    if not src:
        src = Path(input("Drag the key file into this window, then press Enter: ").strip().strip('"').strip("'"))
    try:
        pem = pem_from(src.read_text(errors="ignore"))
    except OSError:
        pem = None
    if not pem:
        print("\nThat file doesn't contain a Kalshi private key. Nothing was saved.")
        return 1
    m = KEY_ID.search(input("\nPaste the Key ID from Kalshi, then press Enter: "))
    if not m:
        print("\nThat doesn't look like a Key ID (letters, numbers and dashes, 36 characters). Nothing was saved.")
        return 1
    try:
        signer = Signer(m.group(0), pem)
    except Exception:
        print("\nThat key file can't be read. Nothing was saved.")
        return 1
    ok, msg = test_key(signer)
    print("\n" + msg)
    if not ok:
        print("Nothing was saved.")
        return 1
    store().mkdir(mode=0o700, exist_ok=True)
    for name, data in (("private-key.pem", pem), ("key-id.txt", m.group(0).encode())):
        p = store() / name
        p.touch(mode=0o600)
        p.write_bytes(data)
    print(f"Saved in {store()}. The bots use it the next time they start, and stay on paper money.")
    return 0


def check() -> int:
    try:
        signer = load_signer()
    except ValueError as e:
        print(f"Kalshi API key problem: {e}.")
        return 1
    if not signer:
        print("No Kalshi API key set. The paper bots still work, using public prices.")
        return 0
    ok, msg = test_key(signer)
    print(msg)
    return 0 if ok else 1


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    if cmd not in ("setup", "check"):
        raise SystemExit(__doc__)
    raise SystemExit(setup() if cmd == "setup" else check())


if __name__ == "__main__":
    main()

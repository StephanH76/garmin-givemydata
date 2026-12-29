#!/usr/bin/env python3
"""Garmin sync on the NAS: same as garmin_givemydata.py, but without a browser.

Logs in with nas/garmin_api.py (no Chrome, standard library only) and then runs
the normal smart sync of garmin_givemydata.py into $GARMIN_DATA_DIR/garmin.db.

    python3 nas/garmin_sync.py                 # incremental sync
    python3 nas/garmin_sync.py --mfa-code 123456   # finish a login that asked for a code
    python3 nas/garmin_sync.py --login-only    # only test the login

Credentials: GARMIN_EMAIL / GARMIN_PASSWORD in $GARMIN_DATA_DIR/.env (only needed
for the first login; afterwards the saved token in garmin_tokens.json is used).
FIT files are skipped by default (--no-files) because fitparse is not installed.
"""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import sys
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))


class _NoSelenium(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """garmin_client imports Selenium at module level; it is not needed here."""

    def find_spec(self, name, path, target=None):
        if name.split(".")[0] in ("selenium", "seleniumbase"):
            return importlib.machinery.ModuleSpec(name, self, is_package=True)
        return None

    def create_module(self, spec):
        mod = types.ModuleType(spec.name)
        mod.__path__ = []
        mod.__getattr__ = lambda attr: type(attr, (), {})
        return mod

    def exec_module(self, module):
        pass


sys.meta_path.insert(0, _NoSelenium())

from garmin_api import GarminApi, GarminLoginError, MfaRequired  # noqa: E402

import garmin_givemydata  # noqa: E402
from garmin_client.client import GarminClient  # noqa: E402

MFA_CODE = None


def _credential_hint(email: str, password: str) -> str:
    """What the NAS actually used, without revealing the password."""
    user, _, domain = (email or "").partition("@")
    masked = (user[:2] + "*" * max(len(user) - 2, 0) + "@" + domain) if domain else repr(email)
    odd = [c for c in password if c in "'\"\\ \t" or ord(c) > 126]
    note = f", contains {len(odd)} special/quote/space character(s)" if odd else ""
    return f"Used e-mail {masked} and a password of {len(password)} characters{note}."


class ApiGarminClient(GarminClient):
    """GarminClient with the browser replaced by direct API calls."""

    def __init__(self, email, password, profile_dir=None, headless=True, session_file=None, **_kwargs):
        self.email = email
        self.password = password
        self.profile_dir = Path(profile_dir) if profile_dir else garmin_givemydata.DATA_DIR / "browser_profile"
        self.session_file = session_file
        self._display_name = None
        self._save_raw_enabled = False
        self.api = GarminApi(garmin_givemydata.DATA_DIR / "garmin_tokens.json")

    def login(self, timeout_ms: int = 0) -> bool:
        try:
            if self.api.has_session() and not MFA_CODE:
                try:
                    self.api.ensure_token()
                    print("Logged in with saved Garmin token.")
                except GarminLoginError as e:
                    print(f"Saved token no longer works ({e}); logging in again...")
                    self.api.tokens.pop("oauth1", None)
                    self.api.tokens.pop("oauth2", None)
            if not self.api.has_session() or MFA_CODE:
                if not self.email or not self.password:
                    print("GARMIN_EMAIL / GARMIN_PASSWORD missing in .env")
                    return False
                print("Logging in to Garmin (no browser)...")
                self.api.login(self.email, self.password, MFA_CODE)
                print("Login successful, token saved.")
        except MfaRequired:
            print("MFA_REQUIRED: Garmin sent a verification code by e-mail or text.")
            print("Run the sync once more with that code: sh sync.sh mfa <code>")
            sys.exit(2)
        except GarminLoginError as e:
            print(f"Login failed: {e}")
            print(_credential_hint(self.email, self.password))
            return False

        status, profile = self.api.get_json("/gc-api/userprofile-service/socialProfile")
        if status != 200 or not isinstance(profile, dict) or not profile.get("displayName"):
            print(f"Logged in, but the profile could not be read (HTTP {status}).")
            return False
        self._display_name = profile["displayName"]
        print(f"Garmin account: {profile.get('fullName') or self._display_name}")
        return True

    def api_fetch(self, api_path: str):
        status, data = self.api.get_json(api_path)
        return data if status == 200 else None

    def download_file(self, api_path: str):
        return self.api.get_bytes(api_path)

    def _fetch_batch(self, rest: dict, gql: dict) -> dict:
        self.api.ensure_token()

        def one(item):
            kind, name, value = item
            try:
                status, data = self.api.graphql(value) if kind == "gql" else self.api.get_json(value)
            except Exception as e:  # network error on one endpoint must not stop the sync
                return name, {"status": "error", "data": str(e)}
            return name, {"status": status, "data": data}

        items = [("rest", k, v) for k, v in rest.items()] + [("gql", k, v) for k, v in gql.items()]
        with ThreadPoolExecutor(max_workers=4) as pool:
            return dict(pool.map(one, items))

    def close(self):
        pass


def main():
    global MFA_CODE
    argv = sys.argv[1:]
    if "--mfa-code" in argv:
        i = argv.index("--mfa-code")
        MFA_CODE = argv[i + 1] if i + 1 < len(argv) else None
        del argv[i : i + 2]
    login_only = "--login-only" in argv
    if login_only:
        argv.remove("--login-only")
    if "--no-files" not in argv and "--fit-only" not in argv:
        argv.append("--no-files")

    garmin_givemydata.GarminClient = ApiGarminClient
    if login_only:
        garmin_givemydata.load_env()
        import os

        client = ApiGarminClient(os.environ.get("GARMIN_EMAIL", ""), os.environ.get("GARMIN_PASSWORD", ""))
        sys.exit(0 if client.login() else 1)
    sys.argv = [sys.argv[0]] + argv
    try:
        garmin_givemydata.main()
    finally:
        _plain_journal()


def _plain_journal():
    """Leave garmin.db as one plain file (no -wal/-shm) for the read-only PHP server."""
    import sqlite3

    db = garmin_givemydata.DATA_DIR / "garmin.db"
    if not db.exists():
        return
    try:
        conn = sqlite3.connect(str(db), timeout=60)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.close()
        db.chmod(0o644)
    except Exception as e:
        print(f"Could not switch garmin.db back to a plain file: {e}")


if __name__ == "__main__":
    main()

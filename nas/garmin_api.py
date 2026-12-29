"""Garmin Connect login and API access without a browser, standard library only.

Used on the Synology NAS, which cannot run Chrome. Implements the same mobile
SSO flow as the garth / garminconnect libraries:

1. sso.garmin.com/mobile/api/login with e-mail and password (optionally an MFA code)
2. the returned ticket is exchanged for an OAuth1 token (valid about a year)
3. the OAuth1 token is exchanged for a short-lived OAuth2 bearer token
4. API calls go to connectapi.garmin.com with that bearer token

Tokens are stored in a JSON file, so after the first login no password (and no
MFA code) is needed until the OAuth1 token expires.

Works on Python 3.8+ (DSM 7 ships Python 3.8).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.cookiejar
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

SSO_HOST = os.environ.get("GARMIN_SSO_HOST", "https://sso.garmin.com")
API = os.environ.get("GARMIN_API_HOST", "https://connectapi.garmin.com")
OAUTH = API + "/oauth-service/oauth/"
CONSUMER_URL = os.environ.get("GARMIN_CONSUMER_URL", "https://thegarth.s3.amazonaws.com/oauth_consumer.json")
CLIENT_ID = "GCM_ANDROID_DARK"
SERVICE_URL = "https://mobile.integration.garmin.com/gcm/android"
LOGIN_PARAMS = {"clientId": CLIENT_ID, "locale": "en-US", "service": SERVICE_URL}
API_UA = "GCM-iOS-5.22.1.4"
OAUTH_UA = "com.garmin.android.apps.connectmobile"
# The SSO endpoints run in a WebView, so requests must look like a browser.
SSO_HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Dest": "document",
}


class GarminLoginError(Exception):
    pass


class MfaRequired(GarminLoginError):
    """Raised when Garmin asks for an MFA code; the SSO state has been saved."""


def _enc(value: str) -> str:
    return urllib.parse.quote(str(value), safe="~-._")


def _oauth1_header(method: str, url: str, consumer: dict, token: Optional[dict], body: Optional[dict]) -> str:
    """RFC 5849 HMAC-SHA1 Authorization header."""
    split = urllib.parse.urlsplit(url)
    base_url = f"{split.scheme}://{split.netloc}{split.path}"
    oauth = {
        "oauth_consumer_key": consumer["consumer_key"],
        "oauth_nonce": secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())),
        "oauth_version": "1.0",
    }
    if token:
        oauth["oauth_token"] = token["oauth_token"]
    params = list(oauth.items())
    params += urllib.parse.parse_qsl(split.query, keep_blank_values=True)
    params += list((body or {}).items())
    norm = "&".join(f"{k}={v}" for k, v in sorted((_enc(k), _enc(v)) for k, v in params))
    base = "&".join([method.upper(), _enc(base_url), _enc(norm)])
    key = _enc(consumer["consumer_secret"]) + "&" + _enc(token["oauth_token_secret"] if token else "")
    sig = base64.b64encode(hmac.new(key.encode(), base.encode(), hashlib.sha1).digest()).decode()
    oauth["oauth_signature"] = sig
    return "OAuth " + ", ".join(f'{_enc(k)}="{_enc(v)}"' for k, v in oauth.items())


class GarminApi:
    """Login + authenticated requests against connectapi.garmin.com."""

    def __init__(self, token_file: Path, timeout: int = 60):
        self.token_file = Path(token_file)
        self.state_file = self.token_file.with_name("garmin_sso_state.json")
        self.cookie_file = self.token_file.with_name("garmin_sso_cookies.txt")
        self.timeout = timeout
        self.tokens: dict = {}
        if self.token_file.exists():
            try:
                self.tokens = json.loads(self.token_file.read_text())
            except Exception:
                self.tokens = {}
        self.cookies = http.cookiejar.LWPCookieJar(str(self.cookie_file))
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookies))
        self._last_url = None

    # ── low-level HTTP ───────────────────────────────────────────

    def _request(self, method, url, headers=None, data=None, params=None):
        if params:
            url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        body = None
        if data is not None:
            body = data if isinstance(data, bytes) else urllib.parse.urlencode(data).encode()
        req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                self._last_url = resp.geturl()
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers or {})

    def _sso_json(self, path: str, payload: dict) -> dict:
        headers = dict(SSO_HEADERS, **{"Content-Type": "application/json"})
        if self._last_url:
            headers["Referer"] = self._last_url
        status, body, _ = self._request(
            "POST", SSO_HOST + path, headers=headers, data=json.dumps(payload).encode(), params=LOGIN_PARAMS
        )
        if status == 429:
            raise GarminLoginError("Garmin is rate-limiting logins (HTTP 429). Try again in an hour.")
        try:
            return json.loads(body)
        except ValueError:
            snippet = body[:300].decode("utf-8", "replace")
            hint = (
                " (Cloudflare challenge?)" if "cloudflare" in snippet.lower() or "challenge" in snippet.lower() else ""
            )
            raise GarminLoginError(f"Garmin SSO {path} returned HTTP {status}, not JSON{hint}: {snippet!r}")

    def _consumer(self) -> dict:
        if "consumer" not in self.tokens:
            status, body, _ = self._request("GET", CONSUMER_URL, headers={"User-Agent": API_UA})
            if status != 200:
                raise GarminLoginError(f"Could not fetch the OAuth consumer key (HTTP {status})")
            self.tokens["consumer"] = json.loads(body)
        return self.tokens["consumer"]

    def _save(self):
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.token_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.tokens, indent=2))
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.token_file)

    # ── login ────────────────────────────────────────────────────

    def login(self, email: str, password: str, mfa_code: Optional[str] = None) -> None:
        """Mobile SSO login (as garth 0.8). Raises MfaRequired if Garmin asks for a code."""
        if mfa_code and self.state_file.exists():
            return self._continue_mfa(mfa_code)
        self.cookies.clear()
        self._last_url = None
        self._request(
            "GET",
            SSO_HOST + "/mobile/sso/en/sign-in",
            headers=dict(SSO_HEADERS, **{"Sec-Fetch-Site": "none"}),
            params={"clientId": CLIENT_ID},
        )
        resp = self._sso_json(
            "/mobile/api/login",
            {"username": email, "password": password, "rememberMe": False, "captchaToken": ""},
        )
        rtype = (resp.get("responseStatus") or {}).get("type")
        if rtype == "MFA_REQUIRED":
            method = (resp.get("customerMfaInfo") or {}).get("mfaLastMethodUsed") or "email"
            self.cookies.save(ignore_discard=True, ignore_expires=True)
            self.state_file.write_text(json.dumps({"mfa_method": method, "last_url": self._last_url}))
            os.chmod(self.state_file, 0o600)
            raise MfaRequired(f"Garmin sent a verification code ({method}). Run again with that code.")
        self._ticket_from(resp)

    def _ticket_from(self, resp: dict) -> None:
        status = resp.get("responseStatus") or {}
        if status.get("type") != "SUCCESSFUL" or not resp.get("serviceTicketId"):
            detail = status.get("type", "UNKNOWN") + (": " + status["message"] if status.get("message") else "")
            hint = ""
            if "CAPTCHA" in detail.upper():
                hint = " Garmin wants a captcha for this login; try again later."
            elif "INVALID" in detail.upper() or "CREDENTIAL" in detail.upper():
                hint = " E-mail or password seems to be wrong."
            raise GarminLoginError(f"Login failed ({detail}).{hint}")
        # Sets the Cloudflare load-balancer cookie for backend pinning (best effort)
        self._request(
            "GET", SSO_HOST + "/portal/sso/embed", headers=dict(SSO_HEADERS, **{"Sec-Fetch-Site": "same-origin"})
        )
        self._ticket_to_tokens(resp["serviceTicketId"])

    def _continue_mfa(self, code: str) -> None:
        state = json.loads(self.state_file.read_text())
        try:
            self.cookies.load(ignore_discard=True, ignore_expires=True)
        except Exception:
            pass
        self._last_url = state.get("last_url")
        resp = self._sso_json(
            "/mobile/api/mfa/verifyCode",
            {
                "mfaMethod": state.get("mfa_method", "email"),
                "mfaVerificationCode": code.strip(),
                "rememberMyBrowser": False,
                "reconsentList": [],
                "mfaSetup": False,
            },
        )
        self.state_file.unlink()
        try:
            self.cookie_file.unlink()
        except FileNotFoundError:
            pass
        self._ticket_from(resp)

    def _ticket_to_tokens(self, ticket: str) -> None:
        consumer = self._consumer()
        url = (
            OAUTH
            + "preauthorized?"
            + urllib.parse.urlencode({"ticket": ticket, "login-url": SERVICE_URL, "accepts-mfa-tokens": "true"})
        )
        headers = {"User-Agent": OAUTH_UA, "Authorization": _oauth1_header("GET", url, consumer, None, None)}
        status, body, _ = self._request("GET", url, headers=headers)
        if status != 200:
            raise GarminLoginError(f"OAuth1 token request failed (HTTP {status}): {body[:200]!r}")
        oauth1 = dict(urllib.parse.parse_qsl(body.decode()))
        if "oauth_token" not in oauth1:
            raise GarminLoginError(f"Unexpected OAuth1 response: {body[:200]!r}")
        oauth1["created_at"] = int(time.time())
        self.tokens["oauth1"] = oauth1
        self._exchange(login=True)

    def _exchange(self, login: bool = False) -> None:
        """OAuth1 -> OAuth2 bearer token (no password or MFA needed)."""
        consumer = self._consumer()
        oauth1 = self.tokens["oauth1"]
        url = OAUTH + "exchange/user/2.0"
        data = {}
        if login:
            data["audience"] = "GARMIN_CONNECT_MOBILE_ANDROID_DI"
        if oauth1.get("mfa_token"):
            data["mfa_token"] = oauth1["mfa_token"]
        headers = {
            "User-Agent": OAUTH_UA,
            "Content-Type": "application/x-www-form-urlencoded",
            "Authorization": _oauth1_header("POST", url, consumer, oauth1, data),
        }
        status, body, _ = self._request("POST", url, headers=headers, data=data)
        if status != 200:
            raise GarminLoginError(f"OAuth2 exchange failed (HTTP {status}): {body[:200]!r}")
        oauth2 = json.loads(body)
        oauth2["expires_at"] = int(time.time()) + int(oauth2.get("expires_in", 3600)) - 60
        self.tokens["oauth2"] = oauth2
        self._save()

    def has_session(self) -> bool:
        return "oauth1" in self.tokens

    def ensure_token(self) -> str:
        if not self.has_session():
            raise GarminLoginError("Not logged in.")
        o2 = self.tokens.get("oauth2") or {}
        if not o2 or o2.get("expires_at", 0) < time.time():
            self._exchange()
        return self.tokens["oauth2"]["access_token"]

    # ── API ──────────────────────────────────────────────────────

    def _api(self, method, path, body=None, accept="application/json"):
        if path.startswith("/gc-api/"):
            path = path[len("/gc-api") :]
        url = API + path
        for attempt in range(2):
            headers = {
                "Authorization": "Bearer " + self.ensure_token(),
                "User-Agent": API_UA,
                "Accept": accept,
            }
            data = None
            if body is not None:
                headers["Content-Type"] = "application/json"
                data = json.dumps(body).encode()
            status, raw, _ = self._request(method, url, headers=headers, data=data)
            if status == 401 and attempt == 0:
                self.tokens.pop("oauth2", None)
                continue
            if status == 429:
                time.sleep(10)
                continue
            return status, raw
        return status, raw

    def get_json(self, path):
        status, raw = self._api("GET", path)
        if status != 200:
            return status, None
        if not raw:
            return 200, None
        try:
            return 200, json.loads(raw)
        except ValueError:
            return 200, raw.decode("utf-8", "replace")

    def graphql(self, query: str):
        status, raw = self._api("POST", "/graphql-gateway/graphql", body={"query": query})
        if status != 200:
            return status, None
        return 200, json.loads(raw)

    def get_bytes(self, path) -> Optional[bytes]:
        status, raw = self._api("GET", path, accept="*/*")
        return raw if status == 200 else None

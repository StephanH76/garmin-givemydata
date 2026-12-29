#!/usr/bin/env python3
"""After a NAS sync: export the Hardloop-app data and put it in the private draft release.

1. tools/export_app_data.py writes $GARMIN_DATA_DIR/garmin.json (a few hundred KB)
2. that file replaces the asset "garmin.json" of the draft release "garmin-db"
   (only visible to people with write access to the repository)

A scheduled Claude task copies it from there into the app every morning, so the
app does not need a live connection to the NAS. Standard library only (Python 3.8+).
Needs the GitHub token in /volume1/garmin/mcp/github_token (Contents: read and write).
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
REPO = os.environ.get("GARMIN_REPO", "StephanH76/garmin-givemydata")
TAG = "garmin-db"
ASSET = "garmin.json"
API = os.environ.get("GITHUB_API", "https://api.github.com")
UPLOADS = os.environ.get("GITHUB_UPLOADS", "https://uploads.github.com")


def token() -> str:
    if os.environ.get("GARMIN_GITHUB_TOKEN"):
        return os.environ["GARMIN_GITHUB_TOKEN"].strip()
    path = Path(os.environ.get("GARMIN_TOKEN_FILE", "/volume1/garmin/mcp/github_token"))
    return path.read_text().strip() if path.exists() else ""


def gh(method, url, tok, data=None, ctype=None):
    headers = {
        "Authorization": "Bearer " + tok,
        "Accept": "application/vnd.github+json",
        "User-Agent": "garmin-nas",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if ctype:
        headers["Content-Type"] = ctype
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            body = r.read()
            return r.status, json.loads(body) if body else None
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:300]


def main() -> int:
    data_dir = Path(os.environ.get("GARMIN_DATA_DIR", ROOT))
    out = data_dir / ASSET
    os.environ["APP_DATA_OUT"] = str(out)
    sys.path.insert(0, str(ROOT / "tools"))
    import export_app_data

    export_app_data.OUT = out
    export_app_data.DATA_DIR = data_dir
    if export_app_data.main() != 0:
        return 1

    tok = token()
    if not tok:
        print("No GitHub token - garmin.json not uploaded.")
        return 1
    status, releases = gh("GET", f"{API}/repos/{REPO}/releases?per_page=100", tok)
    if status != 200:
        print(f"GitHub API error {status}: {releases}")
        return 1
    rel = next((r for r in releases if r.get("tag_name") == TAG), None)
    if rel is None:
        status, rel = gh(
            "POST",
            f"{API}/repos/{REPO}/releases",
            tok,
            json.dumps(
                {
                    "tag_name": TAG,
                    "name": "Garmin database (private draft - do not publish)",
                    "body": "Garmin data for the Hardloop-app. Keep this as a draft so it stays private.",
                    "draft": True,
                }
            ).encode(),
            "application/json",
        )
        if status != 201:
            print(f"Could not create the draft release ({status}): {rel}")
            return 1
    if not rel.get("draft"):
        print("Release 'garmin-db' is not a draft (public!) - not uploading.")
        return 1

    # Upload under a temporary name first, then swap, so there is always one complete file.
    tmp_name = ASSET + ".new"
    for a in rel.get("assets", []):
        if a["name"] == tmp_name:
            gh("DELETE", a["url"], tok)
    upload_url = f"{UPLOADS}/repos/{REPO}/releases/{rel['id']}/assets?" + urllib.parse.urlencode({"name": tmp_name})
    status, new = gh("POST", upload_url, tok, out.read_bytes(), "application/json")
    if status != 201:
        print(f"Upload failed ({status}): {new}")
        return 1
    for a in rel.get("assets", []):
        if a["name"] == ASSET:
            gh("DELETE", a["url"], tok)
    status, renamed = gh("PATCH", new["url"], tok, json.dumps({"name": ASSET}).encode(), "application/json")
    if status != 200:
        print(f"Uploaded as {tmp_name} but renaming failed ({status}): {renamed}")
        return 1
    print(f"Uploaded {ASSET} ({out.stat().st_size / 1024:.0f} KB) to the draft release.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

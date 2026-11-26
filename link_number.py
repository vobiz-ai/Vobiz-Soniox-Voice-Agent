"""link_number.py: point a Vobiz number at the agent, in one command.

    python link_number.py --number +91XXXXXXXXXX
    python link_number.py --number +91XXXXXXXXXX --detach    # unlink it again

Creates a Voice Application named "vobiz-soniox-voice-agent" (or updates it, when it exists)
with answer URL https://PUBLIC_HOSTNAME/answer and hangup URL https://PUBLIC_HOSTNAME/hangup,
then attaches the number to it. Run it again whenever PUBLIC_HOSTNAME changes (a new tunnel).
The same can be done by hand in the Vobiz console: Voice Applications -> Create application.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from urllib.parse import quote

import requests
from dotenv import load_dotenv

from config import normalise_host

load_dotenv(Path(__file__).parent / ".env")
API_BASE = "https://api.vobiz.ai/api/v1/Account"
APP_NAME = "vobiz-soniox-voice-agent"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--number", default=os.getenv("VOBIZ_NUMBER", ""),
                    help="your Vobiz number, E.164 (+91...)")
    ap.add_argument("--host", default=os.getenv("PUBLIC_HOSTNAME", ""),
                    help="public host running app.py, no scheme")
    ap.add_argument("--detach", action="store_true", help="unlink the number from the application")
    args = ap.parse_args()

    auth_id, token = os.getenv("VOBIZ_AUTH_ID", ""), os.getenv("VOBIZ_AUTH_TOKEN", "")
    if not auth_id or not token:
        sys.exit("Set VOBIZ_AUTH_ID and VOBIZ_AUTH_TOKEN in .env")
    if not args.number or "X" in args.number.upper():
        sys.exit("Set --number (or VOBIZ_NUMBER) to your Vobiz number, e.g. +919876543210")
    session = requests.Session()
    session.headers.update({"X-Auth-ID": auth_id, "X-Auth-Token": token,
                            "Content-Type": "application/json"})
    number_url = f"{API_BASE}/{auth_id}/numbers/{quote(args.number, safe='')}/application"

    if args.detach:
        r = session.delete(number_url, timeout=20)
        sys.exit(0 if r.ok else f"Could not detach {args.number}: HTTP {r.status_code} {r.text[:300]}")

    try:
        host = normalise_host(args.host)
    except ValueError as e:
        sys.exit(str(e))
    urls = {"answer_url": f"https://{host}/answer", "answer_method": "POST",
            "hangup_url": f"https://{host}/hangup", "hangup_method": "POST"}

    app_id, offset = None, 0
    while app_id is None:  # applications are listed 20 at a time
        r = session.get(f"{API_BASE}/{auth_id}/Application/", params={"limit": 20, "offset": offset},
                        timeout=20)
        if not r.ok:
            sys.exit(f"Could not list applications: HTTP {r.status_code} {r.text[:300]}")
        page = r.json()
        apps = page.get("objects", [])
        app_id = next((a["app_id"] for a in apps if a.get("app_name") == APP_NAME), None)
        offset += 20
        if not apps or offset >= page.get("meta", {}).get("total_count", 0):
            break

    if app_id:
        r = session.post(f"{API_BASE}/{auth_id}/Application/{app_id}/", json=urls, timeout=20)
        action = "Updated"
    else:
        r = session.post(f"{API_BASE}/{auth_id}/Application/", json={"app_name": APP_NAME, **urls},
                         timeout=20)
        app_id = r.json().get("app_id") if r.ok else None
        action = "Created"
    if not r.ok or not app_id:
        sys.exit(f"Could not save the application: HTTP {r.status_code} {r.text[:300]}")
    print(f"{action} application {APP_NAME} ({app_id})")

    r = session.post(number_url, json={"application_id": app_id}, timeout=20)
    if not r.ok:
        sys.exit(f"Could not attach {args.number}: HTTP {r.status_code} {r.text[:300]}")
    print(f"Attached {args.number} -> {APP_NAME}")
    print(f"  answer_url = {urls['answer_url']}\n  hangup_url = {urls['hangup_url']}")
    print("Call the number to talk to the agent.")


if __name__ == "__main__":
    main()

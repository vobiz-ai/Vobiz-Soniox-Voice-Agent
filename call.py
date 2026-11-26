"""call.py: place an outbound Vobiz call into the agent.

    python call.py --to +91XXXXXXXXXX
    python call.py --to +91XXXXXXXXXX --host abc123.trycloudflare.com
    python call.py --dry-run                 # print the payload without dialling

Inbound calls need none of this: create a Voice Application whose answer URL is
https://PUBLIC_HOSTNAME/answer and attach a number to it (or run link_number.py). This dials out.
Start app.py and the tunnel first, because Vobiz fetches the answer URL the moment the callee
picks up.

Placing a call is billed and rings a real phone: use numbers you own or have permission to call.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

from config import normalise_host

load_dotenv(Path(__file__).parent / ".env")
API_BASE = "https://api.vobiz.ai/api/v1"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--to", default=os.getenv("TO_NUMBER", ""), help="destination number, E.164")
    ap.add_argument("--from", dest="from_", default=os.getenv("FROM_NUMBER", ""),
                    help="a number this Vobiz account owns, E.164")
    ap.add_argument("--host", default=os.getenv("PUBLIC_HOSTNAME", ""),
                    help="public host running app.py, no scheme")
    ap.add_argument("--dry-run", action="store_true", help="print the payload and exit")
    args = ap.parse_args()

    auth_id, token = os.getenv("VOBIZ_AUTH_ID", ""), os.getenv("VOBIZ_AUTH_TOKEN", "")
    if not auth_id or not token:
        sys.exit("Set VOBIZ_AUTH_ID and VOBIZ_AUTH_TOKEN in .env")
    # .env.example ships +91XXXXXXXXXX placeholders, which are truthy: without this check a bare
    # `python call.py` after `cp .env.example .env` would post a placeholder to the live Call API.
    for label, value in (("TO_NUMBER/--to", args.to), ("FROM_NUMBER/--from", args.from_)):
        if not value:
            sys.exit(f"Set {label}")
        if "X" in value.upper():
            sys.exit(f"{label} is still the placeholder {value!r}: set a real number")
    try:
        host = normalise_host(args.host)
    except ValueError as e:
        sys.exit(str(e))

    payload = {"from": args.from_, "to": args.to, "answer_url": f"https://{host}/answer",
               "answer_method": "POST", "hangup_url": f"https://{host}/hangup",
               "hangup_method": "POST"}
    print(json.dumps(payload, indent=2))
    if args.dry_run:
        print("\n--dry-run: nothing was dialled.")
        return

    r = requests.post(f"{API_BASE}/Account/{auth_id}/Call/", json=payload, timeout=30, headers={
        "Content-Type": "application/json", "X-Auth-ID": auth_id, "X-Auth-Token": token})
    print(f"\nHTTP {r.status_code}")
    try:
        print(json.dumps(r.json(), indent=2))
    except ValueError:
        print(r.text[:500])
    if r.status_code >= 400:
        # 401 credentials, 402 balance, "from number ... not owned" = the number is another account's
        sys.exit(1)
    print("\nAnswer the phone and talk. Watch app.py for the caller:, agent: and latency lines.")


if __name__ == "__main__":
    main()

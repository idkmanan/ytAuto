"""Standalone YouTube OAuth flow.

Run this once to generate `data/youtube_token.json`. After that, the regular
`ytauto upload` command will use the saved token (auto-refreshing as needed).

This script intentionally does NOT import ytauto so you can authenticate
before installing the heavy ML dependencies (mediapipe, faster-whisper, etc.).

Usage:
    # Normal: a browser opens on this machine.
    python scripts/auth_standalone.py

    # Headless / SSH box: forward a port from your laptop first, then run with
    # --port matching the forwarded port. Example, from your laptop:
    #     ssh -L 8080:localhost:8080 user@server
    # Then on the server:
    #     python scripts/auth_standalone.py --port 8080 --no-browser
    # Open the printed URL in your laptop's browser; the callback will reach
    # the server through the SSH tunnel.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CLIENT_SECRET = PROJECT_ROOT / "client_secret.json"
TOKEN_PATH = PROJECT_ROOT / "data" / "youtube_token.json"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="Port for the local OAuth callback server (0 = random).",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Don't try to auto-open a browser; print the URL instead. "
             "Use with SSH port-forwarding for headless boxes.",
    )
    args = parser.parse_args()

    if not CLIENT_SECRET.exists():
        print(f"ERROR: {CLIENT_SECRET} not found.", file=sys.stderr)
        print(
            "Download an OAuth 2.0 Desktop client from Google Cloud Console "
            "and save it as client_secret.json in the project root.",
            file=sys.stderr,
        )
        return 1

    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET), SCOPES)
    creds = flow.run_local_server(
        port=args.port,
        open_browser=not args.no_browser,
    )

    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_PATH.write_text(creds.to_json())
    print(f"\n✓ Token saved to {TOKEN_PATH}")
    print("You can now run `ytauto upload` (after installing the full deps).")
    return 0


if __name__ == "__main__":
    sys.exit(main())

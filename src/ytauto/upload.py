"""YouTube upload via Data API v3.

First-time use: run `ytauto auth` to walk through OAuth and save a token to
`data/youtube_token.json`. After that, uploads are non-interactive.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

from .config import DATA_DIR, PROJECT_ROOT, Config
from .metadata import build_description, build_tags, build_title
from .queue import ClipItem
from .utils import get_logger

log = get_logger(__name__)

# Both scopes are requested at OAuth time so we can upload AND read
# analytics from the same token. If you previously authenticated with only
# the upload scope, run `ytauto auth` again to re-grant.
SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]
CLIENT_SECRET_PATH = PROJECT_ROOT / "client_secret.json"
TOKEN_PATH = DATA_DIR / "youtube_token.json"


def _get_credentials() -> Credentials:
    creds: Credentials | None = None
    if TOKEN_PATH.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
    # If the existing token was minted with a narrower scope set
    # (e.g. upload-only, before analytics was added), force re-auth.
    if creds and not set(SCOPES).issubset(set(creds.scopes or [])):
        raise RuntimeError(
            "Existing YouTube token is missing required scopes "
            f"({set(SCOPES) - set(creds.scopes or [])}).\n"
            "Run `ytauto auth` to re-grant with the new scopes."
        )
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        TOKEN_PATH.write_text(creds.to_json())
        return creds
    raise RuntimeError(
        "No valid YouTube credentials. Run `ytauto auth` first.\n"
        f"Expected token at {TOKEN_PATH}"
    )


def run_oauth_flow() -> None:
    """Interactive OAuth flow. Opens a browser; saves token to data/youtube_token.json."""
    if not CLIENT_SECRET_PATH.exists():
        raise RuntimeError(
            f"Missing {CLIENT_SECRET_PATH.name}. Download an OAuth 2.0 Desktop client "
            "from Google Cloud Console and place it in the project root."
        )
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET_PATH), SCOPES)
    creds = flow.run_local_server(port=0)
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_PATH.write_text(creds.to_json())
    log.info(f"✓ Saved YouTube credentials to {TOKEN_PATH}")


def upload_clip(cfg: Config, item: ClipItem, video_path: Path) -> str:
    """Upload a video. Returns the YouTube video ID."""
    creds = _get_credentials()
    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)

    title = build_title(item)
    description = build_description(cfg, item)
    tags = build_tags(cfg, item)

    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags,
            "categoryId": str(cfg.upload.category_id),
        },
        "status": {
            "privacyStatus": cfg.upload.default_visibility,
            "selfDeclaredMadeForKids": False,
        },
    }

    media = MediaFileUpload(str(video_path), chunksize=-1, resumable=True, mimetype="video/mp4")
    log.info(f"⬆️  Uploading clip #{item.id}: {title[:60]}…")
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            log.info(f"   {int(status.progress() * 100)}%")
    video_id = response.get("id", "")
    log.info(f"✅ Uploaded: https://youtube.com/shorts/{video_id}")
    item.uploaded_at = datetime.now(timezone.utc).isoformat()
    return video_id

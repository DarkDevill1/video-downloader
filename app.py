import base64
import ipaddress
import os
import shutil
import socket
import tempfile
import threading
import time
from collections import defaultdict, deque
from urllib.parse import urlparse

import yt_dlp
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

app = FastAPI(title="Universal Video Downloader")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Optional: Netscape-format cookies file for private Instagram / Facebook content
COOKIES_FILE = os.getenv("COOKIES_FILE", os.path.join(BASE_DIR, "cookies.txt"))

# --- access control -------------------------------------------------------
# Set APP_PASSWORD to require a single shared password for the page and the API.
APP_PASSWORD = os.getenv("APP_PASSWORD", "").strip()

# --- abuse limits ---------------------------------------------------------
MAX_DURATION_SECONDS = int(os.getenv("MAX_DURATION_SECONDS", "1800"))  # 30 min
MAX_FILESIZE = int(os.getenv("MAX_FILESIZE_MB", "300")) * 1024 * 1024  # 300 MB
RATE_LIMIT_PER_MIN = int(os.getenv("RATE_LIMIT_PER_MIN", "10"))
MAX_CONCURRENT_DOWNLOADS = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2"))

_download_slots = threading.BoundedSemaphore(MAX_CONCURRENT_DOWNLOADS)
_hits: dict = defaultdict(deque)
_hits_lock = threading.Lock()


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _rate_ok(ip: str) -> bool:
    now = time.monotonic()
    with _hits_lock:
        bucket = _hits[ip]
        while bucket and now - bucket[0] > 60:
            bucket.popleft()
        if len(bucket) >= RATE_LIMIT_PER_MIN:
            return False
        bucket.append(now)
        return True


@app.middleware("http")
async def gate(request: Request, call_next):
    if request.url.path == "/health":
        return await call_next(request)

    if APP_PASSWORD:
        header = request.headers.get("authorization", "")
        ok = False
        if header.lower().startswith("basic "):
            try:
                raw = base64.b64decode(header.split(" ", 1)[1]).decode("utf-8", "replace")
                _, _, supplied = raw.partition(":")
                ok = supplied == APP_PASSWORD
            except Exception:  # noqa: BLE001
                ok = False
        if not ok:
            return JSONResponse(
                {"detail": "Password required"},
                status_code=401,
                headers={"WWW-Authenticate": 'Basic realm="Video Downloader"'},
            )

    if not _rate_ok(_client_ip(request)):
        return JSONResponse({"detail": "Too many requests, wait a minute."}, status_code=429)

    return await call_next(request)


def _check_target(url: str) -> str:
    """Reject anything that is not a public http(s) address."""
    url = (url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Only http and https links are supported.")
    host = parsed.hostname
    if not host:
        raise HTTPException(status_code=400, detail="That link has no host name.")
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="Could not resolve that host name.")
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise HTTPException(status_code=400, detail="That address is not allowed.")
    return url


def base_opts() -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "max_filesize": MAX_FILESIZE,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            )
        },
    }
    if os.path.exists(COOKIES_FILE):
        opts["cookiefile"] = COOKIES_FILE
    return opts


def _too_long(info: dict, *, incomplete: bool = False):
    duration = info.get("duration")
    if duration and duration > MAX_DURATION_SECONDS:
        return f"Video is longer than {MAX_DURATION_SECONDS // 60} minutes."
    return None


class InfoRequest(BaseModel):
    url: str


@app.post("/api/info")
def get_info(req: InfoRequest):
    """Return title, thumbnail and available video heights for a URL."""
    url = _check_target(req.url)
    opts = base_opts()
    opts["match_filter"] = _too_long
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(url, download=False)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Could not read this link: {exc}")

    # If a playlist slipped through, use the first entry
    if data.get("_type") == "playlist" and data.get("entries"):
        data = data["entries"][0]

    duration = data.get("duration")
    if duration and duration > MAX_DURATION_SECONDS:
        raise HTTPException(
            status_code=400,
            detail=f"Video is longer than {MAX_DURATION_SECONDS // 60} minutes.",
        )

    heights = set()
    for f in data.get("formats", []):
        if f.get("vcodec") in (None, "none"):
            continue
        if f.get("height"):
            heights.add(int(f["height"]))

    qualities = [{"value": str(h), "label": f"{h}p"} for h in sorted(heights, reverse=True)]
    if not qualities:
        qualities = [{"value": "best", "label": "Best available"}]

    return {
        "title": data.get("title") or "Untitled",
        "thumbnail": data.get("thumbnail"),
        "duration": data.get("duration"),
        "uploader": data.get("uploader") or data.get("channel"),
        "site": data.get("extractor_key"),
        "qualities": qualities,
    }


@app.get("/api/download")
def download(
    url: str = Query(..., description="Video page URL"),
    quality: str = Query("best", description="Max height, e.g. 1080, or 'best'"),
    audio_only: bool = Query(False),
):
    """Download the media server-side and stream the file to the browser."""
    url = _check_target(url)

    if not _download_slots.acquire(timeout=30):
        raise HTTPException(status_code=429, detail="Server is busy, try again in a moment.")
    try:
        tmp_dir = tempfile.mkdtemp(prefix="vdl_")
        opts = base_opts()
        opts["outtmpl"] = os.path.join(tmp_dir, "%(title).80s.%(ext)s")
        opts["restrictfilenames"] = True
        opts["match_filter"] = _too_long

        if audio_only:
            opts["format"] = "bestaudio/best"
            opts["postprocessors"] = [
                {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}
            ]
        else:
            if quality == "best":
                opts["format"] = "bestvideo+bestaudio/best"
            else:
                opts["format"] = (
                    f"bestvideo[height<={quality}]+bestaudio/"
                    f"best[height<={quality}]/best"
                )
            opts["merge_output_format"] = "mp4"

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.extract_info(url, download=True)
        except HTTPException:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise HTTPException(status_code=400, detail=f"Download failed: {exc}")

        files = [f for f in os.listdir(tmp_dir) if not f.endswith(".part")]
        if not files:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise HTTPException(
                status_code=400,
                detail=(
                    "No file was produced. Links longer than "
                    f"{MAX_DURATION_SECONDS // 60} minutes or bigger than "
                    f"{MAX_FILESIZE // (1024 * 1024)} MB are skipped."
                ),
            )

        file_path = os.path.join(tmp_dir, files[0])
        return FileResponse(
            file_path,
            filename=files[0],
            media_type="application/octet-stream",
            background=BackgroundTask(shutil.rmtree, tmp_dir, True),
        )
    finally:
        _download_slots.release()


@app.get("/", response_class=HTMLResponse)
def home():
    with open(os.path.join(BASE_DIR, "static", "index.html"), encoding="utf-8") as f:
        return f.read()


@app.get("/health")
def health():
    return {"ok": True}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))

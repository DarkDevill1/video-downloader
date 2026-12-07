import os
import shutil
import tempfile

import yt_dlp
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

app = FastAPI(title="Universal Video Downloader")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Optional: Netscape-format cookies file for private Instagram / Facebook content
COOKIES_FILE = os.getenv("COOKIES_FILE", os.path.join(BASE_DIR, "cookies.txt"))


def base_opts() -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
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


class InfoRequest(BaseModel):
    url: str


@app.post("/api/info")
def get_info(req: InfoRequest):
    """Return title, thumbnail and available video heights for a URL."""
    try:
        with yt_dlp.YoutubeDL(base_opts()) as ydl:
            data = ydl.extract_info(req.url.strip(), download=False)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Could not read this link: {exc}")

    # If a playlist slipped through, use the first entry
    if data.get("_type") == "playlist" and data.get("entries"):
        data = data["entries"][0]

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
    tmp_dir = tempfile.mkdtemp(prefix="vdl_")
    opts = base_opts()
    opts["outtmpl"] = os.path.join(tmp_dir, "%(title).80s.%(ext)s")
    opts["restrictfilenames"] = True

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
            ydl.extract_info(url.strip(), download=True)
    except Exception as exc:  # noqa: BLE001
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=f"Download failed: {exc}")

    files = [f for f in os.listdir(tmp_dir) if not f.endswith(".part")]
    if not files:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail="No file was produced")

    file_path = os.path.join(tmp_dir, files[0])
    return FileResponse(
        file_path,
        filename=files[0],
        media_type="application/octet-stream",
        background=BackgroundTask(shutil.rmtree, tmp_dir, True),
    )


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

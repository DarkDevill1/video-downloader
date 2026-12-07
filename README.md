# Video Downloader

Paste a link, read its metadata, download the video or an MP3. FastAPI + yt-dlp, packaged as a Docker image.

## Endpoints

- `POST /api/info` - title, thumbnail, duration and available qualities for a link
- `GET /api/download?url=...&quality=1080&audio_only=false` - server-side download, streamed to the browser
- `GET /health` - health check, returns `{"ok": true}`

## Run

```
docker build -t video-downloader .
docker run -p 8000:8000 video-downloader
```

Then open http://localhost:8000. The container needs ffmpeg (already installed in the image) for MP3 extraction and for merging high-quality video.

## Note

YouTube blocks most datacenter IP ranges, so YouTube links usually fail on a hosted server. TikTok, Instagram, Facebook, X and most other sites work.

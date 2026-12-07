import os
import re
import math
import logging
from typing import Optional, List, Dict, Any
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, HttpUrl
import yt_dlp

# Configure Logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("InstantSave-Backend")

app = FastAPI(
    title="InstantSave Video Extraction API",
    description="High-performance, lightweight video URL extraction API using yt-dlp.",
    version="1.0.0"
)

# Enable CORS for all origins so instantsave.online and local frontend can interact seamlessly
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

class ExtractRequest(BaseModel):
    url: str

class DownloadOption(BaseModel):
    quality: str
    ext: str
    format: str
    url: str
    size: Optional[str] = None

class ExtractResponse(BaseModel):
    success: bool
    title: str
    thumbnail: Optional[str] = None
    duration: Optional[str] = None
    platform: str
    downloads: List[DownloadOption]
    message: Optional[str] = None

def format_duration(seconds: Optional[float]) -> Optional[str]:
    if not seconds:
        return None
    try:
        sec = int(seconds)
        hours = sec // 3600
        minutes = (sec % 3600) // 60
        secs = sec % 60
        if hours > 0:
            return f"{hours:02d}:{minutes:02d}:{secs:02d}"
        return f"{minutes:02d}:{secs:02d}"
    except Exception:
        return None

def format_bytes(bytes_num: Optional[float]) -> Optional[str]:
    if not bytes_num:
        return None
    try:
        b = float(bytes_num)
        if b <= 0:
            return None
        units = ['B', 'KB', 'MB', 'GB']
        i = int(math.floor(math.log(b, 1024)))
        p = math.pow(1024, i)
        s = round(b / p, 1)
        return f"{s} {units[i]}"
    except Exception:
        return None

def detect_platform(url: str, extractor_key: Optional[str] = None) -> str:
    url_lower = url.lower()
    if "instagram.com" in url_lower:
        return "Instagram"
    elif "youtube.com" in url_lower or "youtu.be" in url_lower:
        return "YouTube"
    elif "facebook.com" in url_lower or "fb.watch" in url_lower:
        return "Facebook"
    elif "tiktok.com" in url_lower:
        return "TikTok"
    elif "twitter.com" in url_lower or "x.com" in url_lower:
        return "Twitter / X"
    elif extractor_key:
        return extractor_key.capitalize()
    return "Video"

def build_yt_dlp_opts() -> Dict[str, Any]:
    opts: Dict[str, Any] = {
        'quiet': True,
        'no_warnings': True,
        'skip_download': True,
        'extract_flat': False,
        'format': 'best',
        'nocheckcertificate': True,
        'user_agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    }

    # Check for optional cookies file (cookies.txt in root directory or custom env path)
    cookies_path = os.getenv("COOKIES_FILE", "cookies.txt")
    if os.path.exists(cookies_path):
        opts['cookiefile'] = cookies_path
        logger.info(f"Loaded cookies from {cookies_path}")

    return opts

@app.get("/health")
def health_check():
    return {
        "status": "ok",
        "service": "InstantSave API",
        "version": "1.0.0"
    }

@app.post("/api/extract", response_model=ExtractResponse)
def extract_video(req: ExtractRequest):
    raw_url = req.url.strip()
    if not raw_url:
        raise HTTPException(status_code=400, detail="URL cannot be empty.")

    logger.info(f"Extracting video for URL: {raw_url}")
    ydl_opts = build_yt_dlp_opts()

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(raw_url, download=False)

        if not info:
            raise HTTPException(status_code=400, detail="Unable to extract video information from the provided URL.")

        title = info.get('title') or info.get('description') or "Video Download"
        thumbnail = info.get('thumbnail')
        duration_str = format_duration(info.get('duration'))
        platform = detect_platform(raw_url, info.get('extractor_key'))

        downloads: List[DownloadOption] = []
        seen_urls = set()

        # Handle direct entries or playlist/multi-item entries
        entries = info.get('entries', [info])
        main_entry = entries[0] if entries else info

        # Extract direct media URLs
        formats = main_entry.get('formats', [])

        # If direct single media URL exists on entry level
        if not formats and main_entry.get('url'):
            formats = [{
                'url': main_entry.get('url'),
                'ext': main_entry.get('ext', 'mp4'),
                'format_note': 'Direct HD',
                'filesize': main_entry.get('filesize')
            }]

        # Filter and organize formats (prefer video with audio or highest quality)
        for fmt in formats:
            stream_url = fmt.get('url')
            if not stream_url or stream_url in seen_urls:
                continue

            # Skip m3u8 manifests unless no other options exist
            ext = fmt.get('ext', 'mp4')
            height = fmt.get('height')
            format_note = fmt.get('format_note') or ''
            vcodec = fmt.get('vcodec', '')
            acodec = fmt.get('acodec', '')

            # Labeling quality
            quality_label = "HD Video"
            if height:
                if height >= 1080:
                    quality_label = f"{height}p Full HD"
                elif height >= 720:
                    quality_label = f"{height}p HD"
                else:
                    quality_label = f"{height}p SD"
            elif format_note:
                quality_label = format_note

            if vcodec == 'none' and acodec != 'none':
                quality_label = "Audio Only (MP3/M4A)"

            size_str = format_bytes(fmt.get('filesize') or fmt.get('filesize_approx'))

            downloads.append(DownloadOption(
                quality=quality_label,
                ext=ext,
                format=ext.upper(),
                url=stream_url,
                size=size_str
            ))
            seen_urls.add(stream_url)

        # Fallback if no specific formats list produced valid URLs
        if not downloads and main_entry.get('url'):
            downloads.append(DownloadOption(
                quality="Standard Quality",
                ext=main_entry.get('ext', 'mp4'),
                format=(main_entry.get('ext') or 'MP4').upper(),
                url=main_entry.get('url'),
                size=format_bytes(main_entry.get('filesize'))
            ))

        # Sort downloads so highest quality HD appears at top, audio at bottom
        downloads.reverse()

        return ExtractResponse(
            success=True,
            title=title,
            thumbnail=thumbnail,
            duration=duration_str,
            platform=platform,
            downloads=downloads[:5] # Top 5 best quality options
        )

    except yt_dlp.utils.DownloadError as e:
        logger.error(f"yt-dlp error: {str(e)}")
        error_msg = str(e)
        if "Private video" in error_msg:
            msg = "This video is private and cannot be downloaded."
        elif "login" in error_msg.lower():
            msg = "This platform requires authentication to view this video."
        else:
            msg = "Unable to download this video. Please verify the URL is public and correct."
        return ExtractResponse(
            success=False,
            title="",
            platform=detect_platform(raw_url),
            downloads=[],
            message=msg
        )
    except Exception as e:
        logger.error(f"Unexpected error: {str(e)}")
        return ExtractResponse(
            success=False,
            title="",
            platform=detect_platform(raw_url),
            downloads=[],
            message="An internal server error occurred while processing your request."
        )

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)

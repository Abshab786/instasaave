import os
import re
import math
import time
import json
import logging
import urllib.request
import urllib.parse
from typing import Optional, List, Dict, Any
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, RedirectResponse
from pydantic import BaseModel
import yt_dlp

# Configure Logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("InstantSave-Backend")

# In-Memory Cache (URL -> {"timestamp": float, "data": ExtractResponse})
# TTL: 10 Minutes (600 seconds)
CACHE: Dict[str, Dict[str, Any]] = {}
CACHE_TTL_SECONDS = 600

app = FastAPI(
    title="InstantSave Video Extraction API",
    description="High-performance, lightweight video URL extraction API using yt-dlp.",
    version="1.0.0"
)

# Enable CORS for all origins without credentials flag (required for wildcard origin in browsers)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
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
        'noplaylist': True,
        'extract_flat': False,
        'format': 'best',
        'nocheckcertificate': True,
        'geo_bypass': True,
        'user_agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'http_headers': {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
            'Sec-Fetch-Mode': 'navigate',
        },
        'extractor_args': {
            'youtube': {
                'player_client': ['ios', 'android', 'web']
            }
        }
    }

    # Check for optional cookies file (cookies.txt in root directory or custom env path)
    cookies_path = os.getenv("COOKIES_FILE", "cookies.txt")
    if os.path.exists(cookies_path) and os.path.getsize(cookies_path) > 10:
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

@app.get("/api/proxy")
def proxy_download(url: str = Query(..., description="CDN Video URL"), filename: str = Query("video.mp4", description="Output Filename")):
    raw_cdn_url = url.strip()
    if not raw_cdn_url:
        raise HTTPException(status_code=400, detail="URL parameter is required")

    safe_name = re.sub(r'[^a-zA-Z0-9_\-\.]', '_', filename)
    if not any(safe_name.endswith(ext) for ext in ['.mp4', '.mp3', '.webm', '.m4a', '.jpg', '.png']):
        safe_name += '.mp4'

    try:
        req = urllib.request.Request(
            raw_cdn_url,
            headers={
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
                'Accept': '*/*'
            }
        )
        remote_resp = urllib.request.urlopen(req, timeout=35)
        content_type = remote_resp.headers.get('Content-Type', 'video/mp4')

        def stream_chunks():
            while True:
                chunk = remote_resp.read(64 * 1024)
                if not chunk:
                    break
                yield chunk

        headers = {
            "Content-Disposition": f'attachment; filename="{safe_name}"',
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Expose-Headers": "Content-Disposition"
        }

        return StreamingResponse(
            stream_chunks(),
            media_type=content_type,
            headers=headers
        )
    except Exception as e:
        logger.error(f"Proxy stream error: {str(e)}")
        return RedirectResponse(url=raw_cdn_url)

def fetch_from_backup_api(raw_url: str) -> Optional[ExtractResponse]:
    """
    Backup Fallback Extractor if yt-dlp encounters datacenter/login restrictions
    """
    try:
        logger.info(f"Invoking backend fallback API for URL: {raw_url}")
        req = urllib.request.Request(
            "https://api.getrequest.dev/allinone",
            headers={
                'url': raw_url,
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
            }
        )
        resp = urllib.request.urlopen(req, timeout=12)
        if resp.status == 200:
            content = resp.read().decode('utf-8')
            data = json.loads(content)

            title = data.get('title') or data.get('caption') or "InstantSave Video"
            thumbnail = data.get('thumbnail') or data.get('cover') or ""
            duration = data.get('duration') or ""
            platform = detect_platform(raw_url)

            downloads: List[DownloadOption] = []
            medias = data.get('medias') or data.get('downloads') or data.get('links') or []
            if isinstance(medias, list) and len(medias) > 0:
                for m in medias:
                    if isinstance(m, dict):
                        stream_url = m.get('url') or m.get('link') or m.get('src')
                        if stream_url:
                            quality = m.get('quality') or m.get('subname') or "HD Video"
                            ext = m.get('extension') or m.get('ext') or "mp4"
                            downloads.append(DownloadOption(
                                quality=quality,
                                ext=ext,
                                format=ext.upper(),
                                url=stream_url,
                                size=m.get('formattedSize') or m.get('size')
                            ))
            elif data.get('url') or data.get('link'):
                direct_url = data.get('url') or data.get('link')
                downloads.append(DownloadOption(
                    quality="Standard HD",
                    ext="mp4",
                    format="MP4",
                    url=direct_url
                ))

            if downloads:
                logger.info(f"Backend fallback API succeeded for URL: {raw_url}")
                return ExtractResponse(
                    success=True,
                    title=title,
                    thumbnail=thumbnail,
                    duration=format_duration(duration) if isinstance(duration, (int, float)) else str(duration) if duration else None,
                    platform=platform,
                    downloads=downloads[:8]
                )
    except Exception as fallback_err:
        logger.error(f"Backend fallback API error: {str(fallback_err)}")

    return None

def process_extraction(raw_url: str) -> ExtractResponse:
    raw_url = raw_url.strip()
    if not raw_url:
        return ExtractResponse(
            success=False,
            title="",
            platform="Video",
            downloads=[],
            message="Please provide a valid video URL."
        )

    # In-Memory Cache Lookup (10 Minutes TTL)
    cache_key = raw_url.lower()
    now = time.time()
    if cache_key in CACHE:
        cached_entry = CACHE[cache_key]
        if now - cached_entry["timestamp"] < CACHE_TTL_SECONDS:
            logger.info(f"Returning cached response (<0.1s) for URL: {raw_url}")
            return cached_entry["data"]
        else:
            del CACHE[cache_key]

    logger.info(f"Extracting video for URL: {raw_url}")
    ydl_opts = build_yt_dlp_opts()

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(raw_url, download=False)

        if not info:
            # Try backup fallback if yt-dlp info is empty
            fallback_res = fetch_from_backup_api(raw_url)
            if fallback_res:
                CACHE[cache_key] = {"timestamp": now, "data": fallback_res}
                return fallback_res

            return ExtractResponse(
                success=False,
                title="",
                platform=detect_platform(raw_url),
                downloads=[],
                message="Unable to extract video details. Please verify the URL."
            )

        entries = info.get('entries')
        main_entry = entries[0] if entries and len(entries) > 0 else info

        title = main_entry.get('title') or info.get('title') or "InstantSave Video"
        thumbnail = main_entry.get('thumbnail') or info.get('thumbnail')
        duration_str = format_duration(main_entry.get('duration') or info.get('duration'))
        platform = detect_platform(raw_url, info.get('extractor_key'))

        seen_urls = set()
        combined_downloads: List[DownloadOption] = []
        audio_downloads: List[DownloadOption] = []
        video_only_downloads: List[DownloadOption] = []

        formats = main_entry.get('formats', [])

        if not formats and main_entry.get('url'):
            formats = [{
                'url': main_entry.get('url'),
                'ext': main_entry.get('ext', 'mp4'),
                'format_note': 'Direct HD',
                'vcodec': 'h264',
                'acodec': 'aac',
                'filesize': main_entry.get('filesize')
            }]

        for fmt in formats:
            stream_url = fmt.get('url')
            if not stream_url or stream_url in seen_urls:
                continue

            ext = fmt.get('ext', 'mp4')
            height = fmt.get('height')
            format_note = fmt.get('format_note') or ''
            vcodec = fmt.get('vcodec', '')
            acodec = fmt.get('acodec', '')

            has_video = bool(vcodec and vcodec != 'none')
            has_audio = bool(acodec and acodec != 'none')

            # Build resolution / quality label
            if height:
                if height >= 1080:
                    res_label = f"{height}p Full HD"
                elif height >= 720:
                    res_label = f"{height}p HD"
                else:
                    res_label = f"{height}p SD"
            elif format_note:
                res_label = format_note
            else:
                res_label = "HD Video"

            size_str = format_bytes(fmt.get('filesize') or fmt.get('filesize_approx'))

            if has_video and has_audio:
                # 🔊 FULL VIDEO WITH WORKING AUDIO (Top Priority)
                quality_label = f"{res_label} (With Audio)"
                combined_downloads.append(DownloadOption(
                    quality=quality_label,
                    ext=ext,
                    format=ext.upper(),
                    url=stream_url,
                    size=size_str
                ))
            elif not has_video and has_audio:
                # 🎵 AUDIO ONLY
                audio_downloads.append(DownloadOption(
                    quality="Audio MP3 / M4A (Full Sound)",
                    ext=ext if ext in ['mp3', 'm4a', 'aac'] else 'mp3',
                    format="MP3",
                    url=stream_url,
                    size=size_str
                ))
            elif has_video and not has_audio:
                # 🔇 VIDEO ONLY (NO AUDIO STREAM ON CDN)
                video_only_downloads.append(DownloadOption(
                    quality=f"{res_label} (Video Only - No Sound)",
                    ext=ext,
                    format=ext.upper(),
                    url=stream_url,
                    size=size_str
                ))

            seen_urls.add(stream_url)

        combined_downloads.reverse()
        audio_downloads.reverse()
        video_only_downloads.reverse()

        # Combine: Video+Audio options FIRST, then Audio MP3, then Silent Video options
        final_downloads = combined_downloads + audio_downloads[:1] + video_only_downloads

        # Fallback if empty
        if not final_downloads and main_entry.get('url'):
            final_downloads.append(DownloadOption(
                quality="Standard Video (With Audio)",
                ext=main_entry.get('ext', 'mp4'),
                format=(main_entry.get('ext') or 'MP4').upper(),
                url=main_entry.get('url'),
                size=format_bytes(main_entry.get('filesize'))
            ))

        response = ExtractResponse(
            success=True,
            title=title,
            thumbnail=thumbnail,
            duration=duration_str,
            platform=platform,
            downloads=final_downloads[:8] # Top 8 quality options
        )

        # Store successful extraction in cache
        CACHE[cache_key] = {
            "timestamp": now,
            "data": response
        }

        return response

    except yt_dlp.utils.DownloadError as e:
        logger.error(f"yt-dlp error: {str(e)}. Attempting backend fallback API...")
        # Automatic Backend Fallback on login/datacenter blocks
        fallback_res = fetch_from_backup_api(raw_url)
        if fallback_res:
            CACHE[cache_key] = {"timestamp": now, "data": fallback_res}
            return fallback_res

        error_msg = str(e)
        if "Private video" in error_msg:
            msg = "This video is private and cannot be downloaded."
        elif "login" in error_msg.lower():
            msg = "This platform requires authentication to view this content."
        else:
            msg = "Unable to process this link. Please check if the video is public."
        return ExtractResponse(
            success=False,
            title="",
            platform=detect_platform(raw_url),
            downloads=[],
            message=msg
        )
    except Exception as e:
        logger.error(f"Unexpected error: {str(e)}. Attempting backend fallback API...")
        fallback_res = fetch_from_backup_api(raw_url)
        if fallback_res:
            CACHE[cache_key] = {"timestamp": now, "data": fallback_res}
            return fallback_res

        return ExtractResponse(
            success=False,
            title="",
            platform=detect_platform(raw_url),
            downloads=[],
            message="An unexpected server error occurred while processing the video URL."
        )

# Support POST request
@app.post("/api/extract", response_model=ExtractResponse)
def extract_video_post(req: ExtractRequest):
    return process_extraction(req.url)

# Support GET request
@app.get("/api/extract", response_model=ExtractResponse)
def extract_video_get(url: str = Query(..., description="Video URL to extract")):
    return process_extraction(url)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)

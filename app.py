import os
import re
import sys
import html
import hmac
import time
import json
import uuid
import shutil
import socket
import ipaddress
import subprocess
import threading
import concurrent.futures
import requests
import urllib.request
from urllib.parse import urlparse
from datetime import datetime

# Ensure utf-8 encoding on Windows console
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

from flask import Flask, render_template, request, jsonify, send_file, abort, redirect

# Configure FFmpeg: prioritize system ffmpeg (Linux/Docker) then fallback to imageio_ffmpeg
FFMPEG_PATH = shutil.which("ffmpeg")
if not FFMPEG_PATH:
    try:
        import imageio_ffmpeg
        raw_ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        bin_dir = os.path.dirname(raw_ffmpeg)
        ffmpeg_alias = os.path.join(bin_dir, "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if not os.path.exists(ffmpeg_alias):
            try:
                shutil.copy2(raw_ffmpeg, ffmpeg_alias)
            except Exception:
                pass
        FFMPEG_PATH = ffmpeg_alias if os.path.exists(ffmpeg_alias) else raw_ffmpeg
        os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")
        if os.name != "nt" and FFMPEG_PATH and os.path.exists(FFMPEG_PATH):
            try:
                os.chmod(FFMPEG_PATH, 0o755)
            except Exception:
                pass
    except Exception as e:
        print(f"[Warning] Could not initialize imageio-ffmpeg: {e}")

if FFMPEG_PATH and os.name != "nt" and os.path.exists(FFMPEG_PATH):
    try:
        os.chmod(FFMPEG_PATH, 0o755)
    except Exception:
        pass

import yt_dlp

app = Flask(__name__)

# Base directories
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DOWNLOADS_DIR = os.path.join(BASE_DIR, "downloads")
TASKS_DIR = os.path.join(DOWNLOADS_DIR, "task_states")

os.makedirs(DOWNLOADS_DIR, exist_ok=True)
os.makedirs(TASKS_DIR, exist_ok=True)

def add_instagram_session_cookie(session_val):
    """Format and save Instagram sessionid into cookies.txt."""
    if not session_val:
        return False
    cookie_path = os.path.join(BASE_DIR, "cookies.txt")
    s = session_val.strip()
    if "sessionid=" in s:
        s = s.split("sessionid=")[-1].split(";")[0].strip()
    
    user_id_m = re.match(r"^(\d+)", s)
    user_id = user_id_m.group(1) if user_id_m else "0"

    existing = ""
    if os.path.exists(cookie_path):
        try:
            with open(cookie_path, "r", encoding="utf-8") as f:
                existing = f.read()
        except Exception:
            existing = ""

    lines = [l for l in existing.splitlines() if not (".instagram.com" in l and ("sessionid" in l or "ds_user_id" in l))]
    lines.append(f".instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\t{s}")
    if user_id != "0":
        lines.append(f".instagram.com\tTRUE\t/\tTRUE\t2147483647\tds_user_id\t{user_id}")
    
    try:
        with open(cookie_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        return True
    except Exception as e:
        print(f"[Error] Failed to write instagram session to cookies.txt: {e}")
        return False

# Initialize and sync cookies from environment
env_ig_session = os.environ.get("INSTAGRAM_SESSION_ID")
if env_ig_session:
    add_instagram_session_cookie(env_ig_session)

# Shared persistent task storage across multiple Gunicorn workers
def get_task_state(task_id):
    """Retrieve task state from disk so any Gunicorn worker process can read it."""
    state_file = os.path.join(TASKS_DIR, f"{task_id}.json")
    if not os.path.exists(state_file):
        return None
    try:
        with open(state_file, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None

def update_task_state(task_id, **kwargs):
    """Atomically update task state on disk so all worker processes stay in sync."""
    state_file = os.path.join(TASKS_DIR, f"{task_id}.json")
    try:
        current = get_task_state(task_id) or {}
        current.update(kwargs)
        tmp_file = f"{state_file}.tmp.{os.getpid()}"
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(current, f)
        os.replace(tmp_file, state_file)
    except Exception as e:
        print(f"[Warning] Task state update error: {e}")

def sanitize_filename(name):
    """Sanitize string for safe filenames across platforms."""
    name = re.sub(r'[\\/*?:"<>|]', "", name or "")
    name = re.sub(r'[\s_]+', " ", name).strip()
    return name[:80] if name else "video"

def format_duration(seconds):
    """Convert seconds into HH:MM:SS or MM:SS."""
    if not seconds:
        return "Unknown"
    seconds = int(seconds)
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    secs = seconds % 60
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"

def is_safe_url(url_string):
    """
    Validate URL to protect against SSRF (Server-Side Request Forgery)
    across both IPv4 and IPv6 addresses.
    """
    try:
        parsed = urlparse(url_string)
        if parsed.scheme not in ("http", "https"):
            return False, "Invalid URL scheme. Sirf http aur https allowed hain."

        hostname = parsed.hostname
        if not hostname:
            return False, "Invalid hostname in URL."

        hostname_lower = hostname.lower()

        # Block localhost and local loopback domains
        if hostname_lower in ("localhost", "127.0.0.1", "0.0.0.0", "::1", "::", "local") or hostname_lower.endswith(".local") or hostname_lower.endswith(".internal"):
            return False, "Localhost addresses are not allowed."

        # Resolve all IPv4 & IPv6 addresses and check against restricted ranges
        try:
            addr_info = socket.getaddrinfo(hostname, None)
            if not addr_info:
                return False, "Host address could not be resolved."
            for item in addr_info:
                ip_str = item[4][0].split("%")[0]
                ip_obj = ipaddress.ip_address(ip_str)
                if (
                    ip_obj.is_private
                    or ip_obj.is_loopback
                    or ip_obj.is_link_local
                    or ip_obj.is_reserved
                    or ip_obj.is_multicast
                    or ip_obj.is_unspecified
                ):
                    return False, "Private or internal network URLs are blocked for security."
        except socket.gaierror:
            return False, "Host address could not be resolved."

        return True, None
    except Exception as e:
        return False, f"URL validation error: {str(e)}"

def safe_http_get(url, headers=None, timeout=12, max_redirects=5):
    """Perform HTTP GET while validating every redirect hop against SSRF."""
    curr_url = url
    for _ in range(max_redirects + 1):
        safe, reason = is_safe_url(curr_url)
        if not safe:
            raise ValueError(reason or "Blocked unsafe redirect target")
        resp = requests.get(curr_url, headers=headers, timeout=timeout, allow_redirects=False)
        if resp.is_redirect or resp.is_permanent_redirect or resp.status_code in (301, 302, 303, 307, 308):
            loc = resp.headers.get("Location")
            if not loc:
                return resp
            if loc.startswith("/"):
                p = urlparse(curr_url)
                loc = f"{p.scheme}://{p.netloc}{loc}"
            curr_url = loc
            continue
        return resp
    raise ValueError("Too many redirects.")

def detect_platform(url):
    """Detect source platform from URL."""
    url_l = (url or "").lower()
    if "instagram.com" in url_l:
        return "instagram"
    elif "facebook.com" in url_l or "fb.watch" in url_l:
        return "facebook"
    elif "youtube.com" in url_l or "youtu.be" in url_l:
        return "youtube"
    elif "tiktok.com" in url_l:
        return "tiktok"
    elif "twitter.com" in url_l or "x.com" in url_l:
        return "twitter"
    return "other"

def resolve_canonical_url(url):
    """
    Resolve shortened, share, or redirect URLs (e.g. facebook.com/share/r/,
    fb.watch/, youtu.be/, instagram.com/share/) to their direct canonical media URLs
    with per-hop SSRF validation.
    """
    try:
        url_l = (url or "").lower()
        needs_resolution = any(
            marker in url_l for marker in [
                "facebook.com/share/",
                "fb.watch",
                "instagram.com/share/",
                "youtu.be/",
                "bit.ly/",
                "tinyurl.com/"
            ]
        )
        if needs_resolution:
            resp = safe_http_get(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                },
                timeout=10
            )
            final_url = resp.url
            if final_url and is_safe_url(final_url)[0]:
                return final_url
    except Exception as e:
        print(f"[Info] Redirect resolution notice for {url[:50]}: {e}")
    return url

def fetch_opengraph_fallback(url):
    """
    Fallback extractor for public photo and story posts across Instagram, Facebook, and Twitter
    when video extractors report no video found or fail to resolve.
    Extracts high-resolution og:image, og:video, and title tags directly.
    """
    try:
        resp = safe_http_get(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9"
            },
            timeout=12
        )
        html_body = resp.text

        og_img = re.search(r'<meta[^>]+property=[\'"]og:image[\'"][^>]+content=[\'"]([^\'"]+)[\'"]', html_body, re.I)
        if not og_img:
            og_img = re.search(r'<meta[^>]+content=[\'"]([^\'"]+)[\'"][^>]+property=[\'"]og:image[\'"]', html_body, re.I)
        if not og_img:
            og_img = re.search(r'<meta[^>]+name=[\'"]twitter:image[\'"][^>]+content=[\'"]([^\'"]+)[\'"]', html_body, re.I)

        og_vid = re.search(r'<meta[^>]+property=[\'"]og:video[\'"][^>]+content=[\'"]([^\'"]+)[\'"]', html_body, re.I)
        if not og_vid:
            og_vid = re.search(r'<meta[^>]+content=[\'"]([^\'"]+)[\'"][^>]+property=[\'"]og:video[\'"]', html_body, re.I)

        og_title = re.search(r'<meta[^>]+property=[\'"]og:title[\'"][^>]+content=[\'"]([^\'"]+)[\'"]', html_body, re.I)
        if not og_title:
            og_title = re.search(r'<title>([^<]+)</title>', html_body, re.I)

        title_text = html.unescape(og_title.group(1).strip()) if og_title else "Social Media Post"
        img_url = html.unescape(og_img.group(1)) if og_img else None
        vid_url = html.unescape(og_vid.group(1)) if og_vid else None

        if vid_url:
            return {
                "title": title_text,
                "thumbnail": img_url or "",
                "formats": [{
                    "format_id": "direct_mp4",
                    "url": vid_url,
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                    "height": 1080
                }],
                "duration": None,
                "is_photo": False
            }
        elif img_url:
            return {
                "title": title_text,
                "thumbnail": img_url,
                "thumbnails": [{"url": img_url, "width": 1080, "height": 1080}],
                "formats": [],
                "duration": None,
                "is_photo": True,
                "url": img_url
            }
    except Exception as e:
        print(f"[Info] OpenGraph fallback notice: {e}")
    return None

def parse_media_info(info):
    """
    Intelligently inspect info dict to distinguish between:
    - Standard Video (with formats)
    - Photo / Image post (with thumbnails but no video formats)
    - Carousel / Playlist (with entries)
    Returns: (target_entry, is_photo, best_image_url)
    """
    if not info:
        return None, False, None

    # Handle playlist / carousel entries
    entries = info.get("entries")
    if entries and isinstance(entries, list) and len(entries) > 0:
        valid_entries = [e for e in entries if e]
        # Prefer an entry that has video formats if available, otherwise first entry
        vid_entry = next((e for e in valid_entries if any(f.get("vcodec") != "none" and (f.get("height") or f.get("ext") in ("mp4", "webm", "mkv")) for f in (e.get("formats") or []))), None)
        target = vid_entry or (valid_entries[0] if valid_entries else info)
    else:
        target = info

    formats = target.get("formats") or []
    has_video = any(
        f.get("vcodec") != "none" and (f.get("height") or f.get("ext") in ("mp4", "webm", "mkv"))
        for f in formats
    ) if formats else False

    # Collect best image from thumbnails
    thumbs = target.get("thumbnails") or info.get("thumbnails") or []
    best_image = None
    if thumbs:
        sorted_thumbs = sorted(
            [t for t in thumbs if isinstance(t, dict) and t.get("url")],
            key=lambda x: (x.get("width") or 0) * (x.get("height") or 0),
            reverse=True
        )
        if sorted_thumbs:
            best_image = sorted_thumbs[0].get("url")

    if not best_image:
        best_image = target.get("thumbnail") or info.get("thumbnail")
    if not best_image and target.get("url") and any((target.get("ext") or "").endswith(e) for e in ("jpg", "jpeg", "png", "webp")):
        best_image = target.get("url")

    is_photo = (not has_video) and bool(best_image or target.get("is_photo"))
    return target, is_photo, best_image

def cleanup_old_files():
    """Periodically remove files and task states older than 15 minutes."""
    while True:
        try:
            time.sleep(300)  # every 5 minutes
            now = time.time()
            for directory in [DOWNLOADS_DIR, TASKS_DIR]:
                if os.path.exists(directory):
                    for f in os.listdir(directory):
                        if f in (".gitkeep", ".update.lock"):
                            continue
                        f_path = os.path.join(directory, f)
                        if os.path.isfile(f_path):
                            if now - os.path.getmtime(f_path) > 900:  # 15 minutes
                                try:
                                    os.remove(f_path)
                                except Exception:
                                    pass
        except Exception:
            pass

# Start cleanup thread in daemon mode
cleanup_thread = threading.Thread(target=cleanup_old_files, daemon=True)
cleanup_thread.start()

# --- 24/7 Keep-Alive Daemon to Prevent Idle Sleep ---
def get_site_url():
    """Resolve active canonical public URL across Render, Hugging Face Spaces, or custom domains."""
    explicit = (os.environ.get("SITE_URL") or "").strip().rstrip("/")
    if explicit:
        return explicit
    render_url = (os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if render_url:
        return render_url
    space_host = (os.environ.get("SPACE_HOST") or "").strip()
    if space_host:
        return f"https://{space_host}"
    return "https://one-click-downloader.onrender.com"

def keep_alive_daemon():
    """
    Free cloud containers sleep after 15 minutes of inactivity.
    This background daemon pings the health endpoint every 4 minutes to keep
    the container warm and responsive.
    """
    time.sleep(30)  # Wait 30s after boot
    app_url = get_site_url()
    while True:
        try:
            req = urllib.request.Request(
                f"{app_url}/health",
                headers={"User-Agent": "OneClick-KeepAlive/2.0"}
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                pass
        except Exception:
            pass
        time.sleep(240)  # Ping every 4 minutes

keep_alive_thread = threading.Thread(target=keep_alive_daemon, daemon=True)
keep_alive_thread.start()

# Optimized single-process auto-updater with lock file to prevent CPU/memory spikes
def auto_update_ytdlp_daemon():
    """Periodically check yt-dlp updates in background without starving Gunicorn memory/CPU at boot."""
    time.sleep(21600)  # Wait 6 hours after boot before first check
    while True:
        try:
            lock_file = os.path.join(DOWNLOADS_DIR, ".update.lock")
            now = time.time()
            if os.path.exists(lock_file) and now - os.path.getmtime(lock_file) < 36000:
                time.sleep(3600)
                continue
            with open(lock_file, "w") as f:
                f.write(str(now))
            pip_cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "yt-dlp", "yt-dlp-ejs", "--no-cache-dir"]
            if hasattr(os, "geteuid") and os.geteuid() != 0:
                pip_cmd.insert(4, "--user")
            subprocess.run(
                pip_cmd,
                capture_output=True,
                text=True,
                timeout=180
            )
        except Exception:
            pass
        time.sleep(43200)

auto_update_thread = threading.Thread(target=auto_update_ytdlp_daemon, daemon=True)
auto_update_thread.start()

@app.route("/health")
@app.route("/ping")
def health_check():
    """Ultra-fast, zero-overhead health check for PingGuardBot and keep-alive."""
    return jsonify({"status": "ok", "service": "one-click-downloader", "uptime": "active"}), 200

@app.route("/")
def index():
    return render_template("index.html", site_url=get_site_url())

@app.route("/download-app")
@app.route("/app.apk")
def download_app_apk():
    """Directly download the latest Android APK without opening GitHub."""
    return redirect("https://github.com/s88386243-dotcom/one-click-downloader-app/releases/latest/download/OneClickDownloader.apk")

@app.route("/sw.js")
def serve_sw():
    """Serve Monetag verification & PWA service worker at site root."""
    return send_file(os.path.join(BASE_DIR, "sw.js"), mimetype="application/javascript")

@app.route("/service-worker.js")
def serve_service_worker():
    return send_file(os.path.join(BASE_DIR, "sw.js"), mimetype="application/javascript")

@app.route("/robots.txt")
def serve_robots():
    site_url = get_site_url()
    txt = f"User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /downloads/\n\nSitemap: {site_url}/sitemap.xml\n"
    return app.response_class(txt, mimetype="text/plain")

@app.route("/sitemap.xml")
def serve_sitemap():
    site_url = get_site_url()
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>{site_url}/</loc>
    <lastmod>2026-12-13</lastmod>
    <changefreq>daily</changefreq>
    <priority>1.0</priority>
  </url>
</urlset>"""
    return app.response_class(xml, mimetype="application/xml")

@app.route("/app-ads.txt")
def serve_app_ads():
    """Serve Start.io app-ads.txt verification file for mobile ad networks."""
    return send_file(os.path.join(BASE_DIR, "app-ads.txt"), mimetype="text/plain")

@app.route("/google84aae8bf3db6dc70.html")
def serve_google_verification():
    return send_file(os.path.join(BASE_DIR, "google84aae8bf3db6dc70.html"), mimetype="text/html")

# --- YouTube RapidAPI Engine Configuration ---
RAPIDAPI_KEY = (os.environ.get("RAPIDAPI_KEY") or "").strip() or "7ca6e5ac3emsh2d893690354b277p1b1451jsn7aa5be9f0834"
RAPIDAPI_HOST = (os.environ.get("RAPIDAPI_HOST") or "").strip() or "yt-api.p.rapidapi.com"

def extract_youtube_video_id(url):
    """Extract 11-char YouTube video ID from various URL formats."""
    m = re.search(r'(?:v=|\/|youtu\.be\/|embed\/|shorts\/)([0-9A-Za-z_-]{11})', url or "")
    return m.group(1) if m else None

YOUTUBE_API_CACHE = {}

def fetch_youtube_rapidapi(vid):
    """Fetch video metadata and direct CDN streaming URLs from YT-API with in-memory caching."""
    now = time.time()
    if vid in YOUTUBE_API_CACHE:
        cached_time, cached_data = YOUTUBE_API_CACHE[vid]
        if now - cached_time < 3600:
            return cached_data

    req = urllib.request.Request(
        f"https://{RAPIDAPI_HOST}/dl?id={vid}",
        headers={
            "x-rapidapi-key": RAPIDAPI_KEY,
            "x-rapidapi-host": RAPIDAPI_HOST,
            "User-Agent": "Mozilla/5.0"
        }
    )
    with urllib.request.urlopen(req, timeout=25) as res:
        data = json.loads(res.read().decode("utf-8"))
        if data.get("status") == "OK" or data.get("title"):
            YOUTUBE_API_CACHE[vid] = (now, data)
            return data
        raise Exception(data.get("message") or "RapidAPI could not resolve YouTube video.")

def download_stream_to_file(stream_url, dest_path, task_id, start_pct=0, end_pct=100):
    """Download stream sequentially in chunks using resilient requests session."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    }
    with requests.get(stream_url, headers=headers, stream=True, timeout=45) as r:
        r.raise_for_status()
        total_size = int(r.headers.get("content-length", 0))
        downloaded = 0
        chunk_size = 512 * 1024
        start_time = time.time()
        last_update = start_time

        with open(dest_path, "wb") as out_file:
            for chunk in r.iter_content(chunk_size=chunk_size):
                if chunk:
                    out_file.write(chunk)
                    downloaded += len(chunk)
                    now = time.time()
                    if now - last_update >= 0.35:
                        last_update = now
                        pct_range = end_pct - start_pct
                        curr_pct = round(start_pct + (downloaded / total_size * pct_range), 1) if total_size else round((start_pct + end_pct) / 2, 1)
                        speed_bytes = downloaded / max(now - start_time, 0.001)
                        speed_str = f"{speed_bytes / (1024 * 1024):.1f} MB/s" if speed_bytes > 1024 * 1024 else f"{speed_bytes / 1024:.0f} KB/s"
                        update_task_state(task_id, percent=curr_pct, speed=speed_str, status="downloading")
    return True

def download_stream_turbo(stream_url, dest_path, task_id, start_pct=0, end_pct=100, max_workers=6):
    """
    High-speed turbo multi-threaded chunked downloader for Google Video CDN streams.
    Bypasses YouTube's playback throttling by downloading parallel HTTP Range chunks
    at high speed, reducing download time from minutes to just a few seconds.
    """
    total_size = 0
    try:
        probe_hdrs = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Range": "bytes=0-0"
        }
        probe_res = requests.get(stream_url, headers=probe_hdrs, timeout=12, stream=True)
        cr = probe_res.headers.get("Content-Range", "")
        if cr and "/" in cr:
            total_size = int(cr.split("/")[-1])
        else:
            total_size = int(probe_res.headers.get("Content-Length", 0))
    except Exception as e:
        print(f"[Info] Probe Range header error: {e}")
        total_size = 0

    if total_size <= 2 * 1024 * 1024:
        return download_stream_to_file(stream_url, dest_path, task_id, start_pct, end_pct)

    try:
        with open(dest_path, "wb") as f:
            f.truncate(total_size)

        chunk_size = 2 * 1024 * 1024  # 2MB chunks for optimal throughput
        ranges = []
        for offset in range(0, total_size, chunk_size):
            end = min(offset + chunk_size - 1, total_size - 1)
            ranges.append((offset, end))

        downloaded = 0
        file_lock = threading.Lock()
        start_time = time.time()
        last_update = start_time

        def fetch_range(offset, end):
            nonlocal downloaded, last_update
            range_hdrs = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                "Range": f"bytes={offset}-{end}"
            }
            for attempt in range(3):
                try:
                    res = requests.get(stream_url, headers=range_hdrs, timeout=25)
                    if res.status_code in (200, 206):
                        chunk_bytes = res.content
                        with file_lock:
                            with open(dest_path, "r+b") as out_f:
                                out_f.seek(offset)
                                out_f.write(chunk_bytes)
                            downloaded += len(chunk_bytes)
                            now = time.time()
                            if now - last_update >= 0.35:
                                last_update = now
                                pct_range = end_pct - start_pct
                                curr_pct = round(start_pct + (downloaded / total_size * pct_range), 1)
                                speed_bytes = downloaded / max(now - start_time, 0.001)
                                speed_str = f"{speed_bytes / (1024 * 1024):.1f} MB/s" if speed_bytes > 1024 * 1024 else f"{speed_bytes / 1024:.0f} KB/s"
                                update_task_state(task_id, percent=curr_pct, speed=speed_str, status="downloading")
                        return True
                    else:
                        raise Exception(f"HTTP {res.status_code}")
                except Exception as e:
                    if attempt == 2:
                        raise e
                    time.sleep(0.4)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [pool.submit(fetch_range, r[0], r[1]) for r in ranges]
            for fut in concurrent.futures.as_completed(futures):
                fut.result()

        return True
    except Exception as e:
        print(f"[Warning] Turbo chunk download fallback ({e}), falling back to sequential stream...")
        return download_stream_to_file(stream_url, dest_path, task_id, start_pct, end_pct)

def select_best_audio_stream(adaptive_formats):
    """
    Select the original/native audio track and reject synthetic AI auto-dubbed tracks.
    YouTube's multi-language audio (Aloud AI dubbing) marks English auto-dubs as audioIsDefault=True.
    This selector filters out auto-dubs and prioritizes the true native audio track (e.g. Hindi original).
    """
    audio_formats = [f for f in adaptive_formats if "audio" in f.get("mimeType", "") and f.get("url")]
    if not audio_formats:
        return None

    def audio_score(f):
        track = f.get("audioTrack") or {}
        display_name = (track.get("displayName") or "").lower()
        is_auto_dubbed = track.get("isAutoDubbed", False)
        mime = f.get("mimeType", "").lower()
        itag = f.get("itag", 0)

        score = 0
        # Heavily penalize AI auto-dubs
        if is_auto_dubbed or "dubbed" in display_name or "auto" in display_name:
            score -= 2000

        # Prioritize original audio track
        if "original" in display_name or "native" in display_name:
            score += 1000

        # Prioritize standard AAC (itag 140 or m4a/mp4) for direct container muxing
        if itag == 140 or "mp4" in mime or "m4a" in mime:
            score += 200

        quality = (f.get("audioQuality") or "").lower()
        if "high" in quality:
            score += 100
        elif "medium" in quality:
            score += 50

        # Fallback to audioIsDefault only if not auto-dubbed
        if track.get("audioIsDefault") and not is_auto_dubbed:
            score += 40

        return score

    audio_formats.sort(key=audio_score, reverse=True)
    return audio_formats[0]

def select_best_video_stream(adaptive_formats, quality="best"):
    """
    Select the optimal video stream for the requested resolution.
    Strictly prioritizes universally compatible H.264 (avc1) codec over AV1 (av01) and VP9.
    AV1 / VP9 cause black screen or 'audio only' playback on most Android and Windows media players.
    """
    video_formats = [f for f in adaptive_formats if "video" in f.get("mimeType", "") and f.get("url")]
    if not video_formats:
        return None

    def video_score(f):
        ql = (f.get("qualityLabel") or "").lower()
        mime = (f.get("mimeType") or "").lower()

        height = f.get("height") or 0
        if not height:
            for r in [2160, 1440, 1080, 720, 480, 360, 240, 144]:
                if str(r) in ql:
                    height = r
                    break
        fps = f.get("fps") or 30

        score = 0
        # Codec priority: H.264 (avc1) works seamlessly on 100% of mobile & PC devices
        if "avc1" in mime or "h264" in mime:
            score += 2500
        elif "mp4" in mime and "av01" not in mime:
            score += 1200
        elif "vp9" in mime:
            score -= 100
        elif "av01" in mime:
            score -= 2000  # Avoid AV1 - causes audio-only / black screen on most phones

        target_res = 1080
        if quality == "1080":
            target_res = 1080
        elif quality == "720":
            target_res = 720
        elif quality == "480":
            target_res = 480
        elif quality == "360":
            target_res = 360
        else:  # "best"
            target_res = 1080  # 1080p is the maximum universal H.264 HD resolution

        score -= abs(height - target_res) * 2
        if fps >= 50:
            score += 30

        return score

    video_formats.sort(key=video_score, reverse=True)
    return video_formats[0]

def download_youtube_via_rapidapi(task_id, vid, quality, title_hint):
    """Download YouTube video/audio using high-speed direct CDN streams from YT-API."""
    yt_data = fetch_youtube_rapidapi(vid)
    sanitized_title = sanitize_filename(title_hint or yt_data.get("title") or "youtube_video")
    
    prog_formats = [f for f in yt_data.get("formats", []) if f.get("url")]
    adapt_formats = [f for f in yt_data.get("adaptiveFormats", []) if f.get("url")]
    
    best_audio = select_best_audio_stream(adapt_formats)
    final_output = None

    if quality == "mp3":
        if not best_audio:
            raise Exception("No audio stream found.")
        temp_audio = os.path.join(DOWNLOADS_DIR, f"{task_id}_temp_audio.m4a")
        final_mp3 = os.path.join(DOWNLOADS_DIR, f"{task_id}_{sanitized_title}.mp3")
        
        update_task_state(task_id, status="downloading", speed="Downloading Original Audio...")
        download_stream_turbo(best_audio["url"], temp_audio, task_id, 0, 85, max_workers=4)
        
        update_task_state(task_id, status="processing", speed="Converting to MP3...", percent=90)
        if FFMPEG_PATH and os.path.exists(FFMPEG_PATH):
            cmd = [FFMPEG_PATH, "-y", "-i", temp_audio, "-vn", "-ar", "44100", "-ac", "2", "-b:a", "192k", final_mp3]
            res = subprocess.run(cmd, capture_output=True, timeout=180)
            if os.path.exists(temp_audio):
                try: os.remove(temp_audio)
                except Exception: pass
            if not os.path.exists(final_mp3):
                raise Exception("FFmpeg MP3 conversion failed.")
            final_output = final_mp3
        else:
            final_output = temp_audio
            
    else:
        target_vid = select_best_video_stream(adapt_formats, quality)

        if target_vid and best_audio:
            temp_video = os.path.join(DOWNLOADS_DIR, f"{task_id}_temp_vid.mp4")
            temp_audio = os.path.join(DOWNLOADS_DIR, f"{task_id}_temp_aud.m4a")
            final_mp4 = os.path.join(DOWNLOADS_DIR, f"{task_id}_{sanitized_title}.mp4")

            update_task_state(task_id, status="downloading", speed="Downloading HD Video...")
            download_stream_turbo(target_vid["url"], temp_video, task_id, 0, 75, max_workers=6)

            update_task_state(task_id, status="downloading", speed="Downloading Original Audio...")
            download_stream_turbo(best_audio["url"], temp_audio, task_id, 75, 92, max_workers=4)

            update_task_state(task_id, status="processing", speed="Finalizing HD Video...", percent=95)
            if FFMPEG_PATH and os.path.exists(temp_video) and os.path.exists(temp_audio):
                cmd = [
                    FFMPEG_PATH, "-y",
                    "-i", temp_video,
                    "-i", temp_audio,
                    "-c:v", "copy",
                    "-c:a", "aac",
                    "-b:a", "192k",
                    "-map", "0:v:0",
                    "-map", "1:a:0",
                    "-movflags", "+faststart",
                    final_mp4
                ]
                try:
                    res = subprocess.run(cmd, capture_output=True, timeout=300)
                    if os.path.exists(final_mp4) and os.path.getsize(final_mp4) > 100:
                        final_output = final_mp4
                    else:
                        print("[Warning] FFmpeg output empty, using temp_video")
                        final_output = temp_video
                except Exception as fe:
                    print(f"[Warning] FFmpeg mux error ({fe}), falling back to temp_video")
                    final_output = temp_video
                finally:
                    if final_output == final_mp4 and os.path.exists(temp_video):
                        try: os.remove(temp_video)
                        except Exception: pass
                    if os.path.exists(temp_audio):
                        try: os.remove(temp_audio)
                        except Exception: pass
            else:
                final_output = temp_video

        elif prog_formats:
            target_prog = None
            for f in prog_formats:
                ql = f.get("qualityLabel", "")
                if quality in ql:
                    target_prog = f
                    break
            if not target_prog:
                target_prog = prog_formats[0]
            final_mp4 = os.path.join(DOWNLOADS_DIR, f"{task_id}_{sanitized_title}.mp4")
            download_stream_turbo(target_prog["url"], final_mp4, task_id, 0, 98, max_workers=6)
            final_output = final_mp4
        else:
            raise Exception("No suitable video stream found.")

    if final_output and os.path.exists(final_output):
        final_ext = os.path.splitext(final_output)[1]
        display_name = f"{sanitized_title}{final_ext}"
        update_task_state(
            task_id,
            status="completed",
            percent=100,
            filepath=final_output,
            filename=display_name,
            speed="Done!"
        )
        return True
    return False

def extract_video_info_resilient(url):
    """
    Extract video or photo metadata with resilient fallback strategies.
    YouTube: VisionOS and Android clients waterfall to bypass BotGuard.
    Instagram / Facebook: Desktop User-Agent rotation with optional cookies.txt.
    Public Photos: OpenGraph fallback when video formats are absent.
    """
    is_yt = "youtube.com" in url.lower() or "youtu.be" in url.lower()
    cookie_path = os.path.join(BASE_DIR, "cookies.txt")
    has_cookies = os.path.isfile(cookie_path) and os.path.getsize(cookie_path) > 10

    env_cookies = os.environ.get("YOUTUBE_COOKIES") or os.environ.get("INSTAGRAM_COOKIES") or os.environ.get("COOKIES")
    if env_cookies and not has_cookies:
        try:
            with open(cookie_path, "w", encoding="utf-8") as cf:
                cf.write(env_cookies)
            has_cookies = True
        except Exception:
            pass

    if is_yt:
        strategies = []
        if has_cookies:
            strategies.extend([
                {"extractor_args": {"youtube": {"player_client": ["android"]}}, "use_cookies": True},
                {"extractor_args": {"youtube": {"player_client": ["mweb"]}}, "use_cookies": True},
                {"extractor_args": {"youtube": {"player_client": ["ios"]}}, "use_cookies": True},
                {"extractor_args": {"youtube": {"player_client": ["visionos"]}}, "use_cookies": True},
                {"extractor_args": {"youtube": {"player_client": ["visionos", "web_embedded"]}}, "use_cookies": True},
                {"extractor_args": {}, "use_cookies": True},
            ])
        strategies.extend([
            {"extractor_args": {"youtube": {"player_client": ["android"]}}, "use_cookies": False},
            {"extractor_args": {"youtube": {"player_client": ["android"], "player_skip": ["webpage"]}}, "use_cookies": False},
            {"extractor_args": {"youtube": {"player_client": ["mweb"]}}, "use_cookies": False},
            {"extractor_args": {"youtube": {"player_client": ["ios"]}}, "use_cookies": False},
            {"extractor_args": {"youtube": {"player_client": ["visionos"]}}, "use_cookies": False},
            {"extractor_args": {"youtube": {"player_client": ["visionos", "web_embedded"]}}, "use_cookies": False},
            {"extractor_args": {}, "use_cookies": False},
        ])
    else:
        strategies = []
        if has_cookies:
            strategies.append({"extractor_args": {}, "use_cookies": True})
        strategies.append({"extractor_args": {}, "use_cookies": False})

    last_err = None
    for strat in strategies:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "socket_timeout": 25,
            "cachedir": False,
            "source_address": "0.0.0.0",
            "js_runtimes": {"deno": {}, "node": {}},
        }
        if not is_yt:
            ydl_opts["user_agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ydl_opts["format_sort"] = ["hasaud", "res", "fps"]

        if strat.get("extractor_args"):
            ydl_opts["extractor_args"] = strat["extractor_args"]
        if strat.get("use_cookies") and has_cookies:
            ydl_opts["cookiefile"] = cookie_path

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if info:
                    return info
        except Exception as e:
            last_err = e
            continue

    # Fallback for public photos when yt-dlp reports no video
    if not is_yt:
        og_info = fetch_opengraph_fallback(url)
        if og_info:
            return og_info

    raise last_err or Exception("Could not fetch media information.")

@app.route("/api/info", methods=["POST"])
def get_video_info():
    """Fetch video or photo metadata securely with robust fallback clients."""
    data = request.get_json(force=True, silent=True) or {}
    raw_url = (data.get("url") or "").strip()

    if not raw_url:
        return jsonify({"success": False, "error": "Kripya video ya photo URL enter karein (Please provide a URL)"}), 400

    if len(raw_url) > 2048:
        return jsonify({"success": False, "error": "URL bahut lamba hai (URL length exceeded limit)"}), 400

    if not (raw_url.startswith("http://") or raw_url.startswith("https://")):
        raw_url = "https://" + raw_url

    # SSRF Protection
    is_safe, err_reason = is_safe_url(raw_url)
    if not is_safe:
        return jsonify({"success": False, "error": err_reason or "Invalid URL entered."}), 400

    # Follow redirects for short and share URLs (facebook.com/share/r, fb.watch, instagram.com/share)
    url = resolve_canonical_url(raw_url)
    platform = detect_platform(url)

    # High-speed RapidAPI engine for YouTube
    if platform == "youtube" and RAPIDAPI_KEY:
        vid = extract_youtube_video_id(url)
        if vid:
            try:
                yt_data = fetch_youtube_rapidapi(vid)
                title = yt_data.get("title") or "YouTube Video"
                uploader = yt_data.get("channelTitle") or "YouTube"
                dur_secs = yt_data.get("lengthSeconds")
                duration_str = format_duration(dur_secs)

                thumbs = yt_data.get("thumbnail", [])
                thumbnail = thumbs[-1].get("url") if thumbs else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"

                adapt = yt_data.get("adaptiveFormats", [])
                prog = yt_data.get("formats", [])
                has_1080 = any("1080" in f.get("qualityLabel", "") for f in adapt + prog)
                has_720 = any("720" in f.get("qualityLabel", "") for f in adapt + prog)

                prog_direct = next((f.get("url") for f in prog if f.get("url")), None)
                prog_720_url = next((f.get("url") for f in prog if "720" in f.get("qualityLabel", "") and f.get("url")), None)
                prog_360_url = next((f.get("url") for f in prog if "360" in f.get("qualityLabel", "") and f.get("url")), None) or prog_direct
                best_audio_track = select_best_audio_stream(adapt)
                direct_audio_url = best_audio_track.get("url") if best_audio_track else None

                quality_options = []
                # Direct instant download options (bypasses datacenter bot blocks)
                if prog_360_url:
                    quality_options.append({
                        "id": "direct_fast",
                        "label": "Fast Direct MP4 (Sound Included)",
                        "ext": "mp4",
                        "badge": "Instant ⚡",
                        "desc": "High Speed CDN Download (No Waiting)",
                        "direct_url": prog_360_url
                    })

                quality_options.append({"id": "best", "label": "Maximum Quality (Best)", "ext": "mp4", "badge": "Best MP4", "desc": "Auto Highest Res (Sound Included)"})
                if has_1080:
                    quality_options.append({"id": "1080", "label": "Full HD (1080p)", "ext": "mp4", "badge": "1080p MP4", "desc": "Best Quality"})
                if has_720:
                    quality_options.append({"id": "720", "label": "HD (720p)", "ext": "mp4", "badge": "720p MP4", "desc": "Standard HD"})
                quality_options.append({"id": "480", "label": "SD (480p)", "ext": "mp4", "badge": "480p MP4", "desc": "Fast & Light"})
                quality_options.append({
                    "id": "360",
                    "label": "SD (360p)",
                    "ext": "mp4",
                    "badge": "360p MP4",
                    "desc": "Mobile Friendly",
                    "direct_url": prog_360_url
                })
                if direct_audio_url:
                    quality_options.append({
                        "id": "audio_direct",
                        "label": "Fast Original Audio (M4A)",
                        "ext": "m4a",
                        "badge": "Instant Audio",
                        "desc": "Original Language Direct Audio",
                        "direct_url": direct_audio_url
                    })
                quality_options.append({"id": "mp3", "label": "Audio Only (MP3)", "ext": "mp3", "badge": "MP3 Audio", "desc": "High Quality 192k"})

                return jsonify({
                    "success": True,
                    "data": {
                        "url": url,
                        "title": title,
                        "uploader": uploader,
                        "duration": duration_str,
                        "thumbnail": thumbnail,
                        "platform": platform,
                        "media_type": "video",
                        "qualities": quality_options
                    }
                })
            except Exception as e:
                print(f"[Warning] RapidAPI fetch failed, falling back to yt-dlp: {e}")

    try:
        raw_info = extract_video_info_resilient(url)
        if not raw_info:
            return jsonify({"success": False, "error": "Media details fetch nahi ho paye. Kripya URL check karein."}), 400

        target, is_photo, best_image = parse_media_info(raw_info)
        title = target.get("title") or raw_info.get("title") or "Media"
        uploader = target.get("uploader") or target.get("channel") or raw_info.get("uploader") or platform.capitalize()
        thumbnail = best_image or target.get("thumbnail") or raw_info.get("thumbnail") or ""

        quality_options = []

        if is_photo:
            duration_str = "HD Photo"
            media_type = "photo"
            quality_options.append({
                "id": "photo_hd",
                "label": "Original Photo (High-Res JPG)",
                "ext": "jpg",
                "badge": "HD Photo",
                "desc": "Original Full Resolution Image"
            })
            quality_options.append({
                "id": "photo_sd",
                "label": "Standard Quality Photo (JPG)",
                "ext": "jpg",
                "badge": "Standard JPG",
                "desc": "Compressed & Fast Download"
            })
        else:
            duration_secs = target.get("duration") or raw_info.get("duration")
            duration_str = format_duration(duration_secs)
            media_type = "video"

            formats = target.get("formats") or []
            heights = set()
            for f in formats:
                h = f.get("height")
                if h and isinstance(h, int):
                    heights.add(h)

            quality_options.append({
                "id": "best",
                "label": "Maximum Quality (Best MP4)",
                "ext": "mp4",
                "badge": "Best MP4",
                "desc": "Auto Highest Res (Sound Included)"
            })

            if any(h >= 1080 for h in heights) or platform in ["instagram", "facebook"]:
                quality_options.append({
                    "id": "1080",
                    "label": "Full HD (1080p)",
                    "ext": "mp4",
                    "badge": "1080p MP4",
                    "desc": "Crisp 1080p Audio+Video"
                })

            if any(h >= 720 for h in heights) or platform in ["instagram", "facebook"]:
                quality_options.append({
                    "id": "720",
                    "label": "HD (720p)",
                    "ext": "mp4",
                    "badge": "720p MP4",
                    "desc": "Standard HD Audio+Video"
                })

            quality_options.append({
                "id": "480",
                "label": "SD (480p)",
                "ext": "mp4",
                "badge": "480p MP4",
                "desc": "Fast & Light"
            })

            quality_options.append({
                "id": "mp3",
                "label": "Audio Only (MP3)",
                "ext": "mp3",
                "badge": "MP3 Audio",
                "desc": "High Quality 192k Audio"
            })

            if best_image:
                quality_options.append({
                    "id": "photo_hd",
                    "label": "Download Cover Photo (JPG)",
                    "ext": "jpg",
                    "badge": "HD Photo",
                    "desc": "High-Res Post Thumbnail / Cover"
                })

        return jsonify({
            "success": True,
            "data": {
                "url": url,
                "title": title,
                "uploader": uploader,
                "duration": duration_str,
                "thumbnail": thumbnail,
                "platform": platform,
                "media_type": media_type,
                "qualities": quality_options
            }
        })

    except Exception as e:
        err_msg = str(e)
        err_lower = err_msg.lower()
        if "/stories/" in url.lower():
            err_text = "Instagram Stories 24-ghante ke liye private hoti hain aur Meta inke liye account session maangta hai. Agar aap website owner hain, toh Admin Panel (/admin) me 1-click me Instagram sessionid daal kar Story downloads activate kar sakte hain. Public Reels aur Posts bina kisi login ke 100% download ho rahe hain."
        elif "private video" in err_lower or "login" in err_lower or "this content is only available" in err_lower:
            err_text = "Yeh video ya photo private hai ya isme login ki zaroorat hai. Kripya public link use karein ya Admin panel me cookies add karein."
        elif "this video is unavailable" in err_lower:
            err_text = "Yeh video available nahi hai ya platform se remove ho chuka hai."
        elif "unsupported url" in err_lower:
            err_text = "Unsupported URL. Kripya valid YouTube, Instagram ya Facebook link dalein."
        else:
            first_line = err_msg.strip().splitlines()[-1] if err_msg else ""
            clean_hint = re.sub(r'ERROR:\s*\[.*?\]\s*', '', first_line).strip()
            err_text = f"Fetch error: {clean_hint[:90]}" if clean_hint else "Details fetch karne me error aaya. Kripya link verify karein."
        return jsonify({"success": False, "error": err_text}), 400

def run_download_task(task_id, url, quality, title_hint):
    """Execute video or photo download in background thread with audio guarantee and shared disk state."""
    update_task_state(
        task_id,
        status="downloading",
        percent=0,
        speed="Connecting...",
        eta="--",
        filename="",
        filepath="",
        error=None
    )

    sanitized_title = sanitize_filename(title_hint)
    is_yt = "youtube.com" in url.lower() or "youtu.be" in url.lower()

    # --- PHOTO DOWNLOAD BRANCH ---
    if quality in ("photo_hd", "photo_sd", "photo", "image"):
        try:
            update_task_state(task_id, status="downloading", percent=25, speed="Fetching HD Photo...", eta="1s")
            info = extract_video_info_resilient(url)
            target, is_photo, best_image = parse_media_info(info)

            target_img = best_image or (target.get("thumbnail") if target else None) or (info.get("thumbnail") if info else None)
            if not target_img:
                raise Exception("Could not find photo image URL.")

            output_file = os.path.join(DOWNLOADS_DIR, f"{task_id}_{sanitized_title}.jpg")
            download_stream_to_file(target_img, output_file, task_id, 25, 95)

            if os.path.exists(output_file) and os.path.getsize(output_file) > 100:
                display_name = f"{sanitized_title}.jpg"
                update_task_state(
                    task_id,
                    status="completed",
                    percent=100,
                    filepath=output_file,
                    filename=display_name,
                    speed="Done!"
                )
                return
            else:
                raise Exception("Photo download could not be verified.")
        except Exception as e:
            print(f"[Error] Photo download failed: {e}")
            update_task_state(task_id, status="error", error=f"Photo download failed: {str(e)[:100]}")
            return

    # --- YOUTUBE RAPIDAPI BRANCH ---
    if is_yt and RAPIDAPI_KEY:
        vid = extract_youtube_video_id(url)
        if vid:
            try:
                print(f"[+] Downloading YouTube video {vid} via RapidAPI engine...")
                success = download_youtube_via_rapidapi(task_id, vid, quality, title_hint)
                if success:
                    return
            except Exception as e:
                print(f"[Warning] RapidAPI adaptive download failed: {e}")
                # Fallback to direct progressive stream before attempting yt-dlp
                try:
                    yt_data = fetch_youtube_rapidapi(vid)
                    prog_formats = [f for f in yt_data.get("formats", []) if f.get("url")]
                    if prog_formats:
                        sanitized_title = sanitize_filename(title_hint or yt_data.get("title") or "youtube_video")
                        final_mp4 = os.path.join(DOWNLOADS_DIR, f"{task_id}_{sanitized_title}.mp4")
                        download_stream_turbo(prog_formats[0]["url"], final_mp4, task_id, 10, 95)
                        if os.path.exists(final_mp4) and os.path.getsize(final_mp4) > 100:
                            update_task_state(
                                task_id,
                                status="completed",
                                percent=100,
                                filepath=final_mp4,
                                filename=f"{sanitized_title}.mp4",
                                speed="Done!"
                            )
                            return
                except Exception as prog_e:
                    print(f"[Warning] Progressive fallback failed: {prog_e}, falling back to yt-dlp...")

    # --- YT-DLP VIDEO & AUDIO ENGINE ---
    output_template = os.path.join(DOWNLOADS_DIR, f"{task_id}_{sanitized_title}.%(ext)s")

    def progress_hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            percent = round((downloaded / total * 100), 1) if total > 0 else 0

            speed_bytes = d.get("speed")
            if speed_bytes:
                speed_str = f"{speed_bytes / (1024 * 1024):.1f} MB/s" if speed_bytes > 1024 * 1024 else f"{speed_bytes / 1024:.0f} KB/s"
            else:
                speed_str = "Downloading..."

            eta_seconds = d.get("eta")
            eta_str = f"{eta_seconds}s" if eta_seconds is not None else "--"

            update_task_state(
                task_id,
                percent=percent,
                speed=speed_str,
                eta=eta_str,
                status="downloading"
            )

        elif d.get("status") == "finished":
            update_task_state(
                task_id,
                percent=100,
                status="processing",
                speed="Processing / Merging..."
            )

    cookie_path = os.path.join(BASE_DIR, "cookies.txt")
    has_cookies = os.path.isfile(cookie_path) and os.path.getsize(cookie_path) > 10

    env_cookies = os.environ.get("YOUTUBE_COOKIES") or os.environ.get("INSTAGRAM_COOKIES") or os.environ.get("COOKIES")
    if env_cookies and not has_cookies:
        try:
            with open(cookie_path, "w", encoding="utf-8") as cf:
                cf.write(env_cookies)
            has_cookies = True
        except Exception:
            pass

    ydl_opts = {
        "outtmpl": output_template,
        "progress_hooks": [progress_hook],
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 60,
        "cachedir": False,
        "source_address": "0.0.0.0",
        "js_runtimes": {"deno": {}, "node": {}},
    }

    if not is_yt:
        ydl_opts["user_agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"

    if FFMPEG_PATH:
        ydl_opts["ffmpeg_location"] = FFMPEG_PATH

    if is_yt:
        ydl_opts["format_sort"] = ["vcodec:h264", "lang:original", "res:1080", "fps"]
        if quality == "mp3":
            ydl_opts["format"] = "ba[format_note*=original][ext=m4a]/ba[format_note*=original]/ba[language!*=auto]/ba/b"
            ydl_opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]
        elif quality == "1080":
            ydl_opts["format"] = "bv*[height<=1080][vcodec^=avc]+ba[format_note*=original][ext=m4a]/bv*[height<=1080][vcodec^=avc]+ba[format_note*=original]/bv*[height<=1080][vcodec^=avc]+ba/bv*[height<=1080]+ba/b"
            ydl_opts["merge_output_format"] = "mp4"
        elif quality == "720":
            ydl_opts["format"] = "bv*[height<=720][vcodec^=avc]+ba[format_note*=original][ext=m4a]/bv*[height<=720][vcodec^=avc]+ba[format_note*=original]/bv*[height<=720][vcodec^=avc]+ba/bv*[height<=720]+ba/b"
            ydl_opts["merge_output_format"] = "mp4"
        elif quality == "480":
            ydl_opts["format"] = "bv*[height<=480][vcodec^=avc]+ba[format_note*=original][ext=m4a]/bv*[height<=480][vcodec^=avc]+ba[format_note*=original]/bv*[height<=480][vcodec^=avc]+ba/bv*[height<=480]+ba/b"
            ydl_opts["merge_output_format"] = "mp4"
        else:  # best
            ydl_opts["format"] = "bv*[vcodec^=avc]+ba[format_note*=original][ext=m4a]/bv*[vcodec^=avc]+ba[format_note*=original]/bv*[vcodec^=avc]+ba/bv*+ba/best"
            ydl_opts["merge_output_format"] = "mp4"

        yt_strategies = []
        if has_cookies:
            yt_strategies.extend([
                {"extractor_args": {"youtube": {"player_client": ["android"]}}, "use_cookies": True},
                {"extractor_args": {"youtube": {"player_client": ["mweb"]}}, "use_cookies": True},
                {"extractor_args": {"youtube": {"player_client": ["visionos"]}}, "use_cookies": True},
                {"extractor_args": {"youtube": {"player_client": ["visionos", "web_embedded"]}}, "use_cookies": True},
                {"extractor_args": {}, "use_cookies": True},
            ])
        yt_strategies.extend([
            {"extractor_args": {"youtube": {"player_client": ["android"]}}, "use_cookies": False},
            {"extractor_args": {"youtube": {"player_client": ["mweb"]}}, "use_cookies": False},
            {"extractor_args": {"youtube": {"player_client": ["visionos"]}}, "use_cookies": False},
            {"extractor_args": {"youtube": {"player_client": ["visionos", "web_embedded"]}}, "use_cookies": False},
            {"extractor_args": {}, "use_cookies": False},
        ])
    else:
        # Instagram and Facebook logic:
        # Prioritize progressive combined streams (b) first so audio is 100% baked in and never missing!
        ydl_opts["format_sort"] = ["hasaud", "res", "fps"]
        if quality == "mp3":
            ydl_opts["format"] = "ba/b"
            ydl_opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]
        elif quality == "1080":
            ydl_opts["format"] = "b[height<=1080]/bv*[height<=1080]+ba/b/best"
            ydl_opts["merge_output_format"] = "mp4"
        elif quality == "720":
            ydl_opts["format"] = "b[height<=720]/bv*[height<=720]+ba/b/best"
            ydl_opts["merge_output_format"] = "mp4"
        elif quality == "480":
            ydl_opts["format"] = "b[height<=480]/bv*[height<=480]+ba/b/best"
            ydl_opts["merge_output_format"] = "mp4"
        else:  # best
            ydl_opts["format"] = "b/bv*+ba/best"
            ydl_opts["merge_output_format"] = "mp4"

        yt_strategies = []
        if has_cookies:
            yt_strategies.append({"extractor_args": {}, "use_cookies": True})
        yt_strategies.append({"extractor_args": {}, "use_cookies": False})

    download_success = False
    last_download_err = None

    for strat in yt_strategies:
        current_opts = dict(ydl_opts)
        if strat.get("extractor_args"):
            current_opts["extractor_args"] = strat["extractor_args"]
        if strat.get("use_cookies") and has_cookies:
            current_opts["cookiefile"] = cookie_path

        try:
            with yt_dlp.YoutubeDL(current_opts) as ydl:
                ydl.download([url])
            download_success = True
            break
        except Exception as e:
            last_download_err = e
            err_str = str(e).lower()
            if "cookies are no longer valid" in err_str or ("cookie" in err_str and "expired" in err_str):
                has_cookies = False
            continue

    try:
        if not download_success:
            raise last_download_err or Exception("Download failed.")

        # Locate generated file
        target_file = None
        for f in os.listdir(DOWNLOADS_DIR):
            if f.startswith(task_id) and "_temp_" not in f and not f.endswith((".json", ".part", ".ytdl", ".tmp")):
                candidate = os.path.join(DOWNLOADS_DIR, f)
                if os.path.isfile(candidate):
                    target_file = candidate
                    break

        if target_file and os.path.exists(target_file):
            final_ext = os.path.splitext(target_file)[1]
            display_name = f"{sanitized_title}{final_ext}"
            update_task_state(
                task_id,
                status="completed",
                percent=100,
                filepath=target_file,
                filename=display_name,
                speed="Done!"
            )
        else:
            update_task_state(
                task_id,
                status="error",
                error="Downloaded file could not be located on server."
            )
    except Exception as e:
        err_msg = str(e)
        if "sign in to confirm" in err_msg.lower() or "bot" in err_msg.lower():
            friendly_err = "YouTube ne server HD merge par check lagaya hai. Kripya upar 'Fast Direct MP4 (Instant ⚡)' ya 'Fast Original Audio' chunein — wo bina error ke turant download hoga!"
        else:
            clean_hint = re.sub(r'ERROR:\s*\[.*?\]\s*', '', err_msg.strip().splitlines()[-1] if err_msg else "").strip()
            friendly_err = f"Download failed: {clean_hint[:120]}"
        update_task_state(
            task_id,
            status="error",
            error=friendly_err
        )

@app.route("/api/download/start", methods=["POST"])
def start_download():
    """Start asynchronous download task with strict validation."""
    data = request.get_json(force=True, silent=True) or {}
    url = (data.get("url") or "").strip()
    quality = (data.get("quality") or "best").strip().lower()
    title = (data.get("title") or "media").strip()

    if not url:
        return jsonify({"success": False, "error": "URL missing"}), 400

    if len(url) > 2048:
        return jsonify({"success": False, "error": "URL length exceeded limit"}), 400

    allowed_qualities = {"best", "1080", "720", "480", "360", "mp3", "photo_hd", "photo_sd", "photo", "image"}
    if quality not in allowed_qualities:
        quality = "best"

    # SSRF Protection
    is_safe, err_reason = is_safe_url(url)
    if not is_safe:
        return jsonify({"success": False, "error": err_reason or "Invalid URL entered."}), 400

    url = resolve_canonical_url(url)
    task_id = uuid.uuid4().hex[:12]

    # Pre-initialize task state on disk immediately before returning
    update_task_state(
        task_id,
        status="starting",
        percent=0,
        speed="Initializing...",
        eta="--",
        filename="",
        filepath="",
        error=None
    )

    thread = threading.Thread(
        target=run_download_task,
        args=(task_id, url, quality, title),
        daemon=True
    )
    thread.start()

    return jsonify({"success": True, "task_id": task_id})

@app.route("/api/download/status/<task_id>", methods=["GET"])
def check_status(task_id):
    """Check progress of a download task from shared disk state."""
    if not re.match(r"^[a-fA-F0-9]{8,32}$", task_id):
        return jsonify({"status": "error", "error": "Invalid task ID format"}), 400

    task = get_task_state(task_id)
    if not task:
        # Check if file has already completed and is in downloads directory
        for f in os.listdir(DOWNLOADS_DIR):
            if f.startswith(task_id) and "_temp_" not in f and not f.endswith((".json", ".part", ".ytdl", ".tmp")):
                return jsonify({
                    "status": "completed",
                    "percent": 100,
                    "speed": "Done!",
                    "eta": "0s",
                    "filename": f,
                    "error": None
                })
        return jsonify({"status": "not_found", "error": "Task not found"}), 404

    return jsonify({
        "status": task.get("status", "pending"),
        "percent": task.get("percent", 0),
        "speed": task.get("speed", ""),
        "eta": task.get("eta", ""),
        "filename": task.get("filename", ""),
        "error": task.get("error")
    })

@app.route("/api/download/file/<task_id>", methods=["GET"])
def download_file(task_id):
    """Send completed file to client with fallback file detection and path validation."""
    if not re.match(r"^[a-fA-F0-9]{8,32}$", task_id):
        abort(400, description="Invalid task ID format")

    task = get_task_state(task_id)
    target_file = None

    if task and task.get("filepath") and os.path.exists(task.get("filepath")):
        target_file = task.get("filepath")
    else:
        # Fallback file discovery in DOWNLOADS_DIR
        for f in os.listdir(DOWNLOADS_DIR):
            if f.startswith(task_id) and "_temp_" not in f and not f.endswith((".json", ".part", ".ytdl", ".tmp")):
                candidate = os.path.join(DOWNLOADS_DIR, f)
                if os.path.isfile(candidate):
                    target_file = candidate
                    break

    if not target_file or not os.path.exists(target_file):
        abort(404, description="File not found or expired on server")

    # Path traversal validation
    real_downloads_dir = os.path.realpath(DOWNLOADS_DIR)
    real_filepath = os.path.realpath(target_file)
    if not real_filepath.startswith(real_downloads_dir + os.sep):
        abort(403, description="Access forbidden: Path outside downloads directory")

    filename = (task.get("filename") if task else None) or os.path.basename(target_file)
    ext = os.path.splitext(filename)[1].lower()
    if ext == ".mp3":
        mimetype = "audio/mpeg"
    elif ext in (".jpg", ".jpeg"):
        mimetype = "image/jpeg"
    elif ext == ".png":
        mimetype = "image/png"
    elif ext == ".webp":
        mimetype = "image/webp"
    else:
        mimetype = "video/mp4"

    return send_file(
        real_filepath,
        as_attachment=True,
        download_name=filename,
        mimetype=mimetype
    )

# --- Admin Engine Health & Cookie Manager ---
ADMIN_SECRET = (os.environ.get("ADMIN_SECRET") or "").strip() or "admin888"

@app.route("/admin", methods=["GET"])
def admin_panel():
    """Lightweight admin dashboard to monitor engine health and update YouTube and Instagram cookies on the fly."""
    key = request.args.get("key", "").strip()
    is_authenticated = bool(key) and hmac.compare_digest(key, ADMIN_SECRET)
    safe_key = html.escape(key, quote=True)

    if not is_authenticated:
        return """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Admin Login - One Click Downloader</title>
    <style>
        body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #0f172a; color: #f8fafc; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; }
        .login-box { background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 28px; width: 340px; text-align: center; }
        h2 { color: #38bdf8; margin-top: 0; font-size: 20px; }
        input { width: 100%; box-sizing: border-box; padding: 10px 12px; border-radius: 6px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; margin: 12px 0; font-size: 14px; }
        button { width: 100%; background: #2563eb; color: #fff; border: none; padding: 10px; border-radius: 6px; font-weight: 600; cursor: pointer; }
    </style>
</head>
<body>
    <form class="login-box" method="GET" action="/admin">
        <h2>🔐 Admin Panel</h2>
        <p style="font-size:13px; color:#94a3b8;">Enter Admin PIN to manage engine settings & cookies.</p>
        <input type="password" name="key" placeholder="Admin Secret PIN" required />
        <button type="submit">Unlock Dashboard</button>
    </form>
</body>
</html>""", 200
    
    cookie_path = os.path.join(BASE_DIR, "cookies.txt")
    has_cookies = os.path.isfile(cookie_path) and os.path.getsize(cookie_path) > 10
    cookie_size = os.path.getsize(cookie_path) if os.path.isfile(cookie_path) else 0

    has_ig_session = False
    if os.path.isfile(cookie_path):
        try:
            with open(cookie_path, "r", encoding="utf-8") as f:
                c_data = f.read()
                has_ig_session = ".instagram.com" in c_data and "sessionid" in c_data
        except Exception:
            pass

    ytdlp_ver = getattr(yt_dlp, "__version__", "Unknown")

    admin_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Downloader Engine Admin</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #0f172a; color: #f8fafc; padding: 24px; margin: 0; }}
        .container {{ max-width: 760px; margin: 0 auto; background: #1e293b; border-radius: 12px; padding: 24px; border: 1px solid #334155; }}
        h1 {{ color: #38bdf8; font-size: 22px; margin-top: 0; }}
        .badge {{ display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; margin-right: 6px; }}
        .badge-green {{ background: #065f46; color: #34d399; }}
        .badge-yellow {{ background: #854d0e; color: #fde047; }}
        .card {{ background: #0f172a; border: 1px solid #334155; border-radius: 8px; padding: 16px; margin: 16px 0; }}
        textarea {{ width: 100%; box-sizing: border-box; height: 140px; background: #1e293b; border: 1px solid #475569; color: #f8fafc; font-family: monospace; font-size: 12px; border-radius: 6px; padding: 10px; margin-top: 8px; }}
        input[type="text"], input[type="password"] {{ background: #1e293b; border: 1px solid #475569; color: #f8fafc; padding: 8px 12px; border-radius: 6px; font-size: 14px; width: 100%; box-sizing: border-box; }}
        button {{ background: #2563eb; color: white; border: none; padding: 10px 18px; border-radius: 6px; font-weight: 600; cursor: pointer; margin-top: 10px; transition: 0.2s; }}
        button:hover {{ background: #1d4ed8; }}
        .stat-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 12px; margin: 16px 0; }}
        .stat-box {{ background: #0f172a; border: 1px solid #334155; padding: 12px; border-radius: 8px; }}
        .stat-label {{ font-size: 12px; color: #94a3b8; }}
        .stat-val {{ font-size: 15px; font-weight: 600; color: #f8fafc; margin-top: 4px; }}
    </style>
</head>
<body>
    <div class="container">
        <h1>⚙️ Downloader Engine Control & Health</h1>
        
        <div class="stat-grid">
            <div class="stat-box">
                <div class="stat-label">YouTube Engine</div>
                <div class="stat-val"><span class="badge badge-green">VisionOS Waterfall</span></div>
            </div>
            <div class="stat-box">
                <div class="stat-label">Instagram Reels / Posts</div>
                <div class="stat-val"><span class="badge badge-green">Public (No-Login)</span></div>
            </div>
            <div class="stat-box">
                <div class="stat-label">Instagram Stories</div>
                <div class="stat-val"><span class="badge {'badge-green' if has_ig_session else 'badge-yellow'}">{'Active (Unlocked)' if has_ig_session else 'Needs sessionid'}</span></div>
            </div>
            <div class="stat-box">
                <div class="stat-label">Cookies File</div>
                <div class="stat-val"><span class="badge {'badge-green' if has_cookies else 'badge-yellow'}">{'Active (' + str(cookie_size) + ' B)' if has_cookies else 'Empty'}</span></div>
            </div>
        </div>

        <div class="card" style="border: 1px solid #e1306c;">
            <h3 style="margin-top:0; font-size: 16px; color:#e1306c;">📸 1-Click Instagram Story Unlocker</h3>
            <p style="font-size: 13px; color: #94a3b8; margin: 4px 0 12px;">Instagram Stories 24-ghante ke liye private hoti hain aur Meta inke liye login session maangta hai. Apne dummy ya personal account ka <code>sessionid</code> yahan paste karein. Iske baad aapki website par har user bina login kiye saari Stories download kar sakega!</p>
            <form method="POST" action="/api/admin/update-instagram-session">
                <label style="font-size:12px; color:#94a3b8;">Admin Secret PIN:</label>
                <input type="password" name="admin_secret" value="{safe_key}" placeholder="Enter admin PIN" style="margin-bottom: 10px;">
                <label style="font-size:12px; color:#94a3b8;">Instagram sessionid value:</label>
                <input type="text" name="instagram_session" placeholder="e.g. 67891234567%3Abc987xyz... (or sessionid=...)" style="margin-bottom: 10px;">
                <button type="submit" style="background:#e1306c;">🔓 Unlock Instagram Stories For All Users</button>
            </form>
            <div style="margin-top:12px; font-size: 12px; color:#94a3b8; background: #0f172a; padding: 10px; border-radius: 6px; border: 1px dashed #475569;">
                <strong>💡 How to get sessionid in 20 seconds:</strong><br>
                1. Chrome me <code>instagram.com</code> open karein (jahan aap logged in hain).<br>
                2. Keyboard par <code>F12</code> dabayein &rarr; <strong>Application</strong> tab &rarr; Left me <strong>Cookies</strong> &rarr; <code>instagram.com</code> par click karein.<br>
                3. Table me <strong>sessionid</strong> ka Value copy karke upar paste kar dein!
            </div>
        </div>

        <div class="card">
            <h3 style="margin-top:0; font-size: 16px; color:#38bdf8;">🍪 Universal Netscape Cookie Updater</h3>
            <p style="font-size: 13px; color: #94a3b8; margin: 4px 0 12px;">Paste full Netscape format cookies here for YouTube, Instagram, or Facebook.</p>
            <form method="POST" action="/api/admin/update-cookies">
                <label style="font-size:12px; color:#94a3b8;">Admin Secret PIN:</label>
                <input type="password" name="admin_secret" value="{safe_key}" placeholder="Enter admin PIN" style="margin-bottom: 10px;">
                <label style="font-size:12px; color:#94a3b8;">Paste Netscape Cookie File Content:</label>
                <textarea name="cookies_content" placeholder="# Netscape HTTP Cookie File&#10;.youtube.com\tTRUE\t/\tTRUE...&#10;.instagram.com\tTRUE\t/\tTRUE..."></textarea>
                <button type="submit">💾 Save & Activate Cookies</button>
            </form>
        </div>

        <div style="font-size: 12px; color: #64748b; text-align: center; margin-top: 20px;">
            One Click Downloader Enterprise Resilience Engine
        </div>
    </div>
</body>
</html>"""
    return admin_html

@app.route("/api/admin/update-instagram-session", methods=["POST"])
def admin_update_instagram_session():
    """Instantly save Instagram session ID and activate Story downloads."""
    secret = request.form.get("admin_secret", "").strip() or (request.json or {}).get("admin_secret", "").strip()
    if not secret or not hmac.compare_digest(secret, ADMIN_SECRET):
        return jsonify({"success": False, "error": "Unauthorized: Invalid admin secret PIN"}), 403

    session_val = request.form.get("instagram_session", "").strip() or (request.json or {}).get("instagram_session", "").strip()
    if not session_val:
        return jsonify({"success": False, "error": "Instagram sessionid cannot be empty"}), 400

    success = add_instagram_session_cookie(session_val)
    safe_secret = html.escape(secret, quote=True)
    if success:
        return f"""<body style="background:#0f172a;color:#34d399;font-family:sans-serif;padding:40px;text-align:center;">
            <h2>🎉 Instagram Stories Unlocked Successfully!</h2>
            <p style="color:#94a3b8;">Your Instagram session has been formatted and saved to cookies.txt. All users can now download Instagram Stories on the site!</p>
            <a href="/admin?key={safe_secret}" style="color:#38bdf8;text-decoration:none;">⬅ Back to Admin</a>
        </body>"""
    return jsonify({"success": False, "error": "Could not write cookies"}), 500

@app.route("/api/admin/update-cookies", methods=["POST"])
def admin_update_cookies():
    """Instantly save updated cookies without redeployment."""
    secret = request.form.get("admin_secret", "").strip() or (request.json or {}).get("admin_secret", "").strip()
    if not secret or not hmac.compare_digest(secret, ADMIN_SECRET):
        return jsonify({"success": False, "error": "Unauthorized: Invalid admin secret PIN"}), 403

    content = request.form.get("cookies_content", "").strip() or (request.json or {}).get("cookies_content", "").strip()
    if not content:
        return jsonify({"success": False, "error": "Cookie content cannot be empty"}), 400

    cookie_path = os.path.join(BASE_DIR, "cookies.txt")
    safe_secret = html.escape(secret, quote=True)
    try:
        with open(cookie_path, "w", encoding="utf-8") as f:
            f.write(content)
        return f"""<body style="background:#0f172a;color:#34d399;font-family:sans-serif;padding:40px;text-align:center;">
            <h2>✅ Cookies updated successfully!</h2>
            <p style="color:#94a3b8;">Fresh cookies have been saved to disk and activated.</p>
            <a href="/admin?key={safe_secret}" style="color:#38bdf8;text-decoration:none;">⬅ Back to Admin</a>
        </body>"""
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route("/api/admin/debug-yt", methods=["GET"])
def admin_debug_yt():
    """Diagnostic endpoint to inspect exact YouTube download failure trace on production."""
    secret = request.args.get("key", "").strip()
    if not secret or not hmac.compare_digest(secret, ADMIN_SECRET):
        return jsonify({"error": "unauthorized"}), 403
    vid = request.args.get("vid", "twRjS4N4qb4")
    import traceback
    try:
        task_id = "dbg_" + uuid.uuid4().hex[:6]
        success = download_youtube_via_rapidapi(task_id, vid, "best", "dbg_test")
        task = get_task_state(task_id)
        return jsonify({"success": success, "task": task})
    except Exception as e:
        return jsonify({"success": False, "error": str(e), "traceback": traceback.format_exc()}), 500

@app.after_request
def add_security_headers(response):
    """Enterprise security headers configuration."""
    is_hf_space = bool((os.environ.get("SPACE_HOST") or "").strip())
    response.headers["X-Content-Type-Options"] = "nosniff"
    if not is_hf_space:
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains; preload"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"

    frame_ancestors = "frame-ancestors 'self' https://huggingface.co https://*.hf.space; " if is_hf_space else ""
    csp_policy = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval' https:; "
        "worker-src 'self' blob: https:; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdnjs.cloudflare.com; "
        "font-src 'self' https://fonts.gstatic.com https://cdnjs.cloudflare.com; "
        "img-src 'self' data: https:; "
        "connect-src 'self' https:; "
        "frame-src 'self' https:; "
        f"{frame_ancestors}"
        "object-src 'none'; "
        "base-uri 'self';"
    )
    response.headers["Content-Security-Policy"] = csp_policy

    return response

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print("=" * 60)
    print(f"[+] One Click Downloader starting on port {port}...")
    print(f"[+] Open in browser: http://127.0.0.1:{port}")
    print("=" * 60)
    app.run(host="0.0.0.0", port=port, debug=False)

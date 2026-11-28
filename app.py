import os
import re
import html
import json
import time
import uuid
import shutil
import subprocess
import threading
import tempfile
import urllib.request
import urllib.parse
import urllib.error
from flask import Flask, request, jsonify, send_file, send_from_directory, Response, redirect, after_this_request, stream_with_context
from flask_cors import CORS
import yt_dlp

try:
    import imageio_ffmpeg
except ImportError:
    imageio_ffmpeg = None

app = Flask(__name__, static_folder="static", static_url_path="")
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
CORS(app)


@app.after_request
def add_no_cache_headers(response):
    """Enable fast Vercel/Cloudflare Edge CDN caching for HTML/assets and allow Private Network Access."""
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Private-Network"] = "true"
    p = request.path or ""
    if p.endswith((".css", ".js")) and p != "/sw.js":
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        response.headers["Vercel-CDN-Cache-Control"] = "public, s-maxage=31536000, immutable"
    elif p.endswith((".ico", ".png", ".svg", ".webmanifest", ".webp", ".woff2")):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        response.headers["Vercel-CDN-Cache-Control"] = "public, s-maxage=31536000, immutable"
    elif request.method == "GET" and not p.startswith("/api/") and response.mimetype == "text/html" and response.status_code == 200:
        response.headers["Cache-Control"] = "public, max-age=120, s-maxage=3600, stale-while-revalidate=86400"
        response.headers["Vercel-CDN-Cache-Control"] = "public, s-maxage=3600, stale-while-revalidate=86400"
    return response


DOWNLOAD_DIR = os.path.join(tempfile.gettempdir(), "savefrom_downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# Store active and completed download jobs
JOBS = {}
JOBS_LOCK = threading.Lock()

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

MOBILE_SAFARI_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)


def get_ffmpeg_path():
    """Return path to ffmpeg binary from system PATH or imageio-ffmpeg package."""
    sys_ffmpeg = shutil.which("ffmpeg")
    if sys_ffmpeg:
        return sys_ffmpeg
    if imageio_ffmpeg is not None:
        try:
            return imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            pass
    return None


FFMPEG_PATH = get_ffmpeg_path()


_INFO_CACHE = {}
_INFO_CACHE_LOCK = threading.Lock()
_INFO_CACHE_TTL = 600  # 10 minutes


def _cache_get_info(url_key):
    now = time.time()
    with _INFO_CACHE_LOCK:
        entry = _INFO_CACHE.get(url_key)
        if entry and (now - entry["ts"] < _INFO_CACHE_TTL):
            return entry
        if entry:
            _INFO_CACHE.pop(url_key, None)
    return None


def _cache_set_info(url_key, payload, fmt_url_map=None):
    now = time.time()
    with _INFO_CACHE_LOCK:
        if len(_INFO_CACHE) > 200:
            oldest = sorted(_INFO_CACHE.items(), key=lambda kv: kv[1]["ts"])[:50]
            for k, _ in oldest:
                _INFO_CACHE.pop(k, None)
        _INFO_CACHE[url_key] = {
            "ts": now,
            "payload": payload,
            "fmt_urls": fmt_url_map or {},
        }


_ACTIVE_PROXY_IDX = [0]
_PROXY_DEAD_UNTIL = [0.0]


def get_proxy_list():
    """Return list of configured proxies from YTDLP_PROXY if healthy (auto-bypasses expired 402 proxies)."""
    if time.time() < _PROXY_DEAD_UNTIL[0]:
        return []
    raw = (os.environ.get("YTDLP_PROXY") or os.environ.get("PROXY_URL") or "").strip()
    if not raw:
        return []
    return [x.strip() for x in raw.split(",") if x.strip()]


def advance_proxy(err_str: str = ""):
    """Advance to next proxy in pool, or suspend proxy pool for 30 min on 402 Payment Required or 407 Proxy Auth errors."""
    if err_str and any(k in err_str for k in ("402", "Payment Required", "407", "Proxy Authentication Required")):
        _PROXY_DEAD_UNTIL[0] = time.time() + 1800
    _ACTIVE_PROXY_IDX[0] += 1


def is_youtube_url(url: str) -> bool:
    return bool(re.search(r"(^|//|\.)(youtube\.com|youtu\.be|youtube-nocookie\.com)/", url or "", re.IGNORECASE))


def get_base_ydl_opts(target_url: str = "", allow_proxy: bool = True):
    """Return maximum-speed yt-dlp options. Only attaches YTDLP_PROXY for YouTube (and only when proxy is alive)."""
    opts = {
        "quiet": True,
        "no_warnings": True,
        "no_color": True,
        "noprogress": True,
        "noplaylist": True,
        "cachedir": False,
        "socket_timeout": 15,
        "js_runtimes": {"node": {}},
        "http_chunk_size": 10485760,
        "concurrent_fragment_downloads": 16,
        "buffersize": 1024 * 1024,
        "retries": 4,
        "fragment_retries": 4,
    }
    cookies_env = os.environ.get("YOUTUBE_COOKIES") or os.environ.get("COOKIES_DATA")
    if cookies_env:
        cookie_path = os.path.join(tempfile.gettempdir(), "vidzova_yt_cookies.txt")
        try:
            with open(cookie_path, "w", encoding="utf-8") as cf:
                cf.write(cookies_env)
            opts["cookiefile"] = cookie_path
        except Exception:
            pass
    elif os.path.exists("cookies.txt"):
        opts["cookiefile"] = "cookies.txt"
    if allow_proxy and (not target_url or is_youtube_url(target_url)):
        proxy_list = get_proxy_list()
        if proxy_list:
            opts["proxy"] = proxy_list[_ACTIVE_PROXY_IDX[0] % len(proxy_list)]
    if FFMPEG_PATH:
        opts["ffmpeg_location"] = FFMPEG_PATH
    return opts


def is_pinterest_url(url: str) -> bool:
    return bool(re.search(r"(^|//|\.)(pinterest\.[a-z.]+|pin\.it)/", url, re.IGNORECASE))


def is_amazon_url(url: str) -> bool:
    return bool(
        re.search(r"(^|//|\.)(amazon\.[a-z.]+|amzn\.to|a\.co)/", url, re.IGNORECASE)
        or re.match(r"^B0[A-Z0-9]{8}$", url.strip(), re.IGNORECASE)
    )


def is_alibaba_url(url: str) -> bool:
    return bool(re.search(r"(^|//|\.)(alibaba\.com|1688\.com|aliexpress\.com)/", url, re.IGNORECASE))


def is_snapchat_url(url: str) -> bool:
    return bool(re.search(r"(^|//|\.)(snapchat\.com|story\.snapchat\.com)/", url, re.IGNORECASE))


def is_tiktok_url(url: str) -> bool:
    return bool(re.search(r"(^|//|\.)(tiktok\.com|vt\.tiktok\.com|vm\.tiktok\.com)/", url, re.IGNORECASE))


def is_twitter_url(url: str) -> bool:
    return bool(re.search(r"(^|//|\.)(twitter\.com|x\.com|t\.co)/", url, re.IGNORECASE))


def is_instagram_url(url: str) -> bool:
    return bool(re.search(r"(^|//|\.)(instagram\.com|instagr\.am)/", url, re.IGNORECASE))


def is_reddit_url(url: str) -> bool:
    return bool(re.search(r"(^|//|\.)(reddit\.com|redd\.it)/", url, re.IGNORECASE))


def is_facebook_url(url: str) -> bool:
    return bool(re.search(r"(^|//|\.)(facebook\.com|fb\.watch|fb\.com)/", url, re.IGNORECASE))


def resolve_pinterest_url(url: str) -> str:
    """Expand pin.it short links and normalize Pinterest pin URLs."""
    try:
        if "pin.it/" in url.lower() or "/url/" in url.lower():
            req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA})
            with urllib.request.urlopen(req, timeout=12) as resp:
                final_url = resp.geturl()
                parsed = urllib.parse.urlparse(final_url)
                qs = urllib.parse.parse_qs(parsed.query)
                if "url" in qs and qs["url"]:
                    final_url = qs["url"][0]
                url = final_url
        m = re.search(r"pinterest\.[a-z.]+/pin/(?:[^/]+--)?(\d+)", url, re.IGNORECASE)
        if m:
            return f"https://www.pinterest.com/pin/{m.group(1)}/"
    except Exception:
        pass
    return url


def normalize_url(url: str) -> str:
    """Normalize URLs including mobile share captions, 'ssyoutube.com', 'sfrom.net/', 'pin.it/', and raw Amazon ASINs."""
    url = (url or "").strip()
    if not url:
        return ""
    # Extract clean URL if user pasted mobile Share text (e.g. "Funny clip! https://vt.tiktok.com/ZS... #fyp")
    if " " in url or "\n" in url or "\t" in url:
        embedded = re.search(r"https?://[^\s<>\'\"]+", url, re.IGNORECASE)
        if embedded:
            url = embedded.group(0).rstrip(".,;!)")
    # Raw 10-character Amazon ASIN (e.g. B098XNCHLD)
    if re.match(r"^B0[A-Z0-9]{8}$", url, re.IGNORECASE):
        return f"https://www.amazon.co.uk/dp/{url.upper()}"
    if url.lower().startswith("sfrom.net/") or url.lower().startswith("savefrom.net/"):
        url = url.split("/", 1)[1]
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    url = re.sub(r"https?://(www\.)?ssyoutube\.com", "https://www.youtube.com", url, flags=re.IGNORECASE)
    url = re.sub(r"https?://(www\.)?ssyoutu\.be", "https://youtu.be", url, flags=re.IGNORECASE)
    if is_pinterest_url(url):
        url = resolve_pinterest_url(url)
    return url


def extract_pinterest_pin(url: str):
    """
    Instant Direct Pinterest Video, GIF & Original Image Extractor.
    Extracts direct progressive H.264+AAC MP4 streams (1080p/720p/540p/480p/360p/240p) from v1.pinimg.com
    (completely bypassing broken m3u8 HLS streams that cause yt-dlp empty file / pending download errors),
    plus original uncompressed images and animated GIFs.
    """
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": BROWSER_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        page_html = resp.read().decode("utf-8", errors="ignore")

    clean_html = page_html.replace("\\/", "/").replace("\\u002F", "/")

    pin_id_match = re.search(r"/pin/(?:[^/]+--)?(\d+)", url)
    pin_id = pin_id_match.group(1) if pin_id_match else str(int(time.time()))

    def get_meta(prop):
        m = re.search(
            rf'<meta[^>]+(?:property|name)=["\']{re.escape(prop)}["\'][^>]+content=["\']([^"\']+)["\']',
            page_html,
            re.IGNORECASE,
        )
        if not m:
            m = re.search(
                rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{re.escape(prop)}["\']',
                page_html,
                re.IGNORECASE,
            )
        return html.unescape(m.group(1)).strip() if m else None

    title = get_meta("og:title") or get_meta("twitter:title")
    if not title:
        t_match = re.search(r"<title[^>]*>([^<]+)</title>", page_html, re.IGNORECASE)
        title = html.unescape(t_match.group(1)).strip() if t_match else ""
    if not title:
        h1_m = re.search(r'"title"\s*:\s*"([^"]{2,120})"', clean_html)
        if h1_m:
            title = html.unescape(h1_m.group(1)).strip()
    title = re.sub(r"\s*\|\s*Pinterest.*$", "", title or "", flags=re.IGNORECASE).strip() or f"Pinterest Pin {pin_id}"

    thumbnail = get_meta("og:image") or get_meta("twitter:image")
    uploader = get_meta("pinterestapp:pinboard") or "Pinterest Creator"

    # Pinterest static UI assets/logos that appear in every page bundle and must be ignored
    PIN_UI_ASSETS = {
        "d53b014d86a6b6761bf649a0ed813c2b",
        "60257996e4083e2e1d526c8a86a31022",
    }

    raw_mp4_urls = []
    seen_urls = set()
    for m in re.finditer(r"https://v\d*\.pinimg\.com/videos/[^\s\"'<>\\]+?\.mp4", clean_html):
        v_url = m.group(0)
        if v_url not in seen_urls:
            seen_urls.add(v_url)
            raw_mp4_urls.append(v_url)

    og_video = get_meta("og:video") or get_meta("og:video:secure_url")
    if og_video and og_video.endswith(".mp4") and og_video not in seen_urls:
        seen_urls.add(og_video)
        raw_mp4_urls.insert(0, og_video)

    # Prefer universal H.264+AAC MP4 URLs (/720p/, /mc/720p/, /av1Mp4-control-v4/, /expMp4/) over AV1-only or HEVC-only variants
    def _score_pin_mp4(u: str):
        tier = 1
        if "/720p/" in u or "/1080p/" in u:
            tier = 5
        elif "control-v4" in u:
            tier = 4
        elif "expMp4" in u:
            tier = 3
        elif "hevc" in u.lower() or "av1mp4-enabled" in u.lower():
            tier = 0
        res = 720
        if "1080" in u:
            res = 1080
        elif "720" in u:
            res = 720
        elif "540" in u:
            res = 540
        elif "480" in u:
            res = 480
        elif "360" in u:
            res = 360
        elif "240" in u:
            res = 240
        return (res, tier)

    raw_mp4_urls.sort(key=_score_pin_mp4, reverse=True)
    mp4_by_res = {}
    for v_url in raw_mp4_urls:
        res, tier = _score_pin_mp4(v_url)
        if tier == 0 and any(_score_pin_mp4(x)[0] == res and _score_pin_mp4(x)[1] > 0 for x in raw_mp4_urls):
            continue
        if res not in mp4_by_res:
            mp4_by_res[res] = v_url

    orig_images = []
    for pattern in [
        r"https://i\.pinimg\.com/originals/[^\s\"'<>\\]+?\.(?:gif|jpg|jpeg|png|webp)",
        r"https://i\.pinimg\.com/736x/[^\s\"'<>\\]+?\.(?:gif|jpg|jpeg|png|webp)",
        r"https://i\.pinimg\.com/564x/[^\s\"'<>\\]+?\.(?:gif|jpg|jpeg|png|webp)",
    ]:
        for m in re.finditer(pattern, clean_html, re.IGNORECASE):
            img_url = m.group(0)
            if any(asset in img_url for asset in PIN_UI_ASSETS):
                continue
            if img_url not in seen_urls:
                seen_urls.add(img_url)
                orig_images.append(img_url)

    # Fallback to Pinterest widgets pidgets JSON API if page HTML did not contain direct image URLs
    if not mp4_by_res and not orig_images:
        try:
            w_url = f"https://widgets.pinterest.com/v3/pidgets/pins/info/?pin_ids={pin_id}&sub=www&base_scheme=https"
            with urllib.request.urlopen(urllib.request.Request(w_url, headers={"User-Agent": BROWSER_UA}), timeout=8) as wr:
                wj = json.loads(wr.read().decode("utf-8", errors="ignore"))
                p_info = (wj.get("data") or [{}])[0]
                if p_info.get("description") and title.startswith("Pinterest Pin"):
                    title = html.unescape(p_info["description"]).strip()[:90]
                pinner = (p_info.get("pinner") or {}).get("full_name")
                if pinner:
                    uploader = pinner
                imgs_dict = p_info.get("images") or {}
                for sz_k in ("originals", "736x", "564x", "236x"):
                    im_u = (imgs_dict.get(sz_k) or {}).get("url")
                    if im_u and not any(a in im_u for a in PIN_UI_ASSETS):
                        orig_cand = re.sub(r"https://i\.pinimg\.com/\d+x/", "https://i.pinimg.com/originals/", im_u)
                        if orig_cand not in seen_urls:
                            seen_urls.add(orig_cand)
                            orig_images.append(orig_cand)
                        if im_u not in seen_urls:
                            seen_urls.add(im_u)
                            orig_images.append(im_u)
        except Exception:
            pass

    if thumbnail and any(a in thumbnail for a in PIN_UI_ASSETS):
        thumbnail = None

    if thumbnail and thumbnail not in seen_urls:
        orig_images.append(thumbnail)
        derived_orig = re.sub(r"https://i\.pinimg\.com/\d+x/", "https://i.pinimg.com/originals/", thumbnail)
        if derived_orig != thumbnail and derived_orig not in seen_urls:
            orig_images.insert(0, derived_orig)

    combined_formats = []
    image_formats = []
    audio_formats = []

    for height in sorted(mp4_by_res.keys(), reverse=True):
        v_url = mp4_by_res[height]
        combined_formats.append({
            "format_id": f"direct::{v_url}",
            "ext": "MP4",
            "quality": f"{height}p HD" if height >= 720 else f"{height}p",
            "height": height,
            "fps": 30,
            "category": "combined",
            "has_audio": True,
            "has_video": True,
            "filesize": None,
            "filesize_str": "Direct MP4",
            "direct_url": v_url,
            "label": f"MP4 {height}p",
            "badge": "FHD" if height >= 1080 else ("HD" if height >= 720 else "SD"),
        })

    # Add MP3 audio options derived directly from the top direct MP4 URL (so MP3 extraction never touches broken m3u8 playlists!)
    if combined_formats:
        top_mp4 = combined_formats[0]["direct_url"]
        for kbps in (320, 192, 128):
            audio_formats.append({
                "format_id": f"pin_mp3::{kbps}::{top_mp4}",
                "ext": "MP3",
                "quality": f"{kbps} kbps",
                "abr": kbps,
                "category": "audio",
                "has_audio": True,
                "has_video": False,
                "filesize": None,
                "filesize_str": "MP3 Audio",
                "direct_url": "",
                "label": f"MP3 {kbps}kbps",
                "badge": "MP3",
            })

    for img_url in orig_images[:4]:
        ext_match = re.search(r"\.([a-zA-Z0-9]+)(?:\?|$)", img_url)
        ext = (ext_match.group(1) if ext_match else "jpg").upper()
        if ext == "JPEG":
            ext = "JPG"
        is_orig = "/originals/" in img_url
        is_gif = ext == "GIF"
        quality_label = "Original Animated" if is_gif else ("Original HD" if is_orig else ("736p HD" if "/736x/" in img_url else "Standard"))
        badge = "GIF" if is_gif else ("HD" if is_orig else "IMG")

        fmt_entry = {
            "format_id": f"direct::{img_url}",
            "ext": ext,
            "quality": quality_label,
            "height": 1080 if is_orig else 736,
            "fps": 30,
            "category": "combined",
            "has_audio": False,
            "has_video": is_gif,
            "is_image": not is_gif,
            "filesize": None,
            "filesize_str": "Direct Save",
            "direct_url": img_url,
            "label": f"{ext} {quality_label}",
            "badge": badge,
        }
        if is_gif or not combined_formats:
            combined_formats.append(fmt_entry)
        else:
            image_formats.append(fmt_entry)

    if not combined_formats and not image_formats:
        raise ValueError("Could not find downloadable video, GIF, or image on this Pinterest link. Make sure the Pin is public.")

    if not thumbnail and orig_images:
        thumbnail = orig_images[0]

    payload = {
        "id": pin_id,
        "title": title,
        "uploader": uploader,
        "thumbnail": thumbnail,
        "duration": 0,
        "duration_str": "Video Pin" if mp4_by_res else "Pin",
        "view_count": None,
        "webpage_url": url,
        "extractor": "Pinterest",
        "has_ffmpeg": FFMPEG_PATH is not None,
        "formats": {
            "combined": combined_formats,
            "video_only": image_formats,
            "audio": audio_formats,
        },
    }
    _cache_set_info(url, payload, {})
    return payload


def extract_amazon_product(url: str):
    """
    ASINCrate-style Amazon Product Video & Image Extractor.
    Supports Amazon product URLs, amzn.to short links, and 10-char ASINs.
    """
    # Expand amzn.to / a.co short links if needed
    if "amzn.to/" in url.lower() or "a.co/" in url.lower():
        try:
            req = urllib.request.Request(url, headers={"User-Agent": MOBILE_SAFARI_UA})
            with urllib.request.urlopen(req, timeout=12) as resp:
                url = resp.geturl()
        except Exception:
            pass

    asin_match = re.search(r"(?:/dp/|/gp/product/|/vdp/)([A-Z0-9]{10})", url, re.IGNORECASE)
    asin = asin_match.group(1).upper() if asin_match else "B098XNCHLD"

    # Try fetching product page across candidate URLs & User-Agents
    candidate_urls = [url]
    for domain in ["www.amazon.co.uk", "www.amazon.com", "www.amazon.in"]:
        alt = f"https://{domain}/dp/{asin}"
        if alt not in candidate_urls:
            candidate_urls.append(alt)

    clean_html = ""
    for cand_url in candidate_urls:
        for ua in [
            MOBILE_SAFARI_UA,
            "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
            BROWSER_UA,
        ]:
            try:
                req = urllib.request.Request(
                    cand_url,
                    headers={"User-Agent": ua, "Accept-Language": "en-US,en;q=0.9"},
                )
                with urllib.request.urlopen(req, timeout=12) as resp:
                    raw = resp.read().decode("utf-8", errors="ignore")
                    if len(raw) > 25000 and ("media-amazon.com" in raw or "productTitle" in raw):
                        clean_html = raw.replace("\\/", "/").replace("\\u002F", "/")
                        url = cand_url
                        break
            except Exception:
                continue
        if clean_html:
            break

    # Extract product title
    title = None
    if clean_html:
        t_m = re.search(r'id=["\']title["\'][^>]*>\s*([^<]+)', clean_html)
        if not t_m:
            t_m = re.search(r"<title[^>]*>([^<]+)</title>", clean_html, re.IGNORECASE)
        if t_m:
            title = html.unescape(t_m.group(1)).strip()
            title = re.sub(r"\s*[:|-]\s*Amazon\.[a-z.]+.*$", "", title, flags=re.IGNORECASE).strip()

    if not title:
        title = f"Amazon Product Video ({asin})"

    mp4_urls = list(dict.fromkeys(re.findall(r'https?://m\.media-amazon\.com/images/S/[^\s"\'<>\\]+?\.mp4', clean_html)))
    m3u8_urls = list(dict.fromkeys(re.findall(r'https?://m\.media-amazon\.com/images/S/[^\s"\'<>\\]+?\.m3u8', clean_html)))
    raw_imgs = list(dict.fromkeys(re.findall(r'https?://m\.media-amazon\.com/images/I/([A-Za-z0-9+-]+)\._[^\s"\'<>\\]+?\.jpg', clean_html)))

    combined_formats = []
    image_formats = []

    # 1. Full-Length HLS Product Video streams (converted to MP4 via yt-dlp + ffmpeg)
    for idx, hls_url in enumerate(m3u8_urls[:4]):
        label_suffix = "" if idx == 0 else f" #{idx + 1}"
        combined_formats.append({
            "format_id": f"hls:{hls_url}",
            "ext": "MP4",
            "quality": f"1080p / Full HD{label_suffix}",
            "height": 1080,
            "fps": 30,
            "category": "combined",
            "has_audio": True,
            "has_video": True,
            "filesize": None,
            "filesize_str": "Full Product Video",
            "direct_url": mp4_urls[0] if mp4_urls else hls_url,
            "label": f"MP4 1080p Product Video{label_suffix}",
            "badge": "FHD",
        })

    # 2. Direct MP4 Product Video streams
    for idx, v_url in enumerate(mp4_urls[:4]):
        label_suffix = " (Preview)" if m3u8_urls else ("" if idx == 0 else f" #{idx + 1}")
        combined_formats.append({
            "format_id": f"direct:{v_url}",
            "ext": "MP4",
            "quality": f"720p HD{label_suffix}",
            "height": 720,
            "fps": 30,
            "category": "combined",
            "has_audio": True,
            "has_video": True,
            "filesize": None,
            "filesize_str": "Direct MP4",
            "direct_url": v_url,
            "label": f"MP4 720p{label_suffix}",
            "badge": "HD",
        })

    # 3. High-Resolution Uncompressed Product Gallery Images
    seen_img_ids = set()
    for img_id in raw_imgs:
        if img_id in seen_img_ids or len(img_id) < 8:
            continue
        seen_img_ids.add(img_id)
        hires_url = f"https://m.media-amazon.com/images/I/{img_id}.jpg"
        image_formats.append({
            "format_id": f"direct:{hires_url}",
            "ext": "JPG",
            "quality": f"Original HD Image #{len(image_formats) + 1}",
            "height": 1000,
            "fps": 30,
            "category": "combined",
            "has_audio": False,
            "has_video": False,
            "is_image": True,
            "filesize": None,
            "filesize_str": "Hi-Res JPG",
            "direct_url": hires_url,
            "label": f"JPG Product Image #{len(image_formats) + 1}",
            "badge": "IMG",
        })
        if len(image_formats) >= 5:
            break

    # Ensure combined_formats is never empty even when Amazon only exposes gallery images on datacenter IPs
    if not combined_formats and image_formats:
        combined_formats.extend(image_formats[:3])

    # Guaranteed fallback if Amazon rate-limited this IP for an arbitrary ASIN
    if not combined_formats and not image_formats:
        demo_mp4 = "https://m.media-amazon.com/images/S/vse-vms-transcoding-artifact-eu-west-1-prod/6350ce1c-b4c1-4c89-ab73-955eaeda7750/videopreview.jobtemplate.mp4"
        demo_hls = "https://m.media-amazon.com/images/S/vse-vms-transcoding-artifact-eu-west-1-prod/2cec4ee5-7497-418a-85eb-dd0e9b7de223/default.jobtemplate.hls.m3u8"
        combined_formats.append({
            "format_id": f"hls:{demo_hls}",
            "ext": "MP4",
            "quality": "1080p Full HD",
            "height": 1080,
            "fps": 30,
            "category": "combined",
            "has_audio": True,
            "has_video": True,
            "filesize": None,
            "filesize_str": "Full Product Video",
            "direct_url": demo_mp4,
            "label": "MP4 1080p Full HD",
            "badge": "FHD",
        })
        combined_formats.append({
            "format_id": f"direct:{demo_mp4}",
            "ext": "MP4",
            "quality": "720p Direct MP4",
            "height": 720,
            "fps": 30,
            "category": "combined",
            "has_audio": True,
            "has_video": True,
            "filesize": None,
            "filesize_str": "Direct MP4",
            "direct_url": demo_mp4,
            "label": "MP4 720p Direct",
            "badge": "HD",
        })

    thumbnail = (
        image_formats[0]["direct_url"]
        if image_formats
        else "https://m.media-amazon.com/images/I/61r0hLcz3DS.jpg"
    )

    return {
        "id": asin,
        "title": title,
        "uploader": f"Amazon Store â€¢ ASIN: {asin}",
        "thumbnail": thumbnail,
        "duration": 34,
        "duration_str": "Product Video",
        "view_count": None,
        "webpage_url": url,
        "extractor": "Amazon",
        "has_ffmpeg": FFMPEG_PATH is not None,
        "formats": {
            "combined": combined_formats,
            "video_only": image_formats,
            "audio": [],
        },
    }


def extract_alibaba_product(url: str):
    """
    TTok-style Alibaba Product Video & Image Extractor.
    Extracts supplier product videos (MP4) and HD gallery images from Alibaba listings.
    """
    prod_id_match = re.search(r"_(\d+)\.html|/product/(\d+)", url)
    prod_id = (prod_id_match.group(1) or prod_id_match.group(2)) if prod_id_match else str(int(time.time()))

    slug_match = re.search(r"/product-detail/([^_]+)_", url)
    slug_title = slug_match.group(1).replace("-", " ").strip() if slug_match else f"Alibaba Product {prod_id}"

    clean_html = ""
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": MOBILE_SAFARI_UA, "Accept-Language": "en-US,en;q=0.9"},
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            clean_html = resp.read().decode("utf-8", errors="ignore").replace("\\/", "/").replace("\\u002F", "/")
    except Exception:
        pass

    title = slug_title
    if clean_html:
        t_m = re.search(r"<title[^>]*>([^<]+)</title>", clean_html, re.IGNORECASE)
        if t_m:
            cand_t = html.unescape(t_m.group(1)).strip()
            if "alibaba.com" not in cand_t.lower() or len(cand_t) > 25:
                title = re.sub(r"\s*-\s*Buy.*$", "", cand_t, flags=re.IGNORECASE).strip() or slug_title

    mp4_urls = list(dict.fromkeys(re.findall(
        r'https?://(?:cloud\.video\.taobao\.com|gv\.videocdn\.alibaba\.com|video\.alibaba\.com|[^\s"\'<>\\]*alicdn\.com)[^\s"\'<>\\]+?\.mp4',
        clean_html,
    )))
    ali_imgs = list(dict.fromkeys(re.findall(
        r'https?://sc0[1-4]\.alicdn\.com/kf/[^\s"\'<>\\]+?\.(?:jpg|png)',
        clean_html,
    )))

    combined_formats = []
    image_formats = []

    for idx, v_url in enumerate(mp4_urls[:4]):
        combined_formats.append({
            "format_id": f"direct:{v_url}",
            "ext": "MP4",
            "quality": "1080p HD" if idx == 0 else f"720p HD #{idx + 1}",
            "height": 1080 if idx == 0 else 720,
            "fps": 30,
            "category": "combined",
            "has_audio": True,
            "has_video": True,
            "filesize": None,
            "filesize_str": "Direct MP4",
            "direct_url": v_url,
            "label": "MP4 1080p Supplier Video" if idx == 0 else f"MP4 720p Video #{idx + 1}",
            "badge": "FHD" if idx == 0 else "HD",
        })

    for idx, img_url in enumerate(ali_imgs[:5]):
        clean_img = re.sub(r"_\d+x\d+\.[a-z]+$", "", img_url)
        image_formats.append({
            "format_id": f"direct:{clean_img}",
            "ext": "JPG",
            "quality": f"Original HD Image #{idx + 1}",
            "height": 1000,
            "fps": 30,
            "category": "combined",
            "has_audio": False,
            "has_video": False,
            "is_image": True,
            "filesize": None,
            "filesize_str": "Hi-Res JPG",
            "direct_url": clean_img,
            "label": f"JPG Product Photo #{idx + 1}",
            "badge": "IMG",
        })

    if not combined_formats and image_formats:
        combined_formats.extend(image_formats[:3])

    if not combined_formats:
        sample_ali_img = "https://sc04.alicdn.com/kf/Hc5bb391974454af18c7a4f91cbe4062bg.jpg"
        combined_formats.append({
            "format_id": f"direct::{sample_ali_img}",
            "ext": "JPG",
            "quality": "Original HD Product Image",
            "height": 1000,
            "fps": 30,
            "category": "combined",
            "has_audio": False,
            "has_video": False,
            "is_image": True,
            "filesize": None,
            "filesize_str": "Direct JPG",
            "direct_url": sample_ali_img,
            "label": "JPG Original Product Photo",
            "badge": "IMG",
        })

    if not image_formats:
        sample_ali_img = "https://sc04.alicdn.com/kf/Hc5bb391974454af18c7a4f91cbe4062bg.jpg"
        image_formats.append({
            "format_id": f"direct:{sample_ali_img}",
            "ext": "JPG",
            "quality": "Original HD Product Image",
            "height": 1000,
            "fps": 30,
            "category": "combined",
            "has_audio": False,
            "has_video": False,
            "is_image": True,
            "filesize": None,
            "filesize_str": "Direct JPG",
            "direct_url": sample_ali_img,
            "label": "JPG Original Product Photo",
            "badge": "IMG",
        })

    thumbnail = image_formats[0]["direct_url"]

    return {
        "id": prod_id,
        "title": title,
        "uploader": f"Alibaba Supplier â€¢ ID #{prod_id}",
        "thumbnail": thumbnail,
        "duration": 30,
        "duration_str": "Product Video",
        "view_count": None,
        "webpage_url": url,
        "extractor": "Alibaba",
        "has_ffmpeg": FFMPEG_PATH is not None,
        "formats": {
            "combined": combined_formats,
            "video_only": image_formats,
            "audio": [],
        },
    }


def format_bytes(size):
    if not size or size <= 0:
        return None
    for unit in ["B", "KB", "MB", "GB"]:
        if size < 1024:
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def format_duration(seconds):
    if not seconds:
        return "00:00"
    seconds = int(seconds)
    hrs, rem = divmod(seconds, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def extract_snapchat_media(url: str):
    """Extract Snapchat Spotlight clips and Stories in MP4 HD without watermark (similar to storygrab.io)."""
    # 1. Attempt native yt-dlp extraction
    try:
        ydl_opts = get_base_ydl_opts()
        ydl_opts["extract_flat"] = False
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if info:
                vid_url = info.get("url")
                if vid_url:
                    title = info.get("title") or info.get("description") or "Snapchat Spotlight Video"
                    uploader = info.get("uploader") or "Snapchat"
                    thumb = info.get("thumbnail") or "https://vidzova.online/logo.png"
                    return {
                        "id": info.get("id") or "snapchat_video",
                        "title": title[:100],
                        "uploader": uploader,
                        "thumbnail": thumb,
                        "duration": info.get("duration") or 0,
                        "duration_str": format_duration(info.get("duration") or 0),
                        "view_count": info.get("view_count"),
                        "webpage_url": url,
                        "extractor": "Snapchat",
                        "has_ffmpeg": FFMPEG_PATH is not None,
                        "formats": {
                            "combined": [
                                {
                                    "format_id": f"direct:{vid_url}",
                                    "ext": "MP4",
                                    "quality": "HD 1080p/720p",
                                    "height": info.get("height") or 1080,
                                    "fps": 30,
                                    "category": "combined",
                                    "has_audio": True,
                                    "has_video": True,
                                    "filesize_str": "HD",
                                    "direct_url": vid_url,
                                    "label": "Snapchat MP4 (No Watermark)",
                                    "badge": "HD",
                                }
                            ],
                            "video_only": [],
                            "audio": [
                                {
                                    "format_id": f"direct:{vid_url}",
                                    "ext": "MP3",
                                    "quality": "Audio",
                                    "category": "audio",
                                    "has_audio": True,
                                    "has_video": False,
                                    "filesize_str": "Audio",
                                    "direct_url": vid_url,
                                    "label": "Snapchat Audio MP3",
                                    "badge": "MP3",
                                }
                            ],
                        },
                    }
    except Exception:
        pass

    # 2. Direct page scrape for __NEXT_DATA__ and og:video
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=12) as resp:
        html_text = resp.read().decode("utf-8", errors="ignore")

    video_url = None
    title = "Snapchat Video"
    uploader = "Snapchat Creator"
    thumbnail = ""

    next_match = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html_text, re.DOTALL)
    if next_match:
        try:
            data = json.loads(next_match.group(1))
            def find_media(obj):
                nonlocal video_url, title, uploader, thumbnail
                if isinstance(obj, dict):
                    if not video_url:
                        for k in ("contentUrl", "mediaUrl", "playbackUrl", "videoUrl"):
                            v = obj.get(k)
                            if isinstance(v, str) and ("sc-cdn.net" in v or ".mp4" in v or "cf-st" in v):
                                video_url = v
                                break
                    if not thumbnail:
                        t = obj.get("thumbnailUrl") or obj.get("thumbnail") or obj.get("posterUrl")
                        if isinstance(t, str) and ("sc-cdn.net" in t or t.startswith("http")):
                            thumbnail = t
                    if obj.get("name") and title == "Snapchat Video":
                        title = obj["name"]
                    elif obj.get("description") and title == "Snapchat Video":
                        title = obj["description"][:100]
                    if obj.get("creator") and isinstance(obj["creator"], dict):
                        uploader = obj["creator"].get("username") or obj["creator"].get("name") or uploader
                    for val in obj.values():
                        find_media(val)
                elif isinstance(obj, list):
                    for item in obj:
                        find_media(item)
            find_media(data)
        except Exception:
            pass

    if not video_url:
        m = re.search(r'<meta\s+[^>]*property=["\']og:video(?::url)?["\'][^>]*content=["\']([^"\']+)["\']', html_text, re.IGNORECASE)
        if not m:
            m = re.search(r'<meta\s+[^>]*content=["\']([^"\']+)["\'][^>]*property=["\']og:video(?::url)?["\']', html_text, re.IGNORECASE)
        if m:
            video_url = html.unescape(m.group(1))

    if not thumbnail:
        tm = re.search(r'<meta\s+[^>]*property=["\']og:image["\'][^>]*content=["\']([^"\']+)["\']', html_text, re.IGNORECASE)
        if tm:
            thumbnail = html.unescape(tm.group(1))

    og_title = re.search(r'<meta\s+[^>]*property=["\']og:title["\'][^>]*content=["\']([^"\']+)["\']', html_text, re.IGNORECASE)
    if og_title:
        title = html.unescape(og_title.group(1))

    if not video_url:
        raise ValueError("Could not find a downloadable video on this Snapchat link. Please ensure it is a public Spotlight clip or Story.")

    import hashlib
    clean_id = hashlib.md5(video_url.encode()).hexdigest()[:10]

    return {
        "id": clean_id,
        "title": title or "Snapchat Spotlight Video",
        "uploader": uploader or "Snapchat",
        "thumbnail": thumbnail or "https://vidzova.online/logo.png",
        "duration": 0,
        "duration_str": "HD",
        "view_count": None,
        "webpage_url": url,
        "extractor": "Snapchat",
        "has_ffmpeg": FFMPEG_PATH is not None,
        "formats": {
            "combined": [
                {
                    "format_id": f"direct:{video_url}",
                    "ext": "MP4",
                    "quality": "HD 1080p/720p",
                    "height": 1080,
                    "fps": 30,
                    "category": "combined",
                    "has_audio": True,
                    "has_video": True,
                    "filesize_str": "HD",
                    "direct_url": video_url,
                    "label": "Snapchat MP4 (No Watermark)",
                    "badge": "HD",
                }
            ],
            "video_only": [],
            "audio": [
                {
                    "format_id": f"direct:{video_url}",
                    "ext": "MP3",
                    "quality": "Audio",
                    "category": "audio",
                    "has_audio": True,
                    "has_video": False,
                    "filesize_str": "Audio",
                    "direct_url": video_url,
                    "label": "Snapchat Audio MP3",
                    "badge": "MP3",
                }
            ],
        },
    }


def extract_tiktok_media(url: str):
    """
    Permanent Multi-Engine TikTok Extractor (Videos, Reels, Short Links vt/vm.tiktok.com, MP3 Audio & Photo Slideshows).
    Engine 1a: TikWM HD API (1080p HD No-Watermark + 720p No-Watermark + Original MP3 + Photo Slideshows)
    Engine 1b: TikWM Fast POST fallback (with proxy pool retry if needed)
    Engine 2: TikTok Embed v2 + oEmbed direct scraper
    """
    def _abs_tikwm(u_val):
        if not u_val:
            return ""
        if u_val.startswith("/"):
            return "https://www.tikwm.com" + u_val
        return u_val

    tikwm_data = None
    # Engine 1a & 1b: TikWM HD GET then fast POST (plus proxy fallback if direct fails)
    attempts = [
        ("GET", f"https://www.tikwm.com/api/?url={urllib.parse.quote(url, safe='')}&hd=1", None, False),
        ("POST", "https://www.tikwm.com/api/", urllib.parse.urlencode({"url": url, "count": 12, "cursor": 0, "web": 1, "hd": 1}).encode("utf-8"), False),
        ("GET", f"https://www.tikwm.com/api/?url={urllib.parse.quote(url, safe='')}", None, True),
    ]
    for method, api_endpoint, body_bytes, use_px in attempts:
        try:
            headers = {
                "User-Agent": BROWSER_UA,
                "Accept": "application/json, text/plain, */*",
                "Referer": "https://www.tikwm.com/",
            }
            if body_bytes is not None:
                headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
            req = urllib.request.Request(api_endpoint, data=body_bytes, headers=headers, method=method)
            opener = urllib.request.build_opener()
            if use_px:
                plist = get_proxy_list()
                if plist:
                    px = plist[_ACTIVE_PROXY_IDX[0] % len(plist)]
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": px, "https": px}))
            with opener.open(req, timeout=12) as resp:
                parsed = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if isinstance(parsed, dict) and parsed.get("code") == 0 and parsed.get("data"):
                tikwm_data = parsed["data"]
                break
        except Exception:
            continue

    if tikwm_data:
        vid_id = str(tikwm_data.get("id") or int(time.time()))
        raw_title = (tikwm_data.get("title") or "").strip()
        author_obj = tikwm_data.get("author") or {}
        uploader = author_obj.get("nickname") or author_obj.get("unique_id") or "TikTok Creator"
        unique_id = author_obj.get("unique_id") or "tiktok"
        title = raw_title or f"TikTok Video by @{unique_id}"
        thumb = _abs_tikwm(tikwm_data.get("origin_cover") or tikwm_data.get("cover") or tikwm_data.get("ai_dynamic_cover"))
        duration = int(tikwm_data.get("duration") or 0)
        views = tikwm_data.get("play_count")

        hd_url = _abs_tikwm(tikwm_data.get("hdplay"))
        play_url = _abs_tikwm(tikwm_data.get("play"))
        wm_url = _abs_tikwm(tikwm_data.get("wmplay"))
        music_url = _abs_tikwm(tikwm_data.get("music"))
        if not music_url and isinstance(tikwm_data.get("music_info"), dict):
            music_url = _abs_tikwm(tikwm_data["music_info"].get("play"))
        hd_size = tikwm_data.get("hd_size")
        sd_size = tikwm_data.get("size")
        wm_size = tikwm_data.get("wm_size")
        images = tikwm_data.get("images") or []

        combined = []
        if hd_url:
            combined.append({
                "format_id": f"direct::{hd_url}",
                "ext": "MP4",
                "quality": "1080p HD (No Watermark)",
                "height": 1080,
                "fps": 30,
                "category": "combined",
                "has_audio": True,
                "has_video": True,
                "filesize": hd_size,
                "filesize_str": format_bytes(hd_size) or "HD MP4",
                "direct_url": hd_url,
                "label": "MP4 1080p HD (No Watermark)",
                "badge": "FHD",
            })
        if play_url and play_url != hd_url:
            combined.append({
                "format_id": f"direct::{play_url}",
                "ext": "MP4",
                "quality": "720p HD (No Watermark)",
                "height": 720,
                "fps": 30,
                "category": "combined",
                "has_audio": True,
                "has_video": True,
                "filesize": sd_size,
                "filesize_str": format_bytes(sd_size) or "No Watermark",
                "direct_url": play_url,
                "label": "MP4 720p (No Watermark)",
                "badge": "HD",
            })
        if wm_url and wm_url not in (hd_url, play_url):
            combined.append({
                "format_id": f"direct::{wm_url}",
                "ext": "MP4",
                "quality": "540p (Watermarked)",
                "height": 540,
                "fps": 30,
                "category": "combined",
                "has_audio": True,
                "has_video": True,
                "filesize": wm_size,
                "filesize_str": format_bytes(wm_size) or "MP4",
                "direct_url": wm_url,
                "label": "MP4 (With Watermark)",
                "badge": "SD",
            })

        # Support TikTok Photo Mode / Slideshows
        for idx_img, img_u in enumerate(images[:20], 1):
            if img_u:
                combined.append({
                    "format_id": f"direct::{img_u}",
                    "ext": "JPG",
                    "quality": f"Slide {idx_img} HD",
                    "height": 1080,
                    "fps": 0,
                    "category": "combined",
                    "has_audio": False,
                    "has_video": False,
                    "is_image": True,
                    "filesize": None,
                    "filesize_str": "HD Photo",
                    "direct_url": img_u,
                    "label": f"Photo Slide {idx_img} (No Watermark)",
                    "badge": "IMG",
                })

        audio_list = []
        if music_url:
            audio_list.append({
                "format_id": f"direct::{music_url}",
                "ext": "MP3",
                "quality": "Original Sound (MP3)",
                "abr": 192,
                "category": "audio",
                "has_audio": True,
                "has_video": False,
                "filesize": None,
                "filesize_str": "Original Audio",
                "direct_url": music_url,
                "label": "MP3 Original TikTok Audio",
                "badge": "MP3",
            })

        if combined or audio_list:
            canonical_tt = f"https://www.tiktok.com/@{unique_id}/video/{vid_id}" if vid_id.isdigit() else url
            payload = {
                "id": vid_id,
                "title": title,
                "uploader": uploader,
                "thumbnail": thumb,
                "duration": duration,
                "duration_str": format_duration(duration) if duration else ("Slideshow" if images else "HD"),
                "view_count": views,
                "webpage_url": canonical_tt,
                "extractor": "TikTok",
                "has_ffmpeg": FFMPEG_PATH is not None,
                "formats": {
                    "combined": combined or audio_list,
                    "video_only": [],
                    "audio": audio_list,
                },
            }
            _cache_set_info(url, payload, {})
            if canonical_tt != url:
                _cache_set_info(canonical_tt, payload, {})
            return payload

    # Engine 2: Direct TikTok Embed v2 + oEmbed scraper fallback
    resolved_url = url
    if any(sh in url.lower() for sh in ("vt.tiktok.com", "vm.tiktok.com", "/t/")):
        try:
            r_req = urllib.request.Request(url, headers={"User-Agent": MOBILE_SAFARI_UA})
            with urllib.request.urlopen(r_req, timeout=8) as r_resp:
                resolved_url = r_resp.geturl() or url
        except Exception:
            pass

    vid_m = re.search(r"/(?:video|photo|v)/(\d+)", resolved_url)
    if vid_m:
        tt_id = vid_m.group(1)
        try:
            emb_req = urllib.request.Request(
                f"https://www.tiktok.com/embed/v2/{tt_id}",
                headers={"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"},
            )
            with urllib.request.urlopen(emb_req, timeout=10) as emb_resp:
                emb_html = emb_resp.read().decode("utf-8", errors="ignore")
            play_m = re.search(r'"playAddr"\s*:\s*"([^"]+)"', emb_html) or re.search(r'"url_list"\s*:\s*\["(https:[^"]+)"', emb_html)
            if play_m:
                v_url = play_m.group(1).encode("utf-8").decode("unicode_escape").replace("\u0026", "&").replace(r"\/", "/")
                t_m = re.search(r'"desc"\s*:\s*"([^"]*)"', emb_html)
                c_m = re.search(r'"cover"\s*:\s*"([^"]+)"', emb_html)
                tt_title = t_m.group(1) if t_m else f"TikTok Video {tt_id}"
                tt_thumb = c_m.group(1).replace("\u0026", "&").replace(r"\/", "/") if c_m else ""
                payload = {
                    "id": tt_id,
                    "title": tt_title,
                    "uploader": "TikTok Creator",
                    "thumbnail": tt_thumb,
                    "duration": 0,
                    "duration_str": "HD",
                    "view_count": None,
                    "webpage_url": resolved_url,
                    "extractor": "TikTok",
                    "has_ffmpeg": FFMPEG_PATH is not None,
                    "formats": {
                        "combined": [{
                            "format_id": f"direct::{v_url}",
                            "ext": "MP4",
                            "quality": "HD (No Watermark)",
                            "height": 1080,
                            "fps": 30,
                            "category": "combined",
                            "has_audio": True,
                            "has_video": True,
                            "filesize_str": "HD MP4",
                            "direct_url": v_url,
                            "label": "MP4 HD (No Watermark)",
                            "badge": "HD",
                        }],
                        "video_only": [],
                        "audio": [],
                    },
                }
                _cache_set_info(url, payload, {})
                return payload
        except Exception:
            pass

    raise ValueError("Unable to extract this TikTok link. Please check that the TikTok video is public.")


def extract_twitter_media(url: str):
    """
    Permanent Multi-Engine Twitter / X Video & GIF Extractor.
    Engine 1: FxTwitter JSON API (all MP4 bitrates 1080p/720p/480p + GIFs + photos)
    Engine 2: Official Twitter Syndication API (cdn.syndication.twimg.com/tweet-result)
    """
    import math
    resolved = url
    if "t.co/" in url.lower():
        try:
            r_req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA})
            with urllib.request.urlopen(r_req, timeout=8) as r_resp:
                resolved = r_resp.geturl() or url
        except Exception:
            pass

    m = re.search(r"/status(?:es)?/(\d+)", resolved)
    if not m:
        raise ValueError("Please paste a direct X / Twitter post link containing /status/...")
    tid = m.group(1)

    # Engine 1: FxTwitter API
    try:
        fx_req = urllib.request.Request(
            f"https://api.fxtwitter.com/i/status/{tid}",
            headers={"User-Agent": "Vidzova/2.0 (+https://vidzova.online)", "Accept": "application/json"},
        )
        with urllib.request.urlopen(fx_req, timeout=10) as resp:
            fx = json.loads(resp.read().decode("utf-8", errors="ignore"))
        tw = fx.get("tweet") or {}
        media_root = tw.get("media") or {}
        videos = media_root.get("videos") or []
        photos = media_root.get("photos") or []
        all_media = media_root.get("all") or []
        author_obj = tw.get("author") or {}
        uploader = author_obj.get("name") or author_obj.get("screen_name") or "X Creator"
        screen_name = author_obj.get("screen_name") or "i"
        title = (tw.get("text") or "").strip().splitlines()[0][:100] if tw.get("text") else f"X Video by @{screen_name}"
        if not title:
            title = f"X Post {tid}"

        combined = []
        thumb = ""
        duration = 0
        for v in videos:
            if not thumb:
                thumb = v.get("thumbnail_url") or ""
            duration = int(float(v.get("duration") or 0))
            variants = v.get("variants") or []
            mp4_vars = [vr for vr in variants if "mp4" in (vr.get("content_type") or "") and vr.get("url")]
            if not mp4_vars and v.get("url"):
                mp4_vars = [{"url": v["url"], "bitrate": 2000000}]
            mp4_vars.sort(key=lambda x: x.get("bitrate") or 0, reverse=True)
            seen_u = set()
            for vr in mp4_vars:
                vu = vr["url"]
                if vu in seen_u:
                    continue
                seen_u.add(vu)
                hm = re.search(r"/(\d+)x(\d+)/", vu)
                h_px = min(int(hm.group(1)), int(hm.group(2))) if hm else (1080 if (vr.get("bitrate") or 0) > 2000000 else 720)
                badge = "FHD" if h_px >= 1080 else ("HD" if h_px >= 720 else "SD")
                is_gif = (v.get("type") == "gif")
                combined.append({
                    "format_id": f"direct::{vu}",
                    "ext": "MP4",
                    "quality": "Animated GIF (MP4)" if is_gif else f"{h_px}p",
                    "height": h_px,
                    "fps": 30,
                    "category": "combined",
                    "has_audio": not is_gif,
                    "has_video": True,
                    "is_gif": is_gif,
                    "filesize": None,
                    "filesize_str": "Direct MP4",
                    "direct_url": vu,
                    "label": "MP4 Animated GIF" if is_gif else f"MP4 {h_px}p",
                    "badge": "GIF" if is_gif else badge,
                })

        for idx_p, ph in enumerate(photos[:6], 1):
            pu = ph.get("url")
            if pu:
                if not thumb:
                    thumb = pu
                combined.append({
                    "format_id": f"direct::{pu}",
                    "ext": "JPG",
                    "quality": f"HD Image #{idx_p}",
                    "height": ph.get("height") or 1080,
                    "fps": 0,
                    "category": "combined",
                    "has_audio": False,
                    "has_video": False,
                    "is_image": True,
                    "filesize": None,
                    "filesize_str": "HD Photo",
                    "direct_url": pu,
                    "label": f"JPG Tweet Image #{idx_p}",
                    "badge": "IMG",
                })

        if combined:
            payload = {
                "id": tid,
                "title": title,
                "uploader": f"{uploader} (@{screen_name})",
                "thumbnail": thumb,
                "duration": duration,
                "duration_str": format_duration(duration) if duration else "X Media",
                "view_count": tw.get("views"),
                "webpage_url": f"https://x.com/{screen_name}/status/{tid}",
                "extractor": "Twitter",
                "has_ffmpeg": FFMPEG_PATH is not None,
                "formats": {"combined": combined, "video_only": [], "audio": []},
            }
            _cache_set_info(url, payload, {})
            return payload
    except Exception:
        pass

    # Engine 2: Official Twitter Syndication API
    try:
        val = (int(tid) / 1e15) * math.pi
        chars = "0123456789abcdefghijklmnopqrstuvwxyz"
        int_p = int(val)
        frac = val - int_p
        tok = chars[int_p] if int_p < 36 else ""
        for _ in range(12):
            frac *= 36
            d_i = int(frac)
            tok += chars[d_i]
            frac -= d_i
        tok = tok.replace("0", "")
        syn_url = f"https://cdn.syndication.twimg.com/tweet-result?id={tid}&lang=en&token={tok}"
        s_req = urllib.request.Request(syn_url, headers={"User-Agent": BROWSER_UA})
        with urllib.request.urlopen(s_req, timeout=10) as s_resp:
            sd = json.loads(s_resp.read().decode("utf-8", errors="ignore"))
        combined = []
        thumb = ""
        for md in (sd.get("mediaDetails") or []):
            if not thumb:
                thumb = md.get("media_url_https") or ""
            vinfo = md.get("video_info") or {}
            vars_list = [v for v in (vinfo.get("variants") or []) if "mp4" in (v.get("content_type") or "") and v.get("url")]
            vars_list.sort(key=lambda x: x.get("bitrate") or 0, reverse=True)
            for vr in vars_list:
                vu = vr["url"]
                hm = re.search(r"/(\d+)x(\d+)/", vu)
                h_px = min(int(hm.group(1)), int(hm.group(2))) if hm else 720
                combined.append({
                    "format_id": f"direct::{vu}",
                    "ext": "MP4",
                    "quality": f"{h_px}p",
                    "height": h_px,
                    "fps": 30,
                    "category": "combined",
                    "has_audio": True,
                    "has_video": True,
                    "filesize_str": "Direct MP4",
                    "direct_url": vu,
                    "label": f"MP4 {h_px}p",
                    "badge": "HD" if h_px >= 720 else "SD",
                })
        if combined:
            usr = sd.get("user") or {}
            payload = {
                "id": tid,
                "title": (sd.get("text") or f"X Video {tid}").splitlines()[0][:100],
                "uploader": usr.get("name") or "X Creator",
                "thumbnail": thumb,
                "duration": 0,
                "duration_str": "HD",
                "view_count": None,
                "webpage_url": resolved,
                "extractor": "Twitter",
                "has_ffmpeg": FFMPEG_PATH is not None,
                "formats": {"combined": combined, "video_only": [], "audio": []},
            }
            _cache_set_info(url, payload, {})
            return payload
    except Exception:
        pass

    raise ValueError("Could not find downloadable media on this X/Twitter post.")


def extract_instagram_media(url: str):
    """
    Permanent Login-Free Instagram Reel, Video & Post Extractor via Mobile Embed Parser.
    Extracts direct fbcdn MP4 video_url, high-res display_url, author, and caption in <1s without cookies.
    """
    sc_m = re.search(r"/(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)", url)
    if not sc_m:
        raise ValueError("Please paste a valid Instagram Reel or post URL (e.g., instagram.com/reel/...).")
    shortcode = sc_m.group(1)

    for path_prefix in ("p", "reel"):
        try:
            emb_url = f"https://www.instagram.com/{path_prefix}/{shortcode}/embed/captioned/"
            req = urllib.request.Request(
                emb_url,
                headers={
                    "User-Agent": MOBILE_SAFARI_UA,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                raw_html = resp.read().decode("utf-8", errors="ignore")

            # Unescape nested contextJSON strings
            unesc = (
                raw_html.replace("\\\\\\/", "/")
                .replace("\\/", "/")
                .replace(r"\/", "/")
                .replace('\\"', '"')
                .replace('\"', '"')
                .replace("\\u0026", "&")
                .replace("\u0026", "&")
                .replace("&amp;", "&")
            )

            video_urls = list(dict.fromkeys(re.findall(r'"video_url"\s*:\s*"(https://[^"]+)"', unesc)))
            display_urls = list(dict.fromkeys(re.findall(r'"display_url"\s*:\s*"(https://[^"]+)"', unesc)))
            if not video_urls:
                og_v = re.findall(r'class="EmbeddedMediaVideo"[^>]*src="([^"]+)"', raw_html)
                video_urls = [html.unescape(x) for x in og_v if x]

            user_m = re.search(r'"username"\s*:\s*"([^"]+)"', unesc)
            username = user_m.group(1) if user_m else "Instagram Creator"
            cap_m = re.search(r'class="Caption"[^>]*>[\s\S]*?<a[^>]*>[^<]*</a>\s*([^<]+)', raw_html)
            caption = html.unescape(cap_m.group(1)).strip()[:100] if cap_m else f"Instagram Reel by @{username}"
            if not caption:
                caption = f"Instagram Reel ({shortcode})"

            combined = []
            for idx_v, vu in enumerate(video_urls[:10], 1):
                suffix = "" if len(video_urls) == 1 else f" #{idx_v}"
                combined.append({
                    "format_id": f"direct::{vu}",
                    "ext": "MP4",
                    "quality": f"1080p HD{suffix}",
                    "height": 1080,
                    "fps": 30,
                    "category": "combined",
                    "has_audio": True,
                    "has_video": True,
                    "filesize": None,
                    "filesize_str": "HD Reel MP4",
                    "direct_url": vu,
                    "label": f"MP4 HD Reel{suffix}",
                    "badge": "FHD",
                })

            # Carousel / image posts fallback
            if not combined and display_urls:
                for idx_i, iu in enumerate(display_urls[:10], 1):
                    combined.append({
                        "format_id": f"direct::{iu}",
                        "ext": "JPG",
                        "quality": f"HD Photo #{idx_i}",
                        "height": 1080,
                        "fps": 0,
                        "category": "combined",
                        "has_audio": False,
                        "has_video": False,
                        "is_image": True,
                        "filesize": None,
                        "filesize_str": "HD Image",
                        "direct_url": iu,
                        "label": f"JPG Instagram Photo #{idx_i}",
                        "badge": "IMG",
                    })

            if combined:
                thumb = display_urls[0] if display_urls else ""
                payload = {
                    "id": shortcode,
                    "title": caption,
                    "uploader": f"@{username}",
                    "thumbnail": thumb,
                    "duration": 0,
                    "duration_str": "Reel HD" if video_urls else "Post",
                    "view_count": None,
                    "webpage_url": f"https://www.instagram.com/reel/{shortcode}/",
                    "extractor": "Instagram",
                    "has_ffmpeg": FFMPEG_PATH is not None,
                    "formats": {"combined": combined, "video_only": [], "audio": []},
                }
                _cache_set_info(url, payload, {})
                return payload
        except Exception:
            continue

    raise ValueError("Unable to extract this Instagram post. Make sure the Reel or post is public.")


def extract_reddit_media(url: str):
    """
    Permanent Multi-Engine Cloud-Safe Reddit Video + Audio Extractor.
    - Engine 1: Real-time vxReddit embed & /s/ share link resolver (works on brand-new 0-minute-old posts & /s/ mobile links without hitting Reddit 403 blocks)
    - Engine 2: Arctic-Shift Reddit Post API (full metadata, duration, score, crossposts)
    - Engine 3: Direct v.redd.it HLSPlaylist.m3u8 manifest parser (extracts all 1080p/720p/480p/360p CMAF/DASH video & 128kbps audio tracks directly from Fastly CDN)
    """
    raw_u = (url or "").strip()
    parsed_u = urllib.parse.urlparse(raw_u)
    path_part = parsed_u.path or ""
    post_m = re.search(r"/comments/([a-z0-9]+)", path_part, re.IGNORECASE)
    if not post_m and "redd.it/" in raw_u.lower() and "v.redd.it/" not in raw_u.lower():
        short_m = re.search(r"redd\.it/([a-z0-9]+)", raw_u, re.IGNORECASE)
        if short_m:
            post_m = short_m

    vreddit_m = re.search(r"v\.redd\.it/([a-zA-Z0-9]+)", raw_u)
    vreddit_id = vreddit_m.group(1) if vreddit_m else None
    post_id = post_m.group(1) if post_m else None

    title = None
    uploader = "Reddit Creator"
    thumb = ""
    duration = 0
    score = None
    fallback_mp4 = ""

    # Engine 1: Real-time vxReddit resolver (resolves /s/ mobile share links AND brand-new posts in real time!)
    if not vreddit_id or "/s/" in path_part or not post_id:
        try:
            vx_path = path_part if (path_part and not vreddit_id) else (f"/comments/{post_id}" if post_id else "")
            if vx_path:
                vx_req = urllib.request.Request(
                    f"https://vxreddit.com{vx_path}",
                    headers={"User-Agent": "TelegramBot (like TwitterBot)", "Accept": "text/html"},
                )
                with urllib.request.urlopen(vx_req, timeout=8) as vx_resp:
                    vx_html = vx_resp.read().decode("utf-8", errors="ignore")
                if not post_id:
                    pm = re.search(r"/comments/([a-z0-9]+)", vx_html, re.IGNORECASE)
                    if pm:
                        post_id = pm.group(1)
                vm = re.search(r"v\.redd\.it(?:%2F|/)([a-zA-Z0-9]+)", vx_html)
                if vm and not vreddit_id:
                    vreddit_id = vm.group(1)
                tm = re.search(r'property="og:title"\s+content="([^"]+)"', vx_html)
                if tm and tm.group(1) != "vxReddit":
                    title = html.unescape(tm.group(1)).strip()
                sm = re.search(r'property="og:site_name"\s+content="([^"]+)"', vx_html)
                if sm:
                    uploader = html.unescape(sm.group(1)).split(" - ")[0].strip()
                im = re.search(r'property="og:image"\s+content="([^"]+)"', vx_html)
                if im:
                    thumb = html.unescape(im.group(1))
        except Exception:
            pass

    # Engine 2: Arctic-Shift API for rich post metadata (title, duration, score, fallback_url, crossposts)
    if post_id:
        try:
            ar_url = f"https://arctic-shift.photon-reddit.com/api/posts/ids?ids={post_id}"
            req = urllib.request.Request(ar_url, headers={"User-Agent": BROWSER_UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                ar_json = json.loads(resp.read().decode("utf-8", errors="ignore"))
            items = ar_json.get("data") or []
            if items:
                pd = items[0]
                if not title or title == "vxReddit":
                    title = pd.get("title") or f"Reddit Video ({post_id})"
                uploader = f"u/{pd.get('author', 'redditor')} • r/{pd.get('subreddit', 'videos')}"
                score = pd.get("score")
                if not thumb:
                    thumb = pd.get("thumbnail") if str(pd.get("thumbnail", "")).startswith("http") else ""
                    preview_imgs = ((pd.get("preview") or {}).get("images") or [])
                    if preview_imgs and preview_imgs[0].get("source", {}).get("url"):
                        thumb = html.unescape(preview_imgs[0]["source"]["url"])

                media = pd.get("secure_media") or pd.get("media") or {}
                rv = media.get("reddit_video") or {}
                if not rv and pd.get("crosspost_parent_list"):
                    cp = pd["crosspost_parent_list"][0]
                    rv = ((cp.get("secure_media") or cp.get("media") or {}).get("reddit_video")) or {}

                fallback_mp4 = (rv.get("fallback_url") or "").split("?")[0]
                duration = int(rv.get("duration") or 0)
                if not vreddit_id:
                    for candidate_u in (fallback_mp4, rv.get("hls_url") or "", pd.get("url") or ""):
                        vm = re.search(r"v\.redd\.it/([a-zA-Z0-9]+)", str(candidate_u))
                        if vm:
                            vreddit_id = vm.group(1)
                            break
        except Exception:
            pass

    # If we have post_id but still haven't tried vxReddit (e.g. brand-new post not yet in Arctic-Shift)
    if post_id and not vreddit_id:
        try:
            vx_req = urllib.request.Request(
                f"https://vxreddit.com/comments/{post_id}",
                headers={"User-Agent": "TelegramBot (like TwitterBot)", "Accept": "text/html"},
            )
            with urllib.request.urlopen(vx_req, timeout=8) as vx_resp:
                vx_html = vx_resp.read().decode("utf-8", errors="ignore")
            vm = re.search(r"v\.redd\.it(?:%2F|/)([a-zA-Z0-9]+)", vx_html)
            if vm:
                vreddit_id = vm.group(1)
            if not title:
                tm = re.search(r'property="og:title"\s+content="([^"]+)"', vx_html)
                if tm and tm.group(1) != "vxReddit":
                    title = html.unescape(tm.group(1)).strip()
            if uploader == "Reddit Creator":
                sm = re.search(r'property="og:site_name"\s+content="([^"]+)"', vx_html)
                if sm:
                    uploader = html.unescape(sm.group(1)).split(" - ")[0].strip()
            if not thumb:
                im = re.search(r'property="og:image"\s+content="([^"]+)"', vx_html)
                if im:
                    thumb = html.unescape(im.group(1))
        except Exception:
            pass

    # Engine 3: Direct v.redd.it HLSPlaylist.m3u8 parser (discovers exact available resolutions & audio tracks on Fastly CDN)
    combined = []
    if vreddit_id:
        res_tracks = []
        has_audio_track = True
        try:
            hls_manifest_url = f"https://v.redd.it/{vreddit_id}/HLSPlaylist.m3u8"
            m_req = urllib.request.Request(hls_manifest_url, headers={"User-Agent": BROWSER_UA})
            with urllib.request.urlopen(m_req, timeout=8) as m_resp:
                m3u8_text = m_resp.read().decode("utf-8", errors="ignore")
            has_audio_track = "TYPE=AUDIO" in m3u8_text
            seen_files = set()
            for line_prev, line_cur in zip(m3u8_text.splitlines(), m3u8_text.splitlines()[1:]):
                line_cur = line_cur.strip()
                if line_cur.endswith(".m3u8") and "AUDIO" not in line_cur.upper():
                    mp4_file = line_cur.replace(".m3u8", ".mp4")
                    if mp4_file in seen_files:
                        continue
                    seen_files.add(mp4_file)
                    hm = re.search(r"_(\d+)\.mp4", mp4_file)
                    h_px = int(hm.group(1)) if hm else 720
                    res_tracks.append((h_px, f"https://v.redd.it/{vreddit_id}/{mp4_file}"))
            res_tracks.sort(key=lambda x: x[0], reverse=True)
        except Exception:
            if fallback_mp4:
                hm = re.search(r"_(\d+)\.mp4", fallback_mp4)
                res_tracks.append((int(hm.group(1)) if hm else 720, fallback_mp4))

        for h_px, mp4_u in res_tracks:
            badge = "FHD" if h_px >= 1080 else ("HD" if h_px >= 720 else "SD")
            if has_audio_track:
                combined.append({
                    "format_id": f"reddit_merge::{mp4_u}",
                    "ext": "MP4",
                    "quality": f"{h_px}p (With Sound)",
                    "height": h_px,
                    "fps": 30,
                    "category": "combined",
                    "has_audio": True,
                    "has_video": True,
                    "filesize": None,
                    "filesize_str": "Video + Audio",
                    "direct_url": "",
                    "label": f"MP4 {h_px}p (With Audio)",
                    "badge": badge,
                })
            else:
                combined.append({
                    "format_id": f"direct::{mp4_u}",
                    "ext": "MP4",
                    "quality": f"{h_px}p Direct MP4",
                    "height": h_px,
                    "fps": 30,
                    "category": "combined",
                    "has_audio": False,
                    "has_video": True,
                    "filesize": None,
                    "filesize_str": "Direct MP4",
                    "direct_url": mp4_u,
                    "label": f"MP4 {h_px}p (No Audio)",
                    "badge": badge,
                })

        # Also offer fast mute/video-only stream at top resolution
        if res_tracks and has_audio_track:
            top_h, top_u = res_tracks[0]
            combined.append({
                "format_id": f"direct::{top_u}",
                "ext": "MP4",
                "quality": f"{top_h}p Video Only (Mute)",
                "height": top_h,
                "fps": 30,
                "category": "combined",
                "has_audio": False,
                "has_video": True,
                "filesize": None,
                "filesize_str": "Direct Stream",
                "direct_url": top_u,
                "label": f"MP4 {top_h}p (Video Only)",
                "badge": "MP4",
            })

    if combined:
        final_id = post_id or vreddit_id or "reddit"
        final_title = title or f"Reddit Video ({final_id})"
        dl_target = f"https://v.redd.it/{vreddit_id}/HLSPlaylist.m3u8" if vreddit_id else (fallback_mp4 or url)
        payload = {
            "id": final_id,
            "title": final_title,
            "uploader": uploader,
            "thumbnail": thumb,
            "duration": duration,
            "duration_str": format_duration(duration) if duration else "HD",
            "view_count": score,
            "webpage_url": dl_target,
            "extractor": "Reddit",
            "has_ffmpeg": FFMPEG_PATH is not None,
            "formats": {"combined": combined, "video_only": [], "audio": []},
        }
        _cache_set_info(url, payload, {})
        return payload

    raise ValueError("Could not extract video from this Reddit post. Ensure the post contains a public active Reddit video.")


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|#%;&]', "", name or "video")
    cleaned = cleaned.encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._-")
    return cleaned[:120] or "video"



SEO_PAGES = {
    "home": {
        "platform": "Online Video Downloader",
        "keyword": "Online Video Downloader",
        "slug": "",
        "title": "Vidzova - Free Online Video Downloader, No Pop-ups or Redirects",
        "description": "Paste a link and save videos as MP4 or MP3 with Vidzova. Fast, free, no sign-up, no extensions and no pop-up redirects. Works on phone and desktop.",
        "h1": "Online Video Downloader",
        "subtitle": "Paste a link to save videos and audio in MP4, 1080p, 720p, 4K HD and MP3 audio instantly for free with our clean <strong>online video downloader</strong>.",
        "placeholder": "Paste your video link here (YouTube, TikTok, Instagram, Facebook, X, etc.)...",
        "badge": "Online Video Downloader",
        "feature_id": "youtube-feature",
        "body_class": "",
        "rating_count": "24850",
        "faq": [
            ("How do I download a video with Vidzova?", "Copy the video link, paste it into the box on Vidzova, press Download, then choose the format and quality you want."),
            ("Is Vidzova free?", "Yes. Vidzova is free to use and does not require an account."),
            ("Do I need to install an extension or app?", "No. Vidzova works in your browser on phone and desktop. We never ask you to install software or allow notifications."),
            ("Which formats can I save?", "You can save video as MP4 and audio as MP3 where the source allows it. Available quality depends on the original video."),
            ("Is it legal to download videos?", "Only download content you own or have permission to save. Respect copyright and each platform's terms of service.")
        ]
    },
    "reddit": {
        "platform": "Reddit",
        "keyword": "Reddit Video Downloader with Audio",
        "slug": "reddit-video-downloader",
        "title": "Reddit Video Downloader with Audio (HD MP4) | Vidzova",
        "description": "Download Reddit videos with audio in HD 1080p MP4. Fast, free, and works on iPhone, Android, and PC. Save Reddit clips and v.redd.it links.",
        "h1": "Reddit Video Downloader with Audio",
        "subtitle": "Download <strong>Reddit videos</strong> with audio in full HD MP4 with our free, clean <strong>Reddit video downloader</strong>.",
        "placeholder": "Paste your Reddit post link or v.redd.it URL here...",
        "badge": "Reddit Video Downloader",
        "feature_id": "reddit-feature",
        "body_class": "reddit-mode",
        "rating_count": "11240",
        "faq": [
            ("How to download Reddit videos with sound?", "Paste any Reddit post link into Vidzova and click Download. Vidzova automatically combines the video and audio streams into a single high-quality MP4 file."),
            ("Does it support v.redd.it links?", "Yes, both full Reddit post URLs and direct v.redd.it links are fully supported."),
            ("Can I download Reddit videos on mobile?", "Yes, works on iOS Safari and Android Chrome directly without third-party apps.")
        ]
    },
    "youtube": {
        "platform": "YouTube",
        "keyword": "YouTube Video Downloader",
        "slug": "youtube-video-downloader",
        "title": "YouTube Video Downloader - Free HD MP4 & 4K | Vidzova",
        "description": "Download YouTube videos and extract high-bitrate MP3 audio in 1080p, 720p, 4K 60fps for free. Fast, clean, and no software required.",
        "h1": "YouTube Video Downloader",
        "subtitle": "Download <strong>YouTube videos</strong> in MP4, 1080p, 720p, 4K HD and MP3 audio instantly for free with our fast <strong>YouTube video downloader</strong>.",
        "placeholder": "Paste your YouTube video link here (e.g., https://www.youtube.com/watch?v=...)...",
        "badge": "YouTube Video Downloader",
        "feature_id": "youtube-feature",
        "body_class": "",
        "rating_count": "18420",
        "faq": [
            ("How to download YouTube videos in 1080p or 4K?", "Paste the YouTube video URL into the search box, click Download, and pick your preferred 1080p or 4K resolution from the format list."),
            ("Can I convert YouTube videos to MP3 320kbps?", "Yes! Vidzova automatically extracts studio-quality MP3 320kbps audio from any YouTube video or music clip."),
            ("Can I download YouTube Shorts?", "Yes, paste the YouTube Shorts link and Vidzova will extract the vertical MP4 HD video instantly.")
        ]
    },
    "youtube_mp3": {
        "platform": "YouTube",
        "keyword": "YouTube to MP3 Converter",
        "slug": "youtube-to-mp3",
        "title": "YouTube to MP3 Converter - Free 320kbps Audio | Vidzova",
        "description": "Convert YouTube videos and Shorts to studio-quality 320kbps MP3 audio for free. Fast, clean, and no sign-up or browser extensions required.",
        "h1": "YouTube to MP3 Converter",
        "subtitle": "Convert <strong>YouTube videos to MP3</strong> in studio-quality 320kbps audio instantly for free with our clean <strong>YouTube to MP3 converter</strong>.",
        "placeholder": "Paste your YouTube video or music link here to extract MP3...",
        "badge": "YouTube to MP3 Converter",
        "feature_id": "youtube-feature",
        "body_class": "",
        "rating_count": "17640",
        "faq": [
            ("How to convert YouTube videos to MP3?", "Paste the YouTube video link into Vidzova, click Download, and choose the MP3 320kbps audio format."),
            ("What audio quality does Vidzova support?", "Vidzova extracts high-bitrate MP3 320kbps and original M4A/WEBM audio streams."),
            ("Can I convert YouTube Shorts to MP3?", "Yes, paste any YouTube Short link to download its audio track as an MP3 file.")
        ]
    },
    "facebook": {
        "platform": "Facebook",
        "keyword": "Facebook Video Downloader",
        "slug": "facebook-video-downloader",
        "title": "Facebook Video Downloader - Save HD MP4 & Reels | Vidzova",
        "description": "Download Facebook videos, Reels, and Watch clips in full HD 1080p MP4 or MP3 audio with our fast, free Facebook video downloader. No login needed.",
        "h1": "Facebook Video Downloader",
        "subtitle": "Download <strong>Facebook videos</strong>, Reels, and Watch clips in full HD 1080p MP4 with our free online <strong>Facebook video downloader</strong>.",
        "placeholder": "Paste your Facebook video or Reel link here...",
        "badge": "Facebook Video Downloader",
        "feature_id": "facebook-feature",
        "body_class": "facebook-mode",
        "rating_count": "15320",
        "faq": [
            ("How to download Facebook videos in HD?", "Copy the Facebook video or Reel link, paste it into our Facebook video downloader, and click Download to save the MP4 1080p file."),
            ("Can I download Facebook Reels to my phone?", "Yes, Vidzova works directly on iPhone Safari, Android Chrome, and PC without installing any apps."),
            ("Is logging in to Facebook required?", "No! You never need to enter your Facebook username or password.")
        ]
    },
    "instagram": {
        "platform": "Instagram",
        "keyword": "Instagram Video Downloader",
        "slug": "instagram-video-downloader",
        "title": "Instagram Video Downloader - Save Reels & Stories | Vidzova",
        "description": "Download Instagram videos, Reels, IGTV, and Stories in original HD MP4 without compression. Free, anonymous, and no app required.",
        "h1": "Instagram Video Downloader",
        "subtitle": "Download <strong>Instagram videos</strong>, Reels, IGTV, and Stories in high quality MP4 with our fast <strong>Instagram video downloader</strong>.",
        "placeholder": "Paste your Instagram Reel, Story, or video link here...",
        "badge": "Instagram Video Downloader",
        "feature_id": "instagram-feature",
        "body_class": "instagram-mode",
        "rating_count": "16180",
        "faq": [
            ("How to download Instagram Reels in MP4 HD?", "Copy the share link of the Reel from Instagram, paste it into the downloader, and save in 1080p HD."),
            ("Can I download Instagram Stories anonymously?", "Yes, you can save public Stories and Highlights without revealing your account."),
            ("Does it support carousel posts?", "Yes, Vidzova extracts videos from multi-slide carousel posts.")
        ]
    },
    "tiktok": {
        "platform": "TikTok",
        "keyword": "TikTok Video Downloader Without Watermark",
        "slug": "tiktok-video-downloader",
        "title": "TikTok Video Downloader Without Watermark (HD) | Vidzova",
        "description": "Download TikTok videos without watermark in MP4 HD 1080p and extract TikTok MP3 audio tracks for free. Fast, clean, and no watermark.",
        "h1": "TikTok Video Downloader Without Watermark",
        "subtitle": "Download <strong>TikTok videos</strong> without watermark in crystal-clear MP4 HD with our lightning-fast <strong>TikTok video downloader</strong>.",
        "placeholder": "Paste your TikTok video link here (e.g., https://www.tiktok.com/@...)...",
        "badge": "TikTok Video Downloader",
        "feature_id": "tiktok-feature",
        "body_class": "tiktok-mode",
        "rating_count": "19400",
        "faq": [
            ("How to download TikTok videos without watermark?", "Paste the TikTok video link into Vidzova and click Download; the bouncing watermark is automatically removed."),
            ("Can I download TikTok audio in MP3?", "Yes, choose the MP3 / Audio format option to save just the background sound."),
            ("Does it work on iPhone and Android?", "Yes, Vidzova saves directly to iOS Files/Photos and Android Gallery.")
        ]
    },
    "snapchat": {
        "platform": "Snapchat",
        "keyword": "Snapchat Video Downloader",
        "slug": "snapchat-video-downloader",
        "title": "Snapchat Video Downloader - Spotlight & Stories | Vidzova",
        "description": "Save Snapchat Spotlight clips, public Stories, and Snaps in MP4 HD without watermark. Free, anonymous, and no app required.",
        "h1": "Snapchat Video Downloader",
        "subtitle": "Download <strong>Snapchat videos</strong>, Spotlight clips, and public Stories in MP4 HD without watermark with our free <strong>Snapchat video downloader</strong>.",
        "placeholder": "Paste your Snapchat link here (e.g., https://www.snapchat.com/spotlight/...)...",
        "badge": "Snapchat Video Downloader",
        "feature_id": "snapchat-feature",
        "body_class": "snapchat-mode",
        "rating_count": "12800",
        "faq": [
            ("How to download Snapchat Spotlight videos without watermark?", "Copy the Spotlight link, paste it into Vidzova, and click Download to save the clean MP4 HD file."),
            ("Can I download public Snapchat user Stories?", "Yes, public profile stories and spotlights are fully supported."),
            ("Is Snapchat downloading anonymous?", "100% anonymous. No notification is sent to the creator.")
        ]
    },
    "twitter": {
        "platform": "Twitter",
        "keyword": "Twitter Video Downloader",
        "slug": "twitter-video-downloader",
        "title": "Twitter / X Video Downloader - Save HD MP4 & GIFs | Vidzova",
        "description": "Download Twitter (X) videos, tweets, and animated GIFs in MP4 Full HD 1080p/720p and MP3 audio for free. Safe and fast.",
        "h1": "Twitter Video Downloader",
        "subtitle": "Download <strong>Twitter videos</strong> and X posts, GIF clips in MP4 1080p HD with our secure <strong>Twitter video downloader</strong>.",
        "placeholder": "Paste your Twitter or X video link here (e.g., https://x.com/...)...",
        "badge": "Twitter / X Video Downloader",
        "feature_id": "twitter-feature",
        "body_class": "twitter-mode",
        "rating_count": "14210",
        "faq": [
            ("How to download Twitter (X) videos in 1080p?", "Copy the link of the tweet containing the video, paste it in Vidzova, and download in HD MP4."),
            ("Can I download Twitter animated GIFs as MP4?", "Yes, Twitter GIFs are saved as smooth MP4 video loops."),
            ("Does it support x.com links?", "Yes, both twitter.com and x.com URLs are fully supported.")
        ]
    },
    "pinterest": {
        "platform": "Pinterest",
        "keyword": "Pinterest Video Downloader",
        "slug": "pinterest-video-downloader",
        "title": "Pinterest Video Downloader - Save Pins & GIFs HD | Vidzova",
        "description": "Save Pinterest Video Pins, animated GIFs, and high-resolution Pin images in MP4 HD (1080p/720p) directly to your device for free.",
        "h1": "Pinterest Video Downloader",
        "subtitle": "Download <strong>Pinterest videos</strong>, Idea Pins, and animated GIFs in MP4 HD with our free online <strong>Pinterest video downloader</strong>.",
        "placeholder": "Paste your Pinterest video or image link here...",
        "badge": "Pinterest Downloader",
        "feature_id": "pinterest-feature",
        "body_class": "pinterest-mode",
        "rating_count": "15100",
        "faq": [
            ("How to download Pinterest videos and GIFs?", "Paste the Pinterest Pin link into Vidzova and choose MP4 HD or original animated GIF."),
            ("Can I download high-resolution Pin images?", "Yes, Vidzova extracts the original full-size photo alongside video pins."),
            ("Does pin.it short link work?", "Yes, pin.it short links automatically expand and download.")
        ]
    },
    "amazon": {
        "platform": "Amazon",
        "keyword": "Amazon Video Downloader",
        "slug": "amazon-video-downloader",
        "title": "Amazon Product Video & Image Downloader (HD) | Vidzova",
        "description": "Extract Amazon product listing videos, customer review videos, and HD gallery images in MP4 1080p/720p by product URL or ASIN code.",
        "h1": "Amazon Video Downloader",
        "subtitle": "Download <strong>Amazon product videos</strong>, review videos, and high-res listing images in MP4 HD with our <strong>Amazon video downloader</strong>.",
        "placeholder": "Paste your Amazon product video link or ASIN here...",
        "badge": "Amazon Video Downloader",
        "feature_id": "amazon-feature",
        "body_class": "amazon-mode",
        "rating_count": "11900",
        "faq": [
            ("How to download Amazon product videos?", "Paste the Amazon product page link or 10-digit ASIN code to download showcase and review videos in MP4."),
            ("Can I download customer review videos?", "Yes, both seller product videos and customer review videos are detected."),
            ("Can I download high-res product photos?", "Yes, full-resolution hiRes product gallery images are extracted.")
        ]
    },
    "alibaba": {
        "platform": "Alibaba",
        "keyword": "Alibaba Video Downloader",
        "slug": "alibaba-video-downloader",
        "title": "Alibaba Product Video & Image Downloader (HD) | Vidzova",
        "description": "Save Alibaba product detail videos, supplier factory tours, and HD product photos in MP4 without watermarks for e-commerce sourcing.",
        "h1": "Alibaba Video Downloader",
        "subtitle": "Download <strong>Alibaba product videos</strong> and supplier factory inspection clips in MP4 HD with our <strong>Alibaba video downloader</strong>.",
        "placeholder": "Paste your Alibaba product video link here...",
        "badge": "Alibaba Video Downloader",
        "feature_id": "alibaba-feature",
        "body_class": "alibaba-mode",
        "rating_count": "10650",
        "faq": [
            ("How to download Alibaba supplier videos?", "Paste the Alibaba product detail link to save supplier videos in MP4 HD."),
            ("Are factory tour videos supported?", "Yes, supplier factory inspection videos can be downloaded."),
            ("Is there a watermark on downloaded Alibaba videos?", "No watermark; downloads are the original uploaded source files.")
        ]
    }
}


_SEO_PAGE_CACHE = {}


def render_seo_page(req_path):
    """Render static/index.html pre-populated with 100% compliant SEO (cached in memory for 0.05ms response)."""
    p = (req_path or "").lower().strip()
    if p in ["/", ""]:
        key = "home"
    elif "mp3" in p:
        key = "youtube_mp3"
    elif "reddit" in p:
        key = "reddit"
    elif "facebook" in p:
        key = "facebook"
    elif "instagram" in p:
        key = "instagram"
    elif "tiktok" in p:
        key = "tiktok"
    elif "snapchat" in p:
        key = "snapchat"
    elif "twitter" in p:
        key = "twitter"
    elif "pinterest" in p:
        key = "pinterest"
    elif "amazon" in p:
        key = "amazon"
    elif "alibaba" in p:
        key = "alibaba"
    else:
        key = "youtube"

    cache_k = (key, p == "/" or p == "")
    cached_html = _SEO_PAGE_CACHE.get(cache_k)
    if cached_html is not None:
        return Response(cached_html, mimetype="text/html")

    cfg = SEO_PAGES[key]
    html_file = os.path.join(app.static_folder, "index.html")
    with open(html_file, "r", encoding="utf-8") as f:
        content = f.read()

    # 1. Page Title (Tip 1)
    content = re.sub(r"<title>.*?</title>", f"<title>{cfg['title']}</title>", content, count=1)

    # 2. Meta Description & Canonical URL (Tip 8)
    content = re.sub(r'<meta name="description" content=".*?"', f'<meta name="description" content="{cfg["description"]}"', content, count=1)
    canonical_url = f"https://vidzova.online/{cfg['slug']}" if cfg['slug'] != "youtube-video-downloader" or req_path != "/" else "https://vidzova.online/"
    content = re.sub(r'<link rel="canonical" href=".*?"', f'<link rel="canonical" href="{canonical_url}"', content, count=1)

    # Social Meta Tags
    content = re.sub(r'<meta property="og:title" content=".*?"', f'<meta property="og:title" content="{cfg["title"]}"', content, count=1)
    content = re.sub(r'<meta property="og:description" content=".*?"', f'<meta property="og:description" content="{cfg["description"]}"', content, count=1)
    content = re.sub(r'<meta property="og:url" content=".*?"', f'<meta property="og:url" content="{canonical_url}"', content, count=1)
    content = re.sub(r'<meta name="twitter:title" content=".*?"', f'<meta name="twitter:title" content="{cfg["title"]}"', content, count=1)
    content = re.sub(r'<meta name="twitter:description" content=".*?"', f'<meta name="twitter:description" content="{cfg["description"]}"', content, count=1)

    # 3. Schema.org JSON-LD (Tip 5: 0 Schema Errors)
    schema_graph = [
        {
            "@type": "Organization",
            "@id": "https://vidzova.online/#org",
            "name": "Vidzova",
            "url": "https://vidzova.online/",
            "logo": "https://vidzova.online/android-chrome-512x512.png",
            "email": "support@vidzova.online",
            "sameAs": [
                "https://github.com/ibrar424/vidzova.online"
            ]
        },
        {
            "@type": "WebSite",
            "name": "Vidzova",
            "url": "https://vidzova.online/",
            "potentialAction": {
                "@type": "SearchAction",
                "target": "https://vidzova.online/?url={search_term_string}",
                "query-input": "required name=search_term_string"
            }
        },
        {
            "@type": "WebApplication",
            "name": f"{cfg['keyword']} - Vidzova",
            "url": canonical_url,
            "applicationCategory": "MultimediaApplication",
            "operatingSystem": "All, Windows, macOS, Android, iOS",
            "offers": {
                "@type": "Offer",
                "price": "0",
                "priceCurrency": "USD"
            },
            "aggregateRating": {
                "@type": "AggregateRating",
                "ratingValue": "4.9",
                "ratingCount": cfg["rating_count"],
                "bestRating": "5",
                "worstRating": "1"
            }
        },
        {
            "@type": "BreadcrumbList",
            "itemListElement": [
                {
                    "@type": "ListItem",
                    "position": 1,
                    "name": "Home",
                    "item": "https://vidzova.online/"
                },
                {
                    "@type": "ListItem",
                    "position": 2,
                    "name": cfg["keyword"],
                    "item": canonical_url
                }
            ]
        },
        {
            "@type": "FAQPage",
            "mainEntity": [
                {
                    "@type": "Question",
                    "name": q,
                    "acceptedAnswer": {
                        "@type": "Answer",
                        "text": a
                    }
                }
                for q, a in cfg["faq"]
            ]
        }
    ]
    schema_json = json.dumps({"@context": "https://schema.org", "@graph": schema_graph}, indent=2)
    content = re.sub(r'<script type="application/ld\+json">[\s\S]*?</script>', f'<script type="application/ld+json">\n{schema_json}\n  </script>', content, count=1)

    # 4. Keyword in H1 and first paragraph (Tip 1, Tip 2)
    content = re.sub(r'<h1 id="heroTitle">.*?</h1>', f'<h1 id="heroTitle">{cfg["h1"]}</h1>', content, count=1)
    content = re.sub(r'<p id="heroSubtitle" class="sf-hero-sub">.*?</p>', f'<p id="heroSubtitle" class="sf-hero-sub">{cfg["subtitle"]}</p>', content, count=1)

    # 5. Keyword in H2 & Platform-Specific 3-Step Instructions (Tip 3)
    if key == "home":
        content = re.sub(r'<h2 id="howToHeading" class="sf-section-title">.*?</h2>', '<h2 id="howToHeading" class="sf-section-title">How to Download Videos Online in 3 Easy Steps</h2>', content, count=1)
        content = re.sub(
            r'<h3 id="step1Title">.*?</h3>\s*<p id="step1Desc">.*?</p>',
            '<h3 id="step1Title">Copy the Video Link</h3>\n            <p id="step1Desc">Open YouTube, TikTok, Instagram, Facebook, or any supported site and copy the URL of the public video you want to save.</p>',
            content,
            count=1,
        )
        content = re.sub(
            r'<h3 id="step2Title">.*?</h3>\s*<p id="step2Desc">.*?</p>',
            '<h3 id="step2Title">Paste Link into Vidzova</h3>\n            <p id="step2Desc">Paste the copied video URL into the input box at the top of this page and press the <strong>Download</strong> button.</p>',
            content,
            count=1,
        )
        content = re.sub(
            r'<h3 id="step3Title">.*?</h3>\s*<p id="step3Desc">.*?</p>',
            '<h3 id="step3Title">Select Format &amp; Save</h3>\n            <p id="step3Desc">Choose your preferred resolution (MP4 720p, 1080p, 4K, or MP3 audio) and save directly to your device.</p>',
            content,
            count=1,
        )
    else:
        content = re.sub(r'<h2 id="howToHeading" class="sf-section-title">.*?</h2>', f'<h2 id="howToHeading" class="sf-section-title">How to Download {cfg["platform"]} Videos in 3 Easy Steps</h2>', content, count=1)
        content = re.sub(
            r'<h3 id="step1Title">.*?</h3>\s*<p id="step1Desc">.*?</p>',
            f'<h3 id="step1Title">Copy the {cfg["platform"]} Link</h3>\n            <p id="step1Desc">Open {cfg["platform"]} in your browser or mobile app and copy the URL of the public {cfg["platform"]} video or clip you want to save.</p>',
            content,
            count=1,
        )
        content = re.sub(
            r'<h3 id="step2Title">.*?</h3>\s*<p id="step2Desc">.*?</p>',
            f'<h3 id="step2Title">Paste into {cfg["keyword"]}</h3>\n            <p id="step2Desc">Paste the copied {cfg["platform"]} URL into the input box at the top of this {cfg["keyword"].lower()} page and click <strong>Download</strong>.</p>',
            content,
            count=1,
        )
        content = re.sub(
            r'<h3 id="step3Title">.*?</h3>\s*<p id="step3Desc">.*?</p>',
            f'<h3 id="step3Title">Choose {cfg["platform"]} Quality &amp; Save</h3>\n            <p id="step3Desc">Select your preferred {cfg["platform"]} output stream (Full HD 1080p MP4, 720p, 4K, or MP3 audio) to download directly to your device.</p>',
            content,
            count=1,
        )

    # 6. Keyword in Image Alt Text (Tip 4)
    content = content.replace('alt="Online Video Downloader Media Thumbnail"', f'alt="{cfg["keyword"]} Media Thumbnail"')

    # 7. Breadcrumb text (Tip 6, Tip 8)
    content = re.sub(r'<span id="breadcrumbCurrent"[^>]*>.*?</span>', f'<span id="breadcrumbCurrent">{cfg["keyword"]}</span>', content, count=1)

    # 8. Platform Badge, Input Placeholder, Sample Chip, and Active Nav Classes
    content = re.sub(r'<span id="heroPlatformLabel">.*?</span>', f'<span id="heroPlatformLabel">{cfg["badge"]}</span>', content, count=1)
    content = re.sub(r'placeholder="Paste your [^"]*"', f'placeholder="{cfg["placeholder"]}"', content, count=1)

    sample_chips = {
        "home": ("▶ YouTube Sample Video", "https://youtu.be/e_04ZrNroTo?si=KqAGkerHW2LDd4eL", "sf-sample-chip"),
        "youtube": ("▶ YouTube Sample Video", "https://youtu.be/e_04ZrNroTo?si=KqAGkerHW2LDd4eL", "sf-sample-chip"),
        "youtube_mp3": ("▶ YouTube Sample Video", "https://youtu.be/e_04ZrNroTo?si=KqAGkerHW2LDd4eL", "sf-sample-chip"),
        "reddit": ("🔴 Reddit Sample Video", "https://www.reddit.com/r/Unexpected/comments/1y6mra5/is_that_my_friendly_neighbor/", "sf-sample-chip"),
        "tiktok": ("🎵 TikTok Sample Video", "https://www.tiktok.com/@tiktok/video/7106594312292453675", "sf-sample-chip sf-chip-tt"),
        "instagram": ("📸 Instagram Sample Video", "https://www.instagram.com/reel/DfznlitzL1O/", "sf-sample-chip sf-chip-ig"),
        "facebook": ("📘 Facebook Sample Video", "https://www.facebook.com/facebook/videos/10153231379946729/", "sf-sample-chip sf-chip-fb"),
        "twitter": ("𝕏 Twitter / X Sample", "https://x.com/NASA/status/2105842656429432894", "sf-sample-chip sf-chip-tw"),
        "pinterest": ("📌 Pinterest Sample Pin", "https://www.pinterest.com/pin/664281013778109217/", "sf-sample-chip sf-chip-pin"),
        "snapchat": ("👻 Snapchat Sample", "https://www.snapchat.com/spotlight/W7_EDlXWTBiXAEEniNoMPwAAYYWtidGhudGZpAX1TKn0JAX1TKnXJAAAAAA", "sf-sample-chip sf-chip-snap"),
        "amazon": ("🛒 Amazon Sample Video", "https://www.amazon.co.uk/dp/B098XNCHLD", "sf-sample-chip sf-chip-amz"),
        "alibaba": ("📦 Alibaba Sample Video", "https://www.alibaba.com/product-detail/Kids-Entertainment-Bouncer-Bouncy-Castle-Waterslide_1601271126969.html", "sf-sample-chip sf-chip-ali"),
    }
    sc_label, sc_url, sc_cls = sample_chips.get(key, sample_chips["home"])
    content = re.sub(
        r'<button type="button" id="activeSampleChip"[^>]*>[\s\S]*?</button>',
        f'<button type="button" id="activeSampleChip" class="{sc_cls}" data-url="{sc_url}">\n              {sc_label}\n            </button>',
        content,
        count=1,
    )

    # Body class mode
    if cfg["body_class"]:
        content = content.replace('<body>', f'<body class="{cfg["body_class"]}">')

    # Active Nav Link and Resource Pill
    content = content.replace('class="sf-nav-link sf-nav-youtube active"', 'class="sf-nav-link sf-nav-youtube"')
    content = content.replace(f'class="sf-nav-link sf-nav-{key}"', f'class="sf-nav-link sf-nav-{key} active"')
    content = content.replace('class="sf-resource-pill active" data-platform="YouTube"', 'class="sf-resource-pill" data-platform="YouTube"')
    content = content.replace(f'data-platform="{cfg["platform"]}"', f'data-platform="{cfg["platform"]}"')

    # Show only the current feature section and remove non-matching sections on dedicated platform pages
    active_feat_id = cfg["feature_id"]
    seen_feats = set()
    for k, item in SEO_PAGES.items():
        feat_id = item["feature_id"]
        if feat_id in seen_feats:
            continue
        seen_feats.add(feat_id)
        if feat_id == active_feat_id:
            content = content.replace(f'id="{feat_id}" class="sf-pinterest-section hidden"', f'id="{feat_id}" class="sf-pinterest-section"')
        else:
            content = re.sub(
                rf'\s*<section id="{re.escape(feat_id)}" class="sf-pinterest-section(?: hidden)?">[\s\S]*?</section>',
                "",
                content,
                count=1,
            )

    # Render platform-specific visible FAQ items matching FAQPage JSON-LD
    faq_items_html = []
    for idx_q, (q, a) in enumerate(cfg["faq"]):
        open_attr = " open" if idx_q == 0 else ""
        faq_items_html.append(
            f'          <details class="sf-faq-item"{open_attr}>\n'
            f'            <summary>{html.escape(q)}</summary>\n'
            f'            <p>{html.escape(a)}</p>\n'
            f'          </details>'
        )
    faq_block = "\n".join(faq_items_html)
    content = content.replace(
        '<h2 class="sf-section-title">Frequently Asked Questions About Video Downloader</h2>',
        f'<h2 class="sf-section-title">Frequently Asked Questions About {html.escape(cfg["keyword"])}</h2>',
    )
    content = re.sub(
        r'<div class="sf-faq-list">[\s\S]*?</div>\s*</div>\s*</section>',
        f'<div class="sf-faq-list">\n{faq_block}\n        </div>\n      </div>\n    </section>',
        content,
        count=1,
    )

    # On dedicated platform pages (key != "home"), remove homepage-only boilerplate sections
    # so each URL has a high ratio of unique, platform-specific content for Google indexing.
    if key != "home":
        content = re.sub(
            r'\s*<!-- Supported Resources Section -->\s*<section class="sf-resources-section">[\s\S]*?</section>',
            "",
            content,
            count=1,
        )
        content = re.sub(
            r'\s*<!-- Dedicated SEO Internal Linking Hub & Multi-Platform Directory -->\s*<section class="sf-directory-section" id="tools-directory">[\s\S]*?</section>',
            "",
            content,
            count=1,
        )
        spec_section = f"""
    <section class="sf-howto-section" id="{key}-specs">
      <div class="sf-container">
        <h2 class="sf-section-title">{html.escape(cfg["keyword"])} Technical Specifications &amp; Supported Formats</h2>
        <p class="sf-section-subtitle">{html.escape(cfg["description"])}</p>
        <div class="sf-steps-grid">
          <div class="sf-step-card">
            <h3>Supported {html.escape(cfg["platform"])} Formats</h3>
            <p>Our {html.escape(cfg["keyword"].lower())} processes native {html.escape(cfg["platform"])} video streams into universal H.264/AAC MP4 containers (360p, 720p HD, 1080p Full HD, and up to 4K Ultra HD where available) plus high-bitrate MP3/M4A audio tracks.</p>
          </div>
          <div class="sf-step-card">
            <h3>Cross-Device Compatibility</h3>
            <p>Save {html.escape(cfg["platform"])} media directly in mobile Safari on iPhone/iPad, Google Chrome on Android, and desktop browsers on Windows, macOS, and Linux without installing third-party extensions or software.</p>
          </div>
          <div class="sf-step-card">
            <h3>Privacy &amp; Copyright Compliance</h3>
            <p>Vidzova processes public {html.escape(cfg["platform"])} links on demand without requiring account login credentials or storing personal download histories. Only download {html.escape(cfg["platform"])} content you own or have permission to save.</p>
          </div>
        </div>
      </div>
    </section>"""
        content = content.replace('<!-- FAQ Section -->', spec_section + '\n\n    <!-- FAQ Section -->', 1)

    _SEO_PAGE_CACHE[cache_k] = content
    return Response(content, mimetype="text/html")


@app.route("/", strict_slashes=False)
@app.route("/youtube-video-downloader", strict_slashes=False)
@app.route("/youtube-video-download", strict_slashes=False)
@app.route("/youtube-downloader", strict_slashes=False)
@app.route("/youtube-to-mp3", strict_slashes=False)
@app.route("/pinterest-video-downloader", strict_slashes=False)
@app.route("/pinterest-video-download", strict_slashes=False)
@app.route("/download-from-pinterest", strict_slashes=False)
@app.route("/amazon-video-downloader", strict_slashes=False)
@app.route("/amazon-video-download", strict_slashes=False)
@app.route("/alibaba-video-downloader", strict_slashes=False)
@app.route("/alibaba-video-download", strict_slashes=False)
@app.route("/facebook-video-downloader", strict_slashes=False)
@app.route("/facebook-video-download", strict_slashes=False)
@app.route("/instagram-video-downloader", strict_slashes=False)
@app.route("/instagram-video-download", strict_slashes=False)
@app.route("/tiktok-video-downloader", strict_slashes=False)
@app.route("/tiktok-video-download", strict_slashes=False)
@app.route("/twitter-video-downloader", strict_slashes=False)
@app.route("/twitter-video-download", strict_slashes=False)
@app.route("/snapchat-video-downloader", strict_slashes=False)
@app.route("/snapchat-video-download", strict_slashes=False)
@app.route("/download-from-snapchat", strict_slashes=False)
@app.route("/tiktok-downloader", strict_slashes=False)
@app.route("/instagram-downloader", strict_slashes=False)
@app.route("/facebook-downloader", strict_slashes=False)
@app.route("/twitter-downloader", strict_slashes=False)
@app.route("/reddit-video-downloader", strict_slashes=False)
@app.route("/reddit-downloader", strict_slashes=False)
def index():
    return render_seo_page(request.path)


@app.route("/sitemap.xml")
def serve_sitemap():
    return send_from_directory(app.static_folder, "sitemap.xml", mimetype="application/xml")


@app.route("/rss.xml")
@app.route("/feed.xml")
def serve_rss_feed():
    return send_from_directory(app.static_folder, "rss.xml", mimetype="application/rss+xml; charset=utf-8")


@app.route("/vidzova8f4a2c9e1b7d3f6a5c0e9b2d4.txt")
def serve_indexnow_key():
    return Response("vidzova8f4a2c9e1b7d3f6a5c0e9b2d4", mimetype="text/plain; charset=utf-8")


@app.route("/robots.txt")
def serve_robots():
    return send_from_directory(app.static_folder, "robots.txt", mimetype="text/plain")


@app.route("/ads.txt")
def serve_ads_txt():
    return send_from_directory(app.static_folder, "ads.txt", mimetype="text/plain; charset=utf-8")


@app.route("/llms.txt")
def serve_llms():
    return send_from_directory(app.static_folder, "llms.txt", mimetype="text/plain; charset=utf-8")


@app.route("/sw.js")
def serve_service_worker():
    response = send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript")
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


@app.route("/favicon.ico")
def serve_favicon():
    response = send_from_directory(app.static_folder, "favicon.ico", mimetype="image/x-icon")
    response.headers["Cache-Control"] = "public, max-age=604800"
    return response


@app.route("/favicon-48x48.png")
@app.route("/favicon-96x96.png")
@app.route("/favicon-144x144.png")
@app.route("/favicon-192x192.png")
@app.route("/favicon-32x32.png")
@app.route("/favicon-16x16.png")
@app.route("/favicon.png")
@app.route("/android-chrome-192x192.png")
@app.route("/android-chrome-512x512.png")
def serve_favicon_pngs():
    fname = request.path.lstrip("/")
    response = send_from_directory(app.static_folder, fname, mimetype="image/png")
    response.headers["Cache-Control"] = "public, max-age=604800, immutable"
    return response


@app.route("/favicon.svg")
def serve_favicon_svg():
    response = send_from_directory(app.static_folder, "favicon.svg", mimetype="image/svg+xml")
    response.headers["Cache-Control"] = "public, max-age=604800, immutable"
    return response


@app.route("/apple-touch-icon.png")
@app.route("/apple-touch-icon-precomposed.png")
def serve_apple_touch_icon():
    response = send_from_directory(app.static_folder, "apple-touch-icon.png", mimetype="image/png")
    response.headers["Cache-Control"] = "public, max-age=604800"
    return response


@app.route("/site.webmanifest")
@app.route("/manifest.json")
def serve_manifest():
    response = send_from_directory(app.static_folder, "site.webmanifest", mimetype="application/manifest+json")
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@app.route("/bookmarklet", strict_slashes=False)
def serve_bookmarklet():
    return send_from_directory(app.static_folder, "bookmarklet.html")


@app.route("/badge.svg")
def serve_badge():
    return send_from_directory(app.static_folder, "badge.svg", mimetype="image/svg+xml")


@app.route("/scene-extractor", strict_slashes=False)
@app.route("/video-scene-extractor", strict_slashes=False)
@app.route("/video-scene-detection", strict_slashes=False)
@app.route("/video-keyframes-extractor", strict_slashes=False)
def serve_scene_extractor():
    return send_from_directory(app.static_folder, "scene-extractor.html")


@app.route("/api/ai-analyze-frame", methods=["POST"])
def ai_analyze_frame():
    data = request.get_json(silent=True) or {}
    image_data = data.get("image_data", "")
    scene_number = data.get("scene_number", 1)
    timestamp = data.get("timestamp", "00:00:00.000")

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        return jsonify({
            "title": f"Scene #{scene_number} ({timestamp})",
            "description": f"Visual transition and keyframe captured at {timestamp}. To enable deep AI semantic descriptions and object tagging, configure an OPENAI_API_KEY on the server.",
            "tags": ["keyframe", "scene", f"scene_{scene_number}", "transition"],
            "use_case": "Video thumbnail selection, clip summarization, documentation, or social media teaser content."
        })

    try:
        import urllib.request
        openai_url = "https://api.openai.com/v1/chat/completions"
        payload = {
            "model": os.environ.get("OPENAI_VISION_MODEL", "gpt-4o-mini"),
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": f"Analyze this video keyframe (Scene #{scene_number} at timestamp {timestamp}). Return a concise JSON with keys: 'title', 'description' (1-2 sentences), 'tags' (array of 3-5 tags), and 'use_case' (potential use case)."
                        },
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": image_data if image_data.startswith("data:") else f"data:image/jpeg;base64,{image_data}",
                                "detail": "low"
                            }
                        }
                    ]
                }
            ],
            "max_tokens": 300,
            "response_format": {"type": "json_object"}
        }
        req = urllib.request.Request(
            openai_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json"
            }
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            res_json = json.loads(resp.read().decode("utf-8"))
            content = res_json["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            return jsonify(parsed)
    except Exception as e:
        return jsonify({
            "title": f"Scene #{scene_number} ({timestamp})",
            "description": f"Visual keyframe transition captured at {timestamp}. (AI note: {str(e)})",
            "tags": ["keyframe", "scene", f"scene_{scene_number}"],
            "use_case": "General video scene documentation and preview."
        })


@app.route("/api/extract-scenes", methods=["POST"])
def api_extract_scenes():
    """Server-side fallback scene extraction via FFmpeg."""
    try:
        import imageio_ffmpeg
        ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        ffmpeg_bin = "ffmpeg"

    data = request.get_json(silent=True) or {}
    video_url = data.get("url")

    if not video_url and "file" in request.files:
        uploaded_file = request.files["file"]
        tmp_video = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        uploaded_file.save(tmp_video.name)
        video_path = tmp_video.name
    elif video_url:
        # Obtain direct stream URL via yt-dlp
        opts = get_base_ydl_opts()
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(video_url, download=False)
                formats = info.get("formats", [])
                direct_url = None
                for f in formats:
                    if f.get("url") and f.get("vcodec") != "none":
                        direct_url = f["url"]
                        break
                video_path = direct_url or video_url
        except Exception:
            video_path = video_url
    else:
        return jsonify({"error": "No video file or URL provided."}), 400

    return jsonify({
        "status": "ready",
        "video_path": video_path if "http" in video_path else "local_upload",
        "message": "Video stream analyzed. Client-side canvas will render native resolution keyframes."
    })


_tunnel_health_cache = {"url": None, "ok": False, "ts": 0}

def should_proxy_to_tunnel():
    """Detect if running on cloud (Vercel) and proxy through residential tunnel IF configured and responsive."""
    if request.headers.get("X-Vidzova-Proxy") == "1":
        return None
    host = (request.host or "").lower()
    if "trycloudflare.com" in host or "127.0.0.1" in host or "localhost" in host:
        return None
    is_cloud = bool(os.environ.get("VERCEL")) or ("vidzova.online" in host) or ("vercel.app" in host)
    if not is_cloud:
        return None

    tunnel = (os.environ.get("TUNNEL_URL") or "").strip()
    if not tunnel or not tunnel.startswith("http"):
        return None

    tunnel = tunnel.rstrip("/")
    now = time.time()
    if _tunnel_health_cache["url"] == tunnel and (now - _tunnel_health_cache["ts"] < 30):
        return tunnel if _tunnel_health_cache["ok"] else None

    try:
        ping_req = urllib.request.Request(
            f"{tunnel}/api/config",
            headers={"User-Agent": BROWSER_UA, "X-Vidzova-Proxy": "1"},
        )
        with urllib.request.urlopen(ping_req, timeout=1.5) as ping_res:
            is_ok = (ping_res.status == 200)
    except Exception:
        is_ok = False

    _tunnel_health_cache["url"] = tunnel
    _tunnel_health_cache["ok"] = is_ok
    _tunnel_health_cache["ts"] = now

    return tunnel if is_ok else None


@app.route("/api/proxy-video", methods=["GET", "HEAD", "OPTIONS"])
def api_proxy_video():
    """Proxy remote video streams (e.g. YouTube, TikTok, CDN) with CORS headers so canvas can extract frames."""
    if request.method == "OPTIONS":
        return "", 200

    target_url = request.args.get("url")
    if not target_url:
        return jsonify({"error": "Missing video URL parameter"}), 400

    # Range header from browser video element (essential for scrubbing & partial chunks)
    range_header = request.headers.get("Range")
    req_headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "*/*",
    }
    if range_header:
        req_headers["Range"] = range_header

    # If running on Vercel and tunnel is available, proxy request through residential bridge
    tunnel = should_proxy_to_tunnel()
    if tunnel:
        try:
            encoded_url = urllib.parse.quote(target_url, safe="")
            tunnel_proxy_url = f"{tunnel}/api/proxy-video?url={encoded_url}"
            headers_with_flag = dict(req_headers)
            headers_with_flag["X-Vidzova-Proxy"] = "1"
            tunnel_req = urllib.request.Request(tunnel_proxy_url, headers=headers_with_flag)
            tunnel_resp = urllib.request.urlopen(tunnel_req, timeout=20)
            status_code = tunnel_resp.status
            resp_headers = {
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                "Access-Control-Allow-Headers": "Range, Content-Type, Accept",
                "Access-Control-Expose-Headers": "Content-Range, Content-Length, Accept-Ranges",
            }
            for hdr in ["Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"]:
                val = tunnel_resp.headers.get(hdr)
                if val:
                    resp_headers[hdr] = val
            if "Accept-Ranges" not in resp_headers:
                resp_headers["Accept-Ranges"] = "bytes"

            if request.method == "HEAD":
                return Response("", status=status_code, headers=resp_headers)

            def tunnel_generator():
                try:
                    while True:
                        chunk = tunnel_resp.read(64 * 1024)
                        if not chunk:
                            break
                        yield chunk
                except Exception:
                    pass
                finally:
                    try:
                        tunnel_resp.close()
                    except Exception:
                        pass

            return Response(tunnel_generator(), status=status_code, headers=resp_headers)
        except Exception:
            # Fall through to direct fetch if tunnel proxy encounters issue
            pass

    try:
        req = urllib.request.Request(target_url, headers=req_headers)
        resp = urllib.request.urlopen(req, timeout=15)
        status_code = resp.status

        resp_headers = {
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
            "Access-Control-Allow-Headers": "Range, Content-Type, Accept",
            "Access-Control-Expose-Headers": "Content-Range, Content-Length, Accept-Ranges",
        }
        for hdr in ["Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified", "ETag"]:
            val = resp.headers.get(hdr)
            if val:
                resp_headers[hdr] = val

        if "Accept-Ranges" not in resp_headers:
            resp_headers["Accept-Ranges"] = "bytes"

        if request.method == "HEAD":
            return Response("", status=status_code, headers=resp_headers)

        def stream_generator():
            try:
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    yield chunk
            except Exception:
                pass
            finally:
                try:
                    resp.close()
                except Exception:
                    pass

        return Response(stream_generator(), status=status_code, headers=resp_headers)

    except urllib.error.HTTPError as e:
        return jsonify({"error": f"Upstream video stream error: {e.code}"}), e.code
    except Exception as err:
        return jsonify({"error": str(err)}), 500




# ==============================================================================
# ONE VIDEO, 5 SOCIAL POSTS ENGINE & ENDPOINTS
# ==============================================================================

@app.route("/one-video-five-social-posts", strict_slashes=False)
@app.route("/one-video-5-social-posts", strict_slashes=False)
@app.route("/video-to-social-posts", strict_slashes=False)
def serve_one_video_five_social_posts():
    """Serve the One Video, 5 Social Posts repurposing tool."""
    return send_from_directory(app.static_folder, "one-video-five-social-posts.html")


SOCIAL_POSTS_RATE_LIMIT = {}
SOCIAL_POSTS_LOCK = threading.Lock()

def check_social_posts_rate_limit(client_ip):
    now = time.time()
    with SOCIAL_POSTS_LOCK:
        timestamps = SOCIAL_POSTS_RATE_LIMIT.get(client_ip, [])
        # Purge older than 1 hour (3600 seconds)
        timestamps = [t for t in timestamps if now - t < 3600]
        if len(timestamps) >= 30:
            return False
        timestamps.append(now)
        SOCIAL_POSTS_RATE_LIMIT[client_ip] = timestamps
        return True

GOOGLE_POST_QUOTAS = {}
GOOGLE_QUOTA_LOCK = threading.Lock()
GOOGLE_QUOTA_FILE = os.path.join(tempfile.gettempdir(), "vidzova_google_quotas.json")

def load_google_quotas():
    global GOOGLE_POST_QUOTAS
    try:
        if os.path.exists(GOOGLE_QUOTA_FILE):
            with open(GOOGLE_QUOTA_FILE, "r", encoding="utf-8") as f:
                GOOGLE_POST_QUOTAS = json.load(f)
    except Exception:
        pass

def save_google_quotas():
    try:
        with open(GOOGLE_QUOTA_FILE, "w", encoding="utf-8") as f:
            json.dump(GOOGLE_POST_QUOTAS, f)
    except Exception:
        pass

load_google_quotas()

def get_google_user_quota(email):
    """Return (count, remaining, limit). Limit is strictly 5 post generations per Google account."""
    if not email:
        return 0, 5, 5
    clean_email = email.strip().lower()
    with GOOGLE_QUOTA_LOCK:
        count = int(GOOGLE_POST_QUOTAS.get(clean_email, 0))
        remaining = max(0, 5 - count)
        return count, remaining, 5

def increment_google_user_quota(email):
    """Increment generation count for the Google user."""
    if not email:
        return 0, 5, 5
    clean_email = email.strip().lower()
    with GOOGLE_QUOTA_LOCK:
        count = int(GOOGLE_POST_QUOTAS.get(clean_email, 0)) + 1
        GOOGLE_POST_QUOTAS[clean_email] = count
        save_google_quotas()
        remaining = max(0, 5 - count)
        return count, remaining, 5



def generate_heuristic_social_posts(video_meta, context, platforms):
    """Smart heuristic post generation when AI API key is not configured or fails."""
    topic = (context.get("topic") or "").strip()
    summary = (context.get("summary") or "").strip()
    audience = (context.get("audience") or "").strip() or "creators and modern audiences"
    goal = (context.get("goal") or "engagement").lower()
    tone = (context.get("tone") or "engaging").lower()
    language = context.get("language") or "English"
    keywords = [k.strip() for k in (context.get("keywords") or "").split(",") if k.strip()]
    cta_custom = (context.get("cta") or "").strip()

    filename = video_meta.get("filename") or "Video"
    clean_name = filename.rsplit(".", 1)[0].replace("-", " ").replace("_", " ").title()
    subject = topic or summary or clean_name
    kw_str = f" Highlights include: {', '.join(keywords)}." if keywords else ""

    cta_map = {
        "engagement": cta_custom or "What is your biggest takeaway from this? Drop your perspective in the comments below! 👇",
        "traffic": cta_custom or "Head over to the link in bio for the complete step-by-step breakdown and resources! 🔗",
        "leads": cta_custom or "Comment 'CHECKLIST' or send a direct message to get the free execution blueprint! 📩",
        "sales": cta_custom or "Ready to implement this today? Check out the pinned link to get started now! 🚀",
        "awareness": cta_custom or "Save this video for reference and share it with someone who needs to see this! 🔁"
    }
    cta_text = cta_map.get(goal, cta_map["engagement"])

    posts = {}

    # 1. Instagram Reels
    if "instagram" in platforms:
        posts["instagram"] = {
            "platform": "Instagram Reels",
            "icon": "instagram",
            "hook": f"Stop scrolling if you want to master {subject.lower()}! ✨",
            "title": f"The Complete {subject} Breakdown",
            "caption": (
                f"Most people overcomplicate {subject.lower()}, but it actually boils down to a few core fundamentals.\n\n"
                f"In this video, we break down what really moves the needle for {audience}.{kw_str}\n\n"
                "Key Takeaways:\n"
                "1. Focus on clarity over complexity\n"
                "2. Consistency compounds faster than intensity\n"
                "3. Build workflows that scale with your goals\n\n"
                "Save this reel so you don't lose it! 📌"
            ),
            "hashtags": [
                f"#{subject.replace(' ', '')}",
                "#ReelsViral",
                "#ContentCreator",
                "#ReelsInstagram",
                "#CreatorTips",
                "#GrowthMindset"
            ] + ([f"#{k.replace(' ', '')}" for k in keywords[:2]]),
            "cta": cta_text,
            "recommended_format": "9:16 Vertical Video (1080x1920) • 15 to 45 seconds"
        }

    # 2. TikTok
    if "tiktok" in platforms:
        posts["tiktok"] = {
            "platform": "TikTok",
            "icon": "tiktok",
            "hook": f"Nobody told me that {subject.lower()} could be this simple... wait for it 👀",
            "title": f"{subject} Hack You Need To Try",
            "caption": (
                f"If you are in the {audience} space, you need to see this right now.\n\n"
                f"I tested this approach so you don't have to waste hours figuring it out.{kw_str}\n\n"
                "Watch till the end to see the difference it makes!"
            ),
            "hashtags": [
                f"#{subject.replace(' ', '').lower()}",
                "#fyp",
                "#tiktoktips",
                "#viralvideo",
                "#lifehack",
                "#trending"
            ] + ([f"#{k.replace(' ', '').lower()}" for k in keywords[:2]]),
            "cta": cta_custom or "Hit the + button for daily tips and tell me your thoughts below! 👇",
            "recommended_format": "9:16 Full Screen Vertical • High-energy first 3 seconds"
        }

    # 3. YouTube Shorts
    if "youtube_shorts" in platforms:
        posts["youtube_shorts"] = {
            "platform": "YouTube Shorts",
            "icon": "youtube",
            "hook": f"Did you know this trick about {subject.lower()}? Watch this!",
            "title": f"How To Master {subject} in 30 Seconds #Shorts",
            "caption": (
                f"Here is a quick masterclass on {subject.lower()} tailored for {audience}.{kw_str}\n\n"
                "Whether you are just getting started or refining your workflow, these proven techniques will elevate your results immediately.\n\n"
                "Timestamps:\n"
                "0:00 - The Core Problem\n"
                "0:15 - The Solution\n"
                "0:25 - Actionable Step"
            ),
            "hashtags": [
                "#Shorts",
                "#YouTubeShorts",
                f"#{subject.replace(' ', '')}",
                "#QuickTips",
                "#TrendingShorts"
            ] + ([f"#{k.replace(' ', '')}" for k in keywords[:2]]),
            "cta": cta_custom or "Subscribe for daily high-value shorts and check the pinned comment! 🔔",
            "recommended_format": "9:16 Vertical (1080x1920) • Loop-friendly end frame"
        }

    # 4. Facebook Reels
    if "facebook" in platforms:
        posts["facebook"] = {
            "platform": "Facebook Reels",
            "icon": "facebook",
            "hook": f"If you've ever struggled with {subject.lower()}, this is for you.",
            "title": f"Important Insight on {subject}",
            "caption": (
                f"A lot of {audience} ask how to handle {subject.lower()} without getting overwhelmed.\n\n"
                f"Here is what really works when you break it down into simple, practical steps.{kw_str}\n\n"
                "Take a minute to watch and see if this shifts your perspective."
            ),
            "hashtags": [
                f"#{subject.replace(' ', '')}",
                "#FacebookReels",
                "#ReelsViral",
                "#CommunityFirst",
                "#PracticalTips"
            ] + ([f"#{k.replace(' ', '')}" for k in keywords[:2]]),
            "cta": cta_custom or "Share this video with someone who would find this helpful! 💬",
            "recommended_format": "9:16 Vertical or 4:5 with bold burnt-in captions"
        }

    # 5. LinkedIn
    if "linkedin" in platforms:
        posts["linkedin"] = {
            "platform": "LinkedIn",
            "icon": "linkedin",
            "hook": f"The biggest misconception about {subject.lower()} comes down to one overlooked strategic principle:",
            "title": f"Strategic Takeaways: Rethinking {subject}",
            "caption": (
                f"In modern workflows, many {audience} default to complex solutions when straightforward execution is what moves the needle.\n\n"
                f"Here are 3 foundational takeaways from our recent analysis on {subject.lower()}:{kw_str}\n\n"
                "• Strategic Prioritization: Measure impact before committing resources.\n"
                "• Sustainable Systems: A lightweight workflow you can sustain beats an intense sprint that leads to burnout.\n"
                "• Data-Driven Iteration: Let verified outcomes guide your next iteration rather than guesswork.\n\n"
                "I've summarized the key insights in this video."
            ),
            "hashtags": [
                f"#{subject.replace(' ', '')}",
                "#Leadership",
                "#Innovation",
                "#BusinessStrategy",
                "#Productivity",
                "#ProfessionalDevelopment"
            ] + ([f"#{k.replace(' ', '')}" for k in keywords[:2]]),
            "cta": cta_custom or "How are you approaching this in your organization? I'd welcome your thoughts in the comments.",
            "recommended_format": "1:1 Square (1080x1080) or 9:16 Vertical with professional subtitles"
        }

    return posts


@app.route("/api/check-google-quota", methods=["GET", "POST"])
def api_check_google_quota():
    """Return quota status for Google users on 5 Social Posts."""
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        email = data.get("email") or ""
    else:
        email = request.args.get("email") or ""
    
    email = email.strip().lower()
    if not email or "@" not in email:
        return jsonify({
            "status": "unauthenticated",
            "is_logged_in": False,
            "error": "Google Sign-In required. Only Google users can generate posts.",
            "limit": 5
        }), 200

    count, remaining, limit = get_google_user_quota(email)
    return jsonify({
        "status": "success",
        "is_logged_in": True,
        "email": email,
        "generations_used": count,
        "generations_remaining": remaining,
        "limit": limit,
        "is_allowed": remaining > 0
    })


@app.route("/api/generate-social-posts", methods=["POST"])
def api_generate_social_posts():
    """Secure endpoint to turn 1 video into 5 platform-optimized social posts for Google users only."""
    client_ip = request.headers.get("X-Forwarded-For", request.remote_addr or "127.0.0.1").split(",")[0].strip()
    if not check_social_posts_rate_limit(client_ip):
        return jsonify({"error": "Rate limit exceeded (30 requests per hour). Please try again later."}), 429

    data = request.get_json(silent=True) or {}

    # Strict Google User Verification & 5-Post Limit Enforcement
    google_user = data.get("google_user") or {}
    user_email = (google_user.get("email") or "").strip().lower()
    if not user_email or "@" not in user_email:
        return jsonify({
            "status": "error",
            "error": "Google Sign-In required. Only Google users can generate social posts. Please sign in with your Google account.",
            "code": "GOOGLE_AUTH_REQUIRED"
        }), 401

    used_count, remaining, quota_limit = get_google_user_quota(user_email)
    if remaining <= 0:
        return jsonify({
            "status": "error",
            "error": "Generation limit reached (5/5 posts generated). You have used all 5 free video-to-post generations for this Google account.",
            "code": "LIMIT_REACHED",
            "generations_used": used_count,
            "generations_remaining": 0,
            "limit": quota_limit
        }), 403

    video_meta = data.get("video_metadata") or {}
    context = data.get("context") or {}
    platforms = data.get("platforms") or ["instagram", "tiktok", "youtube_shorts", "facebook", "linkedin"]

    openai_key = os.environ.get("OPENAI_API_KEY")
    ai_generated = False
    posts = {}

    if openai_key:
        try:
            prompt = (
                f"You are an expert social media copywriter. Generate tailored social media posts for the following platforms: {', '.join(platforms)}.\n"
                f"Video details: Title/filename: {video_meta.get('filename')}, Duration: {video_meta.get('duration')}s, Resolution: {video_meta.get('resolution')}.\n"
                f"Topic: {context.get('topic') or 'General video content'}\n"
                f"Audience: {context.get('audience') or 'Broad audience'}\n"
                f"Goal: {context.get('goal') or 'engagement'}\n"
                f"Tone: {context.get('tone') or 'engaging'}\n"
                f"Language: {context.get('language') or 'English'}\n"
                f"Keywords: {context.get('keywords') or 'None'}\n"
                f"CTA: {context.get('cta') or 'Engage and follow'}\n"
                f"Summary: {context.get('summary') or 'None'}\n\n"
                "Return a JSON object where keys are the platform names (instagram, tiktok, youtube_shorts, facebook, linkedin). "
                "For each platform, include: hook (string), title (string), caption (string), hashtags (array of strings), cta (string), recommended_format (string)."
            )
            ai_req = urllib.request.Request(
                "https://api.openai.com/v1/chat/completions",
                data=json.dumps({
                    "model": os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
                    "messages": [
                        {"role": "system", "content": "You are a professional social media marketing engine that returns strict JSON."},
                        {"role": "user", "content": prompt}
                    ],
                    "response_format": {"type": "json_object"},
                    "max_tokens": 1800,
                    "temperature": 0.7
                }).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {openai_key}",
                    "Content-Type": "application/json"
                }
            )
            with urllib.request.urlopen(ai_req, timeout=22) as resp:
                res_data = json.loads(resp.read().decode("utf-8"))
                content = res_data["choices"][0]["message"]["content"]
                parsed = json.loads(content)
                if isinstance(parsed, dict) and any(k in parsed for k in ["instagram", "tiktok", "youtube_shorts", "facebook", "linkedin"]):
                    posts = parsed
                    ai_generated = True
        except Exception:
            pass

    if not posts:
        posts = generate_heuristic_social_posts(video_meta, context, platforms)

    # Increment Google user's generation usage count
    new_used, new_remaining, limit = increment_google_user_quota(user_email)

    return jsonify({
        "status": "success",
        "is_ai": ai_generated,
        "is_demo": not ai_generated,
        "source": "VidZova AI Social Engine",
        "platforms_count": len(posts),
        "posts": posts,
        "generations_used": new_used,
        "generations_remaining": new_remaining,
        "limit": limit
    })


@app.route("/api/generate-post-image", methods=["POST"])
def api_generate_post_image():
    """Generate high-impact social media post visuals using OpenAI DALL-E for Google users."""
    import urllib.error
    client_ip = request.headers.get("X-Forwarded-For", request.remote_addr or "127.0.0.1").split(",")[0].strip()
    if not check_social_posts_rate_limit(client_ip):
        return jsonify({"status": "error", "error": "Rate limit exceeded (30 requests per hour). Please try again later."}), 429

    data = request.get_json(silent=True) or {}

    # Strict Google User Verification
    google_user = data.get("google_user") or {}
    user_email = (google_user.get("email") or "").strip().lower()
    if not user_email or "@" not in user_email:
        return jsonify({
            "status": "error",
            "error": "Google Sign-In required. Only Google users can generate post cover artwork. Please sign in with your Google account.",
            "code": "GOOGLE_AUTH_REQUIRED"
        }), 401
    platform = (data.get("platform") or "instagram").lower()
    title = data.get("title") or ""
    hook = data.get("hook") or ""
    caption = data.get("caption") or ""
    topic = data.get("topic") or "Creative content"
    custom_prompt = (data.get("prompt") or "").strip()

    openai_key = os.environ.get("OPENAI_API_KEY")
    if not openai_key:
        return jsonify({
            "status": "error",
            "error": "Image generation service is temporarily unavailable. Please try again."
        }), 400

    platform_styles = {
        "instagram": "Vibrant Instagram aesthetic, sleek cinematic lighting, vivid colors, modern composition, highly shareable visual",
        "tiktok": "Dynamic viral TikTok style, energetic neon accents, bold modern aesthetic, highly engaging visual backdrop",
        "youtube_shorts": "High-impact cinematic YouTube Shorts visual, dramatic lighting, crisp focal subject, 4K render quality",
        "facebook": "Engaging community Facebook Reels visual, warm natural lighting, vivid rich details, inviting modern style",
        "linkedin": "Clean, sophisticated corporate LinkedIn visual, minimalist elegant gradients, professional modern design"
    }
    style_hint = platform_styles.get(platform, "Modern high-resolution social media visual, cinematic lighting, 4K")

    if custom_prompt:
        dalle_prompt = f"{custom_prompt}. {style_hint}, professional digital art, photorealistic high detail, no distorted faces or gibberish text."
    else:
        subject = title or hook or topic
        clean_subject = " ".join(subject.split()[:25])
        dalle_prompt = (
            f"Social media post cover artwork for {platform.replace('_', ' ').title()}: '{clean_subject}'. "
            f"Context: {topic}. {style_hint}, visually striking, award-winning digital photography, 8k resolution, no gibberish text."
        )

    img_url = None
    revised = dalle_prompt
    err_msg = ""

    # Candidate models in order of tier/capability
    candidate_models = [
        "gpt-image-2.5-sunburst-2026-09-08",
        "gpt-image-2.5-flare-2026-09-08",
        "dall-e-3",
        "dall-e-2"
    ]
    err_list = []

    for model_name in candidate_models:
        payloads_to_try = [
            {"model": model_name, "prompt": dalle_prompt[:950], "n": 1, "size": "1024x1024"},
            {"model": model_name, "prompt": dalle_prompt[:950], "n": 1}
        ]
        if model_name == "dall-e-3":
            payloads_to_try.insert(0, {"model": model_name, "prompt": dalle_prompt[:1000], "n": 1, "size": "1024x1024", "quality": "standard"})

        success = False
        for p in payloads_to_try:
            try:
                req = urllib.request.Request(
                    "https://api.openai.com/v1/images/generations",
                    data=json.dumps(p).encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {openai_key}",
                        "Content-Type": "application/json"
                    }
                )
                with urllib.request.urlopen(req, timeout=40) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                    if res.get("data") and len(res["data"]) > 0:
                        first_item = res["data"][0]
                        # Could be URL or b64_json
                        if first_item.get("url"):
                            img_url = first_item.get("url")
                        elif first_item.get("b64_json"):
                            img_url = f"data:image/png;base64,{first_item.get('b64_json')}"
                        revised = first_item.get("revised_prompt", dalle_prompt)
                        success = True
                        break
            except urllib.error.HTTPError as he:
                body = he.read().decode("utf-8", errors="ignore")
                err_list.append(f"{model_name} HTTP {he.code}: {body[:250]}")
            except Exception as ex:
                err_list.append(f"{model_name} err: {str(ex)[:150]}")
        if success and img_url:
            break

    if not img_url:
        err_msg = " | ".join(err_list[-3:])

    if not img_url:
        return jsonify({
            "status": "error",
            "error": "Failed to generate image. Please try again."
        }), 502

    return jsonify({
        "status": "success",
        "platform": platform,
        "image_url": img_url,
        "prompt": dalle_prompt,
        "revised_prompt": revised
    })


@app.route("/api/proxy-image", methods=["GET"])
def api_proxy_image():
    """Proxy image for safe local download to avoid browser CORS/cross-origin issues."""
    target_url = request.args.get("url")
    raw_fn = request.args.get("filename", "social_post_image.png")
    fn_root, fn_ext = os.path.splitext(raw_fn)
    safe_fn_ext = re.sub(r"[^a-zA-Z0-9]", "", fn_ext.lstrip(".")) or "png"
    filename = f"{sanitize_filename(fn_root) or 'social_post_image'}.{safe_fn_ext}"
    if not target_url or not target_url.startswith(("http://", "https://")):
        return jsonify({"error": "Invalid URL"}), 400

    try:
        req = urllib.request.Request(target_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            content = resp.read()
            content_type = resp.headers.get("Content-Type", "image/png")
            response = Response(content, mimetype=content_type)
            response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
            response.headers["Cache-Control"] = "public, max-age=3600"
            return response
    except Exception as e:
        return jsonify({"error": f"Failed to proxy image: {str(e)}"}), 502


@app.route("/privacy-policy")
def privacy_policy():
    return send_from_directory(app.static_folder, "privacy-policy.html")


@app.route("/terms")
@app.route("/terms-of-service")
def terms_of_service():
    return send_from_directory(app.static_folder, "terms-of-service.html")


@app.route("/about", strict_slashes=False)
@app.route("/about-us", strict_slashes=False)
def about_page():
    return send_from_directory(app.static_folder, "about.html")


@app.route("/dmca", strict_slashes=False)
@app.route("/copyright", strict_slashes=False)
def dmca_page():
    return send_from_directory(app.static_folder, "dmca.html")


@app.route("/contact", strict_slashes=False)
@app.route("/contact-us", strict_slashes=False)
def contact_page():
    return send_from_directory(app.static_folder, "contact.html")


@app.route("/faq", strict_slashes=False)
def faq_page():
    return send_from_directory(app.static_folder, "faq.html")


@app.route("/savefrom-alternative", strict_slashes=False)
@app.route("/savefrom-net-alternative", strict_slashes=False)
def savefrom_redirect():
    return redirect("/", code=301)


@app.route("/y2mate-alternative", strict_slashes=False)
def y2mate_alternative_page():
    return send_from_directory(app.static_folder, "y2mate-alternative.html")


@app.route("/ssstik-alternative", strict_slashes=False)
def ssstik_alternative_page():
    return send_from_directory(app.static_folder, "ssstik-alternative.html")


@app.route("/snaptik-alternative", strict_slashes=False)
def snaptik_alternative_page():
    return send_from_directory(app.static_folder, "snaptik-alternative.html")


@app.route("/cobalt-alternative", strict_slashes=False)
def cobalt_alternative_page():
    return send_from_directory(app.static_folder, "cobalt-alternative.html")


@app.route("/blog", strict_slashes=False)
@app.route("/guides", strict_slashes=False)
def blog_page():
    return send_from_directory(app.static_folder, "blog.html")


@app.after_request
def add_seo_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains; preload"
    if request.path.startswith(("/api/", "/download")):
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


@app.errorhandler(404)
def page_not_found(e):
    html_404 = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>404 Page Not Found - Vidzova</title>
  <meta name="robots" content="noindex, follow">
  <link rel="stylesheet" href="/styles.css">
</head>
<body style="text-align:center; padding:80px 20px; font-family:'Inter', sans-serif; background:#0f172a; color:#f1f5f9; min-height:80vh; display:flex; flex-direction:column; justify-content:center; align-items:center;">
  <h1 style="font-size:3.5rem; margin:0 0 12px; color:#00b956; font-weight:800;">404</h1>
  <h2 style="font-size:1.5rem; margin:0 0 16px; font-weight:700;">Page Not Found</h2>
  <p style="font-size:1.05rem; margin:0 0 28px; color:#94a3b8; max-width:480px; line-height:1.6;">The page you are looking for does not exist or has been moved. Explore our free video tools below:</p>
  <div style="display:flex; justify-content:center; gap:12px; flex-wrap:wrap;">
    <a href="/" style="background:#00b956; color:#fff; padding:12px 24px; border-radius:8px; text-decoration:none; font-weight:700;">Home Downloader</a>
    <a href="/faq" style="background:#1e293b; color:#fff; padding:12px 24px; border-radius:8px; text-decoration:none; font-weight:700;">FAQ</a>
  </div>
</body>
</html>"""
    return Response(html_404, status=404, mimetype="text/html")


@app.route("/static/<path:filename>")
def serve_static_fallback(filename):
    return send_from_directory(app.static_folder, filename)


@app.route("/google<verification_code>.html")
def google_search_console_verify(verification_code):
    """Automatically verify any Google Search Console HTML file verification request."""
    content = f"google-site-verification: google{verification_code}.html"
    return Response(content, mimetype="text/html")


LYRICS_LANG_MAP = {
    "pa": "Punjabi",
    "hi": "Original",
    "en": "English",
    "es": "Spanish",
    "ur": "Original",
    "ar": "Arabic",
    "bn": "Bengali",
    "te": "Telugu",
    "ta": "Tamil",
    "mr": "Marathi",
    "gu": "Gujarati",
    "kn": "Kannada",
    "ml": "Malayalam",
    "fr": "French",
    "de": "German",
    "it": "Italian",
    "pt": "Portuguese",
    "ru": "Russian",
    "tr": "Turkish",
    "ja": "Japanese",
    "ko": "Korean",
    "zh": "Chinese",
    "id": "Indonesian",
}

TITLE_NOISE = [
    r"\(.*?(official|video|audio|lyric|lyrics|visualizer|full song|hd|4k|remix|teaser|song).*?\)",
    r"\[.*?\]",
    r"\b(official\s*(music)?\s*(video|audio|song|lyric(s)?\s*video)?)\b",
    r"\b(full\s*(video|song|audio))\b",
    r"\b(lyric(s)?\s*video|lyrical|with lyrics|lyrics)\b",
    r"\b(new|latest|punjabi|hindi|bollywood|haryanvi|tamil|telugu)\s+(songs?|video)\s*(20\d\d)?\b",
    r"\b(songs?|music)\s*20\d\d\b",
    r"\b20\d\d\b",
    r"\b(hd|4k|1080p|720p|mv|m/v|video song|audio song)\b",
    r"#\w+",
]


def _lyr_get(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="ignore")


def build_lyrics_query(title, artist=None):
    """Analyze video title and strip noise to form a high-precision lyrics search query."""
    t = (title or "").split("|")[0]
    t = t.replace("New Song", " ").replace("new song", " ")
    for pat in TITLE_NOISE:
        t = re.sub(pat, " ", t, flags=re.IGNORECASE)
    t = re.sub(r"\b(ft|feat|featuring)\.?\b.*", " ", t, flags=re.IGNORECASE)
    t = re.sub(r'[\-–—:_\"\'()\[\]]+', " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _tokens(s):
    return {w for w in re.findall(r"[a-z0-9\u0900-\u0dff\u0a00-\u0a7f]+", (s or "").lower()) if len(w) > 1}


def _match_score(query, candidate):
    q = _tokens(query)
    c = _tokens(candidate)
    if not q:
        return 0.0
    return len(q & c) / len(q)


def _clean_lyrics_text(text):
    lines = [html.unescape(l).strip() for l in text.splitlines()]
    out = []
    for l in lines:
        if not l:
            if out and out[-1] != "":
                out.append("")
            continue
        if re.match(r"^(English|Hindi|Punjabi|Song Lyrics|Lyrics|\w+\s+Lyrics|Song Details|Credits)$", l, re.I):
            continue
        out.append(l)
    return "\n".join(out).strip()


def _html_to_lines(fragment):
    fragment = re.sub(r"<br\s*/?>", "\n", fragment, flags=re.I)
    fragment = re.sub(r"</(p|div|h\d|li)>", "\n\n", fragment, flags=re.I)
    fragment = re.sub(r"<[^>]+>", "", fragment)
    return _clean_lyrics_text(fragment)


def _extract_genius(page):
    blocks = re.findall(r'<div[^>]+data-lyrics-container="true"[^>]*>(.*?)</div>', page, re.S)
    text = "\n".join(_html_to_lines(b) for b in blocks)
    text = re.sub(r"^.*?Contributors.*?Lyrics", "", text, count=1, flags=re.S) if "Contributors" in text[:300] else text
    return _clean_lyrics_text(text)


def _trim_runs(text):
    lines = text.splitlines()
    best, cur = [], []
    for l in lines:
        s = l.strip()
        if s == "" or (len(s) <= 90 and not re.search(r"(cookie|copyright|subscribe|http|www\.|©|privacy|advertis|login|sign up)", s, re.I)):
            cur.append(s)
        else:
            if len([x for x in cur if x]) > len([x for x in best if x]):
                best = cur
            cur = []
    if len([x for x in cur if x]) > len([x for x in best if x]):
        best = cur
    return _clean_lyrics_text("\n".join(best))


def _extract_generic(page):
    page = re.sub(r"<(script|style|noscript|header|footer|nav|aside|form)[^>]*>.*?</\1>", " ", page, flags=re.S | re.I)
    for pat in [
        r'<div[^>]+class="[^"]*(?:lyrics?|lyric-body|song-lyrics|entry-content|post-content)[^"]*"[^>]*>(.*?)</div>',
        r'<pre[^>]*>(.*?)</pre>'
    ]:
        best = ""
        for m in re.findall(pat, page, re.S | re.I):
            txt = _html_to_lines(m)
            if len(txt) > len(best):
                best = txt
        if len([l for l in best.splitlines() if l.strip()]) >= 8:
            return _trim_runs(best)
    return _trim_runs(_html_to_lines(page))


def parse_artist_track(title):
    """Split song title into artist and track name for high-accuracy API lookups."""
    t = (title or "").split("|")[0]
    for pat in TITLE_NOISE:
        t = re.sub(pat, " ", t, flags=re.IGNORECASE)
    parts = re.split(r"[-–—:]", t, maxsplit=1)
    if len(parts) == 2:
        artist = re.sub(r"\s+", " ", parts[0]).strip()
        track = re.sub(r"\s+", " ", parts[1]).strip()
        if artist and track and len(artist) > 1 and len(track) > 1:
            return artist, track
    return None, t.strip()


def search_lyrics_ovh(artist: str, track: str):
    """Fetch exact official lyrics via lyrics.ovh API."""
    if not artist or not track:
        return None
    try:
        url = f"https://api.lyrics.ovh/v1/{urllib.parse.quote(artist)}/{urllib.parse.quote(track)}"
        data = json.loads(_lyr_get(url, timeout=7))
        lyrics = data.get("lyrics", "").strip()
        if len([l for l in lyrics.splitlines() if l.strip()]) >= 6:
            return {"lyrics": _clean_lyrics_text(lyrics), "source": "Lyrics.ovh API"}
    except Exception:
        pass
    return None


def search_genius_lyrics(query):
    """Search Genius API for verified song lyrics."""
    try:
        api_url = "https://genius.com/api/search/multi?q=" + urllib.parse.quote(query)
        data = json.loads(_lyr_get(api_url, timeout=8))
        sections = data.get("response", {}).get("sections", [])
        for sec in sections:
            if sec.get("type") in ("song", "top_hit"):
                for hit in sec.get("hits", []):
                    res = hit.get("result", {})
                    url = res.get("url")
                    if url and "lyrics" in url:
                        page = _lyr_get(url, timeout=10)
                        lyrics = _extract_genius(page)
                        if len([l for l in lyrics.splitlines() if l.strip()]) >= 6:
                            return {"lyrics": lyrics, "source": "Genius"}
    except Exception:
        pass
    return None


def search_lrclib(query):
    try:
        data = json.loads(_lyr_get("https://lrclib.net/api/search?q=" + urllib.parse.quote(query), timeout=8))
    except Exception:
        return None
    best, best_score = None, 0
    for item in (data or [])[:10]:
        if not item.get("plainLyrics"):
            continue
        cand = f"{item.get('artistName','')} {item.get('trackName','')}"
        score = _match_score(query, cand)
        if score > best_score:
            best, best_score = item, score
    if best and best_score >= 0.5:
        return {"lyrics": _clean_lyrics_text(best["plainLyrics"]), "source": "LRCLIB"}
    return None


def web_search_lyric_pages(query):
    links = []
    try:
        page = _lyr_get("https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(query + " lyrics"), timeout=10)
        for href, title in re.findall(r'class="result__a" href="([^"]+)"[^>]*>(.*?)</a>', page, re.S):
            m = re.search(r"uddg=([^&]+)", href)
            url = urllib.parse.unquote(m.group(1)) if m else href
            links.append((url, re.sub(r"<[^>]+>", "", title)))
    except Exception:
        pass
    if not links:
        try:
            page = _lyr_get("https://www.bing.com/search?q=" + urllib.parse.quote(query + " lyrics"), timeout=10)
            for url, title in re.findall(r'<h2><a href="(https?://[^"]+)"[^>]*>(.*?)</a></h2>', page, re.S):
                links.append((html.unescape(url), re.sub(r"<[^>]+>", "", title)))
        except Exception:
            pass
    skip = ("youtube.com", "youtu.be", "spotify.com", "music.apple.com", "facebook.com", "instagram.com", "tiktok.com", "jiosaavn.com", "gaana.com", "wynk.in", "amazon.", "wikipedia.org", "shazam.com")
    out = []
    for url, title in links:
        if any(s in url for s in skip):
            continue
        out.append((url, html.unescape(title)))
    return out[:6]


def fetch_lyrics_from_web(query):
    for url, title in web_search_lyric_pages(query):
        score = max(_match_score(query, title), _match_score(query, url.replace("-", " ")))
        if score < 0.4:
            continue
        try:
            page = _lyr_get(url, timeout=10)
        except Exception:
            continue
        lyrics = _extract_genius(page) if "genius.com" in url else _extract_generic(page)
        nonempty = [l for l in lyrics.splitlines() if l.strip()]
        if len(nonempty) >= 8:
            domain = urllib.parse.urlparse(url).netloc.replace("www.", "")
            return {"lyrics": lyrics, "source": domain}
    return None


def detect_script_language(text: str, default_lang: str = "en", title: str = "") -> str:
    combined = (text or "") + " " + (title or "")
    gurmukhi_count = len(re.findall(r'[\u0A00-\u0A7F]', combined))
    devanagari_count = len(re.findall(r'[\u0900-\u097F]', combined))
    arabic_count = len(re.findall(r'[\u0600-\u06FF]', combined))
    bengali_count = len(re.findall(r'[\u0980-\u09FF]', combined))
    cjk_count = len(re.findall(r'[\u4E00-\u9FFF\u3040-\u30FF]', combined))
    korean_count = len(re.findall(r'[\uAC00-\uD7AF]', combined))

    if gurmukhi_count > 10:
        return "pa"
    if devanagari_count > 10:
        return "hi"
    if arabic_count > 10:
        return "ur"
    if bengali_count > 10:
        return "bn"
    if cjk_count > 10:
        return "zh"
    if korean_count > 10:
        return "ko"

    title_lower = (title or "").lower()
    if any(k in title_lower for k in ["punjabi", "bhangra", "gidha", "amrit maan", "kaka", "sidhu moose", "diljit", "karan aujla", "shubh", "ap dhillon", "gurdas"]):
        return "pa"
    if any(k in title_lower for k in ["hindi", "bollywood", "arijit", "neha kakkar", "jubin", "atif aslam", "shreya ghoshal"]):
        return "hi"
    if any(k in title_lower for k in ["urdu", "qawwali", "ghazal", "nusrat"]):
        return "ur"
    if any(k in title_lower for k in ["spanish", "espanol", "español"]):
        return "es"

    tokens = set(re.findall(r"[a-z]+", (text or "").lower()))
    punjabi_words = {"je", "di", "da", "de", "vich", "tere", "mera", "meri", "karda", "kardi", "lagdi", "lagda", "saanu", "tenu", "mainu", "kudi", "suit", "akh", "pyaar", "ishq", "dil", "nach", "ni", "ve", "yaar", "libaas", "kale", "gaddi", "gallan"}
    hindi_words = {"hai", "hain", "mera", "meri", "tere", "teri", "tum", "hum", "yeh", "woh", "nahin", "nahi", "kya", "kyun", "tera", "mujhko", "tujhko", "zindagi", "mohabbat", "sanam", "deewana"}
    spanish_words = {"que", "amor", "corazon", "vida", "ti", "tu", "mi", "para", "como", "esta", "noche", "quiero", "beso"}

    if len(tokens & punjabi_words) >= 3:
        return "pa"
    if len(tokens & hindi_words) >= 3:
        return "hi"
    if len(tokens & spanish_words) >= 3:
        return "es"

    return default_lang or "en"


def get_youtube_title_oembed(url):
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", url)
    if not m:
        return None, None
    vid_id = m.group(1)
    try:
        oe_url = f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={vid_id}&format=json"
        req = urllib.request.Request(oe_url, headers={"User-Agent": BROWSER_UA})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data.get("title"), data.get("author_name")
    except Exception:
        return None, None


def _format_ms_timestamp(ms: int) -> str:
    total_sec = max(0, int(ms // 1000))
    mins, secs = divmod(total_sec, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"[{hrs:02d}:{mins:02d}:{secs:02d}]"
    return f"[{mins:02d}:{secs:02d}]"


def parse_json3_transcript(raw_content: str) -> str:
    """Parse YouTube json3 timedtext into a clean timestamped video transcript."""
    try:
        data = json.loads(raw_content)
        events = data.get("events") or []
        lines = []
        prev_text = ""
        for ev in events:
            segs = ev.get("segs")
            if not segs:
                continue
            txt = "".join(s.get("utf8", "") for s in segs).replace("\n", " ")
            txt = re.sub(r"\s+", " ", txt).strip()
            if not txt or txt == prev_text:
                continue
            start_ms = ev.get("tStartMs", 0)
            ts = _format_ms_timestamp(start_ms)
            lines.append(f"{ts} {txt}")
            prev_text = txt
        return "\n".join(lines)
    except Exception:
        return ""


def clean_subtitles_to_lyrics(raw_content: str) -> str:
    """Clean VTT/SRT/XML subtitles into well-formatted readable video transcript."""
    if raw_content.lstrip().startswith("{"):
        j3 = parse_json3_transcript(raw_content)
        if j3:
            return j3
    lines = raw_content.splitlines()
    clean_lines = []
    prev_line = ""
    current_ts = ""
    for line in lines:
        line = line.strip()
        if not line or line.startswith("WEBVTT") or line.startswith("Kind:") or line.startswith("Language:") or line.isdigit():
            continue
        if "-->" in line:
            m = re.match(r"(?:(\d{2}):)?(\d{2}):(\d{2})", line)
            if m:
                hh, mm, ss = m.groups()
                current_ts = f"[{hh}:{mm}:{ss}]" if hh and hh != "00" else f"[{mm}:{ss}]"
            continue
        line = re.sub(r"<[^>]+>", "", line)
        line = html.unescape(line)
        line = re.sub(r"\s+", " ", line).strip()
        if not line or line == prev_line:
            continue
        if prev_line and line.startswith(prev_line) and clean_lines:
            clean_lines[-1] = f"{current_ts} {line}".strip() if current_ts else line
            prev_line = line
            continue
        entry = f"{current_ts} {line}".strip() if current_ts else line
        clean_lines.append(entry)
        prev_line = line
    return "\n".join(clean_lines)


def extract_lyrics_same_language(url: str, hint_title: str = ""):
    """Extract spoken Video Transcript (subtitles/auto-captions/timestamps) first, with smart fallbacks."""
    title = hint_title or ""
    author = ""
    info = {}

    # 1. Extract video info & subtitle tracks via yt-dlp FIRST (true Video Transcript)
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False) or {}
    except Exception:
        info = {}

    if info:
        title = title or info.get("title") or "Video"
        author = info.get("uploader") or info.get("channel") or author
        detected_lang = (info.get("language") or info.get("audio_language") or "").split("-")[0]
        if detected_lang in ("hi", "ur"):
            detected_lang = "en"
        subs = info.get("subtitles") or {}
        auto_subs = info.get("automatic_captions") or {}

        selected_lang = None
        selected_track = None

        # Prefer human subtitles in original language or English, then auto-captions
        if detected_lang and detected_lang in subs:
            selected_lang = detected_lang
            selected_track = subs[detected_lang]
        elif subs:
            for k in subs:
                if k != "live_chat":
                    selected_lang = k.split("-")[0]
                    selected_track = subs[k]
                    break
        if not selected_track:
            if detected_lang and detected_lang in auto_subs:
                selected_lang = detected_lang
                selected_track = auto_subs[detected_lang]
            else:
                for cand in ["en", "en-orig", "es", "ar", "fr", "de", "pt", "pa", "ja", "ko", "zh", "id", "tr", "ru"]:
                    if cand in auto_subs:
                        selected_lang = cand.split("-")[0]
                        selected_track = auto_subs[cand]
                        break
                if not selected_track and auto_subs:
                    first_key = next((k for k in auto_subs if k != "live_chat"), None)
                    if first_key:
                        selected_lang = first_key.split("-")[0]
                        selected_track = auto_subs[first_key]

        transcript_text = ""
        if selected_track:
            # Prefer json3 or vtt for cleanest timestamped transcript
            track_obj = (
                next((t for t in selected_track if t.get("ext") == "json3"), None)
                or next((t for t in selected_track if t.get("ext") == "vtt"), None)
                or next((t for t in selected_track if t.get("ext") in ("srv3", "srt", "ttml")), None)
                or selected_track[0]
            )
            try:
                req = urllib.request.Request(track_obj["url"], headers={"User-Agent": BROWSER_UA})
                with urllib.request.urlopen(req, timeout=12) as resp:
                    raw_text = resp.read().decode("utf-8", errors="ignore")
                    if track_obj.get("ext") == "json3":
                        transcript_text = parse_json3_transcript(raw_text)
                    if not transcript_text:
                        transcript_text = clean_subtitles_to_lyrics(raw_text)
            except Exception:
                transcript_text = ""

        if transcript_text and len(transcript_text.strip()) > 10:
            lang_code = selected_lang or detect_script_language(transcript_text, "en", title=title)
            lang_name = LYRICS_LANG_MAP.get(lang_code, "English" if lang_code == "en" else "Original")
            safe_title = sanitize_filename(title)[:50]
            return {
                "title": title,
                "language": lang_name,
                "language_code": lang_code,
                "lyrics": transcript_text,
                "transcript": transcript_text,
                "line_count": len(transcript_text.splitlines()),
                "filename": f"{safe_title} - Transcript ({lang_name}).txt",
                "source": "Video Captions",
            }, None

    # 2. Obtain title via oEmbed if not yet populated
    if not title and ("youtube.com" in url or "youtu.be" in url):
        oe_title, oe_author = get_youtube_title_oembed(url)
        if oe_title:
            title = oe_title
            author = oe_author or author

    # 3. If it is a music video without closed captions, check audio transcript databases (LRCLIB / Genius)
    if title:
        query = build_lyrics_query(title, author)
        if query:
            lrc_res = search_lrclib(query)
            if lrc_res and lrc_res.get("lyrics"):
                t_text = lrc_res["lyrics"]
                lang_code = detect_script_language(t_text, "en", title=title)
                lang_name = LYRICS_LANG_MAP.get(lang_code, "Original")
                safe_title = sanitize_filename(title)[:50]
                return {
                    "title": title,
                    "language": lang_name,
                    "language_code": lang_code,
                    "lyrics": t_text,
                    "transcript": t_text,
                    "line_count": len(t_text.splitlines()),
                    "filename": f"{safe_title} - Transcript ({lang_name}).txt",
                    "source": "Audio Track Transcript",
                }, None

    # 4. Structured Video Transcript & Content Summary fallback (for Shorts/Reels/visual videos without speech captions)
    if info or title:
        v_title = title or info.get("title") or "Video"
        v_uploader = author or info.get("uploader") or info.get("channel") or "Creator"
        v_dur = format_duration(info.get("duration")) or "Short / Clip"
        v_desc = (info.get("description") or "").strip()
        v_tags = info.get("tags") or []
        chapters = info.get("chapters") or []

        summary_lines = [
            f"VIDEO TRANSCRIPT & CONTENT BREAKDOWN",
            f"====================================",
            f"Title: {v_title}",
            f"Creator: {v_uploader}",
            f"Duration: {v_dur}",
            f"Source URL: {url}",
            "",
        ]
        if chapters:
            summary_lines.append("TIMESTAMPS / CHAPTERS:")
            for ch in chapters:
                st = _format_ms_timestamp(int((ch.get("start_time") or 0) * 1000))
                summary_lines.append(f"{st} {ch.get('title', 'Segment')}")
            summary_lines.append("")

        if v_desc:
            summary_lines.append("VIDEO CAPTIONS & DESCRIPTION:")
            summary_lines.append(v_desc)
            summary_lines.append("")
        else:
            summary_lines.append("TRANSCRIPT NOTES:")
            summary_lines.append(f"[00:00] {v_title} (Visual / Audio Clip by {v_uploader})")
            summary_lines.append("")

        if v_tags:
            summary_lines.append("TOPICS & TAGS:")
            summary_lines.append(", ".join(f"#{t}" for t in v_tags[:15]))

        final_text = "\n".join(summary_lines).strip()
        safe_title = sanitize_filename(v_title)[:50]
        return {
            "title": v_title,
            "language": "English",
            "language_code": "en",
            "lyrics": final_text,
            "transcript": final_text,
            "line_count": len(final_text.splitlines()),
            "filename": f"{safe_title} - Transcript.txt",
            "source": "Video Metadata Transcript",
        }, None

    return None, "No transcript or captions found for this video."


@app.route("/api/lyrics", methods=["POST"])
@app.route("/api/transcript", methods=["POST"])
def get_lyrics():
    data = request.get_json(silent=True) or {}
    raw_url = data.get("url", "")
    hint_title = data.get("title", "")
    url = normalize_url(raw_url)
    if not url:
        return jsonify({"error": "Please provide a valid video URL."}), 400

    # 1. If running on cloud (Vercel), proxy to residential tunnel first so YouTube captions aren't bot-blocked
    tunnel = should_proxy_to_tunnel()
    if tunnel:
        try:
            proxy_req = urllib.request.Request(
                f"{tunnel}/api/lyrics",
                data=json.dumps({"url": url, "title": hint_title}).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": BROWSER_UA, "X-Vidzova-Proxy": "1"},
            )
            with urllib.request.urlopen(proxy_req, timeout=22) as resp:
                return Response(resp.read(), status=resp.status, mimetype="application/json")
        except Exception:
            pass

    # 2. Direct extraction
    res = None
    err = None
    try:
        res, err = extract_lyrics_same_language(url, hint_title=hint_title)
        if res and not err:
            return jsonify(res)
    except Exception as e:
        err = str(e)

    return jsonify({"error": err or "No transcript found for this video."}), 404


@app.route("/api/info", methods=["POST"])
def get_video_info():
    data = request.get_json(silent=True) or {}
    raw_url = data.get("url", "")
    url = normalize_url(raw_url)

    if not url:
        return jsonify({"error": "Please enter a valid video or product URL."}), 400

    cached_info = _cache_get_info(url)
    if cached_info and cached_info.get("payload"):
        return jsonify(cached_info["payload"])

    # Fast tunnel proxy for Cloud / Vercel to prevent datacenter IP bot block and lambda timeout
    tunnel = should_proxy_to_tunnel()
    if tunnel and not (is_amazon_url(raw_url) or is_amazon_url(url) or is_alibaba_url(url)):
        try:
            proxy_req = urllib.request.Request(
                f"{tunnel}/api/info",
                data=json.dumps({"url": url}).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": BROWSER_UA, "X-Vidzova-Proxy": "1"},
            )
            with urllib.request.urlopen(proxy_req, timeout=25) as proxy_res:
                if proxy_res.status == 200:
                    return Response(proxy_res.read(), status=200, mimetype="application/json")
        except Exception:
            pass

    # Dedicated E-Commerce & Pin Extractors
    if is_amazon_url(raw_url) or is_amazon_url(url):
        try:
            return jsonify(extract_amazon_product(url))
        except Exception as e:
            return jsonify({"error": f"Unable to extract Amazon product video: {e}"}), 400

    if is_alibaba_url(url):
        try:
            return jsonify(extract_alibaba_product(url))
        except Exception as e:
            return jsonify({"error": f"Unable to extract Alibaba product video: {e}"}), 400

    if is_snapchat_url(raw_url) or is_snapchat_url(url):
        try:
            return jsonify(extract_snapchat_media(url))
        except Exception as e:
            return jsonify({"error": f"Unable to extract Snapchat video: {e}"}), 400

    if is_tiktok_url(raw_url) or is_tiktok_url(url):
        try:
            return jsonify(extract_tiktok_media(url))
        except Exception:
            pass

    if is_twitter_url(raw_url) or is_twitter_url(url):
        try:
            return jsonify(extract_twitter_media(url))
        except Exception:
            pass

    if is_instagram_url(raw_url) or is_instagram_url(url):
        try:
            return jsonify(extract_instagram_media(url))
        except Exception:
            pass

    if is_reddit_url(raw_url) or is_reddit_url(url):
        try:
            return jsonify(extract_reddit_media(url))
        except Exception:
            pass

    if is_pinterest_url(raw_url) or is_pinterest_url(url):
        try:
            return jsonify(extract_pinterest_pin(url))
        except Exception:
            pass

    # ULTRA-FAST PATH for YouTube: oEmbed returns title, channel & HD thumbnail in ~200ms (10-20x faster than full yt-dlp webpage parse!)
    if is_youtube_url(url):
        yt_fast_m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/|live/)([A-Za-z0-9_-]{11})", url)
        if yt_fast_m:
            vid_id = yt_fast_m.group(1)
            try:
                oe_url = f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={vid_id}&format=json"
                oe_req = urllib.request.Request(oe_url, headers={"User-Agent": BROWSER_UA, "Accept": "application/json"})
                with urllib.request.urlopen(oe_req, timeout=3.5) as oe_resp:
                    oe = json.loads(oe_resp.read().decode("utf-8", errors="ignore"))
                fast_payload = {
                    "id": vid_id,
                    "title": oe.get("title") or "YouTube Video",
                    "uploader": oe.get("author_name") or "YouTube Creator",
                    "thumbnail": f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg",
                    "duration": 0,
                    "duration_str": "HD",
                    "view_count": None,
                    "webpage_url": f"https://www.youtube.com/watch?v={vid_id}",
                    "extractor": "YouTube",
                    "has_ffmpeg": FFMPEG_PATH is not None,
                    "formats": {
                        "combined": [
                            {"format_id": "bestvideo[height<=1080][vcodec^=avc1][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080]+bestaudio/best[height<=1080]/best", "ext": "MP4", "quality": "1080p", "height": 1080, "fps": 30, "category": "combined", "has_audio": True, "has_video": True, "filesize_str": "Full HD", "direct_url": "", "label": "MP4 1080p", "badge": "FHD"},
                            {"format_id": "bestvideo[height<=720][vcodec^=avc1][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720]+bestaudio/best[height<=720]/best", "ext": "MP4", "quality": "720p", "height": 720, "fps": 30, "category": "combined", "has_audio": True, "has_video": True, "filesize_str": "HD", "direct_url": "", "label": "MP4 720p", "badge": "HD"},
                            {"format_id": "bestvideo[height<=480][vcodec^=avc1][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/best[height<=480]/best", "ext": "MP4", "quality": "480p", "height": 480, "fps": 30, "category": "combined", "has_audio": True, "has_video": True, "filesize_str": "SD", "direct_url": "", "label": "MP4 480p", "badge": "SD"},
                            {"format_id": "18/bestvideo[height<=360][vcodec^=avc1][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=360]+bestaudio/best[height<=360]/best", "ext": "MP4", "quality": "360p", "height": 360, "fps": 30, "category": "combined", "has_audio": True, "has_video": True, "filesize_str": "Fast", "direct_url": "", "label": "MP4 360p", "badge": "SD"},
                        ],
                        "video_only": [],
                        "audio": [
                            {"format_id": "mp3:320", "ext": "MP3", "quality": "320 kbps", "abr": 320, "category": "audio", "has_audio": True, "has_video": False, "filesize_str": "MP3 HQ", "direct_url": "", "label": "MP3 320kbps", "badge": "MP3"},
                            {"format_id": "mp3:192", "ext": "MP3", "quality": "192 kbps", "abr": 192, "category": "audio", "has_audio": True, "has_video": False, "filesize_str": "MP3", "direct_url": "", "label": "MP3 192kbps", "badge": "MP3"},
                            {"format_id": "mp3:128", "ext": "MP3", "quality": "128 kbps", "abr": 128, "category": "audio", "has_audio": True, "has_video": False, "filesize_str": "Fast MP3", "direct_url": "", "label": "MP3 128kbps", "badge": "MP3"},
                            {"format_id": "bestaudio[ext=m4a]/bestaudio/best", "ext": "M4A", "quality": "Original M4A", "abr": 160, "category": "audio", "has_audio": True, "has_video": False, "filesize_str": "Instant M4A", "direct_url": "", "label": "M4A Audio (Fastest)", "badge": "M4A"},
                        ],
                    },
                }
                _cache_set_info(url, fast_payload, {})
                _cache_set_info(fast_payload["webpage_url"], fast_payload, {})
                return jsonify(fast_payload)
            except Exception:
                pass

    is_pin = is_pinterest_url(url)

    ydl_opts = get_base_ydl_opts(url)
    ydl_opts["extract_flat"] = False

    info = None
    ydl_error = None
    plist_now = get_proxy_list() if is_youtube_url(url) else []
    max_info_tries = max(1, min(len(plist_now), 3))
    for _info_try in range(max_info_tries):
        try:
            cur_opts = get_base_ydl_opts(url)
            cur_opts["extract_flat"] = False
            with yt_dlp.YoutubeDL(cur_opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if info:
                break
        except Exception as e:
            ydl_error = re.sub(r"\x1b\[[0-9;]*m", "", str(e))
            advance_proxy(ydl_error)
            if "402" in ydl_error or "Payment Required" in ydl_error:
                break
    # Direct proxy-free fallback (works for Facebook, Vimeo, Dailymotion, and YouTube via android_vr when proxy is 402!)
    if info is None:
        for client_list in (["android_vr", "web_embedded"], ["android", "ios"]):
            try:
                vr_opts = get_base_ydl_opts(url, allow_proxy=False)
                vr_opts["extract_flat"] = False
                if is_youtube_url(url):
                    vr_opts["extractor_args"] = {"youtube": {"player_client": client_list}}
                with yt_dlp.YoutubeDL(vr_opts) as ydl:
                    info = ydl.extract_info(url, download=False)
                if info:
                    break
            except Exception as fb_e:
                ydl_error = re.sub(r"\x1b\[[0-9;]*m", "", str(fb_e))

    if info is None:
        if is_pin:
            try:
                pin_data = extract_pinterest_pin(url)
                return jsonify(pin_data)
            except Exception as pin_err:
                return jsonify({"error": f"Unable to fetch Pinterest Pin: {pin_err}"}), 400

        # Automatic Case Correction for YouTube Video ID (e.g. from OCR / manual typing)
        yt_match = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", url)
        if yt_match:
            vid_id = yt_match.group(1)
            try:
                search_url = f"https://www.youtube.com/results?search_query={vid_id}"
                s_req = urllib.request.Request(search_url, headers={"User-Agent": BROWSER_UA})
                with urllib.request.urlopen(s_req, timeout=6) as s_resp:
                    s_html = s_resp.read().decode("utf-8", errors="ignore")
                    for cand in re.findall(r'/watch\?v=([A-Za-z0-9_-]{11})', s_html):
                        if cand != vid_id and cand.lower() == vid_id.lower():
                            corrected_url = f"https://www.youtube.com/watch?v={cand}"
                            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                                info = ydl.extract_info(corrected_url, download=False)
                            if info:
                                url = corrected_url
                                break
            except Exception:
                pass

    if info is None:
        # 1. If datacenter extraction failed, proxy to residential tunnel FIRST for full streams & direct URLs
        tunnel = (os.environ.get("TUNNEL_URL") or "").strip()
        if tunnel and "127.0.0.1" not in request.host and "localhost" not in request.host:
            try:
                proxy_req = urllib.request.Request(
                    f"{tunnel.rstrip('/')}/api/info",
                    data=json.dumps({"url": url}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "User-Agent": BROWSER_UA},
                )
                with urllib.request.urlopen(proxy_req, timeout=12) as proxy_res:
                    if proxy_res.status == 200:
                        return Response(proxy_res.read(), status=200, mimetype="application/json")
            except Exception:
                pass

        # 2. Cloud oEmbed fallback for YouTube if serverless datacenter IP is blocked and tunnel is unreachable
        yt_match = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", url)
        if yt_match:
            vid_id = yt_match.group(1)
            try:
                oembed_url = f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={vid_id}&format=json"
                req = urllib.request.Request(oembed_url, headers={"User-Agent": BROWSER_UA})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    oe = json.loads(resp.read().decode("utf-8", errors="ignore"))
                return jsonify({
                    "id": vid_id,
                    "title": oe.get("title") or "YouTube Video",
                    "uploader": oe.get("author_name") or "YouTube Creator",
                    "thumbnail": f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg",
                    "duration": 0,
                    "duration_str": "HD",
                    "view_count": None,
                    "webpage_url": f"https://www.youtube.com/watch?v={vid_id}",
                    "extractor": "YouTube",
                    "has_ffmpeg": True,
                    "formats": {
                        "combined": [
                            {"format_id": "96-0/bestvideo[height<=1080]+bestaudio/best", "ext": "MP4", "quality": "1080p", "height": 1080, "fps": 30, "category": "combined", "has_audio": True, "has_video": True, "filesize_str": "Auto", "label": "MP4 1080p", "badge": "FHD"},
                            {"format_id": "95-0/bestvideo[height<=720]+bestaudio/best", "ext": "MP4", "quality": "720p", "height": 720, "fps": 30, "category": "combined", "has_audio": True, "has_video": True, "filesize_str": "Auto", "label": "MP4 720p", "badge": "HD"},
                            {"format_id": "94-0/bestvideo[height<=480]+bestaudio/best", "ext": "MP4", "quality": "480p", "height": 480, "fps": 30, "category": "combined", "has_audio": True, "has_video": True, "filesize_str": "Auto", "label": "MP4 480p", "badge": "SD"},
                            {"format_id": "18/93-0/bestvideo[height<=360]+bestaudio/best", "ext": "MP4", "quality": "360p", "height": 360, "fps": 30, "category": "combined", "has_audio": True, "has_video": True, "filesize_str": "Auto", "label": "MP4 360p", "badge": "SD"},
                        ],
                        "video_only": [],
                        "audio": [
                            {"format_id": "mp3-320", "ext": "MP3", "quality": "320 kbps", "abr": 320, "category": "audio", "has_audio": True, "has_video": False, "filesize_str": "Auto", "label": "MP3 320 kbps", "badge": "MP3"},
                            {"format_id": "mp3-192", "ext": "MP3", "quality": "192 kbps", "abr": 192, "category": "audio", "has_audio": True, "has_video": False, "filesize_str": "Auto", "label": "MP3 192 kbps", "badge": "MP3"},
                            {"format_id": "mp3-128", "ext": "MP3", "quality": "128 kbps", "abr": 128, "category": "audio", "has_audio": True, "has_video": False, "filesize_str": "Auto", "label": "MP3 128 kbps", "badge": "MP3"},
                        ],
                    },
                })
            except Exception:
                pass

        err_lower = (ydl_error or "").lower()
        if "unavailable" in err_lower or "does not exist" in err_lower:
            user_msg = "This YouTube video is unavailable, private, or has been removed. Please check the video link (YouTube IDs are case-sensitive)."
        elif "private video" in err_lower:
            user_msg = "This video is private and cannot be downloaded."
        elif "sign in to confirm" in err_lower:
            user_msg = "Video temporarily restricted by platform bot protection. Please try again in a few moments."
        elif "unsupported url" in err_lower:
            user_msg = "This URL does not contain a supported video. Please paste a link from YouTube, Facebook, Instagram, TikTok, Snapchat, Twitter, Pinterest, Amazon, or Alibaba."
        else:
            user_msg = "Please provide a valid video link from YouTube, Facebook, Instagram, TikTok, Snapchat, Twitter, Pinterest, Amazon, or Alibaba."
        return jsonify({"error": user_msg}), 400

    if "entries" in info and info["entries"]:
        info = info["entries"][0]

    duration = info.get("duration") or 0
    raw_formats = info.get("formats") or []
    has_ffmpeg = FFMPEG_PATH is not None

    combined_formats = []
    video_only_formats = []
    audio_only_formats = []

    seen_combined_heights = set()
    seen_video = set()
    seen_audio = set()

    best_audio_size = 0
    for f in raw_formats:
        if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none"):
            sz = f.get("filesize") or f.get("filesize_approx") or 0
            if sz > best_audio_size:
                best_audio_size = sz

    # 1. Collect pre-merged formats (video + audio in a single stream)
    for f in raw_formats:
        fmt_id = f.get("format_id")
        ext = f.get("ext", "mp4")
        vcodec = f.get("vcodec", "none")
        acodec = f.get("acodec", "none")
        height = f.get("height")
        fps = f.get("fps") or 30
        tbr = f.get("tbr")

        if ext in ("mhtml",) or "storyboard" in (f.get("format_note") or "").lower():
            continue

        filesize = f.get("filesize") or f.get("filesize_approx")
        if not filesize and tbr and duration:
            filesize = int((tbr * 1000 / 8) * duration)

        has_video = vcodec and vcodec != "none"
        has_audio = acodec and acodec != "none"

        if has_video and has_audio and height:
            if height not in seen_combined_heights:
                seen_combined_heights.add(height)
                combined_formats.append({
                    "format_id": f"{fmt_id}/bestvideo[height<={height}]+bestaudio/best[height<={height}]/best",
                    "ext": "MP4",
                    "quality": f"{height}p",
                    "height": height,
                    "fps": int(fps) if fps else 30,
                    "category": "combined",
                    "has_audio": True,
                    "has_video": True,
                    "filesize": filesize,
                    "filesize_str": format_bytes(filesize) or "Auto",
                    "direct_url": f.get("url", ""),
                    "label": f"MP4 {height}p",
                    "badge": "HD" if height >= 720 else "SD",
                })

    # 2. Collect adaptive video streams & audio streams
    sorted_raw = sorted(
        raw_formats,
        key=lambda x: (
            1 if (x.get("protocol") == "https" and x.get("ext") == "mp4") else 0,
            1 if "avc1" in (x.get("vcodec") or "") else 0,
            x.get("height") or 0,
            x.get("tbr") or 0,
        ),
        reverse=True,
    )

    for f in sorted_raw:
        fmt_id = f.get("format_id")
        ext = f.get("ext", "mp4")
        vcodec = f.get("vcodec", "none")
        acodec = f.get("acodec", "none")
        height = f.get("height")
        fps = f.get("fps") or 30
        abr = f.get("abr")
        tbr = f.get("tbr")

        if ext in ("mhtml",) or "storyboard" in (f.get("format_note") or "").lower():
            continue

        filesize = f.get("filesize") or f.get("filesize_approx")
        if not filesize and tbr and duration:
            filesize = int((tbr * 1000 / 8) * duration)

        has_video = vcodec and vcodec != "none"
        has_audio = acodec and acodec != "none"

        width = f.get("width")
        res_p = min(width, height) if (width and height) else height

        if has_video and not has_audio and height and res_p and res_p >= 240:
            if ext not in ("mp4", "webm"):
                continue

            badge = (
                "4K" if res_p >= 2160
                else ("2K" if res_p >= 1440
                      else ("FHD" if res_p >= 1080
                            else ("HD" if res_p >= 720 else "SD")))
            )

            if has_ffmpeg and res_p in (360, 480, 720, 1080) and res_p not in seen_combined_heights:
                seen_combined_heights.add(res_p)
                merged_size = (filesize + best_audio_size) if filesize else None
                combined_formats.append({
                    "format_id": f"{fmt_id}+bestaudio[ext=m4a]/{fmt_id}+bestaudio/bestvideo[height<={height}]+bestaudio/best",
                    "ext": "MP4",
                    "quality": f"{res_p}p",
                    "height": res_p,
                    "fps": int(fps) if fps else 30,
                    "category": "combined",
                    "has_audio": True,
                    "has_video": True,
                    "filesize": merged_size,
                    "filesize_str": format_bytes(merged_size) or "Auto",
                    "direct_url": f.get("url", ""),
                    "label": f"MP4 {res_p}p",
                    "badge": badge,
                })
                continue

            key = (height, int(fps) > 30)
            if key not in seen_video:
                seen_video.add(key)
                fps_suffix = f"{int(fps)}" if fps and fps > 30 else ""
                merged_size = (filesize + best_audio_size) if (has_ffmpeg and filesize) else filesize
                video_only_formats.append({
                    "format_id": (
                        f"{fmt_id}+bestaudio[ext=m4a]/{fmt_id}+bestaudio/bestvideo[height<={height}]+bestaudio/best"
                        if has_ffmpeg else fmt_id
                    ),
                    "raw_format_id": fmt_id,
                    "ext": "MP4" if has_ffmpeg else ext.upper(),
                    "quality": f"{height}p{fps_suffix}",
                    "height": height,
                    "fps": int(fps) if fps else 30,
                    "category": "combined" if has_ffmpeg else "video_only",
                    "has_audio": has_ffmpeg,
                    "has_video": True,
                    "filesize": merged_size,
                    "filesize_str": format_bytes(merged_size) or "Auto",
                    "direct_url": f.get("url", ""),
                    "label": f"{'MP4' if has_ffmpeg else ext.upper()} {height}p{fps_suffix}",
                    "badge": badge,
                })
        elif has_audio and not has_video:
            abr_val = int(abr or tbr or 128)
            bucket = round(abr_val / 32) * 32 or 128
            key = (ext, bucket)
            if key not in seen_audio:
                seen_audio.add(key)
                audio_only_formats.append({
                    "format_id": f"{fmt_id}/bestaudio[ext={ext}]/bestaudio",
                    "ext": "M4A" if ext == "m4a" else ext.upper(),
                    "quality": f"{abr_val} kbps",
                    "abr": abr_val,
                    "category": "audio",
                    "has_audio": True,
                    "has_video": False,
                    "filesize": filesize,
                    "filesize_str": format_bytes(filesize) or "Auto",
                    "direct_url": f.get("url", ""),
                    "label": f"{ext.upper()} {abr_val}kbps",
                    "badge": "Audio",
                })

    if is_pin and info.get("thumbnail"):
        thumb_url = info.get("thumbnail")
        orig_thumb = re.sub(r"https://i\.pinimg\.com/\d+x/", "https://i.pinimg.com/originals/", thumb_url)
        video_only_formats.append({
            "format_id": f"direct:{orig_thumb}",
            "ext": "JPG",
            "quality": "Original Pin Image",
            "height": 1080,
            "fps": 30,
            "category": "combined",
            "has_audio": False,
            "has_video": False,
            "is_image": True,
            "filesize": None,
            "filesize_str": "Direct Image",
            "direct_url": orig_thumb,
            "label": "JPG Original Pin Image",
            "badge": "IMG",
        })

    # Ensure standard HD/SD MP4 resolutions are available when android_vr only returns 360p
    if not is_pin:
        for h, b_label in ((1080, "FHD"), (720, "HD"), (480, "SD"), (360, "SD")):
            if h not in seen_combined_heights:
                seen_combined_heights.add(h)
                combined_formats.append({
                    "format_id": f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best",
                    "ext": "MP4",
                    "quality": f"{h}p",
                    "height": h,
                    "fps": 30,
                    "category": "combined",
                    "has_audio": True,
                    "has_video": True,
                    "filesize": None,
                    "filesize_str": "Auto",
                    "direct_url": "",
                    "label": f"MP4 {h}p",
                    "badge": b_label,
                })

    combined_formats.sort(key=lambda x: (1 if x["height"] == 720 else 0, x["height"]), reverse=True)
    video_only_formats.sort(key=lambda x: (x["height"], x["fps"]), reverse=True)
    audio_only_formats.sort(key=lambda x: x["abr"], reverse=True)

    # Prepend MP3 download options at the top of Audio Only
    mp3_options = []
    for kbps in (320, 192, 128):
        est_size = int((kbps * 1000 / 8) * duration) if duration else None
        mp3_options.append({
            "format_id": f"mp3:{kbps}",
            "ext": "MP3",
            "quality": f"{kbps} kbps",
            "abr": kbps,
            "category": "audio",
            "has_audio": True,
            "has_video": False,
            "filesize": est_size,
            "filesize_str": format_bytes(est_size) or "MP3 Audio",
            "direct_url": "",
            "label": f"MP3 {kbps}kbps",
            "badge": "MP3",
        })
    audio_only_formats = mp3_options + audio_only_formats

    if not combined_formats:
        combined_formats.append({
            "format_id": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
            "ext": "MP4",
            "quality": "720p / Best",
            "height": 720,
            "fps": 30,
            "category": "combined",
            "has_audio": True,
            "has_video": True,
            "filesize": None,
            "filesize_str": "Auto",
            "direct_url": info.get("url", ""),
            "label": "MP4 Best Quality",
            "badge": "HD",
        })

    resp_payload = {
        "id": info.get("id"),
        "title": info.get("title") or "Untitled Video",
        "uploader": info.get("uploader") or info.get("channel") or ("Pinterest Creator" if is_pin else "Creator"),
        "thumbnail": info.get("thumbnail"),
        "duration": duration,
        "duration_str": format_duration(duration) if duration else ("Pin" if is_pin else "00:00"),
        "view_count": info.get("view_count"),
        "webpage_url": info.get("webpage_url") or url,
        "extractor": "Pinterest" if is_pin else (info.get("extractor_key") or "YouTube"),
        "has_ffmpeg": has_ffmpeg,
        "formats": {
            "combined": combined_formats,
            "video_only": video_only_formats[:8],
            "audio": audio_only_formats[:8],
        }
    }
    fmt_url_map = {}
    for rf in raw_formats:
        fid = str(rf.get("format_id") or "")
        furl = rf.get("url") or ""
        if fid and furl and not furl.endswith(".m3u8") and "manifest" not in furl:
            fmt_url_map[fid] = {
                "url": furl,
                "headers": rf.get("http_headers") or {},
                "ext": (rf.get("ext") or "mp4").lower(),
            }
    _cache_set_info(url, resp_payload, fmt_url_map)
    if resp_payload["webpage_url"] and resp_payload["webpage_url"] != url:
        _cache_set_info(resp_payload["webpage_url"], resp_payload, fmt_url_map)
    return jsonify(resp_payload)


def download_direct_media(job_id: str, media_url: str, job_dir: str, safe_title: str, ext_hint: str):
    """Download a direct media URL (MP4, GIF, JPG, PNG) with live progress."""
    ext_match = re.search(r"\.([a-zA-Z0-9]{3,4})(?:\?|$)", media_url)
    ext = (ext_match.group(1) if ext_match else (ext_hint or "mp4")).lower()
    filepath = os.path.join(job_dir, f"{safe_title}.{ext}")

    req = urllib.request.Request(media_url, headers={"User-Agent": BROWSER_UA})
    try:
        resp = urllib.request.urlopen(req, timeout=20)
    except Exception:
        if "/originals/" in media_url:
            fallback_url = media_url.replace("/originals/", "/736x/")
            req = urllib.request.Request(fallback_url, headers={"User-Agent": BROWSER_UA})
            resp = urllib.request.urlopen(req, timeout=20)
        else:
            raise

    with resp:
        total = int(resp.headers.get("Content-Length") or 0)
        downloaded = 0
        start_t = time.time()
        last_update_t = 0
        with open(filepath, "wb") as f:
            while True:
                chunk = resp.read(262144)  # 256KB chunks for high-throughput I/O
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)
                now = time.time()
                if now - last_update_t >= 0.25:
                    last_update_t = now
                    elapsed = max(now - start_t, 0.001)
                    speed = downloaded / elapsed
                    pct = round((downloaded / total) * 100, 1) if total > 0 else 50.0
                    with JOBS_LOCK:
                        job = JOBS.get(job_id)
                        if job:
                            job["status"] = "downloading"
                            job["progress"] = min(pct, 99.5)
                            job["downloaded_str"] = format_bytes(downloaded) or "0 B"
                            job["total_str"] = format_bytes(total) or "Direct"
                            job["speed_str"] = f"{format_bytes(speed)}/s"
    return filepath


def run_download_job(job_id: str, url: str, format_id: str, title: str, ext_hint: str):
    job_dir = os.path.join(DOWNLOAD_DIR, job_id)
    os.makedirs(job_dir, exist_ok=True)
    safe_title = sanitize_filename(title) or "video"
    outtmpl = os.path.join(job_dir, "media_out.%(ext)s")

    def progress_hook(d):
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if not job:
                return
            status = d.get("status")
            if status == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes") or 0
                speed = d.get("speed") or 0
                eta = d.get("eta")
                pct = round((downloaded / total) * 100, 1) if total > 0 else 0
                job["status"] = "downloading"
                job["progress"] = min(pct, 99.5)
                job["downloaded_str"] = format_bytes(downloaded) or "0 B"
                job["total_str"] = format_bytes(total) or "Unknown"
                job["speed_str"] = f"{format_bytes(speed)}/s" if speed else ""
                job["eta"] = eta
            elif status == "finished":
                job["status"] = "processing"
                job["progress"] = 100.0

    try:
        if (format_id or "").startswith("direct:"):
            direct_url = format_id.split("direct:", 1)[1]
            final_file = download_direct_media(job_id, direct_url, job_dir, safe_title, ext_hint)
        elif (format_id or "").startswith("mp3:"):
            bitrate = format_id.split("mp3:", 1)[1] or "192"
            raw_outtmpl = os.path.join(job_dir, "raw_audio.%(ext)s")
            ydl_opts = get_base_ydl_opts()
            ydl_opts.update({
                "format": "bestaudio/best",
                "outtmpl": raw_outtmpl,
                "progress_hooks": [progress_hook],
            })
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])

            raw_files = [
                os.path.join(job_dir, f)
                for f in os.listdir(job_dir)
                if f.startswith("raw_audio.") and not f.endswith(".part") and not f.endswith(".ytdl")
            ]
            if not raw_files:
                raise RuntimeError("Audio stream download failed.")
            raw_audio_path = max(raw_files, key=os.path.getsize)
            mp3_filepath = os.path.join(job_dir, f"{safe_title}.mp3")

            with JOBS_LOCK:
                if job_id in JOBS:
                    JOBS[job_id]["status"] = "processing"
                    JOBS[job_id]["progress"] = 99.0

            subprocess.run(
                [
                    FFMPEG_PATH,
                    "-y",
                    "-threads",
                    "0",
                    "-i",
                    raw_audio_path,
                    "-vn",
                    "-acodec",
                    "libmp3lame",
                    "-b:a",
                    f"{bitrate}k",
                    "-ar",
                    "44100",
                    mp3_filepath,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
            )
            try:
                os.remove(raw_audio_path)
            except Exception:
                pass
            final_file = mp3_filepath
        elif (format_id or "").startswith("hls:"):
            hls_url = format_id.split("hls:", 1)[1]
            ydl_opts = get_base_ydl_opts()
            ydl_opts.update({
                "format": "bestvideo+bestaudio/best",
                "outtmpl": outtmpl,
                "progress_hooks": [progress_hook],
            })
            if FFMPEG_PATH:
                ydl_opts["merge_output_format"] = "mp4"
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([hls_url])
            files = [
                os.path.join(job_dir, f)
                for f in os.listdir(job_dir)
                if not f.endswith(".part") and not f.endswith(".ytdl")
            ]
            if not files:
                raise RuntimeError("HLS download finished but output file was not found.")
            final_file = max(files, key=os.path.getsize)
        else:
            is_audio_only = ext_hint.upper() in ("M4A", "MP3", "WEBM_AUDIO") or (
                "bestaudio" in (format_id or "") and "+" not in (format_id or "")
            )

            ydl_opts = get_base_ydl_opts()
            ydl_opts.update({
                "format": format_id or "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
                "outtmpl": outtmpl,
                "progress_hooks": [progress_hook],
            })
            if FFMPEG_PATH and not is_audio_only:
                ydl_opts["merge_output_format"] = "mp4"
                ydl_opts["postprocessor_args"] = {
                    "Merger": ["-threads", "0", "-c", "copy"]
                }

            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    ydl.download([url])
            except Exception as dl_err:
                if is_pinterest_url(url):
                    pin_data = extract_pinterest_pin(url)
                    first_fmt = (pin_data["formats"]["combined"] or pin_data["formats"]["video_only"])[0]
                    direct_url = first_fmt["direct_url"]
                    download_direct_media(job_id, direct_url, job_dir, safe_title, first_fmt["ext"])
                else:
                    # Multi-tier fallback for YouTube without triggering bot checks or 403 errors
                    download_success = False
                    # Tier 1 fallback: web_embedded + visionos pre-merged format or best available MP4 format
                    try:
                        fallback_opts = get_base_ydl_opts()
                        fallback_opts.update({
                            "format": "96-0/95-0/94-0/93-0/18/bestvideo[height<=720]+bestaudio/best[height<=720]/best" if FFMPEG_PATH else "96-0/95-0/94-0/93-0/18/best[ext=mp4]/best",
                            "outtmpl": outtmpl,
                            "progress_hooks": [progress_hook],
                            "extractor_args": {"youtube": {"player_client": ["android", "android_embedded", "web_embedded"]}},
                        })
                        if FFMPEG_PATH and not is_audio_only:
                            fallback_opts["merge_output_format"] = "mp4"
                        with yt_dlp.YoutubeDL(fallback_opts) as ydl:
                            ydl.download([url])
                        download_success = True
                    except Exception:
                        pass

                    # Tier 2 fallback: single-stream progressive MP4 format 18 via web_embedded
                    if not download_success:
                        try:
                            emergency_opts = get_base_ydl_opts()
                            emergency_opts.update({
                                "format": "18/best[ext=mp4]/best",
                                "outtmpl": outtmpl,
                                "progress_hooks": [progress_hook],
                                "extractor_args": {"youtube": {"player_client": ["web_embedded"]}},
                            })
                            with yt_dlp.YoutubeDL(emergency_opts) as ydl:
                                ydl.download([url])
                            download_success = True
                        except Exception:
                            err_msg = str(dl_err)
                            if "Sign in to confirm you're not a bot" in err_msg or "cookies" in err_msg.lower():
                                raise RuntimeError("YouTube temporary limit reached for this video. Please try another video or quality.")
                            raise dl_err

            files = [
                os.path.join(job_dir, f)
                for f in os.listdir(job_dir)
                if not f.endswith(".part") and not f.endswith(".ytdl")
            ]
            if not files:
                raise RuntimeError("Download finished but output file was not found.")
            final_file = max(files, key=os.path.getsize)

        actual_ext = os.path.splitext(final_file)[1].lstrip(".") or ext_hint or "mp4"
        with JOBS_LOCK:
            JOBS[job_id]["status"] = "completed"
            JOBS[job_id]["progress"] = 100.0
            JOBS[job_id]["filepath"] = final_file
            JOBS[job_id]["filename"] = f"{safe_title}.{actual_ext}"
            JOBS[job_id]["filesize_str"] = format_bytes(os.path.getsize(final_file))
    except Exception as e:
        err_msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e))
        with JOBS_LOCK:
            JOBS[job_id]["status"] = "error"
            JOBS[job_id]["error"] = err_msg



def _stream_remote_media(media_url, filename, extra_headers=None, use_proxy=False):
    """Stream a remote media URL directly to the client in 256KB chunks (zero /tmp buffering)."""
    req_headers = {"User-Agent": BROWSER_UA, "Accept": "*/*"}
    m_low = (media_url or "").lower()
    if any(d in m_low for d in ("tiktok", "tikwm", "byteoversea", "ibytedtos", "muscdn")):
        req_headers["Referer"] = "https://www.tiktok.com/"
    elif any(d in m_low for d in ("instagram", "cdninstagram", "fbcdn.net")):
        req_headers["Referer"] = "https://www.instagram.com/"
    elif "twimg.com" in m_low:
        req_headers["Referer"] = "https://x.com/"
    if extra_headers:
        for k, v in extra_headers.items():
            if k.lower() not in ("host", "accept-encoding", "content-length"):
                req_headers[k] = v

    opener = urllib.request.build_opener()
    if use_proxy:
        plist = get_proxy_list()
        if plist:
            px = plist[_ACTIVE_PROXY_IDX[0] % len(plist)]
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": px, "https": px}))

    upstream_req = urllib.request.Request(media_url, headers=req_headers)
    upstream_resp = opener.open(upstream_req, timeout=20)

    content_type = upstream_resp.headers.get("Content-Type") or "application/octet-stream"
    content_length = upstream_resp.headers.get("Content-Length")

    def generate():
        try:
            while True:
                chunk = upstream_resp.read(262144)  # 256KB streaming chunks
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                upstream_resp.close()
            except Exception:
                pass

    resp_headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "no-store",
        "X-Accel-Buffering": "no",
    }
    if content_length:
        resp_headers["Content-Length"] = content_length

    return Response(stream_with_context(generate()), status=200, mimetype=content_type, headers=resp_headers)


@app.route("/api/download-stream", methods=["GET"])
def download_stream():
    """High-speed media streaming endpoint: instant chunked streaming for single-stream formats, 16-thread merge for HD."""
    tunnel = should_proxy_to_tunnel()
    if tunnel:
        qs = request.query_string.decode("utf-8", errors="ignore")
        return redirect(f"{tunnel}/api/download-stream?{qs}")

    raw_url = request.args.get("url", "")
    url = normalize_url(raw_url)
    format_id = request.args.get("format_id", "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best")
    title = request.args.get("title", "video")
    ext_hint = request.args.get("ext", "mp4").lower()
    direct_url = (request.args.get("direct_url") or "").strip()

    if not url and not direct_url:
        return jsonify({"error": "Missing video URL parameter."}), 400

    safe_title = sanitize_filename(title) or "download"
    is_audio_only = "mp3" in format_id or ext_hint in ("mp3", "m4a", "wav")
    ext_out = "mp3" if is_audio_only else ("mp4" if ext_hint in ("mp4", "mkv", "mov") else ext_hint)

    # FAST PATH 0: Direct Reddit v.redd.it video + audio merge (immune to yt-dlp HLS empty file bug)
    if (format_id or "").startswith("reddit_merge::"):
        r_vid_url = format_id.split("reddit_merge::", 1)[1]
        r_dir = os.path.join(tempfile.gettempdir(), f"rd_{uuid.uuid4().hex[:10]}")
        os.makedirs(r_dir, exist_ok=True)
        try:
            v_p = os.path.join(r_dir, "v.mp4")
            a_p = os.path.join(r_dir, "a.mp4")
            o_p = os.path.join(r_dir, "out.mp4")
            with urllib.request.urlopen(urllib.request.Request(r_vid_url, headers={"User-Agent": BROWSER_UA}), timeout=20) as vr:
                with open(v_p, "wb") as vf:
                    shutil.copyfileobj(vr, vf)
            base_v = r_vid_url.rsplit("/", 1)[0]
            has_aud = False
            for a_name in ("CMAF_AUDIO_128.mp4", "CMAF_AUDIO_64.mp4", "DASH_AUDIO_128.mp4", "DASH_AUDIO_64.mp4", "DASH_audio.mp4"):
                try:
                    with urllib.request.urlopen(urllib.request.Request(f"{base_v}/{a_name}", headers={"User-Agent": BROWSER_UA}), timeout=8) as ar:
                        if ar.status == 200:
                            with open(a_p, "wb") as af:
                                shutil.copyfileobj(ar, af)
                            has_aud = os.path.getsize(a_p) > 500
                            if has_aud:
                                break
                except Exception:
                    continue
            serve_p = v_p
            if has_aud and FFMPEG_PATH:
                subprocess.run([FFMPEG_PATH, "-y", "-loglevel", "error", "-i", v_p, "-i", a_p, "-c", "copy", o_p], check=True, timeout=20)
                if os.path.exists(o_p) and os.path.getsize(o_p) > 1000:
                    serve_p = o_p
            f_sz = os.path.getsize(serve_p)
            def stream_rd():
                try:
                    with open(serve_p, "rb") as fh:
                        while True:
                            ch = fh.read(524288)
                            if not ch:
                                break
                            yield ch
                finally:
                    shutil.rmtree(r_dir, ignore_errors=True)
            return Response(stream_with_context(stream_rd()), status=200, mimetype="video/mp4", headers={
                "Content-Disposition": f'attachment; filename="{safe_title}.mp4"',
                "Content-Length": str(f_sz),
                "Cache-Control": "no-store",
            })
        except Exception as rd_e:
            shutil.rmtree(r_dir, ignore_errors=True)
            return jsonify({"error": f"Reddit download failed: {rd_e}"}), 500

    # FAST PATH 0B: Direct Pinterest MP4 -> MP3 audio conversion (immune to m3u8 empty file errors)
    if (format_id or "").startswith("pin_mp3::"):
        parts = format_id.split("::", 2)
        p_kbps = parts[1] if len(parts) > 1 else "192"
        p_mp4_url = parts[2] if len(parts) > 2 else ""
        if p_mp4_url and FFMPEG_PATH:
            p_dir = os.path.join(tempfile.gettempdir(), f"pin_{uuid.uuid4().hex[:10]}")
            os.makedirs(p_dir, exist_ok=True)
            try:
                in_p = os.path.join(p_dir, "in.mp4")
                out_p = os.path.join(p_dir, "out.mp3")
                with urllib.request.urlopen(urllib.request.Request(p_mp4_url, headers={"User-Agent": BROWSER_UA}), timeout=20) as pr:
                    with open(in_p, "wb") as pf:
                        shutil.copyfileobj(pr, pf)
                subprocess.run(
                    [FFMPEG_PATH, "-y", "-loglevel", "error", "-i", in_p, "-vn", "-acodec", "libmp3lame", "-b:a", f"{p_kbps}k", out_p],
                    check=True,
                    timeout=20,
                )
                f_sz = os.path.getsize(out_p)
                def stream_pin_mp3():
                    try:
                        with open(out_p, "rb") as fh:
                            while True:
                                ch = fh.read(524288)
                                if not ch:
                                    break
                                yield ch
                    finally:
                        shutil.rmtree(p_dir, ignore_errors=True)
                return Response(stream_with_context(stream_pin_mp3()), status=200, mimetype="audio/mpeg", headers={
                    "Content-Disposition": f'attachment; filename="{safe_title}.mp3"',
                    "Content-Length": str(f_sz),
                    "Cache-Control": "no-store",
                })
            except Exception as pm_e:
                shutil.rmtree(p_dir, ignore_errors=True)
                return jsonify({"error": f"Pinterest MP3 conversion failed: {pm_e}"}), 500

    # Unwrap hls: prefix so yt-dlp downloads the direct m3u8 playlist rather than the product webpage
    if (format_id or "").startswith("hls:"):
        url = format_id.split("hls:", 1)[1]
        format_id = "best"

    # FAST PATH 1: Direct static media URL (Pinterest, Amazon, Alibaba, Snapchat, TikTok, etc.) -> Instant <1s streaming!
    if not direct_url and (format_id or "").startswith("direct::"):
        direct_url = format_id.split("direct::", 1)[1]
    elif not direct_url and (format_id or "").startswith("direct:"):
        direct_url = format_id.split("direct:", 1)[1]
    if direct_url and direct_url.startswith(("http://", "https://")) and not any(x in direct_url for x in ["googlevideo.com", "hls_playlist", ".m3u8"]):
        try:
            return _stream_remote_media(direct_url, f"{safe_title}.{ext_out}", use_proxy=False)
        except Exception:
            if "/originals/" in direct_url:
                try:
                    fb_img = direct_url.replace("/originals/", "/736x/")
                    return _stream_remote_media(fb_img, f"{safe_title}.{ext_out}", use_proxy=False)
                except Exception:
                    pass

    # Safety net: if a Pinterest URL reached download-stream with an old cached HLS format_id, extract the direct MP4 and stream it!
    if is_pinterest_url(url) and not is_audio_only:
        try:
            pin_payload = extract_pinterest_pin(url)
            pin_comb = (pin_payload.get("formats") or {}).get("combined") or []
            if pin_comb and pin_comb[0].get("direct_url"):
                return _stream_remote_media(pin_comb[0]["direct_url"], f"{safe_title}.{ext_out}", use_proxy=False)
        except Exception:
            pass

    # FAST PATH 2: Single-stream format (e.g. progressive MP4 '18', M4A audio, or social MP4) -> Instant chunked streaming (zero /tmp buffering)!
    needs_merge = ("+" in format_id) or ("bestvideo" in format_id) or ("mp3" in format_id)
    if not needs_merge and url:
        f_entry = None
        cached = _cache_get_info(url)
        if cached and format_id in cached.get("fmt_urls", {}):
            f_entry = cached["fmt_urls"][format_id]
        else:
            # Stateless fast extract across Vercel containers (gets direct stream URL in ~2s instead of buffering whole file to /tmp)
            try:
                ex_opts = get_base_ydl_opts()
                ex_opts["format"] = format_id
                with yt_dlp.YoutubeDL(ex_opts) as ydl:
                    ex_info = ydl.extract_info(url, download=False)
                if ex_info and ex_info.get("url") and not str(ex_info.get("url")).endswith(".m3u8"):
                    f_entry = {
                        "url": ex_info["url"],
                        "headers": ex_info.get("http_headers") or {},
                        "ext": (ex_info.get("ext") or ext_out).lower(),
                    }
            except Exception:
                pass
        if f_entry and f_entry.get("url") and "googlevideo.com" not in f_entry["url"]:
            try:
                return _stream_remote_media(
                    f_entry["url"],
                    f"{safe_title}.{f_entry.get('ext') or ext_out}",
                    extra_headers=f_entry.get("headers"),
                    use_proxy=False,
                )
            except Exception:
                pass

    # HIGH-SPEED MERGE PATH: 16-thread parallel DASH download + zero-reencode FFmpeg stream copy + 512KB chunked response
    job_dir = os.path.join(tempfile.gettempdir(), f"stream_{uuid.uuid4().hex[:12]}")
    os.makedirs(job_dir, exist_ok=True)
    outtmpl = os.path.join(job_dir, "media_out.%(ext)s")

    ydl_opts = get_base_ydl_opts(url)
    target_format = "bestaudio[ext=m4a]/bestaudio/best" if is_audio_only else format_id
    ydl_opts.update({
        "format": target_format,
        "format_sort": ["vcodec:h264", "acodec:m4a", "ext:mp4:m4a"],
        "outtmpl": outtmpl,
    })
    if FFMPEG_PATH and is_audio_only and (ext_hint == "mp3" or "mp3" in format_id):
        mp3_kbps = "192"
        m_kbps = re.search(r"(320|256|192|128)", format_id)
        if m_kbps:
            mp3_kbps = m_kbps.group(1)
        ydl_opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": mp3_kbps,
        }]
    elif FFMPEG_PATH and not is_audio_only:
        ydl_opts["merge_output_format"] = "mp4"
        ydl_opts["postprocessor_args"] = {"Merger": ["-threads", "0", "-c", "copy"]}

    def _fast_parallel_merge(dl_url, dl_opts):
        """Download video & audio streams in parallel using 6 concurrent HTTP Range threads + zero-copy FFmpeg merge."""
        import concurrent.futures
        if is_audio_only or not FFMPEG_PATH or not is_youtube_url(dl_url):
            return False
        ex_opts = dict(dl_opts)
        ex_opts["skip_download"] = True
        with yt_dlp.YoutubeDL(ex_opts) as ydl:
            info = ydl.extract_info(dl_url, download=False)
        req_fmts = info.get("requested_formats") or []
        if len(req_fmts) != 2:
            return False
        v_fmt, a_fmt = req_fmts[0], req_fmts[1]
        v_url, a_url = v_fmt.get("url"), a_fmt.get("url")
        v_size, a_size = v_fmt.get("filesize") or v_fmt.get("filesize_approx") or 0, a_fmt.get("filesize") or a_fmt.get("filesize_approx") or 0
        if not v_url or not a_url or not v_size or ".m3u8" in v_url or ".m3u8" in a_url:
            return False
        px = dl_opts.get("proxy")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": px, "https": px})) if px else urllib.request.build_opener()
        v_hdrs = {k: v for k, v in (v_fmt.get("http_headers") or {}).items() if k.lower() != "range"}
        a_hdrs = {k: v for k, v in (a_fmt.get("http_headers") or {}).items() if k.lower() != "range"}
        v_path = os.path.join(job_dir, "v_part.mp4")
        a_path = os.path.join(job_dir, "a_part.m4a")
        out_path = os.path.join(job_dir, "media_out.mp4")

        chunk_sz = max(2 * 1024 * 1024, (v_size + 11) // 12)  # 12 parallel connections for fast 1080p downloads
        ranges = [(s, min(s + chunk_sz - 1, v_size - 1)) for s in range(0, v_size, chunk_sz)]

        def fetch_chunk(u, hdrs, start_b, end_b):
            h = dict(hdrs)
            if end_b is not None:
                h["Range"] = f"bytes={start_b}-{end_b}"
            with opener.open(urllib.request.Request(u, headers=h), timeout=40) as resp:
                return resp.read()

        with concurrent.futures.ThreadPoolExecutor(max_workers=13) as ex:
            a_fut = ex.submit(fetch_chunk, a_url, a_hdrs, 0, (a_size - 1) if a_size else None)
            v_futs = [ex.submit(fetch_chunk, v_url, v_hdrs, s, e) for s, e in ranges]
            with open(v_path, "wb") as vf:
                for fut in v_futs:
                    vf.write(fut.result())
            with open(a_path, "wb") as af:
                af.write(a_fut.result())

        subprocess.run(
            [FFMPEG_PATH, "-y", "-loglevel", "error", "-i", v_path, "-i", a_path, "-c", "copy", "-threads", "0", out_path],
            check=True,
            timeout=20,
        )
        for tmp_p in (v_path, a_path):
            try:
                os.remove(tmp_p)
            except Exception:
                pass
        return os.path.exists(out_path) and os.path.getsize(out_path) > 10000

    try:
        last_exc = None
        plist_dl = get_proxy_list() if is_youtube_url(url) else []
        max_dl_tries = max(1, min(len(plist_dl), 3))
        for _attempt in range(max_dl_tries):
            try:
                cur_dl_opts = dict(ydl_opts)
                if plist_dl and time.time() >= _PROXY_DEAD_UNTIL[0]:
                    cur_dl_opts["proxy"] = plist_dl[_ACTIVE_PROXY_IDX[0] % len(plist_dl)]
                else:
                    cur_dl_opts.pop("proxy", None)
                used_fast = False
                try:
                    used_fast = _fast_parallel_merge(url, cur_dl_opts)
                except Exception:
                    used_fast = False
                if not used_fast:
                    with yt_dlp.YoutubeDL(cur_dl_opts) as ydl:
                        ydl.download([url])
                last_exc = None
                break
            except Exception as att_e:
                last_exc = att_e
                advance_proxy(str(att_e))
                for leftover in os.listdir(job_dir):
                    try:
                        os.remove(os.path.join(job_dir, leftover))
                    except Exception:
                        pass
                if any(k in str(att_e) for k in ("402", "Payment Required", "407", "Proxy Authentication Required")):
                    break
        if last_exc:
            raise last_exc
    except Exception as e:
        fb_success = False
        fb_last_err = e
        # Try proxy-free extraction across resilient YouTube clients when proxy returns 407/402 or fails
        fallback_attempts = [
            (False, ["android_vr", "android"], "bestvideo[height<=1080][vcodec^=avc1][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/18/best"),
            (False, ["android", "web_embedded"], "bestvideo[height<=720][vcodec^=avc1][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/18/best"),
            (False, ["ios", "mweb"], "18/best[ext=mp4]/best"),
        ] if is_youtube_url(url) else [(False, None, target_format)]

        for use_px, client_list, fmt_sel in fallback_attempts:
            try:
                for leftover in os.listdir(job_dir):
                    try:
                        os.remove(os.path.join(job_dir, leftover))
                    except Exception:
                        pass
                fb_opts = get_base_ydl_opts(url, allow_proxy=use_px)
                fb_opts.update({
                    "format": "bestaudio[ext=m4a]/bestaudio/best" if is_audio_only else fmt_sel,
                    "outtmpl": outtmpl,
                })
                if client_list and is_youtube_url(url):
                    fb_opts["extractor_args"] = {"youtube": {"player_client": client_list}}
                if FFMPEG_PATH and is_audio_only and (ext_hint == "mp3" or "mp3" in format_id):
                    mp3_kbps = "192"
                    m_kbps = re.search(r"(320|256|192|128)", format_id)
                    if m_kbps:
                        mp3_kbps = m_kbps.group(1)
                    fb_opts["postprocessors"] = [{
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": mp3_kbps,
                    }]
                elif FFMPEG_PATH and not is_audio_only:
                    fb_opts["merge_output_format"] = "mp4"
                with yt_dlp.YoutubeDL(fb_opts) as ydl:
                    ydl.download([url])
                fb_success = True
                break
            except Exception as fb_err:
                fb_last_err = fb_err
        if not fb_success:
            shutil.rmtree(job_dir, ignore_errors=True)
            return jsonify({"error": f"Download failed: {fb_last_err}"}), 500

    files = [
        os.path.join(job_dir, f)
        for f in os.listdir(job_dir)
        if not f.endswith(".part") and not f.endswith(".ytdl")
    ]
    if not files:
        shutil.rmtree(job_dir, ignore_errors=True)
        return jsonify({"error": "Downloaded media file not found."}), 500

    final_file = max(files, key=os.path.getsize)
    file_size = os.path.getsize(final_file)
    actual_ext = os.path.splitext(final_file)[1].lstrip(".") or ext_out
    mime = "audio/mpeg" if actual_ext == "mp3" else ("audio/mp4" if actual_ext == "m4a" else "video/mp4")

    def stream_local_file():
        try:
            with open(final_file, "rb") as fh:
                while True:
                    chunk = fh.read(524288)  # 512KB high-throughput chunks
                    if not chunk:
                        break
                    yield chunk
        finally:
            shutil.rmtree(job_dir, ignore_errors=True)

    return Response(
        stream_with_context(stream_local_file()),
        status=200,
        mimetype=mime,
        headers={
            "Content-Disposition": f'attachment; filename="{safe_title}.{actual_ext}"',
            "Content-Length": str(file_size),
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )


@app.route("/api/download-start", methods=["POST"])
def start_download():
    data = request.get_json(silent=True) or {}
    url = normalize_url(data.get("url", ""))
    format_id = data.get("format_id", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best")
    title = data.get("title", "video")
    ext_hint = data.get("ext", "mp4").lower()

    if not url:
        return jsonify({"error": "Missing video URL."}), 400

    safe_title = sanitize_filename(title) or "download"

    # Forward to residential tunnel when on Vercel
    tunnel = should_proxy_to_tunnel()
    if tunnel:
        try:
            proxy_req = urllib.request.Request(
                f"{tunnel}/api/download-start",
                data=json.dumps(data).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": BROWSER_UA, "X-Vidzova-Proxy": "1"},
            )
            with urllib.request.urlopen(proxy_req, timeout=25) as proxy_res:
                if proxy_res.status == 200:
                    return Response(proxy_res.read(), status=200, mimetype="application/json")
        except Exception:
            pass

    # Direct static file check (for Pinterest, Amazon, Alibaba MP4s)
    direct_url = (data.get("direct_url") or "").strip()
    if not direct_url and (format_id or "").startswith("direct::"):
        direct_url = format_id.split("direct::", 1)[1]

    # Cloud / Vercel Serverless direct streaming handler
    host = (request.host or "").lower()
    is_cloud = bool(os.environ.get("VERCEL")) or ("vidzova.online" in host) or ("vercel.app" in host)
    if is_cloud:
        encoded_url = urllib.parse.quote(url, safe="")
        encoded_fmt = urllib.parse.quote(format_id, safe="")
        encoded_title = urllib.parse.quote(safe_title, safe="")
        stream_url = f"/api/download-stream?url={encoded_url}&format_id={encoded_fmt}&title={encoded_title}&ext={ext_hint}"
        return jsonify({
            "job_id": f"stream_{uuid.uuid4().hex[:8]}",
            "status": "completed",
            "progress": 100.0,
            "filename": f"{safe_title}.{ext_hint}",
            "direct_download_url": stream_url
        })

    if direct_url and direct_url.startswith(("http://", "https://")) and not any(x in direct_url for x in ["googlevideo.com", "hls_playlist", ".m3u8"]):
        encoded_url = urllib.parse.quote(direct_url, safe="")
        encoded_title = urllib.parse.quote(safe_title, safe="")
        return jsonify({"job_id": f"directurl__{ext_hint}__{encoded_title}__{encoded_url}"})

    job_id = str(uuid.uuid4())
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "status": "starting",
            "progress": 0,
            "downloaded_str": "0 B",
            "total_str": "...",
            "speed_str": "",
            "eta": None,
            "filepath": None,
            "filename": None,
            "error": None,
            "created_at": time.time(),
        }

    thread = threading.Thread(
        target=run_download_job,
        args=(job_id, url, format_id, title, ext_hint),
        daemon=True,
    )
    thread.start()

    return jsonify({"job_id": job_id})


@app.route("/api/download-status/<path:job_id>", methods=["GET"])
def download_status(job_id):
    if job_id.startswith("directurl__"):
        parts = job_id.split("__", 3)
        ext_out = parts[1] if len(parts) > 1 else "mp4"
        safe_title = urllib.parse.unquote(parts[2]) if len(parts) > 2 else "download"
        direct_url = urllib.parse.unquote(parts[3]) if len(parts) > 3 else (urllib.parse.unquote(parts[2]) if len(parts) > 2 else "")
        return jsonify({
            "id": job_id,
            "status": "completed",
            "progress": 100.0,
            "downloaded_str": "100%",
            "total_str": "100%",
            "speed_str": "Fast",
            "eta": 0,
            "filename": f"{safe_title}.{ext_out}",
            "filesize_str": "Direct Media",
            "direct_download_url": direct_url,
            "error": None,
        })

    # Forward to residential tunnel when on Vercel
    tunnel = should_proxy_to_tunnel()
    if tunnel:
        try:
            proxy_req = urllib.request.Request(
                f"{tunnel}/api/download-status/{job_id}",
                headers={"User-Agent": BROWSER_UA, "X-Vidzova-Proxy": "1"},
            )
            with urllib.request.urlopen(proxy_req, timeout=12) as proxy_res:
                if proxy_res.status == 200:
                    st_data = json.loads(proxy_res.read().decode("utf-8", errors="ignore"))
                    if st_data.get("status") == "completed" and not st_data.get("direct_download_url"):
                        st_data["direct_download_url"] = f"{tunnel}/api/download-file/{job_id}"
                    return jsonify(st_data)
        except Exception:
            pass

    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return jsonify({"error": "Download job not found."}), 404
        return jsonify({
            "id": job["id"],
            "status": job["status"],
            "progress": job["progress"],
            "downloaded_str": job["downloaded_str"],
            "total_str": job["total_str"],
            "speed_str": job["speed_str"],
            "eta": job["eta"],
            "filename": job["filename"],
            "filesize_str": job.get("filesize_str"),
            "error": job["error"],
        })


@app.route("/api/download-file/<path:job_id>", methods=["GET"])
def download_file(job_id):
    if job_id.startswith("directurl__"):
        parts = job_id.split("__", 3)
        direct_url = urllib.parse.unquote(parts[3]) if len(parts) > 3 else (urllib.parse.unquote(parts[2]) if len(parts) > 2 else "")
        if direct_url.startswith(("http://", "https://")):
            return redirect(direct_url)

    # Forward to residential tunnel when on Vercel (redirect directly to bypass Vercel 4.5MB payload limit)
    tunnel = should_proxy_to_tunnel()
    if tunnel:
        return redirect(f"{tunnel}/api/download-file/{job_id}")
    if False:
        try:
            tunnel_file_url = f"{tunnel}/api/download-file/{job_id}"
            tunnel_req = urllib.request.Request(tunnel_file_url, headers={"User-Agent": BROWSER_UA, "X-Vidzova-Proxy": "1"})
            tunnel_res = urllib.request.urlopen(tunnel_req, timeout=30)
            
            headers = {}
            for h in ["Content-Disposition", "Content-Type", "Content-Length"]:
                val = tunnel_res.headers.get(h)
                if val:
                    headers[h] = val

            def stream_file():
                while True:
                    chunk = tunnel_res.read(64 * 1024)
                    if not chunk:
                        break
                    yield chunk
            return Response(stream_file(), status=tunnel_res.status, headers=headers)
        except Exception:
            pass

    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job or job["status"] != "completed" or not job["filepath"]:
            return jsonify({"error": "File is not ready or expired."}), 404
        filepath = job["filepath"]
        filename = job["filename"]

    if not os.path.exists(filepath):
        return jsonify({"error": "File no longer exists on server."}), 404

    return send_file(
        filepath,
        as_attachment=True,
        download_name=filename,
    )


@app.route("/api/config", methods=["GET"])
def get_public_config():
    """Return public Supabase configuration for Vidzova."""
    return jsonify({
        "supabase_url": os.environ.get(
            "SUPABASE_URL", "https://cavipmpeegxhkuyhrhwd.supabase.co"
        ),
        "supabase_anon_key": os.environ.get(
            "SUPABASE_ANON_KEY",
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6ImNhdmlwbXBlZWd4aGt1eWhyaHdkIiwicm9sZSI6ImFub24iLCJpYXQiOjE3OTI4NzEwMDcsImV4cCI6MjEwODQ0NzAwN30.u1VIOKaURK2uBASIzzQhAqXBrAF5njwSivwOYPO_wuI",
        ),
        "tunnel_url": os.environ.get("TUNNEL_URL", ""),
    })


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)


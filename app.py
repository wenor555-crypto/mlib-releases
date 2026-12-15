import os
import re
import glob
import time
import uuid
import ipaddress
import subprocess
import tempfile
import logging
import threading
from flask import Flask, request, jsonify, send_from_directory, send_file
from flask_cors import CORS
import yt_dlp
from imageio_ffmpeg import get_ffmpeg_exe

import music_catalog as mc

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Error reports to Sentry. The privacy page promises: type of error, place in the code, time, and no
# search words, names, email addresses or IP addresses. So a report is built from a short list of
# allowed fields, like lib/sentry-safe.js on the Node side. Messages, requests, breadcrumbs, local
# variables and source lines are never copied: an error message can hold a video ID, a search or
# an address, and no list of patterns catches every form of those.
_SENTRY_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.<>]{0,99}")
_SENTRY_LEVELS = frozenset({"fatal", "error", "warning", "info"})


def _sentry_name(value):
    return value if isinstance(value, str) and _SENTRY_NAME_RE.fullmatch(value) else None


def _sentry_number(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10**9 else None


def _safe_sentry_frame(frame):
    frame = frame if isinstance(frame, dict) else {}
    filename = frame.get("filename")
    # A path inside the program, never the folder it was installed in (that can hold a user name).
    if isinstance(filename, str):
        path = filename.replace("\\", "/")
        # A library: its path inside site-packages. Our own files: the file name alone.
        filename = path.split("/site-packages/", 1)[1] if "/site-packages/" in path else path.rsplit("/", 1)[-1]
        if not re.fullmatch(r"[A-Za-z0-9_./<>-]{1,200}", filename):
            filename = None
    else:
        filename = None
    return {
        "filename": filename,
        "module": _sentry_name(frame.get("module")),
        "function": _sentry_name(frame.get("function")),
        "lineno": _sentry_number(frame.get("lineno")),
        "in_app": frame.get("in_app") is True,
    }


def scrub_sentry_event(event, _hint=None):
    """A new report with only the allowed fields; None (no report) for anything else."""
    try:
        if not isinstance(event, dict):
            return None
        values = (event.get("exception") or {}).get("values")
        if not isinstance(values, list) or not values:
            return None  # a log line, not an error: its text could hold anything
        out = {
            "event_id": event.get("event_id") if isinstance(event.get("event_id"), str) and re.fullmatch(r"[0-9a-f]{32}", event.get("event_id")) else None,
            "timestamp": event.get("timestamp") if isinstance(event.get("timestamp"), (int, float, str)) and not isinstance(event.get("timestamp"), bool) else None,
            "platform": "python",
            "level": event.get("level") if event.get("level") in _SENTRY_LEVELS else "error",
            "environment": _sentry_name(event.get("environment")),
            "exception": {"values": []},
        }
        for value in values[-5:]:
            value = value if isinstance(value, dict) else {}
            frames = ((value.get("stacktrace") or {}).get("frames")) or []
            out["exception"]["values"].append({
                "type": _sentry_name(value.get("type")) or "Error",
                "module": _sentry_name(value.get("module")),
                "value": "(message removed)",
                "stacktrace": {"frames": [_safe_sentry_frame(f) for f in frames[-50:]] if isinstance(frames, list) else []},
            })
        return {k: v for k, v in out.items() if v is not None}
    except Exception:
        return None  # rather no report than an unchecked one


def _no_transaction(_event, _hint=None):
    return None


def init_sentry(dsn=None, sdk=None, flask_integration_cls=None):
    """Initialize Sentry safely (2.x only; never weakens privacy options or blocks startup)."""
    resolved_dsn = (os.environ.get("SENTRY_DSN", "") if dsn is None else str(dsn)).strip()
    if not resolved_dsn:
        return False
    try:
        if sdk is None:
            import sentry_sdk as sdk
        version = str(getattr(sdk, "VERSION", "") or "").strip()
        major = version.split(".", 1)[0]
        if major != "2":
            logger.warning("sentry-sdk %s is not supported, error reports are off", major or "unknown")
            return False
        if flask_integration_cls is None:
            from sentry_sdk.integrations.flask import FlaskIntegration as flask_integration_cls

        sdk.init(
            dsn=resolved_dsn,
            integrations=[flask_integration_cls()],
            environment=os.environ.get("SENTRY_ENVIRONMENT", "production"),
            traces_sample_rate=0,  # no performance traces: they carry addresses and timings per request
            send_default_pii=False,
            include_local_variables=False,
            include_source_context=False,
            max_breadcrumbs=0,
            before_send=scrub_sentry_event,
            before_send_transaction=_no_transaction,
        )
        logger.info("Sentry error monitoring enabled (YTm3 Flask)")
        return True
    except ImportError:
        logger.warning("sentry-sdk not installed; skipping Sentry initialization")
        return False
    except Exception as exc:
        logger.warning("Sentry initialization failed (%s); continuing without Sentry", type(exc).__name__)
        return False


SENTRY_DSN = os.environ.get("SENTRY_DSN", "").strip()
if SENTRY_DSN:
    init_sentry(SENTRY_DSN)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

AUDIO_DIR = os.environ.get("AUDIO_DIR") or os.path.join(tempfile.gettempdir(), "ytm3_audio")
os.makedirs(AUDIO_DIR, exist_ok=True)

AUDIO_FILES = {}        # token -> { path, filename, ext, video_id, mode, size, created, last_access }
VIDEO_CACHE = {}        # (video_id, mode) -> token
INFLIGHT_JOBS = {}      # (video_id, mode) -> { event, error, status }
AUDIO_LOCK = threading.Lock()

AUDIO_TTL_SECONDS = int(os.environ.get("AUDIO_TTL_SECONDS", 3 * 60 * 60))
MAX_DURATION_SECONDS = int(os.environ.get("MAX_DURATION_SECONDS", 2400))  # 40 min cap
MAX_CACHE_BYTES = int(os.environ.get("MAX_CACHE_MB", 1024)) * 1024 * 1024
FFMPEG_PATH = get_ffmpeg_exe()

# Without a socket timeout a stalled YouTube connection pins a worker thread indefinitely.
YTDLP_SOCKET_TIMEOUT = float(os.environ.get("YTDLP_SOCKET_TIMEOUT", 20))

# Downloads/conversions are CPU and bandwidth heavy and the gthread worker has few threads
# (which also serve /api/file for playing audio). Cap concurrent jobs and fail fast with a
# retryable 503 instead of queueing every thread behind yt-dlp.
MAX_CONCURRENT_DOWNLOADS = int(os.environ.get("MAX_CONCURRENT_DOWNLOADS", 3))
SLOT_WAIT_SECONDS = float(os.environ.get("SLOT_WAIT_SECONDS", 5))
DOWNLOAD_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_DOWNLOADS)
BUSY_RETRY_AFTER_SECONDS = 10

# Native M4A/AAC plays on iOS Safari, Android Chrome & Desktop with ZERO CPU transcode.
STREAM_FORMAT = "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best"
# What each mode asks YouTube for. The mode is part of every cache key, so a Data saver file
# ("stream-saver") is never served as High ("stream") or the other way round. "best under 64
# kbps" rather than "worst": yt-dlp's worst also ranks language and would pick a dubbed track.
FORMAT_BY_MODE = {
    "mp3": "bestaudio/best",
    "stream": STREAM_FORMAT,
    "stream-saver": "bestaudio[ext=m4a][acodec^=mp4a][abr<=64]/" + STREAM_FORMAT,
}

# Videos that cannot be played (private, removed, too long, live) are remembered so client
# retries and queue preloads don't re-run yt-dlp for them.
FAILED_VIDEOS = {}      # video_id -> { until, error, status }
PERMANENT_FAILURE_TTL = int(os.environ.get("PERMANENT_FAILURE_TTL", 30 * 60))
# When YouTube bot-checks this IP, retrying any video makes it worse: pause all extraction.
BOT_CHECK_BACKOFF_SECONDS = int(os.environ.get("BOT_CHECK_BACKOFF_SECONDS", 120))
BOT_CHECK_UNTIL = 0

# DNS rebinding guard: a web page can point its own hostname at 127.0.0.1 and then call a
# local companion same-origin, bypassing CORS. Only accept IP literals, localhost and
# explicitly configured names (e.g. ALLOWED_HOSTS=ytm3 for docker-compose).
ALLOWED_HOSTS = {"localhost"} | {
    h.strip().lower() for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip()
}

YOUTUBE_ID_RE = re.compile(
    r"(?:youtube\.com/(?:[^/]+/.+/|(?:v|e(?:mbed)?|shorts|live)/|.*[?&]v=)|youtu\.be/)([A-Za-z0-9_-]{11})"
)
YOUTUBE_PLAYLIST_RE = re.compile(
    r"(?:youtube\.com|music\.youtube\.com)/.*[?&]list=([A-Za-z0-9_-]{10,})"
)
STATIC_ALLOWLIST = {"index.html", "style.css", "script.js", "logo.png"}
IOS_NATIVE_AUDIO_EXTS = {"m4a", "mp4", "mp3", "aac"}

app = Flask(__name__, static_folder=None)
PORT = int(os.environ.get("PORT", 5000))

_extra_origins = [
    o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()
]
ALLOWED_ORIGINS = [
    f"http://localhost:{PORT}",
    f"http://127.0.0.1:{PORT}",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:3100",
    "http://127.0.0.1:3100",
    "https://mlib.justachillgame.com",
    *_extra_origins,
]

CORS(
    app,
    origins=ALLOWED_ORIGINS,
    allow_headers=["Content-Type", "Range"],
    expose_headers=["Content-Length", "Content-Range", "Accept-Ranges", "Content-Disposition"],
)


def _host_is_allowed(host):
    host = (host or "").strip().lower()
    if host.startswith("["):
        hostname = host[1 : host.find("]")] if "]" in host else ""
    else:
        hostname = host.split(":", 1)[0]
    if not hostname:
        return False
    if hostname in ALLOWED_HOSTS:
        return True
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        return False


@app.before_request
def _reject_unknown_hosts():
    if not _host_is_allowed(request.host):
        return jsonify({"error": "Host not allowed. Add it to ALLOWED_HOSTS."}), 403
    return None


@app.after_request
def _add_pna_and_headers(response):
    # Allow Chrome/Edge Private Network Access when https://mlib.justachillgame.com
    # connects directly to a user's self-hosted http://127.0.0.1:5000 companion.
    if request.headers.get("Access-Control-Request-Private-Network") == "true":
        response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response


AUDIO_MIMETYPES = {
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "webm": "audio/webm",
    "opus": "audio/ogg",
    "ogg": "audio/ogg",
    "mp3": "audio/mpeg",
    "aac": "audio/aac",
    "flac": "audio/flac",
    "wav": "audio/wav",
}


@app.route("/")
def index():
    return send_from_directory(BASE_DIR, "index.html")


@app.route("/<path:filename>")
def static_assets(filename):
    if filename in STATIC_ALLOWLIST:
        return send_from_directory(BASE_DIR, filename)
    return jsonify({"error": "Not found"}), 404


def _extract_youtube_id(url):
    if not isinstance(url, str):
        return None
    s = url.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
        return s
    match = YOUTUBE_ID_RE.search(s)
    return match.group(1) if match else None


def _extract_playlist_id(url):
    if not isinstance(url, str):
        return None
    match = YOUTUBE_PLAYLIST_RE.search(url.strip())
    return match.group(1) if match else None


TOKEN_FILE_RE = re.compile(r"^[0-9a-f]{32}(?:[._].*)?$")


def _sweep_stale_audio_dir():
    """At startup nothing maps to files from a previous run (the index is in memory), so
    they would only use disk outside MAX_CACHE_MB. Remove every token-named file; leave
    anything else alone in case AUDIO_DIR points somewhere shared."""
    for path in glob.glob(os.path.join(AUDIO_DIR, "*")):
        try:
            if os.path.isfile(path) and TOKEN_FILE_RE.match(os.path.basename(path)):
                os.unlink(path)
        except OSError:
            pass


_sweep_stale_audio_dir()


def _parse_js_runtimes(spec):
    """'node' or 'deno=/path/to/deno,node' -> yt-dlp js_runtimes option."""
    runtimes = {}
    for part in (spec or "").split(","):
        name, _, path = part.strip().partition("=")
        if name:
            runtimes[name] = {"path": path} if path else {}
    return runtimes or {"node": {}}


JS_RUNTIMES = _parse_js_runtimes(os.environ.get("YTDLP_JS_RUNTIMES", "node"))


def _base_ydl_opts(format_selector=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "js_runtimes": JS_RUNTIMES,
        "socket_timeout": YTDLP_SOCKET_TIMEOUT,
    }
    if format_selector:
        opts["format"] = format_selector
    return opts


def _safe_filename(name):
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name).strip() or "audio"


def _audio_mimetype(ext):
    return AUDIO_MIMETYPES.get(ext.lower(), "application/octet-stream")


def _unlink_quiet(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _enforce_disk_quota_locked():
    """Evict least-recently-used cached audio files until total size <= MAX_CACHE_BYTES."""
    total = sum(v.get("size", 0) for v in AUDIO_FILES.values())
    if total <= MAX_CACHE_BYTES:
        return []
    evicted = []
    ordered = sorted(
        AUDIO_FILES.items(),
        key=lambda kv: kv[1].get("last_access", kv[1].get("created", 0)),
    )
    for key, entry in ordered:
        if total <= MAX_CACHE_BYTES:
            break
        AUDIO_FILES.pop(key, None)
        cache_key = (entry.get("video_id"), entry.get("mode"))
        if VIDEO_CACHE.get(cache_key) == key:
            VIDEO_CACHE.pop(cache_key, None)
        total -= entry.get("size", 0)
        evicted.append(entry["path"])
    return evicted


def _prune_audio_files():
    while True:
        time.sleep(60)
        try:
            now = time.time()
            paths_to_remove = []
            with AUDIO_LOCK:
                expired_keys = [
                    k
                    for k, v in AUDIO_FILES.items()
                    if now - v.get("last_access", v["created"]) > AUDIO_TTL_SECONDS
                ]
                for key in expired_keys:
                    entry = AUDIO_FILES.pop(key, None)
                    if entry:
                        paths_to_remove.append(entry["path"])
                        cache_key = (entry.get("video_id"), entry.get("mode"))
                        if VIDEO_CACHE.get(cache_key) == key:
                            VIDEO_CACHE.pop(cache_key, None)
                paths_to_remove.extend(_enforce_disk_quota_locked())

            for path in paths_to_remove:
                _unlink_quiet(path)
        except Exception:
            logger.exception("Error while pruning expired audio files")


threading.Thread(target=_prune_audio_files, daemon=True).start()


def format_duration(seconds):
    if not seconds:
        return ""
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


ERROR_GUESS = {
    "sign in": "This video requires YouTube sign-in, which is not supported without cookies. Try another video.",
    "not a bot": "YouTube is temporarily rate-limiting requests. Try again shortly, or set up the Home Engine in Settings so songs download through your own computer.",
    "no video formats": "No downloadable formats found for this video.",
    "no audio stream": "No audio stream is available for this video.",
    "requested format": "The requested audio format is unavailable for this video.",
    "geo": "This video is geo-restricted and cannot be accessed from this server.",
    "private video": "This video is private and cannot be played.",
    "unavailable": "This video is unavailable on YouTube.",
}


def friendly_error(msg):
    lower = msg.lower()
    # "Sign in to confirm you're not a bot" contains "sign in": check the bot case first.
    if "not a bot" in lower:
        return ERROR_GUESS["not a bot"]
    for key, hint in ERROR_GUESS.items():
        if key in lower:
            return hint
    return None


BOT_CHECK_RE = re.compile(r"not a bot|http error 429|too many requests|rate-limited by youtube")
# Failures that are a property of the video, not of the moment. Deliberately narrow:
# "HTTP Error 503: Service Unavailable" must stay retryable.
PERMANENT_FAILURE_RE = re.compile(
    r"video (?:is )?unavailable|this video is not available|private video|"
    r"confirm your age|members-only|geo|not available in your country|"
    r"no video formats|no audio stream|requested format is not available"
)


def classify_failure(msg):
    """Map a yt-dlp error message to (status, user message, cache seconds)."""
    lower = msg.lower()
    if BOT_CHECK_RE.search(lower):
        return 503, ERROR_GUESS["not a bot"], BOT_CHECK_BACKOFF_SECONDS
    if PERMANENT_FAILURE_RE.search(lower):
        return 422, friendly_error(msg) or "This video cannot be played.", PERMANENT_FAILURE_TTL
    return 500, friendly_error(msg) or "Failed to extract audio from YouTube.", 0


def _error_response(message, status, retry_after=None):
    resp = jsonify({"error": message})
    resp.status_code = status
    if retry_after:
        resp.headers["Retry-After"] = str(int(retry_after))
    return resp


def _remembered_failure(video_id):
    """A cached failure response for this video (or for all videos during a bot check)."""
    now = time.time()
    with AUDIO_LOCK:
        if BOT_CHECK_UNTIL > now:
            return _error_response(ERROR_GUESS["not a bot"], 503, BOT_CHECK_UNTIL - now + 1)
        failure = FAILED_VIDEOS.get(video_id)
        if failure and failure["until"] > now:
            return _error_response(failure["error"], failure["status"])
        if failure:
            FAILED_VIDEOS.pop(video_id, None)
    return None


def _remember_failure(video_id, status, message, seconds):
    global BOT_CHECK_UNTIL
    if seconds <= 0:
        return
    with AUDIO_LOCK:
        if status == 503:
            BOT_CHECK_UNTIL = time.time() + seconds
        else:
            FAILED_VIDEOS[video_id] = {"until": time.time() + seconds, "error": message, "status": status}
            if len(FAILED_VIDEOS) > 5000:
                FAILED_VIDEOS.pop(next(iter(FAILED_VIDEOS)))


def bot_check_seconds_left():
    with AUDIO_LOCK:
        return max(0.0, BOT_CHECK_UNTIL - time.time())


def _pause_for_bot_check():
    _remember_failure(None, 503, ERROR_GUESS["not a bot"], BOT_CHECK_BACKOFF_SECONDS)
    return bot_check_seconds_left()


def _is_bot_check(exc):
    return bool(BOT_CHECK_RE.search(str(exc).lower()))


# Every YouTube lookup (radio, playlists, moods, charts) is spaced out and shares the
# bot-check pause, and download starts are paced separately: bursts are what get an IP flagged.
CATALOG = mc.Catalog(
    governor=mc.Governor(
        min_interval=float(os.environ.get("YTM_MIN_INTERVAL", 0.8)),
        jitter=float(os.environ.get("YTM_JITTER", 0.6)),
        max_wait=float(os.environ.get("YTM_MAX_WAIT", 10)),
        paused_for=bot_check_seconds_left,
    ),
    is_bot_check=_is_bot_check,
    on_bot_check=_pause_for_bot_check,
)
DOWNLOAD_PACER = mc.Governor(
    min_interval=float(os.environ.get("DOWNLOAD_MIN_INTERVAL", 1.5)),
    jitter=float(os.environ.get("DOWNLOAD_JITTER", 1.0)),
    max_wait=float(os.environ.get("DOWNLOAD_MAX_WAIT", 12)),
    paused_for=bot_check_seconds_left,
)


def _busy_response(busy):
    return _error_response(str(busy), 503, busy.retry_after)


def _extract_info(url, format_selector=None):
    ydl_opts = _base_ydl_opts(format_selector=format_selector)
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if "entries" in info and len(info["entries"]) > 0:
            info = info["entries"][0]
        return info


def _convert_with_ffmpeg(src_path, dst_path, codec="mp3"):
    if codec == "mp3":
        cmd = [
            FFMPEG_PATH,
            "-y",
            "-loglevel",
            "error",
            "-i",
            src_path,
            "-vn",
            "-c:a",
            "libmp3lame",
            "-q:a",
            "0",
            dst_path,
        ]
    else:
        cmd = [
            FFMPEG_PATH,
            "-y",
            "-loglevel",
            "error",
            "-i",
            src_path,
            "-vn",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            dst_path,
        ]
    subprocess.run(cmd, check=True, timeout=150)


@app.route("/api/status")
def api_status():
    with AUDIO_LOCK:
        cache_files = len(AUDIO_FILES)
        cache_bytes = sum(v.get("size", 0) for v in AUDIO_FILES.values())
    return jsonify(
        {
            "status": "ok",
            "version": "2.1",
            "catalog": True,
            "musicSearch": True,
            "lyrics": True,
            "cache_files": cache_files,
            "cache_mb": round(cache_bytes / (1024 * 1024), 1),
            "max_duration_seconds": MAX_DURATION_SECONDS,
        }
    )


@app.route("/api/info", methods=["POST"])
def get_info():
    data = request.get_json(silent=True) or {}
    video_id = _extract_youtube_id(data.get("url"))
    if not video_id:
        return jsonify({"error": "A valid YouTube URL is required"}), 400
    remembered = _remembered_failure(video_id)
    if remembered:
        return remembered
    url = f"https://www.youtube.com/watch?v={video_id}"

    try:
        CATALOG.governor.acquire()
        info = _extract_info(url)
        vid = info.get("id") or video_id
        title = info.get("title") or "YouTube Audio"
        uploader = info.get("uploader") or info.get("channel") or "YouTube Creator"
        secs = info.get("duration") or 0
        thumbnail = (
            info.get("thumbnail") or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
        )

        return jsonify(
            {
                "id": vid,
                "title": title,
                "author": uploader,
                "duration": format_duration(secs),
                "seconds": int(secs),
                "thumbnail": thumbnail,
                "url": f"https://www.youtube.com/watch?v={vid}",
            }
        )
    except mc.Busy as busy:
        return _busy_response(busy)
    except Exception as e:
        logger.exception("Failed to fetch info for %s", video_id)
        status, err, remember_for = classify_failure(str(e))
        retry_after = remember_for if status == 503 else None
        _remember_failure(video_id, status, err, remember_for)
        return _error_response(err, status, retry_after)


def _flat_entry_track(entry):
    eid = entry.get("id") if isinstance(entry, dict) else None
    if not eid or not re.fullmatch(r"[A-Za-z0-9_-]{11}", str(eid)):
        return None
    title = entry.get("title") or ""
    if title in ("[Private video]", "[Deleted video]"):
        return None
    secs = entry.get("duration") or 0
    thumbs = entry.get("thumbnails") or []
    thumb = (
        entry.get("thumbnail")
        or (thumbs[-1].get("url") if thumbs else None)
        or f"https://i.ytimg.com/vi/{eid}/hqdefault.jpg"
    )
    return {
        "id": eid,
        "title": title or "Untitled",
        "author": entry.get("uploader") or entry.get("channel") or "YouTube",
        "duration": format_duration(secs),
        "seconds": int(secs) if secs else 0,
        "thumbnail": thumb,
        "url": f"https://www.youtube.com/watch?v={eid}",
    }


def _flat_playlist(url, limit):
    """yt-dlp flat extraction (fallback path), paced like every other YouTube call."""
    CATALOG.governor.acquire()
    opts = _base_ydl_opts()
    opts.update({"noplaylist": False, "extract_flat": "in_playlist", "playlistend": limit})
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False) or {}
    except Exception as exc:
        if _is_bot_check(exc):
            raise mc.Busy(_pause_for_bot_check()) from exc
        raise


def _load_radio(vid):
    try:
        tracks = CATALOG.song_radio(vid)
        if tracks:
            return {"source": "ytmusic", "tracks": tracks}
    except mc.Busy:
        raise
    except Exception:
        logger.warning("YouTube Music radio failed for %s; using the YouTube Mix", vid, exc_info=True)
    info = _flat_playlist(f"https://www.youtube.com/watch?v={vid}&list=RD{vid}", 25)
    tracks = []
    for entry in info.get("entries") or []:
        track = _flat_entry_track(entry)
        if not track or track["id"] == vid:
            continue
        if track["seconds"] and (track["seconds"] < 30 or track["seconds"] > 1200):
            continue
        tracks.append(track)
    return {"source": "youtube-mix", "tracks": tracks}


def _catalog_call(fn):
    try:
        return fn()
    except mc.Busy as busy:
        return _busy_response(busy)
    except Exception:
        logger.exception("YouTube Music lookup failed")
        return jsonify({"error": "YouTube Music is unavailable right now. Try again shortly."}), 502


@app.route("/api/radio/<video_id>")
def get_radio(video_id):
    vid = _extract_youtube_id(video_id)
    if not vid:
        return jsonify({"error": "Valid video ID required"}), 400

    def run():
        result, cached = CATALOG.radio_cache.get_or_load(vid, lambda: _load_radio(vid))
        return jsonify({"video_id": vid, "source": result["source"], "results": result["tracks"], "cached": cached})

    return _catalog_call(run)


@app.route("/api/music/playlist/<playlist_id>")
def music_playlist(playlist_id):
    if not mc.PLAYLIST_ID_RE.match(playlist_id or ""):
        return jsonify({"error": "Playlist not found."}), 404
    return _catalog_call(lambda: jsonify({"id": playlist_id, **CATALOG.playlist(playlist_id)}))


@app.route("/api/music/moods")
def music_moods():
    return _catalog_call(lambda: jsonify(CATALOG.moods()))


@app.route("/api/music/mood-playlists")
def music_mood_playlists():
    params = (request.args.get("params") or "").strip()
    if not mc.PARAMS_RE.match(params):
        return jsonify({"error": "A mood or genre is required."}), 400
    return _catalog_call(lambda: jsonify(CATALOG.mood_playlists(params)))


@app.route("/api/music/charts")
def music_charts():
    country = (request.args.get("country") or "ZZ").strip().upper()
    if not mc.COUNTRY_RE.match(country):
        return jsonify({"error": "Country must be a two-letter code."}), 400
    return _catalog_call(lambda: jsonify(CATALOG.charts(country)))


@app.route("/api/music/artist-radio")
def music_artist_radio():
    query = (request.args.get("q") or "").strip()
    if not query or len(query) > 100:
        return jsonify({"error": "An artist name is required."}), 400
    return _catalog_call(lambda: jsonify(CATALOG.artist_radio(query)))


@app.route("/api/music/search")
def music_search():
    # Never log search words.
    query = (request.args.get("q") or "").strip()
    if not query or len(query) > 120:
        return jsonify({"error": "A search query is required."}), 400
    kind = (request.args.get("type") or "songs").strip().lower()
    if kind not in mc.SEARCH_TYPES:
        return jsonify({"error": "Invalid search type."}), 400
    try:
        limit = int(request.args.get("limit", 20))
        offset = int(request.args.get("offset", 0))
    except ValueError:
        return jsonify({"error": "Invalid pagination parameters."}), 400
    return _catalog_call(lambda: jsonify(CATALOG.search(query, kind=kind, limit=limit, offset=offset)))


@app.route("/api/music/artist/<browse_id>")
def music_artist(browse_id):
    if not mc.BROWSE_ID_RE.match(browse_id or ""):
        return jsonify({"error": "Artist not found."}), 404
    return _catalog_call(lambda: jsonify(CATALOG.artist(browse_id)))


@app.route("/api/music/artist/<browse_id>/albums")
def music_artist_albums(browse_id):
    if not mc.BROWSE_ID_RE.match(browse_id or ""):
        return jsonify({"error": "Artist not found."}), 404
    params = (request.args.get("params") or "").strip()
    if not mc.PARAMS_RE.match(params):
        return jsonify({"error": "Valid browse params are required."}), 400
    return _catalog_call(lambda: jsonify(CATALOG.artist_albums(browse_id, params)))


@app.route("/api/music/album/<browse_id>")
def music_album(browse_id):
    if not mc.BROWSE_ID_RE.match(browse_id or ""):
        return jsonify({"error": "Album not found."}), 404
    return _catalog_call(lambda: jsonify(CATALOG.album(browse_id)))


@app.route("/api/music/lyrics/<video_id>")
def music_lyrics(video_id):
    vid = _extract_youtube_id(video_id)
    if not vid:
        return jsonify({"error": "Valid video ID required."}), 400
    return _catalog_call(lambda: jsonify(CATALOG.lyrics(vid)))


@app.route("/api/playlist-import", methods=["POST"])
def import_playlist():
    data = request.get_json(silent=True) or {}
    pl_id = _extract_playlist_id(data.get("url"))
    if not pl_id:
        return jsonify({"error": "A valid YouTube playlist URL is required."}), 400

    try:
        result = CATALOG.playlist(pl_id)
        if result["tracks"]:
            return jsonify(
                {
                    "title": result["title"],
                    "count": len(result["tracks"]),
                    "tracks": result["tracks"],
                    "limit": result.get("limit", mc.PLAYLIST_IMPORT_LIMIT),
                    "total": result.get("total"),
                    "truncated": bool(result.get("truncated")),
                }
            )
    except mc.Busy as busy:
        return _busy_response(busy)
    except Exception:
        logger.warning("YouTube Music playlist %s failed; using yt-dlp", pl_id, exc_info=True)

    fallback_limit = 100
    try:
        info = _flat_playlist(f"https://www.youtube.com/playlist?list={pl_id}", fallback_limit)
        if not info:
            return jsonify({"error": "Playlist not found or private."}), 404
        pl_title = (info.get("title") or "Imported Playlist").strip()[:80]
        raw_entries = info.get("entries") or []
        raw_count = len(raw_entries)
        tracks = [t for t in (_flat_entry_track(e) for e in raw_entries) if t]
        total = mc._parse_track_count(info.get("playlist_count"))
        truncated = bool(
            raw_count >= fallback_limit and (total is None or total > raw_count)
        )
        return jsonify(
            {
                "title": pl_title,
                "count": len(tracks),
                "tracks": tracks,
                "limit": fallback_limit,
                "total": total,
                "truncated": truncated,
            }
        )
    except mc.Busy as busy:
        return _busy_response(busy)
    except Exception as e:
        logger.exception("Failed to import playlist %s", pl_id)
        err = friendly_error(str(e)) or "Failed to import YouTube playlist."
        return jsonify({"error": err}), 500


def _get_cached_response(video_id, mode):
    with AUDIO_LOCK:
        cached_token = VIDEO_CACHE.get((video_id, mode))
        cached_entry = AUDIO_FILES.get(cached_token) if cached_token else None
        if cached_entry and os.path.isfile(cached_entry["path"]):
            cached_entry["last_access"] = time.time()
            return {
                "file_id": cached_token,
                "filename": cached_entry["filename"],
                "ext": cached_entry["ext"],
                "size": cached_entry["size"],
                "mode": mode,
                "cached": True,
            }
    return None


@app.route("/api/download", methods=["POST"])
def download_audio():
    data = request.get_json(silent=True) or {}
    video_id = _extract_youtube_id(data.get("url"))
    if not video_id:
        return jsonify({"error": "A valid YouTube URL is required"}), 400
    mode = str(data.get("mode", "mp3")).lower()
    if mode not in FORMAT_BY_MODE:
        mode = "stream"
    url = f"https://www.youtube.com/watch?v={video_id}"
    cache_key = (video_id, mode)

    # Check cache or join an in-flight download for the same (video_id, mode)
    cached = _get_cached_response(video_id, mode)
    if cached:
        return jsonify(cached)
    remembered = _remembered_failure(video_id)
    if remembered is not None:
        return remembered

    wait_job = None
    with AUDIO_LOCK:
        existing_job = INFLIGHT_JOBS.get(cache_key)
        if existing_job is not None:
            wait_job = existing_job
        else:
            # Double-check cache before claiming slot
            cached_token = VIDEO_CACHE.get(cache_key)
            cached_entry = AUDIO_FILES.get(cached_token) if cached_token else None
            if cached_entry and os.path.isfile(cached_entry["path"]):
                cached_entry["last_access"] = time.time()
                return jsonify(
                    {
                        "file_id": cached_token,
                        "filename": cached_entry["filename"],
                        "ext": cached_entry["ext"],
                        "size": cached_entry["size"],
                        "mode": mode,
                        "cached": True,
                    }
                )
            my_job = {"event": threading.Event(), "error": None, "status": 500, "retry_after": None}
            INFLIGHT_JOBS[cache_key] = my_job

    if wait_job is not None:
        finished = wait_job["event"].wait(timeout=120)
        if not finished:
            return jsonify({"error": "Audio preparation timed out. Please try again."}), 504
        cached = _get_cached_response(video_id, mode)
        if cached:
            return jsonify(cached)
        return _error_response(
            wait_job["error"] or "Failed to extract audio.", wait_job["status"], wait_job.get("retry_after")
        )

    token = uuid.uuid4().hex
    evicted_paths = []
    have_slot = False

    try:
        have_slot = DOWNLOAD_SLOTS.acquire(timeout=SLOT_WAIT_SECONDS)
        if not have_slot:
            my_job["error"] = "The server is busy preparing other songs. Retrying shortly."
            my_job["status"] = 503
            my_job["retry_after"] = BUSY_RETRY_AFTER_SECONDS
            return _error_response(my_job["error"], 503, BUSY_RETRY_AFTER_SECONDS)

        # Fast-path MP3 conversion if native stream file is already cached on disk!
        existing_stream = None
        if mode == "mp3":
            with AUDIO_LOCK:
                s_token = VIDEO_CACHE.get((video_id, "stream"))
                s_entry = AUDIO_FILES.get(s_token) if s_token else None
                if s_entry and os.path.isfile(s_entry["path"]):
                    # Reading it counts as use: keeps the pruner from evicting it mid-convert.
                    s_entry["last_access"] = time.time()
                    existing_stream = dict(s_entry)

        if existing_stream:
            filepath = os.path.join(AUDIO_DIR, f"{token}.mp3")
            _convert_with_ffmpeg(existing_stream["path"], filepath, codec="mp3")
            base_title = os.path.splitext(existing_stream["filename"])[0]
            ext = "mp3"
            filename = f"{base_title}.mp3"
        else:
            DOWNLOAD_PACER.acquire()
            opts = _base_ydl_opts(format_selector=FORMAT_BY_MODE[mode])
            opts["outtmpl"] = os.path.join(AUDIO_DIR, token + ".%(ext)s")
            opts["ffmpeg_location"] = FFMPEG_PATH
            opts["match_filter"] = yt_dlp.utils.match_filter_func(
                f"!is_live & duration <= {MAX_DURATION_SECONDS}"
            )
            if mode == "mp3":
                opts["postprocessors"] = [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "0",
                    }
                ]

            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if not info:
                    msg = f"Live streams and videos longer than {MAX_DURATION_SECONDS // 60} minutes are not supported."
                    my_job["error"] = msg
                    my_job["status"] = 400
                    _remember_failure(video_id, 400, msg, PERMANENT_FAILURE_TTL)
                    return jsonify({"error": msg}), 400
                if "entries" in info and len(info["entries"]) > 0:
                    info = info["entries"][0]

            produced = glob.glob(os.path.join(AUDIO_DIR, token + ".*"))
            if not produced:
                msg = f"Live streams, unavailable videos, or tracks over {MAX_DURATION_SECONDS // 60} min cannot be played."
                my_job["error"] = msg
                my_job["status"] = 400
                _remember_failure(video_id, 400, msg, PERMANENT_FAILURE_TTL)
                return jsonify({"error": msg}), 400

            filepath = max(produced, key=os.path.getmtime)
            ext = os.path.splitext(filepath)[1].lstrip(".").lower() or ("mp3" if mode == "mp3" else "m4a")

            # Guarantee universal playback (incl. iOS Safari) if YouTube only provided webm/opus
            if mode != "mp3" and ext not in IOS_NATIVE_AUDIO_EXTS:
                converted_path = os.path.join(AUDIO_DIR, f"{token}_aac.m4a")
                _convert_with_ffmpeg(filepath, converted_path, codec="aac")
                _unlink_quiet(filepath)
                filepath = converted_path
                ext = "m4a"

            filename = f"{_safe_filename(info.get('title') or 'audio')}.{ext}"

        size = os.path.getsize(filepath)
        now = time.time()
        with AUDIO_LOCK:
            AUDIO_FILES[token] = {
                "path": filepath,
                "filename": filename,
                "ext": ext,
                "video_id": video_id,
                "mode": mode,
                "size": size,
                "created": now,
                "last_access": now,
            }
            VIDEO_CACHE[cache_key] = token
            evicted_paths = _enforce_disk_quota_locked()

        for p in evicted_paths:
            _unlink_quiet(p)

        return jsonify(
            {
                "file_id": token,
                "filename": filename,
                "ext": ext,
                "size": size,
                "mode": mode,
                "cached": False,
            }
        )
    except mc.Busy as busy:
        my_job["error"] = str(busy)
        my_job["status"] = 503
        my_job["retry_after"] = busy.retry_after
        return _busy_response(busy)
    except Exception as e:
        logger.exception("Failed to download audio for %s (mode=%s)", video_id, mode)
        for leftover in glob.glob(os.path.join(AUDIO_DIR, token + "*")):
            _unlink_quiet(leftover)
        status, err, remember_for = classify_failure(str(e))
        retry_after = remember_for if status == 503 else None
        _remember_failure(video_id, status, err, remember_for)
        my_job["error"] = err
        my_job["status"] = status
        my_job["retry_after"] = retry_after
        return _error_response(err, status, retry_after)
    finally:
        if have_slot:
            DOWNLOAD_SLOTS.release()
        with AUDIO_LOCK:
            job = INFLIGHT_JOBS.pop(cache_key, None)
            if job:
                job["event"].set()


@app.route("/api/file/<file_id>")
def serve_audio(file_id):
    with AUDIO_LOCK:
        entry = AUDIO_FILES.get(file_id)
        if entry:
            entry["last_access"] = time.time()
    if not entry or not os.path.isfile(entry["path"]):
        return jsonify({"error": "Audio file expired or not found. Try again."}), 404

    download = request.args.get("download") == "1"
    try:
        resp = send_file(
            entry["path"],
            mimetype=_audio_mimetype(entry["ext"]),
            as_attachment=download,
            download_name=entry["filename"],
            conditional=True,
        )
    except FileNotFoundError:
        # Pruned or evicted between the check above and the open.
        with AUDIO_LOCK:
            if AUDIO_FILES.get(file_id) is entry:
                AUDIO_FILES.pop(file_id, None)
        return jsonify({"error": "Audio file expired or not found. Try again."}), 404
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    app.run(host=host, port=PORT, debug=False, threaded=True)

"""YouTube Music catalog: song/artist radio, playlists, moods & genres, charts.

Every call to YouTube goes through one Governor (spaced out, refused while YouTube is
bot-checking us) and most answers are cached, so one popular mood page or song radio costs
one request per cache period no matter how many people open it.
"""
import copy
import math
import random
import re
import unicodedata
import threading
import time
from collections import OrderedDict

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{2,80}$")
BROWSE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,80}$")
PARAMS_RE = re.compile(r"^[A-Za-z0-9_%=-]{4,200}$")
COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
SEARCH_TYPES = frozenset({"songs", "artists", "albums"})
PLAYLIST_IMPORT_LIMIT = 200
MAX_RELATED_ARTISTS = 10
MAX_TIMED_LYRIC_LINES = 500
MAX_TIMED_LYRIC_TEXT = 300
_NOTE_ONLY_RE = re.compile(r"^[\s\u2669-\u266c\U0001f3b5\U0001f3b6]+$")

HOUR = 60 * 60
YTMUSIC_TIMEOUT_SECONDS = 15


class Busy(Exception):
    """YouTube lookups are paused or queued too long: retry after `retry_after` seconds."""

    def __init__(self, retry_after, message="YouTube lookups are paused briefly to avoid rate limits."):
        super().__init__(message)
        self.retry_after = max(1, int(math.ceil(retry_after)))


class Governor:
    """Spaces calls out across all threads: at most one start per `min_interval` (+ jitter).

    A caller that would wait longer than `max_wait` gets Busy instead of piling up, and
    nothing starts while `paused_for()` reports seconds left (YouTube bot check).
    """

    def __init__(self, min_interval, jitter=0.0, max_wait=8.0, paused_for=None,
                 clock=time.monotonic, sleep=time.sleep):
        self.min_interval = float(min_interval)
        self.jitter = float(jitter)
        self.max_wait = float(max_wait)
        self.paused_for = paused_for
        self._clock = clock
        self._sleep = sleep
        self._next = None
        self._lock = threading.Lock()

    def acquire(self):
        if self.paused_for is not None:
            left = self.paused_for()
            if left > 0:
                raise Busy(left)
        with self._lock:
            now = self._clock()
            start = now if self._next is None else max(now, self._next)
            wait = start - now
            if wait > self.max_wait:
                raise Busy(wait, "YouTube lookups are queued. Retrying shortly.")
            self._next = start + self.min_interval + (random.uniform(0, self.jitter) if self.jitter else 0)
        if wait > 0:
            self._sleep(wait)


class TTLCache:
    """Bounded cache with single-flight loading: concurrent misses for a key run one load.

    Failures are remembered for `error_ttl` so retries do not hammer YouTube; Busy is never
    remembered (the governor already answers it without a request).
    """

    def __init__(self, ttl, error_ttl=30, max_entries=512, clock=time.monotonic, wait_timeout=90):
        self.ttl = ttl
        self.error_ttl = error_ttl
        self.max_entries = max_entries
        self.wait_timeout = wait_timeout
        self._clock = clock
        self._data = OrderedDict()  # key -> (expires_at, ok, value or exception)
        self._inflight = {}
        self._lock = threading.Lock()

    def __len__(self):
        return len(self._data)

    def clear(self):
        with self._lock:
            self._data.clear()

    def _store_locked(self, key, ok, value, ttl):
        if ttl > 0:
            self._data[key] = (self._clock() + ttl, ok, value)
            self._data.move_to_end(key)
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)

    def get_or_load(self, key, loader, ttl=None):
        """Return (value, came_from_cache). Raises the loader's exception."""
        while True:
            with self._lock:
                hit = self._data.get(key)
                if hit is not None:
                    if hit[0] > self._clock():
                        self._data.move_to_end(key)
                        if hit[1]:
                            return hit[2], True
                        raise hit[2]
                    del self._data[key]
                slot = self._inflight.get(key)
                owner = slot is None
                if owner:
                    slot = {"event": threading.Event(), "done": False, "value": None, "error": None}
                    self._inflight[key] = slot
            if not owner:
                if not slot["event"].wait(self.wait_timeout):
                    raise Busy(10, "Still waiting for YouTube. Try again shortly.")
                if slot["error"] is not None:
                    raise slot["error"]
                if slot["done"]:
                    return slot["value"], True
                continue
            try:
                value = loader()
            except Busy as exc:
                slot["error"] = exc
                with self._lock:
                    self._inflight.pop(key, None)
                slot["event"].set()
                raise
            except Exception as exc:
                slot["error"] = exc
                with self._lock:
                    self._store_locked(key, False, exc, self.error_ttl)
                    self._inflight.pop(key, None)
                slot["event"].set()
                raise
            except BaseException as exc:
                slot["error"] = exc
                with self._lock:
                    self._inflight.pop(key, None)
                slot["event"].set()
                raise
            slot["value"] = value
            slot["done"] = True
            with self._lock:
                self._store_locked(key, True, value, self.ttl if ttl is None else ttl)
                self._inflight.pop(key, None)
            slot["event"].set()
            return value, False


def format_duration(seconds):
    seconds = int(seconds or 0)
    if seconds <= 0:
        return "0:00"
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _parse_length(text):
    if not isinstance(text, str) or not re.fullmatch(r"\d{1,3}(?::\d{1,2}){0,2}", text.strip()):
        return 0
    total = 0
    for part in text.strip().split(":"):
        total = total * 60 + int(part)
    return total


def _best_thumbnail(item):
    thumbs = item.get("thumbnails") or item.get("thumbnail") or []
    if isinstance(thumbs, dict):
        thumbs = thumbs.get("thumbnails") or []
    best = None
    for t in thumbs if isinstance(thumbs, list) else []:
        if isinstance(t, dict) and isinstance(t.get("url"), str) and t["url"].startswith("https://"):
            if best is None or (t.get("width") or 0) >= (best.get("width") or 0):
                best = t
    return best["url"] if best else None


def _artist_names(item):
    artists = [a for a in item.get("artists") or [] if isinstance(a, dict) and a.get("name")]
    named = [a for a in artists if a.get("id")] or artists
    if named:
        return ", ".join(a["name"] for a in named)
    author = item.get("author")
    return author if isinstance(author, str) and author else "YouTube"


ARTIST_ID_RE = re.compile(r"UC[A-Za-z0-9_-]{22}")


def _artist_refs(item):
    """The song's artists that have a channel, so the app can open their page: at most five."""
    out = []
    for a in item.get("artists") or []:
        if isinstance(a, dict) and isinstance(a.get("id"), str) and ARTIST_ID_RE.fullmatch(a["id"]) and isinstance(a.get("name"), str) and a["name"].strip():
            name = "".join(" " if unicodedata.category(c) == "Cc" else c for c in a["name"]).strip()[:120]
            if name:
                out.append({"id": a["id"], "name": name})
    return out[:5]


def track_from_ytmusic(item):
    """A YouTube Music song/video dict -> an M-Lib track, or None if it cannot be played."""
    if not isinstance(item, dict) or item.get("isAvailable") is False:
        return None
    vid = item.get("videoId")
    if not isinstance(vid, str) or not VIDEO_ID_RE.match(vid):
        return None
    seconds = item.get("duration_seconds") or _parse_length(item.get("length") or item.get("duration"))
    seconds = int(seconds) if isinstance(seconds, (int, float)) else 0
    track = {
        "id": vid,
        "title": str(item.get("title") or "Untitled")[:300],
        "author": _artist_names(item)[:200],
        "duration": format_duration(seconds),
        "seconds": seconds,
        "thumbnail": _best_thumbnail(item) or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        "url": f"https://www.youtube.com/watch?v={vid}",
    }
    artists = _artist_refs(item)
    if artists:
        track["artists"] = artists
    return track


def tracks_from_ytmusic(items):
    seen = set()
    out = []
    for item in items or []:
        track = track_from_ytmusic(item)
        if track and track["id"] not in seen:
            seen.add(track["id"])
            out.append(track)
    return out


def _playlist_card(item):
    pid = item.get("playlistId") if isinstance(item, dict) else None
    if not isinstance(pid, str) or not PLAYLIST_ID_RE.match(pid):
        return None
    return {
        "id": pid,
        "title": str(item.get("title") or "Playlist")[:200],
        "thumbnail": _best_thumbnail(item),
        "description": str(item.get("description") or "")[:300],
    }


def _related_artist_card(item, self_channel_id):
    if not isinstance(item, dict):
        return None
    bid = item.get("browseId")
    if not isinstance(bid, str) or not bid.startswith("UC") or not BROWSE_ID_RE.match(bid) or bid == self_channel_id:
        return None
    name = item.get("title") or item.get("artist") or item.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    return {
        "id": bid,
        "name": name.strip()[:120],
        "thumbnail": _best_thumbnail(item),
    }


def _parse_ms_int(raw):
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, str) and re.fullmatch(r"\d+", raw.strip()):
        return int(raw.strip())
    return None


def _parse_timed_lyric_lines(raw_lyrics):
    if not isinstance(raw_lyrics, list):
        return []
    lines = []
    prev_start = -1
    for entry in raw_lyrics:
        if len(lines) >= MAX_TIMED_LYRIC_LINES:
            break
        if isinstance(entry, dict):
            start_raw = entry.get("start_time") if "start_time" in entry else entry.get("start")
            end_raw = entry.get("end_time") if "end_time" in entry else entry.get("end")
            text_raw = entry.get("text")
        else:
            start_raw = getattr(entry, "start_time", None)
            end_raw = getattr(entry, "end_time", None)
            text_raw = getattr(entry, "text", None)
        start = _parse_ms_int(start_raw)
        end = _parse_ms_int(end_raw)
        if start is None or end is None or end < start or start < prev_start:
            continue
        if not isinstance(text_raw, str):
            continue
        text = text_raw.strip()[:MAX_TIMED_LYRIC_TEXT]
        if not text:
            continue
        prev_start = start
        lines.append({"start": start, "end": end, "text": text})
    return lines


def _plain_text_from_timed_lines(lines):
    out = []
    for line in lines:
        txt = line["text"]
        if _NOTE_ONLY_RE.match(txt):
            if out and out[-1] != "":
                out.append("")
        else:
            out.append(txt)
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out)


def _extract_plain_lyrics_text(raw_lyrics):
    if isinstance(raw_lyrics, list):
        parts = []
        for line in raw_lyrics:
            if isinstance(line, dict):
                txt = line.get("text")
            elif isinstance(line, str):
                txt = line
            else:
                txt = getattr(line, "text", None)
            if isinstance(txt, str) and txt.strip():
                parts.append(txt.strip())
        return "\n".join(parts).strip()
    if isinstance(raw_lyrics, str):
        return raw_lyrics.strip()
    return ""


def _clean_lyrics_source(data):
    source = data.get("source") if isinstance(data, dict) else None
    return str(source).strip()[:120] if isinstance(source, str) and source.strip() else None


def _artist_card(item):
    if not isinstance(item, dict):
        return None
    bid = item.get("browseId")
    if not isinstance(bid, str) or not BROWSE_ID_RE.match(bid):
        return None
    name = item.get("artist") or item.get("name") or item.get("title")
    if not isinstance(name, str) or not name.strip():
        return None
    subs = item.get("subscribers") or ""
    return {
        "id": bid,
        "name": name.strip()[:120],
        "subscribers": str(subs).strip()[:40] if subs else "",
        "thumbnail": _best_thumbnail(item),
    }


def _album_card(item):
    if not isinstance(item, dict):
        return None
    bid = item.get("browseId")
    if not isinstance(bid, str) or not BROWSE_ID_RE.match(bid):
        return None
    title = item.get("title")
    if not isinstance(title, str) or not title.strip():
        return None
    artist = _artist_names(item) if item.get("artists") else (
        str(item.get("artist") or "").strip() if isinstance(item.get("artist"), str) else ""
    )
    year = item.get("year")
    year_str = str(year).strip()[:12] if year not in (None, "") else ""
    album_type = item.get("type")
    type_str = str(album_type).strip()[:40] if isinstance(album_type, str) and album_type.strip() else ""
    return {
        "id": bid,
        "title": title.strip()[:200],
        "artist": artist[:200],
        "year": year_str,
        "type": type_str,
        "thumbnail": _best_thumbnail(item),
    }


def _dedupe_cards(items, parser):
    seen = set()
    out = []
    for raw in items or []:
        card = parser(raw)
        if card and card["id"] not in seen:
            seen.add(card["id"])
            out.append(card)
    return out


def _parse_track_count(raw):
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, str):
        m = re.search(r"(\d[\d,]*)", raw)
        if m:
            try:
                val = int(m.group(1).replace(",", ""))
                return val if val >= 0 else None
            except ValueError:
                return None
    return None


def _walk_playlist_cards(node, out, seen):
    """Find playlist tiles anywhere in a raw browse response (survives layout changes)."""
    if isinstance(node, dict):
        tile = node.get("musicTwoRowItemRenderer")
        if isinstance(tile, dict):
            browse_id = (((tile.get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId") or "")
            if browse_id.startswith("VL") and PLAYLIST_ID_RE.match(browse_id[2:]) and browse_id not in seen:
                seen.add(browse_id)
                title = "".join(r.get("text", "") for r in (tile.get("title") or {}).get("runs") or [] if isinstance(r, dict))
                thumbs = (((tile.get("thumbnailRenderer") or {}).get("musicThumbnailRenderer") or {})
                          .get("thumbnail") or {}).get("thumbnails") or []
                out.append({
                    "id": browse_id[2:],
                    "title": (title or "Playlist")[:200],
                    "thumbnail": _best_thumbnail({"thumbnails": thumbs}),
                    "description": "",
                })
        for value in node.values():
            _walk_playlist_cards(value, out, seen)
    elif isinstance(node, list):
        for value in node:
            _walk_playlist_cards(value, out, seen)
    return out


def _timeout_session(timeout):
    import requests

    class TimeoutSession(requests.Session):
        def request(self, *args, **kwargs):
            kwargs.setdefault("timeout", timeout)
            return super().request(*args, **kwargs)

    return TimeoutSession()


class Catalog:
    def __init__(self, governor, is_bot_check=None, on_bot_check=None):
        self.governor = governor
        self.is_bot_check = is_bot_check or (lambda exc: False)
        self.on_bot_check = on_bot_check or (lambda: 0)
        self._ytmusic = None
        self._client_lock = threading.Lock()
        self.radio_cache = TTLCache(ttl=6 * HOUR, error_ttl=60, max_entries=2000)
        self.playlist_cache = TTLCache(ttl=6 * HOUR, error_ttl=60, max_entries=1000)
        self.browse_cache = TTLCache(ttl=24 * HOUR, error_ttl=120, max_entries=500)
        self.search_cache = TTLCache(ttl=15 * 60, error_ttl=30, max_entries=1000)
        self.lyrics_cache = TTLCache(ttl=24 * HOUR, error_ttl=60, max_entries=2000)

    def reset(self, ytmusic=None):
        with self._client_lock:
            self._ytmusic = ytmusic
        for cache in (self.radio_cache, self.playlist_cache, self.browse_cache, self.search_cache, self.lyrics_cache):
            cache.clear()

    def _client(self):
        with self._client_lock:
            if self._ytmusic is None:
                from ytmusicapi import YTMusic

                self._ytmusic = YTMusic(requests_session=_timeout_session(YTMUSIC_TIMEOUT_SECONDS))
            return self._ytmusic

    def _cloned_client(self):
        """Shallow clone of the shared YTMusic client with its own deep-copied context.

        ytmusicapi's as_mobile() mutates self.context in place and is not thread-safe; cloning
        under _client_lock (never held during I/O) keeps the shared client WEB_REMIX forever.
        """
        with self._client_lock:
            if self._ytmusic is None:
                from ytmusicapi import YTMusic

                self._ytmusic = YTMusic(requests_session=_timeout_session(YTMUSIC_TIMEOUT_SECONDS))
            clone = copy.copy(self._ytmusic)
            if hasattr(self._ytmusic, "context"):
                clone.context = copy.deepcopy(self._ytmusic.context)
            return clone

    def call(self, name, *args, **kwargs):
        """One paced request to YouTube Music. A bot check becomes Busy and pauses everything."""
        self.governor.acquire()
        client = self._cloned_client() if (name == "get_lyrics" and kwargs.get("timestamps")) else self._client()
        try:
            return getattr(client, name)(*args, **kwargs)
        except Busy:
            raise
        except Exception as exc:
            if self.is_bot_check(exc):
                raise Busy(self.on_bot_check() or 60) from exc
            raise

    # --- lookups -------------------------------------------------------------------------
    def song_radio(self, video_id):
        """Uncached: the caller caches the final answer (including any fallback)."""
        data = self.call("get_watch_playlist", videoId=video_id, limit=50)
        return tracks_from_ytmusic((data or {}).get("tracks"))

    def playlist(self, playlist_id):
        def load():
            data = self.call("get_playlist", playlist_id, limit=PLAYLIST_IMPORT_LIMIT) or {}
            raw_tracks = data.get("tracks") or []
            raw_count = len(raw_tracks)
            tracks = tracks_from_ytmusic(raw_tracks)
            total = _parse_track_count(data.get("trackCount"))
            truncated = bool(
                raw_count >= PLAYLIST_IMPORT_LIMIT and (total is None or total > raw_count)
            )
            return {
                "title": str(data.get("title") or "Playlist")[:120],
                "tracks": tracks,
                "limit": PLAYLIST_IMPORT_LIMIT,
                "total": total,
                "truncated": truncated,
            }

        return self.playlist_cache.get_or_load(playlist_id, load)[0]

    def moods(self):
        def load():
            data = self.call("get_mood_categories") or {}
            sections = []
            for title, items in data.items():
                clean = [
                    {"title": str(i["title"])[:80], "params": i["params"]}
                    for i in items or []
                    if isinstance(i, dict) and i.get("title") and isinstance(i.get("params"), str)
                    and PARAMS_RE.match(i["params"])
                ]
                if clean:
                    sections.append({"title": str(title)[:80], "items": clean})
            return {"sections": sections}

        return self.browse_cache.get_or_load(("moods",), load)[0]

    def mood_playlists(self, params):
        def load():
            try:
                items = self.call("get_mood_playlists", params) or []
                return {"playlists": [c for c in (_playlist_card(i) for i in items) if c][:60]}
            except (KeyError, IndexError, TypeError):
                # ytmusicapi cannot parse some genre pages (mixed shelves): read tiles ourselves.
                raw = self.call("_send_request", "browse",
                                {"browseId": "FEmusic_moods_and_genres_category", "params": params})
                return {"playlists": _walk_playlist_cards(raw, [], set())[:60]}

        return self.browse_cache.get_or_load(("mood", params), load)[0]

    def charts(self, country):
        def load():
            data = self.call("get_charts", country) or {}
            cards = []
            for value in data.values():
                items = value.get("items") if isinstance(value, dict) else value
                for item in items if isinstance(items, list) else []:
                    card = _playlist_card(item)
                    if card and all(c["id"] != card["id"] for c in cards):
                        cards.append(card)
            return {"country": country, "playlists": cards}

        return self.browse_cache.get_or_load(("charts", country), load, ttl=6 * HOUR)[0]

    def artist_radio(self, query):
        key = re.sub(r"\s+", " ", query.strip().lower())

        def load():
            results = self.call("search", query, filter="artists", limit=3) or []
            artist = next((r for r in results if isinstance(r, dict) and r.get("browseId")), None)
            if artist is None:
                return {"artist": query, "tracks": []}
            info = self.call("get_artist", artist["browseId"]) or {}
            playlist_id = info.get("radioId") or info.get("shuffleId")
            name = info.get("name") or artist.get("artist") or query
            if not playlist_id:
                return {"artist": name, "tracks": []}
            data = self.call("get_watch_playlist", playlistId=playlist_id, limit=50) or {}
            return {"artist": name, "tracks": tracks_from_ytmusic(data.get("tracks"))}

        return self.browse_cache.get_or_load(("artist", key), load)[0]

    def search(self, query, kind="songs", limit=20, offset=0):
        kind = kind if kind in SEARCH_TYPES else "songs"
        limit = max(1, min(50, int(limit)))
        offset = max(0, min(100, int(offset)))
        norm = re.sub(r"\s+", " ", query.strip().lower())
        bucket = 60 if offset + limit <= 60 else 100

        def load():
            raw = self.call("search", query.strip(), filter=kind, limit=bucket) or []
            raw_count = len(raw) if isinstance(raw, list) else 0
            if kind == "songs":
                parsed = tracks_from_ytmusic(raw)
            elif kind == "artists":
                parsed = _dedupe_cards(raw, _artist_card)
            else:
                parsed = _dedupe_cards(raw, _album_card)
            return {"items": parsed, "raw_count": raw_count}

        entry = self.search_cache.get_or_load(("search", kind, norm, bucket), load)[0]
        items = entry["items"]
        raw_count = entry["raw_count"]
        page = items[offset : offset + limit]
        has_more = (offset + len(page) < len(items)) or (bucket < 100 and raw_count >= bucket)
        return {
            "type": kind,
            "items": page,
            "offset": offset,
            "limit": limit,
            "total": len(items),
            "hasMore": has_more,
        }

    def artist(self, channel_id):
        def load():
            data = self.call("get_artist", channel_id) or {}
            songs_sec = data.get("songs") if isinstance(data.get("songs"), dict) else {}
            albums_sec = data.get("albums") if isinstance(data.get("albums"), dict) else {}
            singles_sec = data.get("singles") if isinstance(data.get("singles"), dict) else {}
            related_sec = data.get("related") if isinstance(data.get("related"), dict) else {}
            related = _dedupe_cards(
                related_sec.get("results"),
                lambda item: _related_artist_card(item, channel_id),
            )[:MAX_RELATED_ARTISTS]

            songs_browse = songs_sec.get("browseId")
            songs_browse_id = (
                songs_browse
                if isinstance(songs_browse, str) and PLAYLIST_ID_RE.match(songs_browse)
                else None
            )

            def _more_info(sec):
                bid = sec.get("browseId")
                params = sec.get("params")
                if (
                    isinstance(bid, str)
                    and BROWSE_ID_RE.match(bid)
                    and isinstance(params, str)
                    and PARAMS_RE.match(params)
                ):
                    return {"browseId": bid, "params": params}
                return None

            radio_id = data.get("radioId") or data.get("shuffleId")
            return {
                "id": channel_id,
                "name": str(data.get("name") or "Artist")[:120],
                "description": str(data.get("description") or "")[:600],
                "subscribers": str(data.get("subscribers") or "")[:40],
                "thumbnail": _best_thumbnail(data),
                "radioId": radio_id if isinstance(radio_id, str) and PLAYLIST_ID_RE.match(radio_id) else None,
                "songs": tracks_from_ytmusic(songs_sec.get("results")),
                "songsBrowseId": songs_browse_id,
                "albums": _dedupe_cards(albums_sec.get("results"), _album_card),
                "albumsMore": _more_info(albums_sec),
                "singles": _dedupe_cards(singles_sec.get("results"), _album_card),
                "singlesMore": _more_info(singles_sec),
                "related": related,
            }

        return self.browse_cache.get_or_load(("artist_page", channel_id), load)[0]

    def artist_albums(self, channel_id, params):
        def load():
            raw = self.call("get_artist_albums", channel_id, params, limit=100) or []
            return {"items": _dedupe_cards(raw, _album_card)}

        return self.browse_cache.get_or_load(("artist_albums", channel_id, params), load)[0]

    def album(self, browse_id):
        def load():
            data = self.call("get_album", browse_id) or {}
            thumb = _best_thumbnail(data)
            album_artists = [
                {"id": a["id"], "name": str(a["name"])[:120]}
                for a in (data.get("artists") or [])
                if isinstance(a, dict)
                and a.get("name")
                and isinstance(a.get("id"), str)
                and BROWSE_ID_RE.match(a["id"])
            ]
            fallback_author = _artist_names(data)
            raw_tracks = []
            for t in data.get("tracks") or []:
                if not isinstance(t, dict):
                    continue
                enriched = dict(t)
                if not enriched.get("thumbnails") and not enriched.get("thumbnail") and thumb:
                    enriched["thumbnails"] = [{"url": thumb, "width": 544}]
                if not enriched.get("artists") and fallback_author:
                    enriched["author"] = fallback_author
                raw_tracks.append(enriched)
            year = data.get("year")
            return {
                "id": browse_id,
                "title": str(data.get("title") or "Album")[:200],
                "artist": fallback_author[:200],
                "artists": album_artists,
                "year": str(year).strip()[:12] if year not in (None, "") else "",
                "thumbnail": thumb,
                "tracks": tracks_from_ytmusic(raw_tracks),
            }

        return self.browse_cache.get_or_load(("album", browse_id), load)[0]

    def lyrics(self, video_id):
        def load():
            watch = self.call("get_watch_playlist", videoId=video_id, limit=5) or {}
            lyrics_id = watch.get("lyrics")
            if not isinstance(lyrics_id, str) or not lyrics_id.strip():
                return {"found": False, "lyrics": None, "source": None}
            lid = lyrics_id.strip()

            # Ask YouTube for timed lyrics first (isolated cloned client so as_mobile() never
            # mutates the shared client's context).
            timed_data = None
            try:
                timed_data = self.call("get_lyrics", lid, timestamps=True)
            except Busy:
                raise
            except Exception:
                timed_data = None

            mobile_fallback_text = ""
            mobile_fallback_source = None
            if isinstance(timed_data, dict):
                raw_timed = timed_data.get("lyrics")
                lines = _parse_timed_lyric_lines(raw_timed)
                if lines:
                    text = _plain_text_from_timed_lines(lines).strip()[:20000]
                    if text:
                        return {
                            "found": True,
                            "lyrics": text,
                            "source": _clean_lyrics_source(timed_data),
                            "lines": lines,
                        }
                mobile_fallback_text = _extract_plain_lyrics_text(raw_timed)
                mobile_fallback_source = _clean_lyrics_source(timed_data)

            # No timings in the mobile response: do the plain call so verse blank lines stay
            # identical to today; only fall back to mobile text if the plain call fails.
            try:
                data = self.call("get_lyrics", lid) or {}
            except Busy:
                raise
            except Exception:
                if mobile_fallback_text:
                    return {
                        "found": True,
                        "lyrics": mobile_fallback_text[:20000],
                        "source": mobile_fallback_source,
                    }
                raise

            raw_lyrics = data.get("lyrics") if isinstance(data, dict) else None
            text = _extract_plain_lyrics_text(raw_lyrics)
            if text:
                return {"found": True, "lyrics": text[:20000], "source": _clean_lyrics_source(data)}
            if mobile_fallback_text:
                return {
                    "found": True,
                    "lyrics": mobile_fallback_text[:20000],
                    "source": mobile_fallback_source,
                }
            return {"found": False, "lyrics": None, "source": None}

        return self.lyrics_cache.get_or_load(video_id, load)[0]

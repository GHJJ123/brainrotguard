"""Cache management: channel cache, catalog builders, YT script proxy, word filters."""

import asyncio
import datetime
import hashlib
import logging
import random
import re
import time
from urllib.parse import urlparse

import httpx

from data.child_store import ChildStore
from web.helpers import annotate_categories

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# YouTube script proxy
# ---------------------------------------------------------------------------

_YT_CACHE_TTL = 86400  # 24 hours
_YT_SCRIPTURL_RE = re.compile(r"(var\s+scriptUrl\s*=\s*)'([^']+)'")
_YT_ALLOWED_HOSTS = {"www.youtube.com", "youtube.com", "s.ytimg.com", "www.google.com"}


async def fetch_yt_scripts(state):
    """Fetch and cache the iframe API loader + widget API script from youtube.com."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get("https://www.youtube.com/iframe_api")
            resp.raise_for_status()
            raw = resp.text

            # Extract the widget API URL and rewrite it to our proxy
            m = _YT_SCRIPTURL_RE.search(raw)
            extracted_url = None
            if m:
                extracted_url = m.group(2).replace("\\/", "/")
                # Validate extracted URL against allowlist before fetching
                parsed = urlparse(extracted_url)
                if parsed.hostname not in _YT_ALLOWED_HOSTS:
                    logger.error("Rejected widget API URL with unexpected host: %s", parsed.hostname)
                    extracted_url = None
                state.yt_widget_api_url = extracted_url
                # Only rewrite scriptUrl to our proxy if the widget URL passed validation
                if extracted_url:
                    raw = _YT_SCRIPTURL_RE.sub(r"\1'\\/api\\/yt-widget-api.js'", raw)
            else:
                logger.warning("scriptUrl pattern not found in YouTube iframe API response")

            state.yt_iframe_api_cache = raw
            logger.info("YT iframe API SHA-256: %s", hashlib.sha256(raw.encode()).hexdigest())

            if extracted_url:
                resp2 = await client.get(extracted_url)
                resp2.raise_for_status()
                state.yt_widget_api_cache = resp2.text
                logger.info("YT widget API SHA-256: %s", hashlib.sha256(resp2.text.encode()).hexdigest())

            state.yt_cache_time = time.monotonic()
    except httpx.HTTPError as e:
        if getattr(state, "yt_iframe_api_cache", None) is not None:
            logger.warning("Failed to refresh YouTube scripts, serving stale cache: %s", e)
        else:
            logger.error("Failed to fetch YouTube scripts (no cache available): %s", e)


def yt_cache_stale(state) -> bool:
    return getattr(state, "yt_cache_time", 0.0) == 0.0 or (time.monotonic() - state.yt_cache_time) > _YT_CACHE_TTL


# ---------------------------------------------------------------------------
# App state initialization
# ---------------------------------------------------------------------------

def init_app_state(state):
    """Initialize cache state on app.state. Called by main.py after setting deps."""
    # YouTube script cache
    state.yt_iframe_api_cache = None
    state.yt_widget_api_cache = None
    state.yt_widget_api_url = None
    state.yt_cache_time = 0.0
    # Channel cache (per-profile)
    state.channel_caches = {}
    state.channel_cache_task = None
    # Catalog cache (per-profile)
    state.catalog_caches = {}
    state.catalog_cache_times = {}
    # Word filter cache
    state.word_filter_cache = None
    # Heartbeat dedup
    state.last_heartbeat = {}
    state.heartbeat_last_cleanup = 0.0


# ---------------------------------------------------------------------------
# Channel cache
# ---------------------------------------------------------------------------

_CHANNEL_CACHE_TTL = 1800  # default; overridden by youtube_config.channel_cache_ttl


def get_profile_cache(state, profile_id: str) -> dict:
    """Get or create the channel cache for a profile."""
    caches = state.channel_caches
    if profile_id not in caches:
        caches[profile_id] = {"channels": {}, "shorts": {}, "id_to_name": {}, "updated_at": 0.0,
                              "reloading": False, "reload_wanted": False}
    return caches[profile_id]


def _drop_removed_channels(state, profile_id: str):
    """Take channels that are no longer allowed out of a profile's cache."""
    vs = getattr(state, "video_store", None)
    if not vs:
        return
    cache = get_profile_cache(state, profile_id)
    allowed = ChildStore(vs, profile_id).get_channels_with_ids("allowed")
    keep = {key for ch_name, cid, _h, _c in allowed for key in (cid, ch_name)}
    for videos_by_channel in (cache["channels"], cache["shorts"]):
        for key in videos_by_channel.keys() - keep:
            del videos_by_channel[key]


async def _refresh_channel_cache_for_profile(state, profile_id: str):
    """Reload a profile's channels, one reload at a time.

    A reload asked for while one is running is done after it, once, however often it was asked for.
    Side by side, the older one could finish last and bring back an out-of-date channel list.
    """
    cache = get_profile_cache(state, profile_id)
    cache["reload_wanted"] = True
    if cache["reloading"]:
        return
    cache["reloading"] = True
    try:
        while cache["reload_wanted"]:
            cache["reload_wanted"] = False
            try:
                await _load_channels(state, profile_id)
            except Exception as e:
                logger.error("Channel cache refresh error for profile '%s': %s", profile_id, e)
    finally:
        cache["reloading"] = False


async def _load_channels(state, profile_id: str):
    """Fetch latest videos and Shorts for a profile's allowlisted channels."""
    vs = getattr(state, "video_store", None)
    if not vs:
        return
    cache = get_profile_cache(state, profile_id)
    child_store = ChildStore(vs, profile_id)
    allowed = child_store.get_channels_with_ids("allowed")
    if not allowed:
        cache["channels"] = {}
        cache["shorts"] = {}
        cache["id_to_name"] = {}
        cache["updated_at"] = time.monotonic()
        return
    yt_cfg = getattr(state, "youtube_config", None)
    max_vids = yt_cfg.channel_cache_results if yt_cfg else 200
    extractor = getattr(state, "extractor", None)
    if extractor:
        fetch_channel_videos = extractor.fetch_channel_videos
    else:
        from youtube.extractor import fetch_channel_videos

    async def fetch_videos(rows) -> dict[str, list[dict]]:
        tasks = [fetch_channel_videos(name, max_results=max_vids, channel_id=cid) for name, cid, _handle, _cat in rows]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        videos = {}
        for (ch_name, cid, _h, _c), result in zip(rows, results):
            if isinstance(result, Exception):
                logger.error("Channel cache fetch failed for '%s': %s", ch_name, result)
                result = []
            videos[cid or ch_name] = result
        return videos

    # The extractor returns an empty list when a fetch fails, so an empty list
    # never replaces the videos (or Shorts) that a channel already has.
    fetched = await fetch_videos(allowed)
    previous = cache["channels"]
    channels = {}
    for ch_name, cid, _h, _c in allowed:
        cache_key = cid or ch_name
        # Until its id is known, a channel is stored under its name.
        channels[cache_key] = fetched[cache_key] or previous.get(cache_key) or previous.get(ch_name, [])
    channel_id_to_name = {cid: ch_name for ch_name, cid, _h, _c in allowed if cid}

    # Fetch Shorts from each channel's /shorts tab
    shorts_enabled_val = False
    db_val = child_store.get_setting("shorts_enabled", "")
    if db_val:
        shorts_enabled_val = db_val.lower() == "true"
    elif yt_cfg:
        shorts_enabled_val = yt_cfg.shorts_enabled

    if shorts_enabled_val:
        shorts_max = max(max_vids // 4, 20)
        if extractor:
            shorts_tasks = [extractor.fetch_channel_shorts(name, max_results=shorts_max, channel_id=cid) for name, cid, _handle, _cat in allowed]
        else:
            from youtube.extractor import fetch_channel_shorts
            shorts_tasks = [fetch_channel_shorts(name, max_results=shorts_max, channel_id=cid) for name, cid, _handle, _cat in allowed]
        shorts_results = await asyncio.gather(*shorts_tasks, return_exceptions=True)
        shorts = {}
        for (ch_name, cid, _h, _c), result in zip(allowed, shorts_results):
            cache_key = cid or ch_name
            if isinstance(result, Exception):
                logger.debug("Channel shorts fetch failed for '%s': %s", ch_name, result)
                result = []
            shorts[cache_key] = result or cache["shorts"].get(cache_key, [])
    else:
        shorts = {}

    cache["channels"] = channels
    cache["shorts"] = shorts
    cache["id_to_name"] = channel_id_to_name
    _drop_removed_channels(state, profile_id)  # some may have been removed during the fetches
    cache["updated_at"] = time.monotonic()
    logger.info("Refreshed channel cache for profile '%s': %d channels, %d with shorts",
                profile_id, len(channels), sum(1 for v in shorts.values() if v))

    # The next reload can be hours away, so a channel with nothing to show gets one more try.
    # The others are on the page by now and do not wait for it. A reload already asked for does it instead.
    empty = [row for row in allowed if not channels.get(row[1] or row[0])]
    if empty and not cache["reload_wanted"]:
        channels.update(await fetch_videos(empty))
        _drop_removed_channels(state, profile_id)
        cache["updated_at"] = time.monotonic()
        still_empty = [ch_name for ch_name, cid, _h, _c in empty if not channels.get(cid or ch_name)]
        if still_empty:
            logger.warning("No videos for %d of %d channels of profile '%s' after a second try: %s",
                           len(still_empty), len(channels), profile_id, ", ".join(still_empty))


async def _refresh_all_channel_caches(state):
    """Refresh channel caches for all profiles."""
    vs = getattr(state, "video_store", None)
    if not vs:
        return
    profiles = vs.get_profiles()
    if not profiles:
        await _refresh_channel_cache_for_profile(state, "default")
        return
    for p in profiles:
        await _refresh_channel_cache_for_profile(state, p["id"])


def invalidate_channel_cache(state, profile_id: str = ""):
    """Mark cache as stale. If profile_id given, only that profile; otherwise all."""
    invalidate_catalog_cache(state)
    if profile_id:
        cache = get_profile_cache(state, profile_id)
        _drop_removed_channels(state, profile_id)
        cache["updated_at"] = 0.0
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(_refresh_channel_cache_for_profile(state, profile_id))
        except RuntimeError:
            pass
    else:
        for cache in state.channel_caches.values():
            cache["updated_at"] = 0.0
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(_refresh_all_channel_caches(state))
        except RuntimeError:
            pass


async def channel_cache_loop(state):
    """Background loop to refresh channel caches periodically."""
    await asyncio.sleep(5)
    while True:
        try:
            await _refresh_all_channel_caches(state)
        except Exception as e:
            logger.error("Channel cache refresh error: %s", e)
        yt_cfg = getattr(state, "youtube_config", None)
        ttl = yt_cfg.channel_cache_ttl if yt_cfg else _CHANNEL_CACHE_TTL
        await asyncio.sleep(ttl)


# ---------------------------------------------------------------------------
# Word filter cache
# ---------------------------------------------------------------------------

def get_word_filter_patterns(state) -> list[re.Pattern]:
    """Compile word filter patterns (cached; invalidated with catalog cache)."""
    if getattr(state, "word_filter_cache", None) is not None:
        return state.word_filter_cache
    vs = getattr(state, "video_store", None)
    if not vs:
        return []
    words = vs.get_word_filters_set()
    if not words:
        state.word_filter_cache = []
        return state.word_filter_cache
    state.word_filter_cache = [re.compile(r'\b' + re.escape(w) + r'\b', re.IGNORECASE) for w in words]
    return state.word_filter_cache


def title_matches_filter(title: str, patterns: list[re.Pattern]) -> bool:
    """Check if a video title matches any word filter pattern."""
    return any(p.search(title) for p in patterns)


# ---------------------------------------------------------------------------
# Catalog cache
# ---------------------------------------------------------------------------

def invalidate_catalog_cache(state, profile_id: str = ""):
    """Mark catalog cache and word filter cache as stale."""
    if profile_id:
        state.catalog_cache_times[profile_id] = 0.0
    else:
        for k in list(state.catalog_cache_times):
            state.catalog_cache_times[k] = 0.0
    state.word_filter_cache = None


def build_shorts_catalog(state, profile_id: str = "default") -> list[dict]:
    """Build Shorts catalog from channel cache + DB approved shorts for a profile."""
    vs = getattr(state, "video_store", None)
    child_store = ChildStore(vs, profile_id) if vs else None

    # Check shorts enabled without request — use state directly
    shorts_enabled_val = False
    if child_store:
        db_val = child_store.get_setting("shorts_enabled", "")
        if db_val:
            shorts_enabled_val = db_val.lower() == "true"
        elif getattr(state, "youtube_config", None):
            shorts_enabled_val = state.youtube_config.shorts_enabled
    if not shorts_enabled_val:
        return []

    denied_ids = child_store.get_denied_video_ids() if child_store else set()
    seen_ids = set(denied_ids)
    shorts = []

    cache = get_profile_cache(state, profile_id)
    shorts_channels = cache.get("shorts", {})
    if shorts_channels:
        # Collect all shorts, then shuffle with a daily seed so the
        # selection rotates each day but stays consistent within a day.
        for vids in shorts_channels.values():
            for v in vids:
                vid = v.get("video_id", "")
                if vid and vid not in seen_ids:
                    seen_ids.add(vid)
                    shorts.append(dict(v))
        day_seed = datetime.date.today().isoformat() + profile_id
        random.Random(day_seed).shuffle(shorts)

    if child_store:
        for v in child_store.get_approved_shorts():
            vid = v.get("video_id", "")
            if vid and vid not in seen_ids:
                seen_ids.add(vid)
                shorts.append(dict(v))

    if child_store:
        annotate_categories(shorts, child_store)

    wf = get_word_filter_patterns(state)
    if wf:
        shorts = [v for v in shorts if not title_matches_filter(v.get("title", ""), wf)]

    return shorts


def build_active_row(state, limit: int = 50, profile_id: str = "default",
                     channel_filter: str = "", category_filter: str = "") -> list[dict]:
    """Build the homepage Active row from approved videos for a profile."""
    vs = getattr(state, "video_store", None)
    if not vs:
        return []
    child_store = ChildStore(vs, profile_id)
    active = child_store.get_active_videos(limit=limit)
    annotate_categories(active, child_store)
    channel_filter_name = ""
    if channel_filter:
        id_to_name = get_profile_cache(state, profile_id).get("id_to_name", {})
        channel_filter_name = (id_to_name.get(channel_filter) or "").strip().lower()
    if channel_filter:
        active = [
            v for v in active
            if (
                (v.get("channel_id") or "") == channel_filter
                or (v.get("channel_name") or "") == channel_filter
                or (channel_filter_name and (v.get("channel_name") or "").strip().lower() == channel_filter_name)
            )
        ]
    if category_filter:
        active = [v for v in active if v.get("category", "fun") == category_filter]

    # Filter out titles matching word filters
    wf = get_word_filter_patterns(state)
    if wf:
        active = [v for v in active if not title_matches_filter(v.get("title", ""), wf)]

    return active


def build_requests_row(state, limit: int = 50, profile_id: str = "default") -> list[dict]:
    """Backward-compatible alias for the old homepage row builder."""
    return build_active_row(state, limit=limit, profile_id=profile_id)


def _annotate_progress(videos: list[dict], child_store: ChildStore | None) -> list[dict]:
    """Attach playback progress to catalog videos without mutating the cached source list."""
    if not videos:
        return []
    copied = [dict(video) for video in videos]
    if not child_store:
        return copied

    video_ids = [video.get("video_id", "") for video in copied if video.get("video_id")]
    if not video_ids:
        return copied

    progress_info = child_store.get_batch_progress_info(video_ids)
    for video in copied:
        video_id = video.get("video_id", "")
        if not video_id:
            continue
        db_info = progress_info.get(video_id, {})
        duration = int(video.get("duration") or db_info.get("duration") or 0)
        progress_seconds = max(
            int(round(db_info.get("watch_minutes", 0.0) * 60)),
            int(video.get("resume_seconds") or db_info.get("resume_seconds") or 0),
        )
        if duration > 0 and progress_seconds > 0:
            video["progress_seconds"] = max(0, min(progress_seconds, duration))
        else:
            video.pop("progress_seconds", None)
    return copied


def build_catalog(state, channel_filter: str = "", profile_id: str = "default") -> list[dict]:
    """Build unified catalog for a profile."""
    cache = get_profile_cache(state, profile_id)
    channels = cache.get("channels", {})
    vs = getattr(state, "video_store", None)
    child_store = ChildStore(vs, profile_id) if vs else None
    denied_ids = child_store.get_denied_video_ids() if child_store else set()

    if channel_filter:
        seen_ids = set(denied_ids)
        filtered = []
        for v in channels.get(channel_filter, []):
            vid = v.get("video_id", "")
            if vid and vid not in seen_ids and not v.get("is_short"):
                seen_ids.add(vid)
                filtered.append(dict(v))
        id_to_name = cache.get("id_to_name", {})
        is_channel_id = channel_filter in id_to_name
        if child_store:
            if is_channel_id:
                db_vids = child_store.get_by_status("approved", channel_id=channel_filter)
            else:
                db_vids = child_store.get_by_status("approved", channel_name=channel_filter)
            for v in db_vids:
                vid = v.get("video_id", "")
                if vid and vid not in seen_ids and not v.get("is_short"):
                    seen_ids.add(vid)
                    filtered.append(v)
        filtered.sort(key=lambda v: v.get("timestamp") or 0, reverse=True)
        if child_store:
            annotate_categories(filtered, child_store)
        wf = get_word_filter_patterns(state)
        if wf:
            filtered = [v for v in filtered if not title_matches_filter(v.get("title", ""), wf)]
        return _annotate_progress(filtered, child_store)

    # Check catalog cache (per-profile)
    cache_age = cache.get("updated_at", 0.0)
    cached = state.catalog_caches.get(profile_id)
    cache_time = state.catalog_cache_times.get(profile_id, 0.0)
    if cached and cache_time >= cache_age and cache_time > 0:
        return _annotate_progress(cached, child_store)

    seen_ids = set(denied_ids)
    catalog = []
    if channels:
        chan_lists = [list(vids) for vids in channels.values() if vids]
        indices = [0] * len(chan_lists)
        while True:
            added = False
            for i, vids in enumerate(chan_lists):
                if indices[i] < len(vids):
                    v = vids[indices[i]]
                    vid = v.get("video_id", "")
                    indices[i] += 1
                    if v.get("is_short"):
                        added = True
                        continue
                    if vid and vid not in seen_ids:
                        seen_ids.add(vid)
                        catalog.append(dict(v))
                    added = True
            if not added:
                break

    if child_store:
        for v in child_store.get_by_status("approved"):
            vid = v.get("video_id", "")
            if vid and vid not in seen_ids and not v.get("is_short"):
                seen_ids.add(vid)
                catalog.append(v)

    if child_store:
        annotate_categories(catalog, child_store)

    wf = get_word_filter_patterns(state)
    if wf:
        catalog = [v for v in catalog if not title_matches_filter(v.get("title", ""), wf)]

    state.catalog_caches[profile_id] = catalog
    state.catalog_cache_times[profile_id] = time.monotonic()
    return _annotate_progress(catalog, child_store)

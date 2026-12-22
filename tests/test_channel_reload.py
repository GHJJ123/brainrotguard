"""Tests for the channel list reload: web/cache.py together with youtube/extractor.py."""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from config import YouTubeConfig
from web import cache as web_cache
from web.cache import build_catalog, get_profile_cache, init_app_state, invalidate_channel_cache
from youtube import extractor as yt


def _video(channel_id, title="Video"):
    return {"video_id": f"{channel_id:_<11}", "title": title, "channel_name": channel_id}


def _state(video_store, extractor, channel_ids, shorts=False):
    for cid in channel_ids:
        video_store.add_channel(f"Channel {cid}", "allowed", channel_id=cid)
    state = SimpleNamespace(
        video_store=video_store,
        extractor=extractor,
        youtube_config=YouTubeConfig(channel_cache_results=10, shorts_enabled=shorts),
    )
    init_app_state(state)
    return state


def _reload(state):
    asyncio.run(web_cache._refresh_channel_cache_for_profile(state, "default"))


def _without_videos(state):
    return [cid for cid, videos in get_profile_cache(state, "default")["channels"].items() if not videos]


# ---------------------------------------------------------------------------
# The real extractor, with a stand-in for yt-dlp
# ---------------------------------------------------------------------------

class FakeYoutubeDL:
    """Answers like yt-dlp. `on_channel` runs in the worker thread for each channel fetch."""

    on_channel = staticmethod(lambda channel_id: None)

    def __init__(self, opts):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=False):
        if url.startswith("ytsearch"):
            return {"entries": [{"id": "searchhit01", "title": "Cats", "channel": "Someone"}]}
        channel_id = url.split("/channel/")[1].split("/")[0]
        self.on_channel(channel_id)
        return {"channel": channel_id, "entries": [{"id": f"{channel_id:_<11}", "title": "Video"}]}


@pytest.fixture
def fake_ydl(monkeypatch):
    """Swap yt-dlp for the stand-in. A channel fetch may take half a second."""
    monkeypatch.setattr(yt.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(yt, "_YDL_TIMEOUT", 0.25)
    return lambda on_channel: monkeypatch.setattr(FakeYoutubeDL, "on_channel", staticmethod(on_channel))


def _run_with_two_default_threads(coro_fn):
    """Run with a default thread pool of two, so the result does not depend on the CPU count."""
    async def _main():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=2))
        return await coro_fn()
    return asyncio.run(_main())


def test_all_channels_load_when_the_reload_outlasts_one_fetch_limit(video_store, fake_ydl, caplog):
    """The limit is for one fetch. Waiting for a free thread does not use it up."""
    fake_ydl(lambda channel_id: time.sleep(0.05))
    state = _state(video_store, yt.YouTubeExtractor(), [f"UC{i:02d}" for i in range(48)])

    started = time.monotonic()
    _run_with_two_default_threads(lambda: web_cache._refresh_channel_cache_for_profile(state, "default"))

    assert time.monotonic() - started > yt._YDL_TIMEOUT * 2, "too quick to test the limit"
    assert "timed out" not in caplog.text, "a second try would hide this"
    assert _without_videos(state) == []


def test_search_answers_while_channels_reload(video_store, fake_ydl):
    release = threading.Event()
    fake_ydl(lambda channel_id: release.wait(5))
    state = _state(video_store, yt.YouTubeExtractor(), [f"UC{i:02d}" for i in range(20)])

    async def _search_during_reload():
        reload = asyncio.create_task(web_cache._refresh_channel_cache_for_profile(state, "default"))
        await asyncio.sleep(0.05)
        try:
            return await yt.search("cats")
        finally:
            release.set()
            await reload

    results = _run_with_two_default_threads(_search_during_reload)
    assert [r["video_id"] for r in results] == ["searchhit01"]


def test_fetches_that_hang_do_not_cost_the_other_channels(video_store, fake_ydl):
    """A fetch that ran out of time still holds its thread. The rest wait for it and then load."""
    tries = []

    def _hang_the_first_time(channel_id):
        tries.append(channel_id)
        if channel_id.startswith("UCslow") and tries.count(channel_id) == 1:
            time.sleep(0.9)

    fake_ydl(_hang_the_first_time)
    slow = [f"UCslow{i}" for i in range(yt._CHANNEL_FETCH_THREADS)]
    state = _state(video_store, yt.YouTubeExtractor(), slow + [f"UC{i:02d}" for i in range(10)])

    _run_with_two_default_threads(lambda: web_cache._refresh_channel_cache_for_profile(state, "default"))

    assert _without_videos(state) == []


def test_cancelled_reload_drops_the_fetches_still_waiting(video_store, fake_ydl):
    fetched = []
    release = threading.Event()

    def _wait(channel_id):
        fetched.append(channel_id)
        release.wait(5)

    fake_ydl(_wait)
    state = _state(video_store, yt.YouTubeExtractor(), [f"UC{i:02d}" for i in range(20)])

    async def _cancel_midway():
        reload = asyncio.create_task(web_cache._refresh_channel_cache_for_profile(state, "default"))
        while len(fetched) < yt._CHANNEL_FETCH_THREADS:
            await asyncio.sleep(0.01)
        reload.cancel()
        await asyncio.gather(reload, return_exceptions=True)
        release.set()
        # Runs only once every fetch ahead of it in the queue is done or dropped.
        await yt.fetch_channel_videos("Last", channel_id="UClast")

    asyncio.run(_cancel_midway())
    assert len(fetched) == yt._CHANNEL_FETCH_THREADS + 1
    assert not get_profile_cache(state, "default")["reloading"], "the next reload would never start"


# ---------------------------------------------------------------------------
# What the reload keeps, tries again and publishes, with a stand-in extractor
# ---------------------------------------------------------------------------

class FakeExtractor:
    """Returns one video per channel, or what `answers` holds for the channel id."""

    def __init__(self):
        self.answers = {}
        self.shorts_answers = {}
        self.fails_once = set()
        self.calls = []

    @staticmethod
    def _answer(answer):
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def fetch_channel_videos(self, channel_name, max_results=10, channel_id=None):
        self.calls.append(channel_id)
        await asyncio.sleep(0)
        if channel_id in self.fails_once:
            self.fails_once.remove(channel_id)
            return []
        return self._answer(self.answers.get(channel_id, [_video(channel_id)]))

    async def fetch_channel_shorts(self, channel_name, max_results=50, channel_id=None):
        await asyncio.sleep(0)
        return self._answer(self.shorts_answers.get(channel_id, [_video(channel_id + "s", "Short")]))


@pytest.mark.parametrize("failure", [[], RuntimeError("network down")])
def test_failed_fetch_keeps_the_videos_from_the_last_reload(video_store, failure):
    extractor = FakeExtractor()
    state = _state(video_store, extractor, ["UCa", "UCb"], shorts=True)
    _reload(state)

    extractor.answers = {"UCa": failure}
    extractor.shorts_answers = {"UCa": failure}
    extractor.calls.clear()
    _reload(state)

    cache = get_profile_cache(state, "default")
    assert cache["channels"]["UCa"] == [_video("UCa")]
    assert cache["shorts"]["UCa"] == [_video("UCas", "Short")]
    assert build_catalog(state, channel_filter="UCa")
    assert sorted(extractor.calls) == ["UCa", "UCb"], "a channel that still has videos can wait"


def test_successful_fetch_replaces_the_videos_from_the_last_reload(video_store):
    extractor = FakeExtractor()
    state = _state(video_store, extractor, ["UCa"])
    _reload(state)
    extractor.answers = {"UCa": [_video("UCa", "Newer")]}
    _reload(state)
    assert [v["title"] for v in get_profile_cache(state, "default")["channels"]["UCa"]] == ["Newer"]


def test_channel_that_is_no_longer_allowed_is_not_kept(video_store):
    extractor = FakeExtractor()
    state = _state(video_store, extractor, ["UCa", "UCb"])
    _reload(state)
    video_store.remove_channel("Channel UCa")
    extractor.answers = {"UCb": []}
    _reload(state)
    assert list(get_profile_cache(state, "default")["channels"]) == ["UCb"]


def test_channel_with_nothing_to_show_gets_one_more_try(video_store):
    extractor = FakeExtractor()
    extractor.fails_once = {"UCa"}
    extractor.answers = {"UCb": []}
    state = _state(video_store, extractor, ["UCa", "UCb", "UCc"])
    _reload(state)
    assert _without_videos(state) == ["UCb"]
    assert sorted(extractor.calls) == ["UCa", "UCa", "UCb", "UCb", "UCc"]
    assert {v["channel_name"] for v in build_catalog(state)} == {"UCa", "UCc"}


def test_second_try_does_not_hold_back_the_other_channels(video_store):
    seen = []

    class SlowSecondTry(FakeExtractor):
        async def fetch_channel_videos(self, channel_name, max_results=10, channel_id=None):
            if channel_id in self.calls:
                seen.append([v["channel_name"] for v in build_catalog(state)])
            return await super().fetch_channel_videos(channel_name, max_results, channel_id)

    extractor = SlowSecondTry()
    extractor.fails_once = {"UCa"}
    state = _state(video_store, extractor, ["UCa", "UCb"])
    _reload(state)
    assert seen == [["UCb"]]
    assert {v["channel_name"] for v in build_catalog(state)} == {"UCa", "UCb"}


def test_changes_during_a_reload_lead_to_one_more_reload(video_store):
    """Side by side, the older reload could finish last and bring back the old channel list."""
    extractor = FakeExtractor()
    state = _state(video_store, extractor, ["UCa", "UCb"])

    async def _change_channels_midway():
        reload = asyncio.create_task(web_cache._refresh_channel_cache_for_profile(state, "default"))
        while not extractor.calls:
            await asyncio.sleep(0)
        video_store.remove_channel("Channel UCa")
        invalidate_channel_cache(state, "default")
        video_store.add_channel("Channel UCc", "allowed", channel_id="UCc")
        invalidate_channel_cache(state, "default")
        await reload
        await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))

    asyncio.run(_change_channels_midway())
    assert sorted(get_profile_cache(state, "default")["channels"]) == ["UCb", "UCc"]
    assert len(extractor.calls) == 4, "two channels in each of two reloads"

    _reload(state)
    assert len(extractor.calls) == 6, "a later reload runs as usual"


def test_removed_channel_leaves_the_page_without_waiting_for_a_reload(video_store):
    state = _state(video_store, FakeExtractor(), ["UCa", "UCb"], shorts=True)
    _reload(state)

    video_store.remove_channel("Channel UCa")
    invalidate_channel_cache(state, "default")

    cache = get_profile_cache(state, "default")
    assert list(cache["channels"]) == ["UCb"]
    assert list(cache["shorts"]) == ["UCb"]
    assert [v["channel_name"] for v in build_catalog(state)] == ["UCb"]


@pytest.mark.parametrize("during", ["first try", "second try"])
def test_running_reload_does_not_bring_back_a_removed_channel(video_store, during):
    """What the page holds is looked at when the follow-up reload begins."""
    on_page = []

    class RemovedMidway(FakeExtractor):
        async def fetch_channel_videos(self, channel_name, max_results=10, channel_id=None):
            videos = await super().fetch_channel_videos(channel_name, max_results, channel_id)
            if channel_id == "UCa" and self.calls.count("UCa") == (1 if during == "first try" else 2):
                video_store.remove_channel("Channel UCa")
                invalidate_channel_cache(state, "default")
            if channel_id == "UCb" and self.calls.count("UCb") == 2:
                on_page.append(list(get_profile_cache(state, "default")["channels"]))
            return videos

    extractor = RemovedMidway()
    if during == "second try":
        extractor.fails_once = {"UCa"}
    state = _state(video_store, extractor, ["UCa", "UCb"])
    _reload(state)
    assert on_page == [["UCb"]]


def test_waiting_reload_takes_the_place_of_the_second_try(video_store):
    extractor = FakeExtractor()
    extractor.answers = {"UCa": []}
    state = _state(video_store, extractor, ["UCa", "UCb"])

    async def _ask_again_midway():
        reload = asyncio.create_task(web_cache._refresh_channel_cache_for_profile(state, "default"))
        while not extractor.calls:
            await asyncio.sleep(0)
        await web_cache._refresh_channel_cache_for_profile(state, "default")
        await reload

    asyncio.run(_ask_again_midway())
    assert extractor.calls.count("UCb") == 2
    assert extractor.calls.count("UCa") == 3, "one try in each reload, and a second try only in the last"


def test_channel_keeps_its_videos_when_its_id_becomes_known(video_store):
    """Such a channel moves from being stored under its name to being stored under its id."""
    class ByName(FakeExtractor):
        async def fetch_channel_videos(self, channel_name, max_results=10, channel_id=None):
            return [] if channel_id else [_video("byname")]

    state = _state(video_store, ByName(), [])
    video_store.add_channel("New channel", "allowed")
    _reload(state)
    video_store.update_channel_id("New channel", "UCnew")
    invalidate_channel_cache(state, "default")
    _reload(state)
    assert get_profile_cache(state, "default")["channels"] == {"UCnew": [_video("byname")]}


def test_reload_asked_for_during_one_that_breaks_still_runs(video_store, monkeypatch):
    extractor = FakeExtractor()
    state = _state(video_store, extractor, ["UCa"])
    load, loads = web_cache._load_channels, []

    async def _break_the_first(state, profile_id):
        loads.append(profile_id)
        if len(loads) == 1:
            await web_cache._refresh_channel_cache_for_profile(state, profile_id)
            raise RuntimeError("database is locked")
        await load(state, profile_id)

    monkeypatch.setattr(web_cache, "_load_channels", _break_the_first)
    _reload(state)
    assert len(loads) == 2
    assert _without_videos(state) == [] and extractor.calls == ["UCa"]

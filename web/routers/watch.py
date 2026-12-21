"""Watch, pending, status polling, and heartbeat routes."""

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from web.shared import templates, limiter
from web.deps import get_child_store, get_extractor
from web.helpers import (
    VIDEO_ID_RE, HeartbeatRequest,
    base_ctx, resolve_video_category,
    get_time_limit_info, get_category_time_info,
    get_schedule_info, get_next_start_time,
)
from web.cache import invalidate_catalog_cache
from i18n import category_label

router = APIRouter()


@router.get("/pending/{video_id}", response_class=HTMLResponse)
async def pending_video(request: Request, video_id: str):
    """Waiting screen with polling."""
    if not VIDEO_ID_RE.match(video_id):
        return RedirectResponse(url="/", status_code=303)
    cs = get_child_store(request)
    video = cs.get_video(video_id)

    if not video:
        return RedirectResponse(url="/", status_code=303)

    if video["status"] == "approved":
        return RedirectResponse(url=f"/watch/{video_id}", status_code=303)
    elif video["status"] == "denied":
        return templates.TemplateResponse(request, "denied.html", {
            **base_ctx(request),
            "video": video,
        })
    else:
        w_cfg = request.app.state.web_config
        poll_interval = w_cfg.poll_interval if w_cfg else 3000
        return templates.TemplateResponse(request, "pending.html", {
            **base_ctx(request),
            "video": video,
            "poll_interval": poll_interval,
        })


@router.get("/watch/{video_id}", response_class=HTMLResponse)
async def watch_video(request: Request, video_id: str):
    """Play approved video (embed)."""
    if not VIDEO_ID_RE.match(video_id):
        return RedirectResponse(url="/", status_code=303)
    state = request.app.state
    wl_cfg = state.wl_config
    cs = get_child_store(request)
    video = cs.get_video(video_id)

    if not video:
        # Video not in DB -- auto-approve if channel is allowlisted
        extractor = get_extractor(request)
        metadata = await extractor.extract_metadata(video_id)
        if not metadata:
            return RedirectResponse(url="/", status_code=303)
        if not cs.is_channel_allowed(metadata['channel_name'],
                                     channel_id=metadata.get('channel_id') or ""):
            return RedirectResponse(url="/", status_code=303)
        cs.add_video(
            video_id=metadata['video_id'],
            title=metadata['title'],
            channel_name=metadata['channel_name'],
            thumbnail_url=metadata.get('thumbnail_url'),
            duration=metadata.get('duration'),
            channel_id=metadata.get('channel_id'),
            is_short=metadata.get('is_short', False),
            yt_view_count=metadata.get('view_count'),
        )
        cs.update_status(video_id, "approved")
        invalidate_catalog_cache(state)
        video = cs.get_video(video_id)

    if not video or video["status"] != "approved":
        return RedirectResponse(url="/", status_code=303)

    video_cat = resolve_video_category(video, store=cs)
    locale = getattr(request.app.state, "locale", "en")
    cat_label = category_label(video_cat, locale)
    cat_info = get_category_time_info(store=cs, wl_cfg=wl_cfg)
    base = base_ctx(request)
    time_info = None
    if cat_info:
        cat_budget = cat_info["categories"].get(video_cat, {})
        if cat_budget.get("exceeded"):
            available = []
            for c, info in cat_info["categories"].items():
                if not info["exceeded"] and c != video_cat:
                    c_label = category_label(c, locale)
                    available.append({"name": c, "label": c_label, "remaining_min": info["remaining_min"]})
            return templates.TemplateResponse(request, "timesup.html", {
                **base,
                "time_info": cat_budget,
                "category": cat_label,
                "available_categories": available,
                "next_start": get_next_start_time(store=cs, wl_cfg=wl_cfg),
            })
        if cat_budget.get("limit_min", 0) > 0:
            time_info = cat_budget
    else:
        time_info = get_time_limit_info(store=cs, wl_cfg=wl_cfg)
        if time_info and time_info["exceeded"]:
            return templates.TemplateResponse(request, "timesup.html", {
                **base,
                "time_info": time_info,
                "next_start": get_next_start_time(store=cs, wl_cfg=wl_cfg),
            })

    schedule_info = get_schedule_info(store=cs, wl_cfg=wl_cfg)
    if schedule_info and not schedule_info["allowed"]:
        return templates.TemplateResponse(request, "outsidehours.html", {
            **base,
            "schedule_info": schedule_info,
        })

    cs.record_view(video_id)

    return templates.TemplateResponse(request, "watch.html", {
        **base,
        "video": video,
        "time_info": time_info,
        "schedule_info": schedule_info,
        "video_cat": video_cat,
        "cat_label": cat_label,
        "is_short": bool(video.get("is_short")),
        "profile_id": cs.profile_id,
    })


@router.get("/api/status/{video_id}")
@limiter.limit("30/minute")
async def api_status(request: Request, video_id: str):
    """JSON status endpoint for polling."""
    if not VIDEO_ID_RE.match(video_id):
        return JSONResponse({"status": "not_found"})

    vs = request.app.state.video_store
    profile_id = request.session.get("child_id", "default")
    video = vs.get_video(video_id, profile_id=profile_id) if vs else None

    if not video:
        return JSONResponse({"status": "not_found"})

    return JSONResponse({"status": video["status"]})


@router.post("/api/watch-heartbeat")
# Each pause or seek costs two check-ins, a 429 counts as a failed one, and the
# key is the client IP, which several tablets can share: room for quick seeking.
@limiter.limit("300/minute")
async def watch_heartbeat(request: Request, body: HeartbeatRequest):
    """Player check-in: credit server-timed watch time, return remaining budget.

    The page reports only its state (playing / paused / ended). Time is
    measured by the server's clock between check-ins (see WatchMeter); no
    number supplied by the browser is added to the watch log.
    """
    vid = body.video_id

    if not VIDEO_ID_RE.match(vid):
        return JSONResponse({"error": "invalid"}, status_code=400)

    state = request.app.state
    wl_cfg = state.wl_config
    cs = get_child_store(request)
    profile_id = cs.profile_id

    # The session cookie is shared across tabs: a profile switch in another tab
    # must not bill this tab's viewing to the other child.
    if body.profile_id is not None and body.profile_id != profile_id:
        return JSONResponse({"error": "profile_changed"}, status_code=403)

    video = cs.get_video(vid)
    if not video or video["status"] != "approved":
        return JSONResponse({"error": "not_approved"}, status_code=400)

    credit = state.watch_meter.check_in(
        profile_id, vid, playing=(body.state == "playing"), now=state.watch_clock(),
    )
    if credit > 0:
        cs.record_watch_seconds(vid, credit)
    if body.position_seconds is not None:
        cs.update_playback_position(vid, body.position_seconds)

    # Schedule check comes after crediting so time watched up to the cutoff counts.
    schedule_info = get_schedule_info(store=cs, wl_cfg=wl_cfg)
    if schedule_info and not schedule_info["allowed"]:
        return JSONResponse({"error": "outside_schedule"}, status_code=403)

    # Per-category time limit check
    video_cat = resolve_video_category(video, store=cs) if video else "fun"
    cat_info = get_category_time_info(store=cs, wl_cfg=wl_cfg)
    remaining = -1
    time_limit_cb = state.time_limit_notify_cb
    if cat_info:
        cat_budget = cat_info["categories"].get(video_cat, {})
        if cat_budget.get("limit_min", 0) > 0:
            remaining = cat_budget.get("remaining_sec", -1)
        if cat_budget.get("exceeded") and time_limit_cb:
            await time_limit_cb(cat_budget["used_min"], cat_budget["limit_min"], video_cat, profile_id)
    else:
        time_info = get_time_limit_info(store=cs, wl_cfg=wl_cfg)
        remaining = time_info["remaining_sec"] if time_info else -1
        if time_info and time_info["exceeded"] and time_limit_cb:
            await time_limit_cb(time_info["used_min"], time_info["limit_min"], "", profile_id)

    return JSONResponse({"remaining": remaining})

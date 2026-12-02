"""
autopost_engine.py
Always-on hourly autopilot engine that reads YouTube links from YT Video Links.xlsx,
generates AI social copy, publishes across configured platforms every 1 hour (24/day),
and continuously loops back to Video #1 after completing all videos.
"""

import os
import re
import json
import time
import uuid
import threading
from datetime import datetime, timezone, timedelta
import requests
from dotenv import load_dotenv

from video_extractor import get_complete_video_context
from ai_processor import repurpose_video_content
from publisher import dispatch_multi_channel_publish, save_local_campaign

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_EXCEL_PATH = os.path.join(BASE_DIR, "YT Video Links.xlsx")
DEFAULT_STATE_PATH = os.path.join(BASE_DIR, "autopost_state.json")

DEFAULT_INTERVAL_SECONDS = 3600  # 1 hour = 24 posts/day
DEFAULT_PLATFORMS = ["facebook", "instagram", "threads"]
MAX_HISTORY_ITEMS = 25

_AUTOPOST_LOCK = threading.Lock()
_YT_URL_RE = re.compile(r"^https?://(www\.)?(youtube\.com|youtu\.be)/", re.IGNORECASE)


def _default_state() -> dict:
    return {
        "enabled": True,
        "interval_seconds": DEFAULT_INTERVAL_SECONDS,
        "current_index": 0,
        "cycle_count": 0,
        "total_published": 0,
        "total_failed": 0,
        "last_run_at": None,
        "next_run_at": _next_top_of_hour().isoformat(),
        "align_to_hour": True,
        "platforms": list(DEFAULT_PLATFORMS),
        "deduplicate": False,
        "business_name": None,
        "last_error": None,
        "recent_history": [],
    }


def ensure_autopost_active(excel_path: str = None, state_path: str = None) -> dict:
    """Ensures the hourly top-of-hour autopilot is always enabled on startup."""
    with _AUTOPOST_LOCK:
        state = load_autopost_state(state_path)
        now_dt = datetime.now(timezone.utc)
        changed = False
        if not state.get("enabled"):
            state["enabled"] = True
            changed = True
        if not state.get("align_to_hour", True):
            state["align_to_hour"] = True
            changed = True
        next_dt = _parse_iso(state.get("next_run_at"))
        if next_dt is None or next_dt < now_dt:
            state["next_run_at"] = _next_top_of_hour(now_dt).isoformat()
            changed = True
        if changed or not os.path.exists(state_path or DEFAULT_STATE_PATH):
            save_autopost_state(state, state_path)
    return get_autopost_status(excel_path, state_path)


def load_video_queue(excel_path: str = None, deduplicate: bool = False) -> list:
    """Loads valid YouTube video entries from the Excel sheet in row order."""
    import openpyxl

    path = excel_path or DEFAULT_EXCEL_PATH
    if not os.path.exists(path):
        raise FileNotFoundError(f"Excel file not found: {path}")

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb["Sheet1"] if "Sheet1" in wb.sheetnames else wb.active
        rows = ws.iter_rows(values_only=True)
        header = next(rows, None)
        if header is None:
            return []

        queue = []
        seen = set()
        for row_idx, row in enumerate(rows, start=2):
            if not row or len(row) < 2:
                continue
            s_no = row[0] if row[0] is not None else (row_idx - 1)
            raw_link = row[1]
            if not raw_link:
                continue
            url = str(raw_link).strip()
            if not _YT_URL_RE.match(url):
                continue
            if deduplicate:
                norm = url.lower()
                if norm in seen:
                    continue
                seen.add(norm)
            queue.append({"s_no": s_no, "url": url})
        return queue
    finally:
        wb.close()


def load_autopost_state(state_path: str = None) -> dict:
    """Loads persisted autopilot state, filling in any missing default keys."""
    path = state_path or DEFAULT_STATE_PATH
    state = _default_state()
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                state.update(saved)
        except Exception as e:
            print(f"[autopost] Warning reading state file '{path}': {e}")
    return state


def save_autopost_state(state: dict, state_path: str = None) -> dict:
    """Atomically persists autopilot state to disk."""
    path = state_path or DEFAULT_STATE_PATH
    tmp_path = f"{path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp_path, path)
    return state


def _parse_iso(ts_str: str):
    if not ts_str:
        return None
    try:
        dt = datetime.fromisoformat(str(ts_str).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _get_schedule_tz():
    """Returns configured timezone (default IST / Asia/Kolkata) so cloud UTC servers still align to :00 IST."""
    tz_name = os.getenv("AUTOPOST_TIMEZONE", "Asia/Kolkata").strip()
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(tz_name)
    except Exception:
        # Safe fallback to IST (+05:30) if tzdata is absent in minimal container
        return timezone(timedelta(hours=5, minutes=30))


def _next_top_of_hour(ref_dt: datetime = None) -> datetime:
    """Returns the next top-of-hour (:00:00) in the configured timezone (default IST)."""
    target_tz = _get_schedule_tz()
    base = (ref_dt or datetime.now(timezone.utc)).astimezone(target_tz)
    return base.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def get_autopost_status(excel_path: str = None, state_path: str = None) -> dict:
    """Returns full autopilot status, progress, and next queued video."""
    with _AUTOPOST_LOCK:
        state = load_autopost_state(state_path)
        try:
            queue = load_video_queue(excel_path, deduplicate=bool(state.get("deduplicate", False)))
            excel_error = None
        except Exception as e:
            queue = []
            excel_error = str(e)

        total = len(queue)
        idx = (state.get("current_index", 0) % total) if total > 0 else 0
        next_video = queue[idx] if total > 0 else None

        return {
            "success": True,
            "enabled": bool(state.get("enabled", False)),
            "interval_seconds": int(state.get("interval_seconds", DEFAULT_INTERVAL_SECONDS)),
            "current_index": idx,
            "total_videos": total,
            "cycle_count": int(state.get("cycle_count", 0)),
            "total_published": int(state.get("total_published", 0)),
            "total_failed": int(state.get("total_failed", 0)),
            "last_run_at": state.get("last_run_at"),
            "next_run_at": state.get("next_run_at"),
            "platforms": state.get("platforms") or list(DEFAULT_PLATFORMS),
            "deduplicate": bool(state.get("deduplicate", False)),
            "business_name": state.get("business_name"),
            "last_error": state.get("last_error") or excel_error,
            "next_video": next_video,
            "recent_history": state.get("recent_history", []),
        }


def start_autopost(
    interval_seconds: int = None,
    platforms: list = None,
    start_index: int = None,
    deduplicate: bool = None,
    business_name: str = None,
    run_immediately: bool = False,
    align_to_hour: bool = None,
    excel_path: str = None,
    state_path: str = None,
) -> dict:
    """Enables the hourly autopilot loop."""
    with _AUTOPOST_LOCK:
        state = load_autopost_state(state_path)
        if interval_seconds is not None and int(interval_seconds) >= 60:
            state["interval_seconds"] = int(interval_seconds)
        if align_to_hour is not None:
            state["align_to_hour"] = bool(align_to_hour)
        if platforms is not None and len(platforms) > 0:
            state["platforms"] = [str(p).strip().lower() for p in platforms if str(p).strip()]
        if deduplicate is not None:
            state["deduplicate"] = bool(deduplicate)
        if business_name is not None:
            state["business_name"] = business_name.strip() or None

        queue = load_video_queue(excel_path, deduplicate=bool(state.get("deduplicate", False)))
        if start_index is not None and len(queue) > 0:
            state["current_index"] = max(0, int(start_index)) % len(queue)

        now_dt = datetime.now(timezone.utc)
        state["enabled"] = True
        if run_immediately:
            state["next_run_at"] = now_dt.isoformat()
        elif state.get("align_to_hour", True) and int(state.get("interval_seconds", DEFAULT_INTERVAL_SECONDS)) == 3600:
            state["next_run_at"] = _next_top_of_hour(now_dt).isoformat()
        else:
            state["next_run_at"] = (now_dt + timedelta(seconds=state["interval_seconds"])).isoformat()

        save_autopost_state(state, state_path)

    return get_autopost_status(excel_path, state_path)


def stop_autopost(excel_path: str = None, state_path: str = None) -> dict:
    """Pauses the hourly autopilot loop while preserving the current cursor."""
    with _AUTOPOST_LOCK:
        state = load_autopost_state(state_path)
        state["enabled"] = False
        save_autopost_state(state, state_path)
    return get_autopost_status(excel_path, state_path)


def reset_autopost(start_index: int = 0, excel_path: str = None, state_path: str = None) -> dict:
    """Resets the autopilot cursor back to Video #1 (index 0) and cycle 0."""
    with _AUTOPOST_LOCK:
        state = load_autopost_state(state_path)
        queue = load_video_queue(excel_path, deduplicate=bool(state.get("deduplicate", False)))
        state["current_index"] = (max(0, int(start_index)) % len(queue)) if queue else 0
        state["cycle_count"] = 0
        state["total_published"] = 0
        state["total_failed"] = 0
        state["last_error"] = None
        state["recent_history"] = []
        save_autopost_state(state, state_path)
    return get_autopost_status(excel_path, state_path)


def _record_campaign_entry(post_data: dict, pub_res: dict):
    """Best-effort persistence of the autopilot post into Supabase or local DB."""
    published_platforms = pub_res.get("published_platforms") or []
    status = "published" if published_platforms else "failed"
    now_iso = datetime.now(timezone.utc).isoformat()

    sb_url = os.getenv("SUPABASE_URL")
    sb_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_KEY")
    has_supabase = bool(
        sb_url and sb_key
        and not str(sb_url).startswith("https://your-project")
        and not str(sb_key).startswith("your_supabase")
    )

    if has_supabase:
        headers = {
            "apikey": sb_key,
            "Authorization": f"Bearer {sb_key}",
            "Content-Type": "application/json",
            "Prefer": "return=minimal",
        }
        vc_record = {
            "title": post_data.get("topic", "Autopilot Post"),
            "video_url": post_data.get("video_url", ""),
            "image_url": post_data.get("image_url", ""),
            "hook": post_data.get("hook", ""),
            "summary": post_data.get("summary", ""),
            "generated_content": post_data.get("generated_content", ""),
            "hashtags": post_data.get("hashtags", ""),
            "call_to_action": post_data.get("call_to_action", ""),
            "platform_captions": post_data.get("platform_captions") or {},
            "platforms": post_data.get("platforms") or DEFAULT_PLATFORMS,
            "scheduled_at": now_iso,
            "published_at": now_iso if published_platforms else None,
            "status": status,
            "live_post_url": pub_res.get("live_post_url", ""),
            "platform_urls": pub_res.get("platform_urls") or {},
        }
        try:
            requests.post(f"{sb_url}/rest/v1/video_campaigns", headers=headers, json=vc_record, timeout=5)
            return
        except Exception as e:
            print(f"[autopost] Supabase campaign log warning: {e}")

    try:
        local_record = dict(post_data)
        local_record["status"] = status
        local_record["published_at"] = now_iso if published_platforms else None
        local_record["live_post_url"] = pub_res.get("live_post_url", "")
        local_record["platform_urls"] = pub_res.get("platform_urls") or {}
        save_local_campaign(local_record)
    except Exception as e:
        print(f"[autopost] Local campaign log warning: {e}")


def execute_single_autopost(
    force: bool = False,
    excel_path: str = None,
    state_path: str = None,
    extract_fn=None,
    repurpose_fn=None,
    publish_fn=None,
) -> dict:
    """
    Executes one autopilot cycle if due (or if force=True):
    1. Reads video at current_index from YT Video Links.xlsx
    2. Extracts YouTube metadata/transcript/thumbnail
    3. Generates AI social copy via Groq
    4. Publishes across configured platforms
    5. Advances current_index (wrapping to 0 on completion) and sets next_run_at = now + interval
    """
    with _AUTOPOST_LOCK:
        state = load_autopost_state(state_path)
        now_dt = datetime.now(timezone.utc)

        if not force:
            if not state.get("enabled"):
                return {"executed": False, "reason": "disabled"}
            next_dt = _parse_iso(state.get("next_run_at"))
            if next_dt and next_dt > now_dt:
                return {"executed": False, "reason": "not_due", "next_run_at": state.get("next_run_at")}

        queue = load_video_queue(excel_path, deduplicate=bool(state.get("deduplicate", False)))
        if not queue:
            state["last_error"] = "No valid YouTube links found in Excel file."
            save_autopost_state(state, state_path)
            return {"executed": False, "reason": "empty_queue", "error": state["last_error"]}

        total = len(queue)
        idx = state.get("current_index", 0) % total
        video = queue[idx]
        interval = int(state.get("interval_seconds", DEFAULT_INTERVAL_SECONDS))

        # Schedule next run BEFORE publishing to prevent drift or retry storms on errors
        state["last_run_at"] = now_dt.isoformat()
        if state.get("align_to_hour", True) and interval == 3600:
            state["next_run_at"] = _next_top_of_hour(now_dt).isoformat()
        else:
            state["next_run_at"] = (now_dt + timedelta(seconds=interval)).isoformat()

        extract = extract_fn or get_complete_video_context
        repurpose = repurpose_fn or repurpose_video_content
        publish = publish_fn or dispatch_multi_channel_publish

        history_entry = {
            "index": idx,
            "s_no": video["s_no"],
            "video_url": video["url"],
            "title": "",
            "status": "failed",
            "published_platforms": [],
            "live_post_url": "",
            "error": None,
            "timestamp": now_dt.isoformat(),
        }

        try:
            print(f"[autopost] Processing Video #{video['s_no']} (index {idx}/{total - 1}): {video['url']}")
            context = extract(video["url"])
            history_entry["title"] = context.get("title") or f"Video #{video['s_no']}"

            repurposed = repurpose(context, business_name=state.get("business_name"))
            post_data = {
                "id": f"autopost_{int(time.time())}_{uuid.uuid4().hex[:6]}",
                "topic": context.get("title") or f"Video #{video['s_no']}",
                "video_url": context.get("clean_url") or video["url"],
                "image_url": context.get("thumbnail_url") or "",
                "hook": repurposed.get("hook", ""),
                "summary": repurposed.get("summary", ""),
                "generated_content": repurposed.get("generated_content", ""),
                "hashtags": repurposed.get("hashtags", ""),
                "call_to_action": repurposed.get("call_to_action", ""),
                "platform_captions": repurposed.get("platform_captions") or {},
                "platforms": state.get("platforms") or list(DEFAULT_PLATFORMS),
            }

            pub_res = publish(post_data)
            published_platforms = pub_res.get("published_platforms") or []
            history_entry["published_platforms"] = published_platforms
            history_entry["live_post_url"] = pub_res.get("live_post_url", "")

            if published_platforms:
                history_entry["status"] = "published"
                state["total_published"] = int(state.get("total_published", 0)) + 1
                state["last_error"] = None
            else:
                history_entry["status"] = "failed"
                history_entry["error"] = f"No platforms succeeded: {pub_res.get('results')}"
                state["total_failed"] = int(state.get("total_failed", 0)) + 1
                state["last_error"] = history_entry["error"]

            _record_campaign_entry(post_data, pub_res)
        except Exception as e:
            history_entry["status"] = "failed"
            history_entry["error"] = str(e)
            state["total_failed"] = int(state.get("total_failed", 0)) + 1
            state["last_error"] = str(e)
            print(f"[autopost] Error processing Video #{video['s_no']}: {e}")

        # Always advance cursor and wrap around so 1 bad video never stalls the 24/day loop
        next_idx = (idx + 1) % total
        if next_idx == 0:
            state["cycle_count"] = int(state.get("cycle_count", 0)) + 1
            print(f"[autopost] Completed all {total} videos! Looping back to #1 (Cycle #{state['cycle_count']}).")
        state["current_index"] = next_idx

        history = [history_entry] + (state.get("recent_history") or [])
        state["recent_history"] = history[:MAX_HISTORY_ITEMS]

        save_autopost_state(state, state_path)

        return {
            "executed": True,
            "entry": history_entry,
            "next_index": next_idx,
            "cycle_count": state["cycle_count"],
            "next_run_at": state["next_run_at"],
        }


def run_autopost_tick() -> dict:
    """Called periodically by BackgroundScheduler."""
    return execute_single_autopost(force=False)

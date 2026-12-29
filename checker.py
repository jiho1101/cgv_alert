import argparse
import base64
import json
import os
import re
import sys
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse
from zoneinfo import ZoneInfo

import requests
from latency_trace import traced, source_timed, event as latency_event
from delivery_journal import DeliveryJournal, DeliveryError, retry_seconds
from discord_receipt import post_waited, public_receipt
from verified_feed import FeedError, enabled as verified_feed_enabled, read_verified_feed
from cgv_payload_contract import parse_cgv_schedule_payload
from collection_outcome import annotate as annotate_collection
from moviebara_fallback import SnapshotError, read_cinema_snapshot
from production_shadow import record_shadow
from collection_observer import observe as observe_collection, recent_observations
from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from shadow_public_monitor import (
    BASE as PUBLIC_TIMETABLE_BASE,
    canonical as public_canonical,
    extract_rows as public_extract_rows,
    identity_key as public_identity_key,
    inspect_rows as public_inspect_rows,
    natural_end_of_day as public_natural_end_of_day,
    structural_valid as public_structural_valid,
)

read_cinema_snapshot = source_timed(read_cinema_snapshot, "independent")

CONFIG_PATH = Path("config.json")
STATE_PATH = Path("state.json")
RUNTIME_STATUS_PATH = Path("runtime_status.json")
KST = ZoneInfo("Asia/Seoul")
BOOKING_URL = "https://cgv.co.kr/cnm/movieBook/cinema"


def load_json(path: Path, default):
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state):
    # Keep the previous JSON intact if the process dies during a write.
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=STATE_PATH.parent,
                                         prefix=STATE_PATH.name+".", delete=False) as f:
            name = f.name
            json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, STATE_PATH)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def save_config(config):
    with CONFIG_PATH.open("w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
        f.write("\n")


def parse_ymd(value: str):
    return datetime.strptime(str(value), "%Y%m%d").date()


def daterange(start_ymd: str, end_ymd: str):
    start = parse_ymd(start_ymd)
    end = parse_ymd(end_ymd)
    if end < start:
        raise ValueError("date_range.end는 start보다 빠를 수 없습니다")
    result = []
    current = start
    while current <= end:
        result.append(current.strftime("%Y%m%d"))
        current += timedelta(days=1)
    return result


def resolve_target_range(target):
    date_range = target.get("date_range") or {}
    if date_range:
        return daterange(date_range["start"], date_range["end"])
    return [str(target["date"])]


def target_end_ymd(target):
    date_range = target.get("date_range") or {}
    if date_range:
        return str(date_range.get("end", ""))
    return str(target.get("date", ""))


def migrate_state(state) -> bool:
    """v1의 혼합 감지 기록을 v2에서 구조화/보조 기록으로 분리한다."""
    try:
        version = int(state.get("version", 1))
    except (TypeError, ValueError):
        version = 1

    if version >= 2:
        return False

    seen = state.setdefault("seen", {})
    fallback_seen = state.setdefault("fallback_seen", {})

    # v1에서는 보조 감지 결과도 seen에 섞여 저장될 수 있었다.
    # 기존 기록을 보조 후보 기록으로 옮기고, 구조화 감지는 새로 기준을 잡는다.
    for target_id, keys in list(seen.items()):
        merged = set(fallback_seen.get(target_id, []))
        merged.update(keys or [])
        fallback_seen[target_id] = sorted(merged)

    state["seen"] = {}
    state["version"] = 2
    print(
        "[상태 마이그레이션] 기존 혼합 감지 기록을 보조 후보 기록으로 "
        "분리했습니다. 다음 정상 구조화 조회에서 실제 회차 기준을 새로 잡습니다."
    )
    return True


def prune_expired_targets(config, state, today_ymd: str):
    removed_ids = []
    kept = []
    for target in config.get("targets", []):
        end_ymd = target_end_ymd(target)
        if end_ymd and end_ymd < today_ymd:
            removed_ids.append(str(target.get("id", "")))
            print(
                f"[자동정리] 감시 종료 대상 삭제: "
                f"{target.get('label', target.get('id', 'unknown'))} ({end_ymd})"
            )
            continue
        kept.append(target)

    config_changed = len(kept) != len(config.get("targets", []))
    if config_changed:
        config["targets"] = kept

    state_changed = False
    seen = state.setdefault("seen", {})
    fallback_seen = state.setdefault("fallback_seen", {})
    public_movie_codes = state.setdefault("public_movie_codes", {})
    for target_id in removed_ids:
        if target_id and target_id in seen:
            seen.pop(target_id, None)
            state_changed = True
        if target_id and target_id in fallback_seen:
            fallback_seen.pop(target_id, None)
            state_changed = True
        if target_id and target_id in public_movie_codes:
            public_movie_codes.pop(target_id, None)
            state_changed = True

    pages = state.setdefault("health", {}).setdefault("pages", {})
    for page_id in list(pages):
        parts = page_id.split("|", 1)
        if len(parts) == 2 and parts[1] < today_ymd:
            pages.pop(page_id, None)
            state_changed = True

    return config_changed, state_changed


def reconcile_health_watch_scope(config, state):
    """Don't let a prior watch's acknowledged outage hide a new watch outage."""
    health = state.setdefault("health", {})
    scope = sorted(
        f"{target['id']}|{target['theater_code']}|{','.join(resolve_target_range(target))}"
        for target in config.get("targets", []) if target.get("enabled", False)
    )
    previous = health.get("watch_scope")
    if previous == scope:
        return False
    health["watch_scope"] = scope
    # Legacy state has no scope, and newly added watches deserve a fresh
    # incident window. Removing just one of several watches needn't re-alert.
    if previous is None or not scope or set(scope) - set(previous):
        health.pop("run_warning", None)
    return True


def is_due(interval_minutes: int, now: datetime) -> bool:
    interval_minutes = max(int(interval_minutes), 5)
    minute_of_day = now.hour * 60 + now.minute
    return (minute_of_day % interval_minutes) < 5


def _preopen_scan_intervals(strategy, today_ymd: str):
    """예매 전 단계에서도 핵심 날짜와 전체 날짜를 서로 다른 주기로 확인한다.

    핵심 날짜는 빠르게 확인하되 전체 범위도 주기적으로 스캔해,
    첫 날짜가 아닌 뒤쪽 날짜만 먼저 열리는 경우의 미탐을 막는다.
    """
    priority_minutes = int(
        strategy.get("preopen_priority_interval_minutes", 5)
    )
    full_minutes = int(
        strategy.get("preopen_full_interval_minutes", 30)
    )

    for stage in strategy.get("preopen_stages") or []:
        start = str(stage.get("from", "00000000"))
        end = str(stage.get("until", "99999999"))
        if start <= today_ymd <= end:
            priority_minutes = int(
                stage.get("priority_interval_minutes", priority_minutes)
            )
            full_minutes = int(
                stage.get("full_interval_minutes", full_minutes)
            )
            break

    return max(priority_minutes, 5), max(full_minutes, 5)


def planned_dates(target, now: datetime, force_all: bool = False):
    all_dates = resolve_target_range(target)
    if force_all:
        return all_dates
    if len(all_dates) <= 1:
        return all_dates

    strategy = target.get("scan_strategy", {})
    priority = strategy.get("priority_range") or {}
    p_start = str(priority.get("start", all_dates[0]))
    p_end = str(priority.get("end", all_dates[-1]))
    priority_dates = [d for d in all_dates if p_start <= d <= p_end]

    fast_mode_from = str(strategy.get("fast_mode_from", all_dates[0]))
    today_ymd = now.strftime("%Y%m%d")
    selected = set()

    if today_ymd < fast_mode_from:
        priority_minutes, full_minutes = _preopen_scan_intervals(
            strategy, today_ymd
        )
        if is_due(priority_minutes, now):
            selected.update(priority_dates)
        if is_due(full_minutes, now):
            selected.update(all_dates)
        return sorted(selected)

    if is_due(int(strategy.get("priority_interval_minutes", 5)), now):
        selected.update(priority_dates)
    if is_due(int(strategy.get("full_interval_minutes", 15)), now):
        selected.update(all_dates)
    return sorted(selected)


def format_ymd(value: str) -> str:
    value = str(value or "")
    if len(value) == 8 and value.isdigit():
        return f"{value[:4]}-{value[4:6]}-{value[6:8]}"
    return value or "-"


def target_date_text(target) -> str:
    dates = resolve_target_range(target)
    if not dates:
        return "-"
    if len(dates) == 1:
        return format_ymd(dates[0])
    return f"{format_ymd(dates[0])} ~ {format_ymd(dates[-1])}"


def current_interval_text(target, now: datetime) -> str:
    strategy = target.get("scan_strategy") or {}
    if not strategy:
        return "5분"

    today = now.strftime("%Y%m%d")
    fast_from = str(strategy.get("fast_mode_from", "99999999"))

    if today < fast_from:
        priority, full = _preopen_scan_intervals(strategy, today)
        return f"우선 {priority}분 / 전체 {full}분"

    priority = int(strategy.get("priority_interval_minutes", 5))
    full = int(strategy.get("full_interval_minutes", 15))
    return f"우선 {priority}분 / 전체 {full}분"


def _runtime_detection_mode(
    matching_results,
    api_guard_active: bool = False,
    sentinel_unhealthy: bool = False,
):
    """이번 실행에서 실제로 사용한 감지 경로를 상태 UI용으로 분류한다."""
    if any(not result.get("ok") for result in matching_results):
        return "failed"

    source_modes = {
        str(result.get("source_mode") or "")
        for result in matching_results
        if result.get("ok")
    }

    for mode in (
        "verified_feed",
        "cloudflare_fallback",
        "primary_independent_combined",
        "independent_static",
        "text_fallback",
        "cgv_official",
    ):
        if mode in source_modes:
            return mode

    public_results = [
        result
        for result in matching_results
        if result.get("ok")
        and result.get("source_mode") == "public_primary"
    ]
    if public_results:
        if all(result.get("empty_unconfirmed") for result in public_results):
            return "empty_unconfirmed"
        return "public_primary"

    if api_guard_active:
        return "api_protection"
    if sentinel_unhealthy:
        return "source_unhealthy"
    return "not_checked"


def build_runtime_snapshot(
    config, state, targets, now: datetime, page_results, found=None
):
    pages = state.setdefault("health", {}).setdefault("pages", {})
    found = found or {}
    target_items = []
    health_levels = {"normal": 0, "fallback": 1, "warning": 2, "error": 3}
    overall = "normal"
    recent_error = None
    any_monitoring_success = False
    any_primary_success = False

    sentinel_sites = (
        state.get("public_source_sentinel", {}).get("sites", {}) or {}
    )
    guard = state.get("public_api_guard") or {}
    guard_active = _public_guard_active(state, now)
    guard_until = guard.get("backoff_until") if guard_active else None

    for target in targets:
        target_id = str(target["id"])
        theater_code = str(target["theater_code"])
        target_dates = set(resolve_target_range(target))

        matching_results = []
        for page_id, result in page_results.items():
            parts = page_id.split("|", 1)
            if len(parts) != 2:
                continue
            if parts[0] == theater_code and parts[1] in target_dates:
                matching_results.append(result)

        matching_health = []
        for page_id, entry in pages.items():
            parts = page_id.split("|", 1)
            if len(parts) != 2:
                continue
            if parts[0] == theater_code and parts[1] in target_dates:
                matching_health.append(entry)

        sentinel_incident = sentinel_sites.get(theater_code)
        using_verified = bool(matching_results) and all(r.get("source_mode") == "verified_feed" for r in matching_results)
        sentinel_unhealthy = bool(sentinel_incident) and not using_verified
        sentinel_checked_healthy = any(
            result.get("source_sentinel_checked")
            and result.get("source_sentinel_healthy") is True
            for result in matching_results
        )
        sentinel_status = (
            "unhealthy"
            if sentinel_unhealthy
            else "healthy"
            if sentinel_checked_healthy
            else "not_checked"
        )
        sentinel_reason = (
            str((sentinel_incident or {}).get("reason") or "")
            if sentinel_unhealthy
            else None
        )

        monitoring_success_now = any(
            result.get("ok") for result in matching_results
        )
        primary_success_now = any(
            result.get("ok")
            and result.get("source_mode") == "public_primary"
            for result in matching_results
        )
        if monitoring_success_now:
            any_monitoring_success = True
        if primary_success_now:
            any_primary_success = True

        failed_now = next(
            (result for result in matching_results if not result.get("ok")),
            None,
        )
        degraded_now = next(
            (
                result
                for result in matching_results
                if result.get("ok") and result.get("degraded")
            ),
            None,
        )
        alerted = any(entry.get("alerted") for entry in matching_health)

        available_session_count = sum(
            len(rows) for rows in (found.get(target_id) or {}).values()
        )
        detection_mode = _runtime_detection_mode(
            matching_results,
            api_guard_active=guard_active,
            sentinel_unhealthy=sentinel_unhealthy,
        )

        if alerted:
            health_status = "error"
        elif failed_now or sentinel_unhealthy:
            health_status = "warning"
        elif (
            detection_mode
            in {
                "cgv_official",
                "primary_independent_combined",
                "independent_static",
                "text_fallback",
                "cloudflare_fallback",
                "api_protection",
            }
            or guard_active
        ):
            health_status = "fallback"
        elif using_verified:
            health_status = "normal"
        elif matching_health:
            health_status = "warning"
        else:
            health_status = "normal"

        if health_levels[health_status] > health_levels[overall]:
            overall = health_status

        last_error = None
        if failed_now:
            last_error = failed_now.get("error")
        elif sentinel_unhealthy:
            last_error = (
                "제3자 소스 Sentinel 이상: "
                + (sentinel_reason or "원인 미확인")
            )
        elif degraded_now:
            last_error = degraded_now.get("error")
        elif guard_active:
            last_error = (
                "제3자 API 보호모드 활성"
                + (f" · {guard_until}까지" if guard_until else "")
            )
        elif matching_health:
            last_error = matching_health[0].get("last_error")

        if last_error and recent_error is None:
            recent_error = last_error

        priority_dates = _priority_dates_for_target(target)
        priority_available_session_count = sum(
            len(rows)
            for play_ymd, rows in (found.get(target_id) or {}).items()
            if play_ymd in priority_dates
        )
        # Only mark a watched movie observed if its own session was parsed
        # from a validated structured page FOR THE SAME DATE. An unrelated
        # successful page cannot corroborate a fallback candidate elsewhere.
        structured_modes = {
            "public_primary", "cgv_official", "independent_static",
            "verified_feed", "primary_independent_combined",
        }
        trusted_target_session_dates = sorted(
            play_ymd
            for play_ymd, rows in (found.get(target_id) or {}).items()
            if rows
            and (page_results.get(f"{theater_code}|{play_ymd}") or {}).get("ok")
            and (page_results.get(f"{theater_code}|{play_ymd}") or {}).get("source_mode")
                in structured_modes
            and int((page_results.get(f"{theater_code}|{play_ymd}") or {}).get("row_count") or 0) > 0
        )
        priority_primary_success = False
        for page_id, result in page_results.items():
            parts = page_id.split("|", 1)
            if (
                len(parts) == 2
                and parts[0] == theater_code
                and parts[1] in priority_dates
                and result.get("ok")
                and result.get("source_mode") in {"public_primary", "verified_feed"}
                and not result.get("empty_unconfirmed")
                and int(result.get("row_count") or 0) > 0
            ):
                priority_primary_success = True
                break

        priority_session_keys = None
        if priority_primary_success:
            priority_session_keys = sorted(
                {
                    str(row.get("_key"))
                    for play_ymd, rows in (found.get(target_id) or {}).items()
                    if play_ymd in priority_dates
                    for row in rows
                    if row.get("_key") and not row.get("_fallback")
                }
            )

        priority_seen_keys = sorted(
            {
                str(key)
                for key in (state.get("seen") or {}).get(target_id, [])
                if any(
                    f"|{play_ymd}|{target_id}|public|" in str(key)
                    for play_ymd in priority_dates
                )
            }
        )

        pinned_movie_code = str(
            (
                (state.get("public_movie_codes") or {})
                .get(target_id, {})
                .get("movie_code")
                or ""
            )
        ).strip() or None

        priority_probe = next(
            (
                result for result in matching_results
                if "independent_probe_ok" in result
            ),
            None,
        )
        priority_independent_probe = (
            {
                "ok": bool(priority_probe.get("independent_probe_ok")),
                "rows": priority_probe.get("independent_rows"),
                "source_age_seconds": priority_probe.get(
                    "independent_source_age_seconds"
                ),
                "snapshot_age_seconds": priority_probe.get(
                    "independent_snapshot_age_seconds"
                ),
                "extra_watched_rows": priority_probe.get(
                    "independent_extra_rows", 0
                ),
                "error": priority_probe.get("independent_probe_error"),
            }
            if priority_probe is not None else None
        )

        target_items.append(
            {
                "id": target_id,
                "label": target.get("label", target_id),
                "theater_name": target.get("theater_name", "CGV"),
                "date_text": target_date_text(target),
                "interval_text": current_interval_text(target, now),
                "health_status": health_status,
                "last_success_at": (
                    now.isoformat() if monitoring_success_now else None
                ),
                "last_primary_success_at": (
                    now.isoformat() if primary_success_now else None
                ),
                "last_structured_success_at": (
                    now.isoformat() if primary_success_now else None
                ),
                "last_error": last_error,
                "available_session_count": available_session_count,
                "priority_available_session_count": priority_available_session_count,
                "trusted_target_session_dates": trusted_target_session_dates,
                "detection_mode": detection_mode,
                "priority_independent_probe": priority_independent_probe,
                "source_sentinel_status": sentinel_status,
                "source_sentinel_reason": sentinel_reason,
                "api_guard_active": bool(guard_active),
                "api_guard_until": guard_until,
                "checked_page_count": len(matching_results),
                "theater_code": theater_code,
                "watched_dates": sorted(target_dates),
                "priority_dates": sorted(priority_dates),
                "movie_aliases": list(
                    target.get("movie_aliases")
                    or [target.get("label", target_id)]
                ),
                "screen_keywords": list(target.get("screen_keywords") or []),
                "require_sale_open": bool(
                    target.get("require_sale_open", False)
                ),
                "min_remaining_seats": int(
                    target.get("min_remaining_seats", 0) or 0
                ),
                "pinned_movie_code": pinned_movie_code,
                "priority_session_keys": priority_session_keys,
                "priority_seen_keys": priority_seen_keys[-1000:],
                "priority_session_snapshot_at": (
                    now.isoformat() if priority_primary_success else None
                ),
            }
        )

    snapshot = {
        "last_run_at": now.isoformat(),
        "last_primary_success_at": (
            now.isoformat() if any_primary_success else None
        ),
        "last_cgv_success_at": (
            now.isoformat() if any_primary_success else None
        ),
        "last_monitoring_success_at": (
            now.isoformat() if any_monitoring_success else None
        ),
        "health_summary": overall,
        "recent_error": recent_error,
        "active_count": len(target_items),
        "targets": target_items,
    }
    snapshot["source_collection_observations"] = recent_observations(state, now)
    return annotate_collection(snapshot, page_results, now)


def write_runtime_status(snapshot):
    with RUNTIME_STATUS_PATH.open("w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)
        f.write("\n")


def merge_emergency_seen_from_worker(state) -> bool:
    """Cloudflare 비상 감시가 이미 알린 구조화 회차를 seen에 합친다."""
    token = os.getenv("STATUS_API_TOKEN", "").strip()
    browser_url = os.getenv("BROWSER_CHECK_URL", "").strip()
    if not token or not browser_url:
        return False

    try:
        parsed = urlparse(browser_url)
        if not parsed.scheme or not parsed.netloc:
            return False
        endpoint = f"{parsed.scheme}://{parsed.netloc}/api/emergency-seen"
        response = requests.get(
            endpoint,
            headers={"Authorization": f"Bearer {token}"},
            timeout=5,
        )
        if response.status_code != 200:
            print(
                "Cloudflare 비상 감시 seen 동기화 건너뜀 · "
                f"HTTP {response.status_code}"
            )
            return False
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        print(
            "Cloudflare 비상 감시 seen 동기화 경고 · "
            f"{type(exc).__name__}"
        )
        return False

    notified = payload.get("notified") if isinstance(payload, dict) else None
    if not isinstance(notified, dict):
        return False

    seen_root = state.setdefault("seen", {})
    changed = False
    for target_id, keys in notified.items():
        if not isinstance(keys, list):
            continue
        incoming = {str(key) for key in keys if str(key).strip()}
        if not incoming:
            continue
        current = set(seen_root.get(str(target_id), []))
        merged = current | incoming
        if merged != current:
            seen_root[str(target_id)] = sorted(merged)
            changed = True
    return changed


def normalize(text: str) -> str:
    return re.sub(r"[^0-9a-zA-Z가-힣]", "", str(text)).casefold()


def target_aliases(target):
    aliases = target.get("movie_aliases") or [target.get("label", "")]
    return [normalize(alias) for alias in aliases if str(alias).strip()]


def page_site_name(target):
    name = str(target.get("site_name") or target.get("theater_name") or "").strip()
    return name.removeprefix("CGV ").strip()


def summarize_cgv_error(value, limit=160) -> str:
    text = str(value or "").strip()
    if not text:
        return "응답 내용 없음"

    lowered = text.casefold()
    if "<!doctype html" in lowered or "<html" in lowered:
        return "CGV가 HTML 오류/차단 페이지를 반환함"

    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] or "응답 내용 없음"


class CgvBrowser:
    def __init__(self, timeout=15):
        options = Options()
        options.add_argument("--headless=new")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-gpu")
        options.add_argument("--window-size=1920,1080")
        options.add_argument("--lang=ko-KR")
        options.page_load_strategy = "eager"
        options.set_capability("goog:loggingPrefs", {"performance": "ALL"})
        try:
            self.driver = webdriver.Chrome(options=options)
            self.driver.set_script_timeout(max(int(timeout) + 5, 20))
            self.driver.set_page_load_timeout(max(int(timeout), 15))
            self.driver.execute_cdp_cmd(
                "Network.enable",
                {
                    "maxTotalBufferSize": 10_000_000,
                    "maxResourceBufferSize": 2_000_000,
                },
            )
            self.driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {
                    "source": r"""
(() => {
  const save = (url, status, ok, text) => {
    try {
      if (!String(url || "").includes("searchMovScnInfo")) return;
      window.__cgvScheduleResponses = window.__cgvScheduleResponses || [];
      window.__cgvScheduleResponses.push({
        url: String(url || ""),
        status: Number(status || 0),
        ok: Boolean(ok),
        text: String(text || ""),
      });
      if (window.__cgvScheduleResponses.length > 20) {
        window.__cgvScheduleResponses.shift();
      }
    } catch (_) {}
  };

  const nativeFetch = window.fetch;
  if (nativeFetch) {
    window.fetch = async function(...args) {
      const response = await nativeFetch.apply(this, args);
      try {
        const input = args[0];
        const requestUrl =
          typeof input === "string" ? input : (input && input.url) || "";
        if (String(requestUrl).includes("searchMovScnInfo")) {
          const clone = response.clone();
          clone.text()
            .then((text) =>
              save(response.url || requestUrl, response.status, response.ok, text)
            )
            .catch(() => {});
        }
      } catch (_) {}
      return response;
    };
  }

  const NativeXHR = window.XMLHttpRequest;
  if (NativeXHR) {
    const nativeOpen = NativeXHR.prototype.open;
    const nativeSend = NativeXHR.prototype.send;

    NativeXHR.prototype.open = function(method, url, ...rest) {
      this.__cgvRequestUrl = url;
      return nativeOpen.call(this, method, url, ...rest);
    };

    NativeXHR.prototype.send = function(...args) {
      try {
        if (String(this.__cgvRequestUrl || "").includes("searchMovScnInfo")) {
          this.addEventListener("load", () => {
            save(
              this.responseURL || this.__cgvRequestUrl,
              this.status,
              this.status >= 200 && this.status < 300,
              this.responseText
            );
          });
        }
      } catch (_) {}
      return nativeSend.apply(this, args);
    };
  }
})();
"""
                },
            )
        except WebDriverException as exc:
            raise RuntimeError(f"Chrome 시작 실패 ({type(exc).__name__})") from None
        self.timeout = timeout
        self.last_request_at = 0.0
        self.current_site = None
        self._pending_schedule_requests = {}
        browser_version = str(
            self.driver.capabilities.get("browserVersion") or "unknown"
        )
        print(f"Chrome 실제 브라우저 버전: {browser_version}")

    def close(self):
        try:
            self.driver.quit()
        except Exception:
            pass

    def _bootstrap(self, site_no: str, site_name: str, play_ymd: str):
        site_key = (str(site_no), str(site_name), str(play_ymd))
        if self.current_site == site_key:
            return

        url = (
            f"{BOOKING_URL}?siteNo={quote(site_no)}&siteNm={quote(site_name)}"
            f"&scnYmd={quote(play_ymd)}"
        )
        self._pending_schedule_requests = {}
        try:
            self.driver.get_log("performance")
        except WebDriverException:
            pass
        self.driver.get(url)
        WebDriverWait(self.driver, self.timeout).until(
            lambda d: d.execute_script("return document.readyState")
            in {"interactive", "complete"}
        )
        time.sleep(0.8)

        try:
            text = self.driver.find_element(By.TAG_NAME, "body").text
        except WebDriverException:
            text = ""
        lowered = text.casefold()
        blocked = ["access denied", "just a moment", "비정상적인 접근", "captcha"]
        if any(word in lowered for word in blocked):
            raise RuntimeError("CGV가 GitHub Actions 브라우저 접속을 제한했습니다")

        self.current_site = site_key

    def _schedule_url_matches(
        self,
        raw_url: str,
        site_no: str,
        play_ymd: str,
    ) -> bool:
        if "searchMovScnInfo" not in str(raw_url or ""):
            return False
        try:
            query = parse_qs(urlparse(str(raw_url)).query)
        except ValueError:
            return False

        captured_site = str((query.get("siteNo") or [""])[0])
        captured_date = str((query.get("scnYmd") or [""])[0])
        if captured_site and captured_site != str(site_no):
            return False
        if captured_date and captured_date != str(play_ymd):
            return False
        return True

    def _parse_schedule_payload(self, body: str):
        return parse_cgv_schedule_payload(body)

    def _consume_performance_schedule(
        self,
        site_no: str,
        play_ymd: str,
    ):
        """Chrome DevTools 네트워크에서 완료된 CGV 구조화 응답만 읽는다.

        Network.responseReceived에서 요청 ID를 기억하고,
        Network.loadingFinished 뒤에만 response body를 읽는다.
        """
        try:
            entries = self.driver.get_log("performance")
        except WebDriverException:
            return None

        saw_403 = False
        finished_ids = []

        for entry in entries:
            try:
                outer = json.loads(entry.get("message") or "{}")
                message = outer.get("message") or {}
            except (TypeError, json.JSONDecodeError):
                continue

            method = message.get("method")
            params = message.get("params") or {}

            if method == "Network.responseReceived":
                response = params.get("response") or {}
                raw_url = str(response.get("url") or "")
                if not self._schedule_url_matches(
                    raw_url, site_no, play_ymd
                ):
                    continue

                request_id = str(params.get("requestId") or "")
                status = _safe_int(response.get("status"), 0)
                if status == 403:
                    saw_403 = True

                if request_id:
                    self._pending_schedule_requests[request_id] = {
                        "status": status,
                        "url": raw_url,
                    }

            elif method == "Network.loadingFinished":
                request_id = str(params.get("requestId") or "")
                if request_id in self._pending_schedule_requests:
                    finished_ids.append(request_id)

            elif method == "Network.loadingFailed":
                request_id = str(params.get("requestId") or "")
                self._pending_schedule_requests.pop(request_id, None)

        for request_id in finished_ids:
            meta = self._pending_schedule_requests.pop(request_id, {})
            status = _safe_int(meta.get("status"), 0)
            if status == 403:
                saw_403 = True
                continue
            if status < 200 or status >= 300:
                continue

            try:
                response_body = self.driver.execute_cdp_cmd(
                    "Network.getResponseBody",
                    {"requestId": request_id},
                )
            except WebDriverException:
                continue

            body = str(response_body.get("body") or "")
            if response_body.get("base64Encoded"):
                try:
                    body = base64.b64decode(body).decode(
                        "utf-8", errors="replace"
                    )
                except (ValueError, UnicodeDecodeError):
                    continue

            rows = self._parse_schedule_payload(body)
            if rows is not None:
                print(
                    "CGV Chrome 네트워크 구조화 응답 캡처 성공: "
                    f"{play_ymd} 응답 {len(rows)}개"
                )
                return {"ok": True, "rows": rows}

        if saw_403:
            return {
                "ok": False,
                "status": 403,
                "error": "CGV 공식 페이지 네트워크 요청도 HTTP 403",
            }
        return None
    def _consume_browser_schedule(
        self,
        site_no: str,
        play_ymd: str,
        wait_seconds: float = 10.0,
    ):
        """CGV 공식 페이지가 직접 요청한 구조화 시간표 응답을 2중으로 읽는다.

        1) 페이지 fetch/XHR 응답 캡처
        2) Chrome DevTools Network 응답 캡처

        별도 인증이나 차단 우회는 하지 않는다. 두 공식 브라우저 경로에서
        응답이 없을 때만 기존 구조화 조회 경로로 넘어간다.
        """
        deadline = time.monotonic() + max(0.5, float(wait_seconds))
        saw_403 = False

        while time.monotonic() < deadline:
            # 먼저 Chrome 자체 네트워크 로그를 확인한다. JS 후킹보다 낮은
            # 레벨이라 fetch/XHR 래퍼를 거치지 않는 응답도 잡을 수 있다.
            network_result = self._consume_performance_schedule(
                site_no, play_ymd
            )
            if network_result:
                if network_result.get("ok"):
                    return network_result
                if _safe_int(network_result.get("status"), 0) == 403:
                    saw_403 = True

            try:
                captured = self.driver.execute_script(
                    """
                    const rows = Array.isArray(window.__cgvScheduleResponses)
                      ? window.__cgvScheduleResponses.splice(0)
                      : [];
                    return rows;
                    """
                )
            except WebDriverException:
                captured = []

            for item in captured or []:
                if not isinstance(item, dict):
                    continue
                raw_url = str(item.get("url") or "")
                if not self._schedule_url_matches(
                    raw_url, site_no, play_ymd
                ):
                    continue

                status = _safe_int(item.get("status"), 0)
                if status == 403:
                    saw_403 = True
                    continue
                if not item.get("ok"):
                    continue

                rows = self._parse_schedule_payload(
                    str(item.get("text") or "")
                )
                if rows is not None:
                    print(
                        "CGV 페이지 JS 구조화 응답 캡처 성공: "
                        f"{play_ymd} 응답 {len(rows)}개"
                    )
                    return {"ok": True, "rows": rows}

            time.sleep(0.25)

        if saw_403:
            return {
                "ok": False,
                "status": 403,
                "error": "CGV 공식 페이지 구조화 요청 HTTP 403",
            }
        return None
    def fetch_schedule(
        self,
        site_no: str,
        site_name: str,
        play_ymd: str,
        attempts: int = 1,
        retry_delay: float = 3.0,
    ) -> list:
        attempts = max(1, int(attempts))
        last_error = None

        for attempt in range(1, attempts + 1):
            elapsed = time.monotonic() - self.last_request_at
            if self.last_request_at and elapsed < 1.0:
                time.sleep(1.0 - elapsed)

            try:
                self._bootstrap(site_no, site_name, play_ymd)

                browser_result = self._consume_browser_schedule(
                    site_no, play_ymd
                )
                if browser_result and browser_result.get("ok"):
                    return browser_result.get("rows") or []

                # 첫 로드에서 공식 구조화 응답이 안 잡힌 경우, fallback에서
                # 나중에 페이지를 다시 여는 대신 여기서 공식 예매 페이지를
                # 한 번만 새로 로드해 구조화 응답을 다시 기다린다.
                first_browser_status = (
                    _safe_int(browser_result.get("status"), 0)
                    if browser_result
                    else 0
                )
                self.current_site = None
                try:
                    self._bootstrap(site_no, site_name, play_ymd)
                    retry_browser_result = self._consume_browser_schedule(
                        site_no, play_ymd, wait_seconds=8.0
                    )
                except (RuntimeError, TimeoutException, WebDriverException):
                    retry_browser_result = None

                if retry_browser_result and retry_browser_result.get("ok"):
                    print("CGV 공식 페이지 재로드 후 구조화 응답 복구")
                    return retry_browser_result.get("rows") or []

                retry_browser_status = (
                    _safe_int(retry_browser_result.get("status"), 0)
                    if retry_browser_result
                    else 0
                )
                if first_browser_status == 403 and retry_browser_status == 403:
                    raise RuntimeError(
                        "CGV 상영정보 API 접근 거부 (HTTP 403)"
                    )

                # 공식 페이지의 두 번의 정상 로드에서도 구조화 응답을
                # 얻지 못한 경우에만 기존 구조화 경로를 사용한다.
                result = self.driver.execute_async_script(
                    """
                    const siteNo = arguments[0];
                    const playYmd = arguments[1];
                    const done = arguments[arguments.length - 1];
                    const url =
                      "/api/v1/booking/searchMovScnInfo" +
                      "?coCd=A420" +
                      "&siteNo=" + encodeURIComponent(siteNo) +
                      "&scnYmd=" + encodeURIComponent(playYmd) +
                      "&rtctlScopCd=08";

                    fetch(url, {
                      method: "GET",
                      credentials: "include",
                      headers: { "Accept": "application/json" },
                    })
                      .then(async (response) => {
                        const text = await response.text();
                        done({
                          ok: response.ok,
                          status: response.status,
                          text,
                        });
                      })
                      .catch((error) => {
                        done({
                          ok: false,
                          status: 0,
                          text: "",
                          error: String(error),
                        });
                      });
                    """,
                    str(site_no),
                    str(play_ymd),
                )

                if not isinstance(result, dict):
                    raise RuntimeError("CGV 상영정보 API 응답을 받지 못했습니다")

                body = str(result.get("text") or "")
                lowered = body.casefold()
                blocked = ["access denied", "just a moment", "비정상적인 접근", "captcha"]
                if any(word in lowered for word in blocked):
                    raise RuntimeError("CGV가 GitHub Actions 브라우저 접속을 제한했습니다")

                if not result.get("ok"):
                    status = result.get("status", 0)
                    if int(status or 0) == 403:
                        raise RuntimeError(
                            "CGV 상영정보 API 접근 거부 (HTTP 403)"
                        )
                    detail = summarize_cgv_error(
                        result.get("error") or body
                    )
                    raise RuntimeError(
                        f"CGV 상영정보 API 조회 실패 "
                        f"(HTTP {status}: {detail})"
                    )

                try:
                    payload = json.loads(body)
                except json.JSONDecodeError:
                    raise RuntimeError("CGV 상영정보 API가 JSON이 아닌 응답을 반환했습니다") from None

                if not isinstance(payload, dict):
                    raise RuntimeError("CGV 상영정보 API 응답 구조가 예상과 다릅니다")

                status_code = payload.get("statusCode")
                if status_code not in (None, 0, "0"):
                    raise RuntimeError(
                        f"CGV 상영정보 API 오류 (statusCode={status_code})"
                    )

                rows = payload.get("data")
                if rows is None:
                    return []
                if not isinstance(rows, list):
                    raise RuntimeError("CGV 상영정보 API data 구조가 예상과 다릅니다")

                return rows
            except TimeoutException:
                last_error = RuntimeError("CGV 상영정보 API 응답 시간 초과")
            except WebDriverException as exc:
                last_error = RuntimeError(
                    f"CGV 상영정보 브라우저 조회 실패 ({type(exc).__name__})"
                )
            except RuntimeError as exc:
                last_error = exc
                if "HTTP 403" in str(exc):
                    print(
                        "CGV 상영정보 API 403 확인: "
                        "추가 구조화 재시도 없이 보조 감지로 즉시 전환합니다."
                    )
                    break
            finally:
                self.last_request_at = time.monotonic()

            if attempt < attempts:
                print(
                    f"CGV 상영정보 일시 오류 - {retry_delay:g}초 후 재시도 "
                    f"({attempt + 1}/{attempts})"
                )
                self.current_site = None
                try:
                    self.driver.execute_script("window.stop();")
                except WebDriverException:
                    pass
                time.sleep(retry_delay)

        raise last_error from None

    def fetch_text_fallback(
        self,
        site_no: str,
        site_name: str,
        play_ymd: str,
        target_alias_map=None,
        attempts: int = 2,
        retry_delay: float = 3.0,
    ) -> dict:
        """구조화 API가 실패했을 때만 쓰는 보수적인 보조 경로.

        전체 본문과 함께 각 목표 영화 제목이 들어있는 가장 작은
        상영시간표 DOM 구역을 찾아 저장한다. 파서는 이 구역을 우선 사용하고,
        구역을 찾지 못했을 때만 전체 본문을 더 엄격하게 검사한다.
        """
        url = (
            f"{BOOKING_URL}?siteNo={quote(site_no)}&siteNm={quote(site_name)}"
            f"&scnYmd={quote(play_ymd)}"
        )
        attempts = max(1, int(attempts))
        last_error = None
        alias_map = target_alias_map or {}

        for attempt in range(1, attempts + 1):
            elapsed = time.monotonic() - self.last_request_at
            if self.last_request_at and elapsed < 1.0:
                time.sleep(1.0 - elapsed)

            try:
                self.driver.get(url)
                WebDriverWait(self.driver, self.timeout).until(
                    lambda d: len(
                        d.find_element(By.TAG_NAME, "body").text.strip()
                    ) > 120
                )
                time.sleep(1.5)
                text = self.driver.find_element(By.TAG_NAME, "body").text
                lowered = text.casefold()
                blocked = [
                    "access denied",
                    "just a moment",
                    "비정상적인 접근",
                    "captcha",
                ]
                if any(word in lowered for word in blocked):
                    raise RuntimeError(
                        "CGV가 GitHub Actions 브라우저 접속을 제한했습니다"
                    )

                regions = {}
                if alias_map:
                    try:
                        regions = self.driver.execute_script(
                            r"""
                            const groups = arguments[0] || {};
                            const normalize = (value) =>
                              String(value || "")
                                .replace(/[^0-9a-zA-Z가-힣]/g, "")
                                .toLowerCase();
                            const hasTime = (value) =>
                              /(?:^|\s)(?:[0-2]?\d):[0-5]\d(?:\s|$)/.test(
                                String(value || "")
                              );
                            const hasScreen = (value) =>
                              /(IMAX|4DX|SCREENX|\d+\s*관|상영관)/i.test(
                                String(value || "")
                              );

                            const elements = Array.from(
                              document.querySelectorAll("body *")
                            );
                            const out = {};

                            for (const [targetId, rawAliases] of Object.entries(groups)) {
                              const aliases = (rawAliases || [])
                                .map(normalize)
                                .filter(Boolean);
                              if (!aliases.length) continue;

                              const candidates = [];
                              for (const el of elements) {
                                const own = String(el.innerText || "").trim();
                                if (!own || own.length > 220) continue;
                                const norm = normalize(own);
                                if (!aliases.some((alias) => norm.includes(alias))) {
                                  continue;
                                }

                                let node = el;
                                for (let depth = 0; node && depth < 8; depth += 1) {
                                  const block = String(node.innerText || "").trim();
                                  if (
                                    block.length >= 20 &&
                                    block.length <= 5000 &&
                                    hasTime(block) &&
                                    hasScreen(block)
                                  ) {
                                    candidates.push(block);
                                    break;
                                  }
                                  node = node.parentElement;
                                }
                              }

                              if (candidates.length) {
                                candidates.sort((a, b) => a.length - b.length);
                                const shortest = candidates[0].length;
                                out[targetId] = candidates
                                  .filter((value) => value.length <= shortest * 1.8)
                                  .slice(0, 3)
                                  .join("\n");
                              }
                            }
                            return out;
                            """,
                            alias_map,
                        ) or {}
                    except WebDriverException:
                        regions = {}

                return {"body": text, "regions": regions}
            except TimeoutException:
                last_error = RuntimeError("CGV 예매 페이지 보조 확인 시간 초과")
            except WebDriverException as exc:
                last_error = RuntimeError(
                    f"CGV 예매 페이지 보조 확인 실패 ({type(exc).__name__})"
                )
            except RuntimeError as exc:
                last_error = exc
            finally:
                self.last_request_at = time.monotonic()

            if attempt < attempts:
                print(
                    f"CGV 보조 확인 일시 오류 - {retry_delay:g}초 후 재시도 "
                    f"({attempt + 1}/{attempts})"
                )
                time.sleep(retry_delay)

        raise last_error from None


def is_access_restriction_error(*values) -> bool:
    text = " ".join(str(value or "") for value in values).casefold()
    markers = (
        "http 403",
        "접근 거부",
        "접근을 제한",
        "access denied",
        "captcha",
        "just a moment",
    )
    return any(marker in text for marker in markers)


def fetch_cloudflare_browser_text(
    site_no: str,
    site_name: str,
    play_ymd: str,
    timeout: int = 25,
) -> str:
    """GitHub 쪽 순수 네트워크 실패 때만 쓰는 비상 브라우저 확인.

    명시적 HTTP 403/접근 제한을 우회하는 용도로는 호출하지 않는다.
    """
    endpoint = os.getenv("BROWSER_CHECK_URL", "").strip()
    token = os.getenv("STATUS_API_TOKEN", "").strip()
    if not endpoint or not token:
        raise RuntimeError("Cloudflare Browser Run 비상 경로가 아직 설정되지 않았습니다")

    try:
        response = requests.post(
            endpoint,
            json={
                "site_no": str(site_no),
                "site_name": str(site_name),
                "play_ymd": str(play_ymd),
            },
            headers={"Authorization": f"Bearer {token}"},
            timeout=max(int(timeout), 10),
        )
    except requests.RequestException as exc:
        raise RuntimeError(
            f"Cloudflare Browser Run 호출 실패 ({type(exc).__name__})"
        ) from None

    if response.status_code == 429:
        raise RuntimeError("Cloudflare Browser Run 일일 안전 예산에 도달했습니다")
    if response.status_code not in {200, 204}:
        raise RuntimeError(
            f"Cloudflare Browser Run 확인 실패 (HTTP {response.status_code})"
        )

    try:
        payload = response.json()
    except ValueError:
        raise RuntimeError("Cloudflare Browser Run 응답 형식이 올바르지 않습니다") from None

    if not payload.get("ok"):
        raise RuntimeError(
            f"Cloudflare Browser Run 확인 실패: "
            f"{summarize_cgv_error(payload.get('error'))}"
        )

    text = str(payload.get("text") or "")
    if len(text.strip()) < 120:
        raise RuntimeError("Cloudflare Browser Run 페이지 내용이 충분하지 않습니다")
    return text


def _safe_int(value, default=0):
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default




def _priority_dates_for_target(target):
    dates = resolve_target_range(target)
    if not dates:
        return set()
    strategy = target.get("scan_strategy") or {}
    priority = strategy.get("priority_range") or {}
    start = str(priority.get("start", dates[0]))
    end = str(priority.get("end", dates[-1]))
    return {date for date in dates if start <= date <= end}


def _is_priority_date(target, play_ymd: str) -> bool:
    return str(play_ymd) in _priority_dates_for_target(target)


def _ordered_due_pages(theater_code, dates, target_by_id, state):
    """Priority dates first; otherwise oldest actual primary attempt first.

    When the bounded primary budget runs out, later due dates still use the
    independent feed. On the next full scan, those unattempted dates get the
    primary budget first, rather than repeatedly starving at the end.
    Never schedule additional dates or bypass upstream rate limits.
    """
    observations = (state.get("collection_observations") or {}).get("pages") or {}

    def order(item):
        date, target_ids = item
        if any(_is_priority_date(target_by_id[tid], date) for tid in target_ids):
            return (0, 0, date)
        page = observations.get(f"{theater_code}|{date}") or {}
        try:
            attempted = datetime.fromisoformat(str(page.get("last_attempt_at") or "").replace("Z", "+00:00"))
            age_key = attempted.timestamp() if attempted.tzinfo is not None else float("-inf")
        except (ValueError, TypeError, OverflowError, OSError):
            age_key = float("-inf")
        return (1, age_key, date)

    return sorted(dates.items(), key=order)


def _public_api_guard(state):
    guard = state.setdefault(
        "public_api_guard",
        {
            "version": 1,
            "failure_count": 0,
            "backoff_until": None,
            "last_status": None,
            "last_failure_at": None,
        },
    )
    guard.setdefault("version", 1)
    guard.setdefault("failure_count", 0)
    return guard


def _parse_retry_after_seconds(value, now: datetime):
    raw = str(value or "").strip()
    if not raw:
        return None

    if raw.isdigit():
        return max(int(raw), 0)

    try:
        retry_at = parsedate_to_datetime(raw)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        seconds = int(
            (retry_at.astimezone(KST) - now).total_seconds()
        )
        return max(seconds, 0)
    except (TypeError, ValueError, OverflowError):
        return None


def _public_guard_active(state, now: datetime) -> bool:
    guard = _public_api_guard(state)
    raw = guard.get("backoff_until")
    if not raw:
        return False
    try:
        until = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return False
    return now < until


def _public_guard_priority_probe_allowed(state, now: datetime) -> bool:
    """보호 중에도 5xx는 핵심 날짜 1차 소스를 다음 5분에 다시 확인한다.

    429는 공급자가 명시한 호출 제한이므로 핵심 날짜도 보호 종료까지
    제3자 호출을 쉬어야 한다. 5xx는 일시 서버 오류일 수 있으므로
    핵심 날짜까지 막아 미탐 구간을 만들지 않는다.
    """
    if not _public_guard_active(state, now):
        return True

    guard = _public_api_guard(state)
    try:
        status = int(guard.get("last_status") or 0)
    except (TypeError, ValueError):
        return False

    return (500 <= status <= 599
            and not str(guard.get("retry_after_raw") or "").strip())


def _public_guard_failure(
    state,
    status,
    retry_after,
    now: datetime,
):
    """429/5xx에서만 adaptive backoff를 건다.

    명시적인 Retry-After는 우선 존중하고, 없으면 짧은 지수형 backoff를
    사용한다. 일반 오류나 403에는 이 보호 장치를 적용하지 않는다.
    """
    try:
        status_int = int(status or 0)
    except (TypeError, ValueError):
        return False

    if status_int != 429 and not (500 <= status_int <= 599):
        return False

    guard = _public_api_guard(state)
    # 한 실행 내 2~3회 단기 재시도는 연속 '실행 장애' 한 번이다.
    # 실패 수를 호출별로 증폭하면 백오프가 불필요하게 1시간까지 늘어난다.
    same_run = guard.get("last_failure_at") == now.isoformat()
    previous_failures = int(guard.get("failure_count") or 0)
    failures = min(
        previous_failures if same_run and previous_failures else previous_failures + 1,
        8,
    )

    retry_seconds = _parse_retry_after_seconds(retry_after, now)
    if retry_seconds is not None:
        # 서버가 직접 요청한 대기 시간을 임의로 단축하지 않는다.
        delay_seconds = max(retry_seconds, 300)
        reason = "retry_after"
    else:
        base = 600 if status_int == 429 else 300
        # 429: 10m -> 20m -> 40m -> 60m
        # 5xx: 5m -> 10m -> 20m -> 40m -> 60m
        delay_seconds = min(base * (2 ** (failures - 1)), 3600)
        reason = "adaptive"

    until = now + timedelta(seconds=delay_seconds)
    guard.update(
        {
            "failure_count": failures,
            "backoff_until": until.isoformat(),
            "last_status": status_int,
            "last_failure_at": now.isoformat(),
            "backoff_reason": reason,
            "retry_after_raw": str(retry_after or ""),
        }
    )
    print(
        "제3자 API 한도 보호 활성화 · "
        f"HTTP {status_int} · 비핵심 날짜 일시 축소 · "
        f"{until.strftime('%H:%M:%S')} KST까지"
    )
    return True


def _public_guard_success(state, now: datetime):
    """보호 모드 뒤 정상 구조화 응답이 돌아오면 즉시 원래 주기로 복귀한다."""
    guard = _public_api_guard(state)
    if not guard.get("backoff_until") and not int(
        guard.get("failure_count") or 0
    ):
        return False

    guard.update(
        {
            "failure_count": 0,
            "backoff_until": None,
            "last_status": 200,
            "last_success_at": now.isoformat(),
            "backoff_reason": None,
            "retry_after_raw": "",
        }
    )
    print("제3자 API 한도 보호 해제 · 정상 응답 확인 · 원래 감시주기 즉시 복귀")
    return True


@__import__("functools").partial(source_timed, source="primary")
def _production_public_request(site_no: str, play_ymd: str):
    """Production용 구조화 요청.

    Shadow와 동일한 공개 endpoint를 쓰되 Retry-After 헤더까지 읽어
    adaptive rate-limit protection에 사용한다.
    """
    # The published remote relay has been permanently retired. Keep its
    # parser/test path available, but never contact it in the retired deployment.
    if os.getenv("CGV_PUBLIC_RELAY_RETIRED", "").strip() == "1":
        return None, 0.0, None, "public timetable relay permanently retired", None
    started = time.monotonic()
    try:
        response = requests.get(
            PUBLIC_TIMETABLE_BASE + "/api/cgv/timetable",
            params={
                "playDate": play_ymd,
                "theaterCode": site_no,
                "limit": 200,
            },
            headers={"Accept": "application/json"},
            timeout=20,
        )
        elapsed = round(time.monotonic() - started, 3)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        return (
            response.status_code,
            elapsed,
            payload,
            None,
            response.headers.get("Retry-After"),
        )
    except requests.RequestException as exc:
        return (
            None,
            round(time.monotonic() - started, 3),
            None,
            f"{type(exc).__name__}: {exc}",
            None,
        )


def _public_sentinel_root(state):
    root = state.setdefault(
        "public_source_sentinel",
        {"version": 1, "sites": {}},
    )
    root.setdefault("version", 1)
    root.setdefault("sites", {})
    return root


def _public_sentinel_should_check(state, site_no: str, now: datetime) -> bool:
    """정상 시 10분마다, 이상 상태에서는 매 실행마다 재확인한다."""
    incident = _public_sentinel_root(state)["sites"].get(str(site_no))
    return bool(incident) or is_due(10, now)


def _public_sentinel_result_healthy(result) -> bool:
    """구조적으로 유효한 비어있지 않은 시간표를 강한 source-health 근거로 쓴다."""
    if not isinstance(result, dict):
        return False
    return bool(
        result.get("accepted")
        and result.get("state") in {
            "nonempty_trusted",
            "future_partial_drop_guarded",
        }
        and (result.get("rows") or [])
    )


def _public_sentinel_cached_evidence(public_cache, site_no: str):
    """이번 실행에서 같은 극장의 비어있지 않은 정상 응답이 이미 있으면 재사용한다."""
    site_no = str(site_no)
    candidates = []
    for key, result in (public_cache or {}).items():
        if not isinstance(key, tuple) or len(key) != 2:
            continue
        if str(key[0]) != site_no:
            continue
        if _public_sentinel_result_healthy(result):
            candidates.append((str(key[1]), result))

    if not candidates:
        return None

    candidates.sort(key=lambda item: item[0])
    play_ymd, result = candidates[0]
    return {
        "play_ymd": play_ymd,
        "result": result,
    }


def _public_sentinel_transition(
    state,
    site_no: str,
    healthy: bool,
    reason: str,
    now: datetime,
) -> bool:
    """Sentinel 이상/복구 전환만 저장해 state commit 폭증을 막는다."""
    sites = _public_sentinel_root(state)["sites"]
    key = str(site_no)
    existing = sites.get(key)

    if healthy:
        if existing is None:
            return False
        sites.pop(key, None)
        return True

    if existing is not None:
        return False

    sites[key] = {
        "first_unhealthy_at": now.isoformat(),
        "reason": str(reason or "sentinel_unhealthy")[:300],
    }
    return True


def _public_snapshot_root(state):
    root = state.setdefault(
        "public_primary_validation",
        {"version": 1, "pages": {}},
    )
    root.setdefault("version", 1)
    root.setdefault("pages", {})
    return root


def _public_snapshot_update_if_changed(
    state,
    page_key: str,
    inspection,
    rows,
    now: datetime,
):
    """직전 정상 비어있지 않은 구조화 스냅샷만 보존한다.

    매 5분마다 timestamp만 바꾸지 않고, 실제 회차 집합이 달라질 때만
    state를 갱신해 불필요한 GitHub state commit을 만들지 않는다.
    """
    root = _public_snapshot_root(state)
    pages = root["pages"]
    previous = pages.get(page_key) or {}

    latest_end = None
    values = []
    for row in rows:
        raw_end = str(row.get("end_time") or "").replace(":", "").strip()
        raw_start = str(row.get("start_time") or "").replace(":", "").strip()

        def parse_minutes(raw):
            if len(raw) != 4 or not raw.isdigit():
                return None
            hour = int(raw[:2])
            minute = int(raw[2:])
            if hour > 47 or minute > 59:
                return None
            return hour * 60 + minute

        end_min = parse_minutes(raw_end)
        start_min = parse_minutes(raw_start)
        if end_min is not None:
            if start_min is not None and end_min < start_min:
                end_min += 24 * 60
            values.append(end_min)
        elif start_min is not None:
            values.append(start_min + 240)

    if values:
        latest_end = max(values)

    candidate = {
        "last_nonempty_at": now.isoformat(),
        "last_nonempty_count": inspection["rows"],
        "last_nonempty_hash": inspection["identity_hash"],
        "last_nonempty_keys": inspection["identity_keys"],
        "last_nonempty_latest_end_minutes": latest_end,
        "last_nonempty_rows": rows,
    }

    stable_fields = (
        "last_nonempty_count",
        "last_nonempty_hash",
        "last_nonempty_keys",
        "last_nonempty_latest_end_minutes",
    )
    if all(previous.get(k) == candidate.get(k) for k in stable_fields):
        return False

    pages[page_key] = candidate
    return True


def _guard_future_partial_drop(previous, rows, play_ymd: str, now: datetime):
    """미래 날짜에서는 회차 '삭제'를 즉시 신뢰하지 않는다.

    이전 정상 회차는 보존하고 현재 응답의 신규 회차는 즉시 합친다.
    따라서 제3자 소스가 일부 회차만 누락해도 신규 회차 감지는 계속 가능하며,
    좌석 수 변화는 identity에 포함되지 않아 신규로 오인하지 않는다.
    """
    if str(play_ymd) <= now.strftime("%Y%m%d"):
        return rows, False, 0, 0

    previous_rows = previous.get("last_nonempty_rows") or []
    if not previous_rows:
        return rows, False, 0, 0

    previous_map = {
        public_identity_key(row): row
        for row in previous_rows
        if isinstance(row, dict)
    }
    current_map = {
        public_identity_key(row): row
        for row in rows
        if isinstance(row, dict)
    }

    removed = set(previous_map) - set(current_map)
    added = set(current_map) - set(previous_map)
    if not removed:
        return rows, False, 0, len(added)

    # 기존 회차는 유지하고, 현재 응답의 값(좌석 등)은 최신 값으로 덮어쓴다.
    merged = dict(previous_map)
    merged.update(current_map)
    merged_rows = list(merged.values())
    return merged_rows, True, len(removed), len(added)


def _public_failure_reason(result):
    """실제 HTTP 429/5xx와 구조 오류를 구분한다. 감시 주기는 변경하지 않는다."""
    status = result.get("status")
    state = str(result.get("state") or "unknown")
    error = str(result.get("error") or "").strip()

    if state == "supplier_retired":
        return "기존 제3자 공개 시간표 서비스 종료 (호출 중단)"
    if state == "adaptive_backoff":
        return error or "제3자 API 호출 제한 보호 대기 중"
    if status is None:
        return (
            f"제3자 API 네트워크 확인 실패: {error[:160]}"
            if error else "제3자 API 응답 없음"
        )
    if status == 429:
        retry_after = str(result.get("retry_after") or "").strip()
        detail = f" · Retry-After={retry_after}" if retry_after else ""
        return f"제3자 API HTTP 429 호출 제한{detail}"
    if isinstance(status, int) and 500 <= status <= 599:
        diagnostics = result.get("supplier_diagnostics") or {}
        detail = ""
        if diagnostics:
            detail = f" [{diagnostics.get('code', 'UNKNOWN')}, upstream={diagnostics.get('upstream_status', 'unknown')}]"
        return f"제3자 API HTTP {status} 공급자 오류{detail}"
    if status != 200:
        return f"제3자 API HTTP {status} 응답 실패"
    if error:
        return error[:160]
    return f"제3자 API HTTP 200 구조 검증 실패 ({state})"


def _fetch_public_page(state, site_no: str, play_ymd: str, now: datetime):
    result = _fetch_public_page_impl(state, site_no, play_ymd, now)
    result['collection_observation'] = observe_collection(
        state, str(site_no), str(play_ymd), now, result.get('status'),
        result.get('rows') or [], result.get('accepted'), extract_public_sessions,
        reason=result.get('state'))
    result['state_changed'] = True
    return result


def _fetch_public_page_impl(state, site_no: str, play_ymd: str, now: datetime):
    """현재 검증된 제3자 구조화 시간표를 production 1차 경로로 읽는다.

    HTTP 200 + []는 곧바로 '예매 없음'으로 확정하지 않는다.
    직전 비어있지 않은 정상 스냅샷이 갑자기 0건이 되면 신뢰 실패로
    처리하고, 이전 정상 상태는 지우지 않는다.
    """
    status, elapsed, payload, error, retry_after = (
        _production_public_request(str(site_no), str(play_ymd))
    )
    raw_rows, payload_shape_ok = public_extract_rows(payload)
    rows = [
        item
        for item in (public_canonical(row) for row in raw_rows)
        if item is not None
    ]
    inspection = public_inspect_rows(rows)
    structural = public_structural_valid(
        status, error, payload_shape_ok, inspection
    )

    if any(row.get("theater_code") != str(site_no) or
           row.get("play_date") != str(play_ymd) for row in rows):
        structural = False
        error = "supplier returned a different theater/date"

    page_key = f"{site_no}|{play_ymd}"
    pages = _public_snapshot_root(state)["pages"]
    previous = pages.get(page_key) or {}

    result = {
        "status": status,
        "elapsed_seconds": elapsed,
        "error": error,
        "payload_shape_ok": payload_shape_ok,
        "rows": rows,
        "inspection": inspection,
        "state_changed": False,
        "accepted": False,
        "empty_unconfirmed": False,
        "state": "invalid_structure",
        "retry_after": retry_after,
        "guard_state_changed": False,
    }
    # Preserve only bounded, public diagnostic identifiers. Do not log raw
    # provider bodies, request headers, tokens, or arbitrary error text.
    diagnostic = payload.get("diagnostics") if isinstance(payload, dict) else None
    if isinstance(diagnostic, dict):
        code = str(diagnostic.get("code") or "")
        upstream = diagnostic.get("upstreamStatus")
        if re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code):
            result["supplier_diagnostics"] = {"code": code}
            if isinstance(upstream, int) and not isinstance(upstream, bool) and 100 <= upstream <= 599:
                result["supplier_diagnostics"]["upstream_status"] = upstream

    if error == "public timetable relay permanently retired":
        result["state"] = "supplier_retired"
        return result

    if not structural:
        result["guard_state_changed"] = _public_guard_failure(
            state, status, retry_after, now
        )
        return result

    result["guard_state_changed"] = _public_guard_success(state, now)

    if rows:
        guarded_rows, guarded, removed_count, added_count = (
            _guard_future_partial_drop(previous, rows, play_ymd, now)
        )

        if guarded:
            guarded_inspection = public_inspect_rows(guarded_rows)
            # Keep omitted rows in storage for identity continuity, not in
            # this run's evidence. Old seat counts cannot trigger an alert
            # or block independent confirmation of that same session.
            result["state_changed"] = _public_snapshot_update_if_changed(
                state, page_key, guarded_inspection, guarded_rows, now
            )
            result["accepted"] = True
            result["state"] = "future_partial_drop_guarded"
            result["partial_drop_guarded"] = True
            result["retained_row_count"] = len(guarded_rows)
            result["removed_identity_count"] = removed_count
            result["added_identity_count"] = added_count
            return result

        result["state_changed"] = _public_snapshot_update_if_changed(
            state, page_key, inspection, rows, now
        )
        result["accepted"] = True
        result["state"] = "nonempty_trusted"
        result["partial_drop_guarded"] = False
        result["removed_identity_count"] = 0
        result["added_identity_count"] = added_count
        return result

    if previous.get("last_nonempty_count"):
        if public_natural_end_of_day(now, play_ymd, previous):
            result["accepted"] = True
            result["state"] = "empty_after_last_show"
            return result

        result["state"] = "sudden_empty_untrusted"
        result["error"] = (
            "제3자 구조화 시간표가 직전 정상 "
            f"{previous.get('last_nonempty_count')}회차에서 갑자기 0건으로 감소"
        )
        return result

    # 아직 한 번도 회차가 존재하지 않았던 미래 날짜의 []는
    # '예매 없음'의 확정 증거로 저장하지 않는다. 다만 5분 감시는
    # 계속할 수 있도록 대기 상태로 사용하며, 첫 비어있지 않은 응답이
    # 나타나는 순간 신규 회차 감지를 수행한다.
    result["accepted"] = True
    result["empty_unconfirmed"] = True
    result["state"] = "empty_unconfirmed"
    return result


def _fetch_priority_public_with_retry(
    state, site_no: str, play_ymd: str, now: datetime,
    fetch_fn=None, sleep_fn=None,
):
    """핵심 날짜의 일시 5xx만 최대 두 번 짧게 재확인한다.

    429/4xx/구조 오류/네트워크 실패는 즉시 종료하고 기존 보호 정책을
    따른다. Retry-After가 있는 5xx도 공급자의 대기 지시를 존중한다.
    정상 시 호출 수와 5분 스케줄에는 변화가 없다.
    """
    fetch = fetch_fn or _fetch_public_page
    sleep = sleep_fn or time.sleep

    # 이미 전 주기에서 5xx가 반복됐다면 주기당 한 번만 확인한다.
    # 외부 서비스 장기 장애에 매 주기 3배 요청을 보내지 않는다.
    previous_guard = _public_api_guard(state)
    previous_status = previous_guard.get("last_status")
    try:
        previous_status = int(previous_status or 0)
    except (TypeError, ValueError):
        previous_status = 0
    # 이미 한 번 5xx를 본 이후에는 즉시 3배 호출을 멈춘다.
    # 다음 5분 핵심 조회는 그대로 유지하고 429 Retry-After는 존중한다.
    recurring_5xx = (
        500 <= previous_status <= 599
        and int(previous_guard.get("failure_count") or 0) >= 1
    )
    max_attempts = 1 if recurring_5xx else 3

    for attempt in range(max_attempts):
        result = fetch(state, site_no, play_ymd, now)
        if result.get("accepted"):
            return result

        status = result.get("status")
        temporary_server_error = (
            isinstance(status, int)
            and 500 <= status <= 599
        )
        if (
            not temporary_server_error
            or result.get("retry_after")
            or attempt >= max_attempts - 1
        ):
            return result

        delay = (attempt + 1) * 2
        print(
            f"[{site_no}] {play_ymd} 핵심 날짜 HTTP {status} "
            f"단기 재시도 {attempt + 1}/2 · {delay}초 후 재확인"
        )
        sleep(delay)


def _public_movie_code_store(state):
    return state.setdefault("public_movie_codes", {})


def resolve_public_movie_code(
    state,
    target,
    public_rows: list,
    play_ymd: str,
    now: datetime,
):
    """제목으로 처음 발견한 영화가 단일 movieCode일 때만 자동 고정한다.

    고정 코드와 정확한 제목 alias를 함께 검증한다.
    같은 alias에 여러 코드가 동시에 걸리면 코드를 추측하지 않는다.
    """
    configured = str(target.get("movie_code") or "").strip()
    if configured:
        return configured, False, False

    target_id = str(target["id"])
    store = _public_movie_code_store(state)
    learned = store.get(target_id) or {}
    learned_code = str(learned.get("movie_code") or "").strip()
    if learned_code:
        return learned_code, False, False

    aliases = set(target_aliases(target))
    candidates = {}
    for row in public_rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("play_date") or "") != str(play_ymd):
            continue
        theater_code = str(row.get("theater_code") or "")
        if theater_code != str(target["theater_code"]):
            continue

        movie_name = str(row.get("movie_name") or "").strip()
        movie_code = str(row.get("movie_code") or "").strip()
        if (
            movie_code
            and normalize(movie_name) in aliases
        ):
            candidates.setdefault(movie_code, movie_name)

    if len(candidates) != 1:
        return None, False, len(candidates) > 1

    movie_code, movie_name = next(iter(candidates.items()))
    store[target_id] = {
        "movie_code": movie_code,
        "movie_name_at_learning": movie_name,
        "learned_at": now.isoformat(),
        "theater_code": str(target["theater_code"]),
    }
    return movie_code, True, False


def _future_start(play_ymd, hhmm):
    try:
        day = datetime.strptime(str(play_ymd), "%Y%m%d").replace(tzinfo=KST)
        start = day + timedelta(hours=int(hhmm[:2]), minutes=int(hhmm[2:]))
        return start > datetime.now(KST)
    except (TypeError, ValueError):
        return False


def _public_sale_open_evidence(row, target):
    """require_sale_open 대상의 확정 예매 가능 근거를 확인한다.

    현재 public source는 CGV booking UI 시간표의 stcnt/frSeatCnt를
    totalSeats/remainingSeats로 정규화한다. 따라서 총좌석이 실제로
    존재하고 잔여좌석이 1석 이상이며 총좌석을 넘지 않을 때만
    '예매 가능' 확정 근거로 사용한다.
    """
    if not target.get("require_sale_open", False):
        return True

    total = _safe_int(row.get("total_seats"), -1)
    remaining = _safe_int(row.get("remaining_seats"), -1)
    return total > 0 and 0 < remaining <= total


def extract_public_sessions(
    public_rows: list,
    target,
    play_ymd: str,
    pinned_movie_code=None,
    include_closed=False,
):
    """제3자 구조화 시간표를 안정적인 회차 key로 정규화한다."""
    aliases = set(target_aliases(target))
    screen_keywords = [
        normalize(keyword)
        for keyword in (target.get("screen_keywords") or [])
        if str(keyword).strip()
    ]
    min_remaining = max(_safe_int(target.get("min_remaining_seats"), 0), 0)

    # 현재 public source에는 상영관명이 없으므로 특정 관 필터가 있는
    # target은 확정 감지하지 않는다.
    if screen_keywords:
        return []

    sessions = []
    seen_keys = set()

    for row in public_rows:
        if not isinstance(row, dict):
            continue

        if not include_closed and row.get("_verified_feed") and not row.get("_bookable"):
            continue
        row_date = str(row.get("play_date") or "")
        theater_code = str(row.get("theater_code") or "")
        if row_date != str(play_ymd):
            continue
        if theater_code != str(target["theater_code"]):
            continue

        movie_name = str(row.get("movie_name") or "").strip()
        movie_norm = normalize(movie_name)
        movie_code = str(row.get("movie_code") or "").strip()

        pinned = str(pinned_movie_code or "").strip()
        if not movie_norm or movie_norm not in aliases:
            continue
        if pinned and movie_code != pinned:
            continue

        schedule_id = str(row.get("schedule_id") or "").strip()
        start_text = str(row.get("start_time") or "").strip()
        start_raw = start_text.replace(":", "")
        if (
            not movie_code
            or not schedule_id
            or not re.fullmatch(
                re.escape(row_date + theater_code) + r"[0-9]+", schedule_id)
            or not start_raw.isdigit()
            or len(start_raw) not in (3, 4)
        ):
            continue

        start_raw = start_raw.zfill(4)
        hour = _safe_int(start_raw[:2], -1)
        minute = _safe_int(start_raw[2:], -1)
        if hour < 0 or hour > 29 or minute < 0 or minute > 59:
            continue

        if target.get("require_sale_open") and not _future_start(play_ymd, start_raw):
            continue

        remaining = _safe_int(row.get("remaining_seats"), 0)
        total = _safe_int(row.get("total_seats"), 0)
        if target.get("require_sale_open") or include_closed:
            try:
                if any(isinstance(row.get(field), bool) or
                       int(row[field]) != float(row[field]) for field in ("total_seats", "remaining_seats")):
                    continue
            except (KeyError, TypeError, ValueError, OverflowError):
                continue

        if include_closed:
            if not (total > 0 and 0 <= remaining <= total):
                continue
        elif not _public_sale_open_evidence(row, target):
            continue
        if not include_closed and min_remaining and remaining < min_remaining:
            continue

        display = f"{hour:02d}:{minute:02d}"
        stable_key = (
            f"{target['theater_code']}|{play_ymd}|{target['id']}|public|"
            f"{movie_code}|{schedule_id}|{display}"
        )
        if stable_key in seen_keys:
            continue
        seen_keys.add(stable_key)

        sessions.append(
            {
                "MovieNmKor": movie_name or target.get("label", "영화"),
                "PlayStartTm": start_raw,
                "PlayYmd": str(play_ymd),
                "ScreenNm": row.get("screen") if row.get("_verified_feed") else "상영관 정보 미제공",
                "RemainingSeats": remaining,
                "TotalSeats": total,
                "_public_structured": True,
                "_sale_open_evidence": total > 0 and 0 < remaining <= total and remaining >= min_remaining,
                "_degraded_source": bool(row.get("_degraded_source")),
                "_key": stable_key,
                "_dedup_aliases": ([f"{target['theater_code']}|{play_ymd}|{target['id']}|{row.get('screen')}|{display}"] if row.get("_verified_feed") else []),
            }
        )

    sessions.sort(key=lambda row: row["PlayStartTm"])
    return sessions


def observe_notification_sessions(state, rows, target, day, movie_code):
    observed = state.setdefault("notification_observed", {}).setdefault(target["id"], {})
    sessions = extract_public_sessions(rows, target, day, movie_code, include_closed=True)
    for row in sessions:
        bookable = bool(row["_sale_open_evidence"])
        # The independent snapshot can lag during a relay outage. Its zero
        # seats are not evidence that the first live observation was sold out.
        # Do not permanently suppress a potential new opening on that basis.
        if row.get("_degraded_source") and not bookable:
            continue
        observed.setdefault(row["_key"], bookable)
    save_state(state)
    return sessions


def extract_sessions(api_rows: list, target, play_ymd: str):
    aliases = target_aliases(target)
    screen_keywords = [
        normalize(keyword)
        for keyword in (target.get("screen_keywords") or [])
        if str(keyword).strip()
    ]
    min_remaining = max(_safe_int(target.get("min_remaining_seats"), 0), 0)

    sessions = []
    seen_sessions = set()

    for row in api_rows:
        if not isinstance(row, dict):
            continue

        row_date = str(row.get("scnYmd") or "")
        if row_date != str(play_ymd):
            continue

        if str(row.get("siteNo") or "") != str(target["theater_code"]):
            continue
        if row.get("cntlYn") == "Y" or row.get("salYn") == "N":
            continue
        if any(word in str(row.get("salsStusNm") or "") for word in ("예매종료", "판매종료", "판매중지")):
            continue

        movie_name = str(row.get("movNm") or "")
        product_name = str(row.get("expoProdNm") or "")
        movie_norm = normalize(movie_name)
        product_norm = normalize(product_name)

        if not any(
            alias
            and (
                alias == movie_norm
                or (product_norm and alias == product_norm)
            )
            for alias in aliases
        ):
            continue

        screen_name = str(row.get("scnsNm") or row.get("scnsEnm") or "").strip()
        if not screen_name:
            continue

        if screen_keywords:
            screen_haystack = normalize(
                " ".join(
                    [
                        screen_name,
                        str(row.get("scnsEnm") or ""),
                        product_name,
                    ]
                )
            )
            if not any(keyword in screen_haystack for keyword in screen_keywords):
                continue

        remaining = _safe_int(row.get("frSeatCnt"), -1)
        total = _safe_int(row.get("stcnt"), -1)
        if target.get("require_sale_open") and not (total > 0 and 0 < remaining <= total):
            continue
        if not row.get("movNo") or not row.get("scnsNo") or not row.get("scnSseq"):
            continue
        if min_remaining and remaining < min_remaining:
            continue

        start_raw = str(row.get("scnsrtTm") or "").replace(":", "").strip()
        if not start_raw.isdigit() or len(start_raw) not in (3, 4):
            continue
        start_raw = start_raw.zfill(4)
        hour = _safe_int(start_raw[:2], -1)
        minute = _safe_int(start_raw[2:], -1)
        if hour < 0 or hour > 29 or minute < 0 or minute > 59:
            continue

        if target.get("require_sale_open") and not _future_start(play_ymd, start_raw):
            continue

        display = f"{hour:02d}:{minute:02d}"
        session_identity = (screen_name, display)
        if session_identity in seen_sessions:
            continue
        seen_sessions.add(session_identity)

        sessions.append(
            {
                "MovieNmKor": movie_name or target.get("label", "영화"),
                "PlayStartTm": start_raw,
                "PlayYmd": str(play_ymd),
                "ScreenNm": screen_name,
                "RemainingSeats": remaining,
                "TotalSeats": total,
                "MovieNo": str(row["movNo"]),
                "ScreenNo": str(row["scnsNo"]),
                "ScheduleSequence": str(row["scnSseq"]),
                "_sale_open_evidence": total > 0 and 0 < remaining <= total,
                "_key": (
                    f"{target['theater_code']}|{play_ymd}|{target['id']}|"
                    f"{screen_name}|{display}"
                ),
            }
        )

    sessions.sort(key=lambda row: (row["PlayStartTm"], row.get("ScreenNm", "")))
    return sessions


def _fallback_screen_line(value: str) -> bool:
    text = str(value or "").strip()
    lowered = text.casefold()
    return bool(
        re.search(r"(?<!\d)\d{1,2}\s*관(?!람)", text)
        or any(
            keyword in lowered
            for keyword in ("imax", "4dx", "screenx", "상영관")
        )
    )


def find_screen_name_fallback(lines, time_index):
    for i in range(time_index - 1, max(-1, time_index - 9), -1):
        candidate = lines[i].strip()
        if (
            _fallback_screen_line(candidate)
            and not re.search(r"\d{1,2}:\d{2}", candidate)
        ):
            return candidate[:80]
    return None


def _looks_like_next_movie_block(lines, index: int, title_index: int) -> bool:
    """전체 본문에서 다른 영화 블록의 시작을 보수적으로 추정한다."""
    candidate = str(lines[index] or "").strip()
    if not candidate or len(candidate) > 90:
        return False
    if re.search(r"\d{1,2}:\d{2}", candidate):
        return False
    if _fallback_screen_line(candidate):
        return False

    # 첫 회차가 나오기 전의 장르/등급 같은 메타데이터를 영화 제목으로
    # 오인하지 않도록, 현재 영화에서 시간 하나 이상을 본 뒤에만 경계를 만든다.
    prior_has_time = any(
        re.search(r"(?<!\d)([0-2]?\d):([0-5]\d)(?!\d)", line)
        for line in lines[title_index + 1 : index]
    )
    if not prior_has_time:
        return False

    lowered = candidate.casefold()
    metadata_words = (
        "관람가",
        "상영",
        "예매",
        "좌석",
        "잔여",
        "자막",
        "더빙",
        "극장",
        "날짜",
        "시간",
        "전체",
        "매진",
    )
    if any(word in lowered for word in metadata_words):
        return False

    lookahead = lines[index + 1 : min(len(lines), index + 10)]
    has_screen = any(_fallback_screen_line(line) for line in lookahead)
    has_time = any(
        re.search(r"(?<!\d)([0-2]?\d):([0-5]\d)(?!\d)", line)
        for line in lookahead
    )
    return has_screen and has_time


def extract_sessions_fallback(
    body_text: str,
    target,
    play_ymd: str,
    scoped: bool = False,
):
    """API 장애 때만 사용하는 보수적인 보조 텍스트 파서.

    목표 영화 DOM 구역을 좁힌 텍스트를 우선 사용한다. 전체 본문을 쓸 때는
    제목 뒤 최대 36줄만 검사한다. 다른 영화 블록으로 보이는 구간에서
    멈추며, 상영관까지 같이 확인할 수 없는 시간은 후보로 사용하지 않는다.
    """
    lines = [line.strip() for line in body_text.splitlines() if line.strip()]
    aliases = target_aliases(target)
    title_indexes = [
        i
        for i, line in enumerate(lines)
        if any(alias and alias in normalize(line) for alias in aliases)
    ]
    if not title_indexes:
        return []

    sessions = []
    seen_sessions = set()
    for title_index in title_indexes:
        hard_end = min(
            len(lines),
            title_index + (90 if scoped else 36),
        )
        chunk_end = hard_end

        for boundary in range(title_index + 2, hard_end):
            if _looks_like_next_movie_block(lines, boundary, title_index):
                chunk_end = boundary
                break

        for i in range(title_index + 1, chunk_end):
            matches = re.findall(
                r"(?<!\d)([0-2]?\d):([0-5]\d)(?!\d)",
                lines[i],
            )
            for hour_text, minute_text in matches:
                hour = _safe_int(hour_text, -1)
                minute = _safe_int(minute_text, -1)
                if hour < 0 or hour > 29 or minute < 0 or minute > 59:
                    continue

                screen_name = find_screen_name_fallback(lines, i)
                if not screen_name:
                    continue

                display = f"{hour:02d}:{minute:02d}"
                session_identity = (screen_name, display)
                if session_identity in seen_sessions:
                    continue
                seen_sessions.add(session_identity)

                sessions.append(
                    {
                        "MovieNmKor": target.get("label", "영화"),
                        "PlayStartTm": f"{hour:02d}{minute:02d}",
                        "PlayYmd": str(play_ymd),
                        "ScreenNm": screen_name,
                        "_fallback": True,
                        "_key": (
                            f"{target['theater_code']}|{play_ymd}|{target['id']}|"
                            f"{screen_name}|{display}"
                        ),
                    }
                )

    sessions.sort(
        key=lambda row: (row["PlayStartTm"], row.get("ScreenNm", ""))
    )
    return sessions


def pretty_time(value) -> str:
    raw = str(value or "").replace(":", "").zfill(4)
    if len(raw) == 4 and raw.isdigit():
        return f"{raw[:2]}:{raw[2:]}"
    return str(value or "-")


def build_hierarchical_message(notification_items):
    checked_at = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    hierarchy = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    new_keys = set()

    for item in notification_items:
        target = item["target"]
        movie_name = target.get("label", target["id"])
        theater_name = target.get("theater_name", "CGV")
        new_keys.update(item["new_keys"])

        for play_ymd, sessions in item["by_date"].items():
            hierarchy[movie_name][theater_name][play_ymd].extend(sessions)

    lines = [
        "🎬 CGV 예매 오픈 감지",
        f"확인시각: {checked_at}",
        "",
    ]

    for movie_name in sorted(hierarchy):
        lines.append(f"■ 영화: {movie_name}")

        for theater_name in sorted(hierarchy[movie_name]):
            lines.append(f"  └ 극장: {theater_name}")

            for play_ymd in sorted(hierarchy[movie_name][theater_name]):
                date_text = datetime.strptime(play_ymd, "%Y%m%d").strftime("%Y-%m-%d")
                sessions = hierarchy[movie_name][theater_name][play_ymd]

                unique = {}
                for row in sessions:
                    unique[row["_key"]] = row
                ordered = sorted(
                    unique.values(),
                    key=lambda row: (row.get("PlayStartTm", ""), row.get("ScreenNm", "")),
                )

                lines.append(f"     └ 날짜: {date_text} ({len(ordered)}회차)")
                for row in ordered:
                    mark = " 🆕" if row["_key"] in new_keys else ""
                    lines.append(
                        f"        {pretty_time(row.get('PlayStartTm'))} · "
                        f"{row.get('ScreenNm') or '상영관 정보 확인 필요'}{mark}"
                    )
            lines.append("")
        lines.append("")

    lines.extend([
        "※ 알림 발송 시점에 확인된 현재 정보입니다.",
        "예매: https://cgv.co.kr/cnm/movieBook/cinema",
    ])
    return "\n".join(lines).strip()


def split_discord_message(message: str, limit=1900):
    if len(message) <= limit:
        return [message]

    chunks = []
    current = []
    current_len = 0
    for line in message.splitlines():
        line_len = len(line) + 1
        if current and current_len + line_len > limit:
            chunks.append("\n".join(current))
            current = []
            current_len = 0
        if len(line) > limit:
            if current:
                chunks.append("\n".join(current))
                current = []
                current_len = 0
            chunks.append(line[:limit])
            continue
        current.append(line)
        current_len += line_len

    if current:
        chunks.append("\n".join(current))
    return chunks


def send_discord(message: str) -> bool:
    webhook = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook:
        print("DISCORD_WEBHOOK_URL Secret이 아직 없어 실제 알림은 보내지 않았습니다.")
        return False

    chunks = split_discord_message(message)
    for index, chunk in enumerate(chunks, start=1):
        if len(chunks) > 1:
            chunk = f"[{index}/{len(chunks)}]\n{chunk}"
        try:
            response = requests.post(webhook, json={"content": chunk}, timeout=15)
        except requests.RequestException as exc:
            raise RuntimeError(f"Discord 전송 실패 ({type(exc).__name__})") from None
        if response.status_code not in {200, 204}:
            raise RuntimeError(f"Discord 전송 실패 (HTTP {response.status_code})")
    print("Discord 알림 전송 완료")
    return True


def send_health_message(message: str) -> bool:
    try:
        return send_discord(message)
    except RuntimeError as exc:
        print(f"경고: 감시 상태 Discord 알림 전송 실패: {exc}")
        return False


def update_page_health(state, page_results, now: datetime) -> bool:
    """페이지별 장애 알림은 전역 장기 장애 알림으로 통합한다.

    예전 pages 상태가 남아 있으면 한 번만 정리하고, 이후에는 매 5분
    상태 변화마다 state.json을 갱신하지 않는다.
    """
    pages = state.setdefault("health", {}).setdefault("pages", {})
    if pages:
        pages.clear()
        return True
    return False


def notify_failed_pages(state, page_results, now: datetime) -> bool:
    """5분 감시는 유지하되, 30분 지속 장애와 60분 연속 조회 재개 후 상태 알림만 보낸다.

    복구 판단은 과거에 장애였던 모든 날짜가 아니라 이번 실행에서 실제로
    조회한 날짜를 기준으로 한다. 이미 지난 날짜나 현재 조회 차례가 아닌
    장기 감시 날짜가 복구를 영구적으로 막지 않게 한다.
    """
    health = state.setdefault("health", {})
    incident = health.get("run_warning")
    changed = False

    # 이번 실행에 CGV 외부 조회가 없었다면 장애/복구 상태를 판단하지 않는다.
    if not page_results:
        return False

    unhealthy_ids = {
        page_id
        for page_id, result in page_results.items()
        if (not result.get("ok")) or result.get("degraded")
    }

    # 장애가 처음 시작되면 시각/대상만 저장한다. Discord에는 아직 알리지 않는다.
    if not incident and unhealthy_ids:
        health["run_warning"] = {
            "state": "pending",
            "first_failure_at": now.isoformat(),
            "page_ids": sorted(unhealthy_ids),
            "alerted": False,
        }
        print(
            "CGV 조회 불안정 시작: 5분 감시는 계속하며, "
            "30분 이상 지속될 때만 Discord 장애 알림을 보냅니다."
        )
        return True

    if not incident:
        return False

    if unhealthy_ids:
        tracked_ids = set(incident.get("page_ids") or [])
        new_ids = unhealthy_ids - tracked_ids
        if new_ids:
            tracked_ids.update(new_ids)
            incident["page_ids"] = sorted(tracked_ids)
            changed = True

        # 복구 확인 중 다시 구조화 조회가 흔들리면 복구 타이머를 취소한다.
        if incident.get("recovery_started_at"):
            incident.pop("recovery_started_at", None)
            incident["state"] = "failed" if incident.get("alerted") else "pending"
            changed = True

        try:
            first_failure = datetime.fromisoformat(
                incident.get("first_failure_at", "")
            )
        except (TypeError, ValueError):
            incident["first_failure_at"] = now.isoformat()
            first_failure = now
            changed = True

        # 30분 전에는 계속 조용히 재시도한다.
        if now - first_failure < timedelta(minutes=30):
            return changed

        if incident.get("alerted"):
            return changed

        details = []
        for page_id in sorted(unhealthy_ids)[:5]:
            result = page_results[page_id]
            mode = (
                "보조 감시는 정상 동작 중"
                if result.get("ok") and result.get("degraded")
                else "구조화/보조 감지 모두 실패"
            )
            error_text = str(result.get("error") or "")
            first_cause = error_text.split("; ", 1)[0]
            first_cause = first_cause.removeprefix("제3자 구조화 실패: ")
            first_cause = summarize_cgv_error(first_cause, limit=150)
            detail = (
                f" · 원인: {first_cause}"
                if first_cause and first_cause != "응답 내용 없음"
                else ""
            )
            details.append(
                f"- {result.get('theater_name', 'CGV')} "
                f"{result.get('play_ymd', '-')}: {mode}{detail}"
            )
        extra = (
            f"\n- 외 {len(unhealthy_ids) - 5}개 날짜"
            if len(unhealthy_ids) > 5
            else ""
        )
        message = (
            "⚠️ **CGV 확인 장애 지속**\n"
            "1차 구조화 조회가 30분 이상 안정적으로 동작하지 않았습니다. "
            "예매 없음으로 처리하지 않으며 5분 감시는 계속 재시도합니다.\n"
            + "\n".join(details)
            + extra
            + f"\n- 장애 시작: {incident.get('first_failure_at', '-')}"
            + f"\n- 확인 시각: {now.strftime('%Y-%m-%d %H:%M:%S KST')}"
        )
        if send_health_message(message):
            incident["state"] = "failed"
            incident["alerted"] = True
            incident["alerted_at"] = now.isoformat()
            changed = True
        return changed

    # 이번 실행에서 실제로 조회한 모든 날짜가 구조화 API로 정상 확인됐다.
    if not incident.get("alerted"):
        health.pop("run_warning", None)
        print(
            "CGV 일시 조회 불안정이 정상화되었습니다. "
            "30분 미만 장애이므로 Discord 알림 없이 종료합니다."
        )
        return True

    recovery_started_at = incident.get("recovery_started_at")
    if not recovery_started_at:
        incident["recovery_started_at"] = now.isoformat()
        incident["state"] = "recovering"
        print(
            "CGV 구조화 조회 정상화 확인 시작: "
            "실제 조회 회차가 60분 동안 안정적으로 유지되면 조회 재개 알림을 보냅니다."
        )
        return True

    try:
        recovery_started = datetime.fromisoformat(recovery_started_at)
    except (TypeError, ValueError):
        incident["recovery_started_at"] = now.isoformat()
        return True

    if now - recovery_started < timedelta(minutes=60):
        return changed

    message = (
        "✅ **CGV 구조화 조회 재개**\n"
        "- 1차 구조화 조회가 최근 60분 동안 정상 응답했습니다.\n"
        "- 공급자 HTTP 502 장애가 재발할 수 있어 완전 복구를 보장하지 않습니다.\n"
        f"- 복구 확인: {now.strftime('%Y-%m-%d %H:%M:%S KST')}"
    )
    if send_health_message(message):
        health.pop("run_warning", None)
        return True

    return changed
def build_booking_url(target, play_ymd: str) -> str:
    return (
        f"{BOOKING_URL}?siteNo={quote(str(target['theater_code']))}"
        f"&siteNm={quote(page_site_name(target))}&scnYmd={quote(play_ymd)}"
    )


def build_alert_embeds(notification_items):
    checked_at = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    embeds = []

    for item in notification_items:
        target = item["target"]
        movie_name = target.get("label", target["id"])
        theater_name = target.get("theater_name", "CGV")
        new_keys = item["new_keys"]

        for play_ymd in sorted(item["by_date"]):
            date_text = datetime.strptime(play_ymd, "%Y%m%d").strftime("%Y-%m-%d")
            unique = {}
            for row in item["by_date"][play_ymd]:
                if row["_key"] in new_keys:
                    unique[row["_key"]] = row

            ordered = sorted(
                unique.values(),
                key=lambda row: (
                    row.get("ScreenNm", ""),
                    row.get("PlayStartTm", ""),
                ),
            )
            new_count = sum(1 for row in ordered if row["_key"] in new_keys)
            if not new_count:
                continue
            fallback_used = any(row.get("_fallback") or row.get("_degraded_source") for row in ordered)

            by_screen = defaultdict(list)
            for row in ordered:
                screen = row.get("ScreenNm") or "상영관 정보 확인 필요"
                mark = "🆕 " if row["_key"] in new_keys else ""
                by_screen[screen].append((
                    f"{mark}`{pretty_time(row.get('PlayStartTm'))}` "
                    f"(잔여 {row.get('RemainingSeats', '미제공')}/{row.get('TotalSeats', '미제공')}석)", row
                ))

            fields = []
            for screen in sorted(by_screen):
                texts, delivery_rows = [], []
                for text, row in by_screen[screen]:
                    if texts and len("  ".join(texts + [text])) > 1000:
                        fields.append({"name": f"🎥 {screen}", "value": "  ".join(texts),
                                       "inline": False, "_rows": delivery_rows})
                        texts, delivery_rows = [], []
                    texts.append(text)
                    delivery_rows.append(row)
                if texts:
                    fields.append({"name": f"🎥 {screen}", "value": "  ".join(texts),
                                   "inline": False, "_rows": delivery_rows})

            if not fields:
                fields = [{
                    "name": "🎥 상영관 / 시간",
                    "value": "회차 정보 없음",
                    "inline": False,
                }]

            chunks = []
            current = []
            current_chars = 0
            for field in fields:
                size = len(field["name"]) + len(field["value"])
                if current and (len(current) >= 20 or current_chars + size > 4200):
                    chunks.append(current)
                    current = []
                    current_chars = 0
                current.append(field)
                current_chars += size
            if current:
                chunks.append(current)

            chunks = [chunk for chunk in chunks if any(
                row["_key"] in new_keys
                for field in chunk for row in field.get("_rows", []))]
            for part, chunk in enumerate(chunks, start=1):
                new_count = sum(row["_key"] in new_keys for field in chunk
                                for row in field.get("_rows", []))
                title_suffix = f" · {part}/{len(chunks)}" if len(chunks) > 1 else ""
                embeds.append({
                    "_fallback": fallback_used,
                    "_rebuild": {"target_id": item["target_id"], "target": target,
                                 "by_date": {play_ymd: [row for field in chunk for row in field.get("_rows", [])]},
                                 "new_keys": {row["_key"] for field in chunk for row in field.get("_rows", [])}},
                    "title": (
                        f"⚠️ 보조 감지 후보 · {movie_name}{title_suffix}"
                        if fallback_used
                        else f"🎟️ 예매 오픈 · {movie_name}{title_suffix}"
                    ),
                    "url": build_booking_url(target, play_ymd),
                    "description": (
                        f"🏢 **극장**  {theater_name}\n"
                        f"📅 **날짜**  {date_text}\n"
                        f"✨ **신규 회차**  **{new_count}개**\n"
                        + (
                            "⚠️ **보조 감지 사용** — 구조화 데이터 조회가 실패해 "
                            "독립 보조 자료로 확인했습니다. 최신성은 확정되지 않았습니다. "
                            "오탐 가능성이 있으니 앱/웹에서 한 번 확인하세요.\n"
                            if fallback_used
                            else ""
                        )
                        + "\n아래에서 상영관별 시간을 확인하세요. "
                        "🆕 표시는 이번에 새로 감지된 회차입니다."
                    ),
                    "_delivery": {
                        "target_id": item["target_id"],
                        "seen": [row["_key"] for field in chunk for row in field.get("_rows", []) if not row.get("_fallback")],
                        "fallback_seen": [row["_key"] for field in chunk for row in field.get("_rows", []) if row.get("_fallback")],
                    },
                    "fields": [{k: v for k, v in field.items() if k != "_rows"} for field in chunk],
                    "footer": {
                        "text": (
                            f"CGV 보조 감지 후보 · {checked_at} · 제목을 누르면 예매 페이지로 이동"
                            if fallback_used
                            else f"CGV 예매 오픈 감지 · {checked_at} · 제목을 누르면 예매 페이지로 이동"
                        )
                    },
                })

    return embeds


def send_discord_embeds(embeds, content_override=None, on_delivered=None, journal=None) -> bool:
    webhook = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook:
        print("DISCORD_WEBHOOK_URL Secret이 아직 없어 실제 알림은 보내지 않았습니다.")
        return False

    any_fallback = any(embed.get("_fallback") for embed in embeds)
    any_structured = any(not embed.get("_fallback") for embed in embeds)

    confirmed_count, deferred_count = 0, 0
    for index, embed in enumerate(embeds):
        receipt = embed.get("_delivery") or {}
        items = [{"key": key, "target_id": receipt.get("target_id")}
                 for category in ("seen", "fallback_seen") for key in receipt.get(category, [])]
        if journal and items:
            result = journal.call("claim", items)
            granted = {r["key"] for r in result["items"] if r["status"] == "granted"}
            delivered = {r["key"] for r in result["items"] if r["status"] == "delivered"}
            if delivered and on_delivered:
                on_delivered({"_delivery": {"target_id": receipt["target_id"], **{
                    cat: [key for key in receipt.get(cat, []) if key in delivered]
                    for cat in ("seen", "fallback_seen")}}})
            if not granted:
                deferred_count += 1
                continue
            item = dict(embed["_rebuild"], new_keys=granted)
            embed = build_alert_embeds([item])[0]
            items = [item for item in items if item["key"] in granted]
        payload_embed = dict(embed)
        payload_embed.pop("_fallback", None)
        payload_embed.pop("_delivery", None)
        payload_embed.pop("_rebuild", None)
        payload = {"embeds": [payload_embed]}
        if index == 0:
            if content_override:
                payload["content"] = str(content_override)[:2000]
            elif any_fallback and any_structured:
                payload["content"] = "🔎 **CGV 감지 결과**"
            elif any_fallback:
                payload["content"] = "⚠️ **CGV 보조 감지 후보**"
            else:
                payload["content"] = "🎟️ **CGV 예매 오픈 감지**"
        try:
            latency_event("discord_request_started", keys=[item["key"] for item in items])
            response, delivery_receipt = post_waited(requests, webhook, payload)
            latency_event("discord_response", **public_receipt(delivery_receipt), keys=[item["key"] for item in items])
            if response.status_code in {200, 204}:
                print("DISCORD_MESSAGE_RECEIPT " + json.dumps(public_receipt(delivery_receipt), ensure_ascii=False))
        except requests.RequestException as exc:
            if journal and items:
                journal.call("fail", items, uncertain=True)
            raise RuntimeError(f"Discord 전송 실패 ({type(exc).__name__})") from None
        if response.status_code not in {200, 204}:
            if journal and items:
                journal.call("fail", items, http_status=response.status_code, retry_seconds=retry_seconds(response))
            raise RuntimeError(f"Discord 전송 실패 (HTTP {response.status_code})")
        confirmed_count += 1
        ack_error = None
        if journal and items:
            try:
                journal.call("complete", items)
            except DeliveryError as exc:
                ack_error = exc
        if on_delivered is not None:
            on_delivered(embed)
        if ack_error:
            raise ack_error

    print(f"Discord HTTP 전달 성공 {confirmed_count}개 · 공유 기록/예약으로 전송 제외 {deferred_count}개")
    return confirmed_count > 0


def run_discord_e2e_test():
    """실제 알림 builder + webhook 전송을 검증하되 감시 state는 건드리지 않는다."""
    play_ymd = datetime.now(KST).strftime("%Y%m%d")
    target = {
        "id": "discord-e2e-test",
        "label": "CGV Alert E2E 테스트",
        "theater_code": "0128",
        "theater_name": "CGV 울산삼산",
        "site_name": "울산삼산",
    }
    row = {
        "MovieNmKor": "CGV Alert E2E 테스트",
        "PlayStartTm": "1234",
        "PlayYmd": play_ymd,
        "ScreenNm": "테스트 상영관",
        "RemainingSeats": 42,
        "TotalSeats": 100,
        "_public_structured": True,
        "_sale_open_evidence": True,
        "_key": (
            f"0128|{play_ymd}|discord-e2e-test|public|"
            "TEST-MOVIE|TEST-SCHEDULE|12:34"
        ),
    }
    items = [{
        "target_id": target["id"],
        "target": target,
        "by_date": {play_ymd: [row]},
        "new_keys": {row["_key"]},
    }]

    embeds = build_alert_embeds(items)
    if len(embeds) != 1:
        raise RuntimeError(
            f"Discord E2E 테스트 Embed 생성 오류: {len(embeds)}개"
        )

    for embed in embeds:
        embed["title"] = "🧪 CGV Alert E2E 테스트 · 실제 예매 오픈 아님"
        embed["description"] = (
            "⚠️ **테스트 메시지입니다. 실제 예매 오픈이 아닙니다.**\n\n"
            + str(embed.get("description") or "")
        )
        embed["footer"] = {
            "text": (
                "CGV Alert Discord E2E 검증 · state.json 미변경 · "
                "실제 예매 알림 아님"
            )
        }

    sent = send_discord_embeds(
        embeds,
        content_override=(
            "🧪 **CGV Alert E2E 테스트 · 실제 예매 오픈이 아닙니다**"
        ),
    )
    if not sent:
        raise RuntimeError("Discord E2E 테스트 실패: Webhook 미설정")

    print(
        "DISCORD_E2E PASS · 실제 Embed builder + Webhook 전송 성공 · "
        "감시 state 미변경"
    )


def run_self_test(timeout: int):
    """네트워크를 추가로 호출하지 않는 로컬 파서 자체점검.

    push 실행 직후 실제 감시 단계가 CGV를 조회하므로 self-test에서 같은
    사이트를 한 번 더 호출하지 않는다. 배포 때 불필요한 요청과 지연을 줄인다.
    """
    # Acknowledged historical outages cannot suppress a different watch.
    scope_state = {"health": {"run_warning": {"alerted": True}}}
    new_watch = {"targets": [{"id": "new", "theater_code": "0128", "date": "20990104", "enabled": True}]}
    assert reconcile_health_watch_scope(new_watch, scope_state)
    assert "run_warning" not in scope_state["health"]
    scope_state["health"]["run_warning"] = {"alerted": True}
    assert not reconcile_health_watch_scope(new_watch, scope_state)
    assert scope_state["health"]["run_warning"]["alerted"]
    assert reconcile_health_watch_scope({"targets": []}, scope_state)
    assert "run_warning" not in scope_state["health"]
    print("Watch scope outage notification isolation passed")

    # 감시 속도/호출량과 무관한 HTTP 원인 표시 검증.
    assert "HTTP 429" in _public_failure_reason(
        {"status": 429, "state": "invalid_structure", "retry_after": "6"}
    )
    assert "Retry-After=6" in _public_failure_reason(
        {"status": 429, "state": "invalid_structure", "retry_after": "6"}
    )
    assert "HTTP 502" in _public_failure_reason(
        {"status": 502, "state": "invalid_structure"}
    )
    assert "구조 검증 실패" in _public_failure_reason(
        {"status": 200, "state": "invalid_structure"}
    )
    assert "보호 대기" in _public_failure_reason(
        {"status": 429, "state": "adaptive_backoff",
         "error": "제3자 API 429 보호 대기 중"}
    )
    print("API 원인 표시 자체점검 통과 · 429/502/200구조오류 구분")

    # 같은 실행 내 여러 5xx 요청은 장애 횟수를 1회로 계산한다.
    sample_state = {}
    sample_now = datetime(2099, 12, 1, tzinfo=KST)
    for _ in range(3):
        _public_guard_failure(sample_state, 502, None, sample_now)
    if sample_state["public_api_guard"]["failure_count"] != 1:
        raise RuntimeError("단기 재시도 중 API 장애 횟수 중복 집계")
    sample_next = sample_now + timedelta(minutes=5)
    _public_guard_failure(sample_state, 502, None, sample_next)
    if sample_state["public_api_guard"]["failure_count"] != 2:
        raise RuntimeError("다음 주기 5xx 누적 횟수 집계 실패")

    # 반복적인 5xx에서는 5분 주기 하나만 호출한다.
    outage_calls = []
    outage_delays = []
    outage_result = _fetch_priority_public_with_retry(
        sample_state, "0128", "20991218", sample_next,
        fetch_fn=lambda *_: (
            outage_calls.append(502) or
            {"accepted": False, "status": 502, "retry_after": None}
        ),
        sleep_fn=outage_delays.append,
    )
    if (
        outage_result.get("status") != 502
        or len(outage_calls) != 1
        or outage_delays
    ):
        raise RuntimeError("장기 5xx 주기당 1회 조회 제한 실패")

    # 정상 응답 또는 즉시 회복 시에는 불필요한 추가 호출 없이 종료.
    healthy_calls = []
    healthy_result = _fetch_priority_public_with_retry(
        sample_state, "0128", "20991218", sample_next,
        fetch_fn=lambda *_: (
            healthy_calls.append(200) or
            {"accepted": True, "status": 200}
        ),
        sleep_fn=outage_delays.append,
    )
    if not healthy_result.get("accepted") or len(healthy_calls) != 1:
        raise RuntimeError("장기 장애 중 정상 응답 즉시 수용 실패")
    print("공급자 장기 5xx 호출 절감 자체점검 완료 · 주기당 1회/단기 재시도 집계 1회")

    # 핵심 날짜 서버 5xx만 즉시 제한적 재시도하고 429는 보존한다.
    transient_responses = iter([
        {"accepted": False, "status": 502, "retry_after": None},
        {"accepted": False, "status": 502, "retry_after": None},
        {"accepted": True, "status": 200},
    ])
    retry_delays = []
    recovered = _fetch_priority_public_with_retry(
        {}, "0128", "20991218", datetime(2099, 12, 1, tzinfo=KST),
        fetch_fn=lambda *_: next(transient_responses),
        sleep_fn=retry_delays.append,
    )
    if not recovered.get("accepted") or retry_delays != [2, 4]:
        raise RuntimeError("핵심 날짜 5xx 단기 재시도 자체점검 실패")

    for stop_status, retry_after in [(429, "6"), (403, None), (502, "120")]:
        calls = []
        stopped = _fetch_priority_public_with_retry(
            {}, "0128", "20991218", datetime(2099, 12, 1, tzinfo=KST),
            fetch_fn=lambda *_, status=stop_status, ra=retry_after: (
                calls.append(status)
                or {"accepted": False, "status": status, "retry_after": ra}
            ),
            sleep_fn=lambda *_: (_ for _ in ()).throw(
                RuntimeError("제한 호출 재시도 금지")
            ),
        )
        if len(calls) != 1 or stopped.get("status") != stop_status:
            raise RuntimeError("429/403/Retry-After 우회 방지 자체점검 실패")
    print("핵심 날짜 5xx 제한 재시도 자체점검 완료 · 429/403/Retry-After 즉시 중단")

    sample_target = {
        "id": "self-test",
        "label": "테스트 영화",
        "theater_code": "0128",
        "movie_aliases": ["테스트 영화"],
        "screen_keywords": [],
        "min_remaining_seats": 1,
    }
    sample_rows = [
        {
            "scnYmd": "20990101",
            "siteNo": "0128", "movNo": "TEST", "scnsNo": "001", "scnSseq": "1", "stcnt": 100,
            "movNm": "테스트 영화",
            "scnsNm": "1관",
            "scnsrtTm": "1230",
            "frSeatCnt": "10",
        },
        {
            "scnYmd": "20990101",
            "siteNo": "0128", "movNo": "TEST", "scnsNo": "001", "scnSseq": "1", "stcnt": 100,
            "movNm": "다른 영화",
            "scnsNm": "2관",
            "scnsrtTm": "1300",
            "frSeatCnt": "10",
        },
    ]
    parsed = extract_sessions(sample_rows, sample_target, "20990101")
    if len(parsed) != 1 or parsed[0]["ScreenNm"] != "1관":
        raise RuntimeError("CGV 구조화 파서 자체점검 실패")

    fallback_text = """
    테스트 영화
    1관
    12:30
    다른 영화
    2관
    13:00
    """
    fallback_parsed = extract_sessions_fallback(
        fallback_text, sample_target, "20990101"
    )
    if (
        len(fallback_parsed) != 1
        or not fallback_parsed[0].get("_fallback")
        or fallback_parsed[0]["PlayStartTm"] != "1230"
    ):
        raise RuntimeError(
            "CGV 보조 파서 자체점검 실패: 다른 영화 회차 혼입 가능성"
        )

    public_sample = [
        {
            "movie_code": "M1",
            "movie_name": "테스트 영화",
            "theater_code": "0128",
            "play_date": "20990101",
            "schedule_id": "2099010101281",
            "start_time": "12:30",
            "remaining_seats": 10,
        },
        {
            "movie_code": "M2",
            "movie_name": "다른 영화",
            "theater_code": "0128",
            "play_date": "20990101",
            "schedule_id": "2099010101282",
            "start_time": "13:00",
            "remaining_seats": 10,
        },
    ]
    public_parsed = extract_public_sessions(
        public_sample, sample_target, "20990101"
    )
    if (
        len(public_parsed) != 1
        or "|public|M1|2099010101281|12:30" not in public_parsed[0]["_key"]
    ):
        raise RuntimeError("제3자 구조화 production 파서 자체점검 실패")

    seat_changed = [dict(public_sample[0], remaining_seats=1)]
    changed_parsed = extract_public_sessions(
        seat_changed, sample_target, "20990101"
    )
    if changed_parsed[0]["_key"] != public_parsed[0]["_key"]:
        raise RuntimeError("제3자 구조화 좌석 변화가 회차 key를 바꿈")

    schedule_target = {
        "date_range": {"start": "20991218", "end": "20991220"},
        "scan_strategy": {
            "priority_range": {"start": "20991218", "end": "20991218"},
            "fast_mode_from": "20991118",
            "preopen_priority_interval_minutes": 5,
            "preopen_full_interval_minutes": 30,
            "priority_interval_minutes": 5,
            "full_interval_minutes": 15,
            "preopen_stages": [
                {
                    "from": "20990901",
                    "until": "20991115",
                    "priority_interval_minutes": 5,
                    "full_interval_minutes": 30,
                },
                {
                    "from": "20991116",
                    "until": "20991117",
                    "priority_interval_minutes": 5,
                    "full_interval_minutes": 15,
                },
            ],
        },
    }
    preopen_fast = planned_dates(
        schedule_target,
        datetime(2099, 10, 1, 0, 5, tzinfo=KST),
    )
    if preopen_fast != ["20991218"]:
        raise RuntimeError(
            "감시주기 자체점검 실패: 5분 핵심 날짜 스캔이 동작하지 않음"
        )

    preopen_full = planned_dates(
        schedule_target,
        datetime(2099, 10, 1, 0, 30, tzinfo=KST),
    )
    if preopen_full != ["20991218", "20991219", "20991220"]:
        raise RuntimeError(
            "감시주기 자체점검 실패: 30분 전체 범위 스캔이 동작하지 않음"
        )

    fast_mode_full = planned_dates(
        schedule_target,
        datetime(2099, 11, 18, 0, 15, tzinfo=KST),
    )
    if fast_mode_full != ["20991218", "20991219", "20991220"]:
        raise RuntimeError(
            "감시주기 자체점검 실패: fast mode 전체 범위 스캔이 동작하지 않음"
        )

    print(
        "감시주기 자체점검 완료 · 예매 전 핵심 5분 / 전체 30분 · "
        "근접 단계 전체 15분"
    )

    future_previous_rows = [
        {
            "movie_code": "M1",
            "movie_name": "테스트 영화",
            "theater_code": "0128",
            "play_date": "20991218",
            "schedule_id": "2099121801281",
            "start_time": "10:00",
            "end_time": "12:00",
            "screen": "",
            "remaining_seats": 100,
        },
        {
            "movie_code": "M1",
            "movie_name": "테스트 영화",
            "theater_code": "0128",
            "play_date": "20991218",
            "schedule_id": "2099121801282",
            "start_time": "13:00",
            "end_time": "15:00",
            "screen": "",
            "remaining_seats": 90,
        },
        {
            "movie_code": "M1",
            "movie_name": "테스트 영화",
            "theater_code": "0128",
            "play_date": "20991218",
            "schedule_id": "2099121801283",
            "start_time": "16:00",
            "end_time": "18:00",
            "screen": "",
            "remaining_seats": 80,
        },
    ]
    future_current_rows = [
        dict(future_previous_rows[0], remaining_seats=70),
        {
            "movie_code": "M1",
            "movie_name": "테스트 영화",
            "theater_code": "0128",
            "play_date": "20991218",
            "schedule_id": "2099121801284",
            "start_time": "19:00",
            "end_time": "21:00",
            "screen": "",
            "remaining_seats": 120,
        },
    ]
    guarded_rows, guarded, removed_count, added_count = (
        _guard_future_partial_drop(
            {"last_nonempty_rows": future_previous_rows},
            future_current_rows,
            "20991218",
            datetime(2099, 10, 1, 0, 0, tzinfo=KST),
        )
    )
    guarded_keys = {
        public_identity_key(row) for row in guarded_rows
    }
    if (
        not guarded
        or removed_count != 2
        or added_count != 1
        or len(guarded_keys) != 4
        or not any("|2099121801284|" in key for key in guarded_keys)
    ):
        raise RuntimeError(
            "부분 누락 방어 자체점검 실패: 기존 회차 보존/신규 회차 반영 오류"
        )

    same_day_rows, same_day_guarded, _, _ = _guard_future_partial_drop(
        {"last_nonempty_rows": future_previous_rows},
        future_current_rows,
        "20991218",
        datetime(2099, 12, 18, 20, 0, tzinfo=KST),
    )
    if same_day_guarded or len(same_day_rows) != 2:
        raise RuntimeError(
            "부분 누락 방어 자체점검 실패: 당일 자연 감소를 막고 있음"
        )

    print(
        "부분 누락 방어 자체점검 완료 · 미래 회차 삭제 보존 · "
        "신규 회차 즉시 반영 · 당일 자연 감소 허용"
    )

    sentinel_state = {}
    sentinel_now = datetime(2099, 10, 1, 12, 10, tzinfo=KST)
    sentinel_good = {
        "accepted": True,
        "state": "nonempty_trusted",
        "rows": [{"schedule_id": "2099121801281"}],
    }
    sentinel_empty = {
        "accepted": True,
        "state": "empty_unconfirmed",
        "rows": [],
    }
    if not _public_sentinel_result_healthy(sentinel_good):
        raise RuntimeError(
            "Sentinel 자체점검 실패: 당일 비어있지 않은 정상 시간표 거부"
        )
    if _public_sentinel_result_healthy(sentinel_empty):
        raise RuntimeError(
            "Sentinel 자체점검 실패: 빈 응답을 health 정상으로 오인"
        )
    sentinel_partial = {
        "accepted": True,
        "state": "future_partial_drop_guarded",
        "rows": [{"schedule_id": "2099121801282"}],
    }
    if not _public_sentinel_result_healthy(sentinel_partial):
        raise RuntimeError(
            "Sentinel 자체점검 실패: 유효한 부분누락 방어 응답 거부"
        )

    cached_evidence = _public_sentinel_cached_evidence(
        {
            ("0128", "20991002"): sentinel_partial,
            ("9999", "20991002"): sentinel_good,
        },
        "0128",
    )
    if (
        not cached_evidence
        or cached_evidence.get("play_ymd") != "20991002"
    ):
        raise RuntimeError(
            "Sentinel 자체점검 실패: 같은 극장 비어있지 않은 응답 재사용 오류"
        )
    if not _public_sentinel_should_check(
        sentinel_state, "0128", sentinel_now
    ):
        raise RuntimeError(
            "Sentinel 자체점검 실패: 10분 정기 확인 누락"
        )
    if not _public_sentinel_transition(
        sentinel_state,
        "0128",
        False,
        "empty_unconfirmed",
        sentinel_now,
    ):
        raise RuntimeError(
            "Sentinel 자체점검 실패: 이상 상태 기록 누락"
        )
    if not _public_sentinel_should_check(
        sentinel_state,
        "0128",
        sentinel_now + timedelta(minutes=5),
    ):
        raise RuntimeError(
            "Sentinel 자체점검 실패: 이상 중 5분 재확인 누락"
        )
    if _public_sentinel_transition(
        sentinel_state,
        "0128",
        False,
        "still_bad",
        sentinel_now + timedelta(minutes=5),
    ):
        raise RuntimeError(
            "Sentinel 자체점검 실패: 반복 이상으로 불필요 state 변경"
        )
    if not _public_sentinel_transition(
        sentinel_state,
        "0128",
        True,
        "recovered",
        sentinel_now + timedelta(minutes=10),
    ):
        raise RuntimeError(
            "Sentinel 자체점검 실패: 복구 상태 정리 누락"
        )

    print(
        "소스 Sentinel 자체점검 완료 · 같은 극장 정상응답 재사용 · "
        "당일/다음날 교차검증 · 이상 중 5분 재확인 · 전환만 상태 저장"
    )

    mode_cases = [
        (
            [{"ok": True, "source_mode": "public_primary", "empty_unconfirmed": False}],
            False, False, "public_primary",
        ),
        (
            [{"ok": True, "source_mode": "public_primary", "empty_unconfirmed": True}],
            False, False, "empty_unconfirmed",
        ),
        (
            [{"ok": True, "source_mode": "cgv_official", "degraded": True}],
            False, False, "cgv_official",
        ),
        (
            [{"ok": True, "source_mode": "text_fallback", "degraded": True}],
            False, False, "text_fallback",
        ),
        (
            [{"ok": True, "source_mode": "cloudflare_fallback", "degraded": True}],
            False, False, "cloudflare_fallback",
        ),
        ([], True, False, "api_protection"),
        ([], False, True, "source_unhealthy"),
        ([{"ok": False, "source_mode": "failed"}], False, False, "failed"),
    ]
    for results, guard_on, sentinel_bad, expected in mode_cases:
        actual = _runtime_detection_mode(
            results,
            api_guard_active=guard_on,
            sentinel_unhealthy=sentinel_bad,
        )
        if actual != expected:
            raise RuntimeError(
                "상태 모드 자체점검 실패: "
                f"expected={expected}, actual={actual}"
            )

    print(
        "상태 모드 자체점검 완료 · 제3자/0건미확정/공식보조/"
        "텍스트보조/Browser보조/API보호/Sentinel/실패 구분"
    )

    guard_5xx_state = {}
    guard_5xx_now = datetime(2099, 10, 1, 11, 0, tzinfo=KST)
    if not _public_guard_failure(
        guard_5xx_state, 500, None, guard_5xx_now
    ):
        raise RuntimeError("API 보호 자체점검 실패: 5xx 보호 미작동")
    if not _public_guard_priority_probe_allowed(
        guard_5xx_state, guard_5xx_now + timedelta(minutes=1)
    ):
        raise RuntimeError(
            "API 보호 자체점검 실패: 5xx에서 핵심 날짜 재시도 차단"
        )

    guard_429_state = {}
    if not _public_guard_failure(
        guard_429_state, 429, "600", guard_5xx_now
    ):
        raise RuntimeError("API 보호 자체점검 실패: 429 보호 미작동")
    if _public_guard_priority_probe_allowed(
        guard_429_state, guard_5xx_now + timedelta(minutes=1)
    ):
        raise RuntimeError(
            "API 보호 자체점검 실패: 429 대기 중 핵심 API 재호출"
        )

    guard_test_state = {}
    guard_now = datetime(2099, 10, 1, 12, 0, tzinfo=KST)
    if not _public_guard_failure(
        guard_test_state, 429, "600", guard_now
    ):
        raise RuntimeError("API 한도 보호 자체점검 실패: 429 보호 미작동")
    if not _public_guard_active(
        guard_test_state, guard_now + timedelta(minutes=5)
    ):
        raise RuntimeError("API 한도 보호 자체점검 실패: backoff 유지 오류")
    if not _public_guard_success(
        guard_test_state, guard_now + timedelta(minutes=10)
    ):
        raise RuntimeError("API 한도 보호 자체점검 실패: 정상복귀 미작동")
    if _public_guard_active(
        guard_test_state, guard_now + timedelta(minutes=10)
    ):
        raise RuntimeError("API 한도 보호 자체점검 실패: 정상복귀 후 보호 잔존")

    priority_test_target = {
        "date_range": {"start": "20991218", "end": "20991220"},
        "scan_strategy": {
            "priority_range": {"start": "20991218", "end": "20991218"}
        },
    }
    if (
        not _is_priority_date(priority_test_target, "20991218")
        or _is_priority_date(priority_test_target, "20991219")
    ):
        raise RuntimeError("API 한도 보호 자체점검 실패: 핵심 날짜 판별 오류")

    print(
        "API 보호 자체점검 완료 · 5xx는 핵심 날짜 5분 재시도 · "
        "429는 Retry-After 존중 · 비핵심 축소 · 정상응답 즉시 복귀"
    )

    code_test_state = {}
    code_target = {
        "id": "movie-code-test",
        "label": "테스트 영화",
        "theater_code": "0128",
        "movie_aliases": ["테스트 영화"],
        "screen_keywords": [],
        "min_remaining_seats": 0,
    }
    discovery_rows = [
        {
            "movie_code": "M-REAL",
            "movie_name": "테스트 영화",
            "theater_code": "0128",
            "play_date": "20991218",
            "schedule_id": "2099121801281",
            "start_time": "10:00",
            "remaining_seats": 10,
        }
    ]
    learned_code, learned_now, ambiguous = resolve_public_movie_code(
        code_test_state,
        code_target,
        discovery_rows,
        "20991218",
        datetime(2099, 10, 1, tzinfo=KST),
    )
    first_sessions = extract_public_sessions(
        discovery_rows,
        code_target,
        "20991218",
        pinned_movie_code=learned_code,
    )
    if (
        learned_code != "M-REAL"
        or not learned_now
        or ambiguous
        or len(first_sessions) != 1
    ):
        raise RuntimeError(
            "movieCode 자동 고정 자체점검 실패: 첫 감지/학습 오류"
        )

    renamed_and_imposter = [
        {
            "movie_code": "M-REAL",
            "movie_name": "테스트 영화 - 새 표기",
            "theater_code": "0128",
            "play_date": "20991218",
            "schedule_id": "2099121801282",
            "start_time": "13:00",
            "remaining_seats": 10,
        },
        {
            "movie_code": "M-WRONG",
            "movie_name": "테스트 영화",
            "theater_code": "0128",
            "play_date": "20991218",
            "schedule_id": "2099121801283",
            "start_time": "16:00",
            "remaining_seats": 10,
        },
    ]
    pinned_code, learned_again, ambiguous_again = resolve_public_movie_code(
        code_test_state,
        code_target,
        renamed_and_imposter,
        "20991218",
        datetime(2099, 10, 2, tzinfo=KST),
    )
    pinned_sessions = extract_public_sessions(
        renamed_and_imposter,
        code_target,
        "20991218",
        pinned_movie_code=pinned_code,
    )
    if (
        pinned_code != "M-REAL"
        or learned_again
        or ambiguous_again
        or pinned_sessions
    ):
        raise RuntimeError(
            "movieCode 자동 고정 자체점검 실패: 영화명/코드 교차 검증 오류"
        )

    ambiguous_state = {}
    ambiguous_rows = [
        dict(discovery_rows[0], movie_code="M-A"),
        dict(
            discovery_rows[0],
            movie_code="M-B",
            schedule_id="2099121801289",
            start_time="20:00",
        ),
    ]
    code, changed, ambiguous = resolve_public_movie_code(
        ambiguous_state,
        code_target,
        ambiguous_rows,
        "20991218",
        datetime(2099, 10, 3, tzinfo=KST),
    )
    if code is not None or changed or not ambiguous:
        raise RuntimeError(
            "movieCode 자동 고정 자체점검 실패: 다중 후보를 추측해 고정함"
        )

    print(
        "movieCode 자동 고정 자체점검 완료 · 첫 감지 즉시 학습 · "
        "이후 영화명/코드 교차 검증 · 다중 후보 추측 금지"
    )

    sale_target = {
        "id": "sale-open-test",
        "label": "테스트 영화",
        "theater_code": "0128",
        "movie_aliases": ["테스트 영화"],
        "screen_keywords": [],
        "require_sale_open": True,
        "min_remaining_seats": 1,
    }
    preopen_like = [
        {
            "movie_code": "M-SALE",
            "movie_name": "테스트 영화",
            "theater_code": "0128",
            "play_date": "20991218",
            "schedule_id": "SALE-0",
            "start_time": "10:00",
            "total_seats": 0,
            "remaining_seats": 100,
        }
    ]
    if extract_public_sessions(
        preopen_like,
        sale_target,
        "20991218",
        pinned_movie_code="M-SALE",
    ):
        raise RuntimeError(
            "예매 오픈 근거 자체점검 실패: 총좌석 없는 회차를 오픈으로 확정"
        )

    impossible_seats = [
        dict(
            preopen_like[0],
            schedule_id="SALE-BAD",
            total_seats=80,
            remaining_seats=100,
        )
    ]
    if extract_public_sessions(
        impossible_seats,
        sale_target,
        "20991218",
        pinned_movie_code="M-SALE",
    ):
        raise RuntimeError(
            "예매 오픈 근거 자체점검 실패: 잔여좌석>총좌석 회차를 확정"
        )

    bookable = [
        dict(
            preopen_like[0],
            schedule_id="2099121801281",
            total_seats=150,
            remaining_seats=120,
        )
    ]
    bookable_sessions = extract_public_sessions(
        bookable,
        sale_target,
        "20991218",
        pinned_movie_code="M-SALE",
    )
    if (
        len(bookable_sessions) != 1
        or bookable_sessions[0].get("RemainingSeats") != 120
        or bookable_sessions[0].get("TotalSeats") != 150
        or not bookable_sessions[0].get("_sale_open_evidence")
    ):
        raise RuntimeError(
            "예매 오픈 근거 자체점검 실패: 정상 예매 가능 회차 누락"
        )

    sold_out = [
        dict(
            preopen_like[0],
            schedule_id="SALE-SOLDOUT",
            total_seats=150,
            remaining_seats=0,
        )
    ]
    if extract_public_sessions(
        sold_out,
        sale_target,
        "20991218",
        pinned_movie_code="M-SALE",
    ):
        raise RuntimeError(
            "예매 오픈 근거 자체점검 실패: 잔여좌석 0 회차를 알림 대상으로 확정"
        )

    print(
        "예매 오픈 근거 자체점검 완료 · 총좌석>0 · "
        "잔여좌석 1~총좌석 범위만 확정 · 비정상/매진 회차 제외"
    )

    print(
        "CGV 파서 자체점검 완료 · 다른 영화 혼입 방지 + "
        "제3자 구조화 production key 검증 통과"
    )
@traced
def run_checker(force_all: bool = False):
    config = load_json(CONFIG_PATH, {"targets": []})
    state = load_json(STATE_PATH, {"version": 2, "seen": {}})
    state.setdefault("version", 2)
    state.setdefault("seen", {})
    state.setdefault("fallback_seen", {})
    state.setdefault("health", {}).setdefault("pages", {})

    migration_changed = migrate_state(state)
    now = datetime.now(KST)
    config_changed, state_changed = prune_expired_targets(
        config, state, now.strftime("%Y%m%d")
    )
    scope_changed = reconcile_health_watch_scope(config, state)
    state_changed = state_changed or migration_changed or scope_changed
    if config_changed:
        save_config(config)
    if state_changed:
        save_state(state)

    timeout = int(config.get("request", {}).get("timeout_seconds", 15))
    targets = [target for target in config.get("targets", []) if target.get("enabled", False)]
    if not targets:
        print("활성화된 감시 조건이 없습니다.")
        write_runtime_status(
            build_runtime_snapshot(config, state, targets, now, {})
        )
        return

    target_by_id = {str(t["id"]): t for t in targets}
    scheduled = defaultdict(lambda: defaultdict(set))
    if force_all:
        print(
            "즉시확인 모드: 주기를 무시하고 활성 감시 대상의 전체 날짜를 확인합니다."
        )
    for target in targets:
        for play_ymd in planned_dates(target, now, force_all=force_all):
            # A 5xx/429 backoff suppresses primary API traffic, not the
            # configured non-priority scan. The independent source can still
            # detect openings without increasing upstream API requests.
            scheduled[str(target["theater_code"])][play_ymd].add(str(target["id"]))

    if not scheduled:
        print("이번 5분 실행은 CGV 조회 차례가 아니므로 외부 요청을 건너뜁니다.")
        write_runtime_status(
            build_runtime_snapshot(config, state, targets, now, {})
        )
        return

    browser = None
    page_cache = {}
    page_results = {}
    found = defaultdict(dict)
    public_cache = {}
    independent_cache = {}
    public_sentinel_cache = {}
    verified_feed_cache = {}
    primary_run_deadline = time.monotonic() + 150

    # Parallelize supplier reads, never notification decisions.
    # The verified publication is fetched once per theater per run.
    independent_executor = ThreadPoolExecutor(
        max_workers=min(len(scheduled), 4), thread_name_prefix="cgv-publisher"
    )
    independent_futures = {
        site_no: independent_executor.submit(read_cinema_snapshot, site_no, now)
        for site_no in scheduled if not verified_feed_enabled()
    }

    def independent_for_page(site_no, play_ymd):
        """Cache one independently validated, prefetched snapshot per theater."""
        if site_no not in independent_cache:
            try:
                if site_no not in independent_futures:
                    independent_futures[site_no] = independent_executor.submit(read_cinema_snapshot, site_no, now)
                independent_cache[site_no] = independent_futures[site_no].result()
            except (SnapshotError, requests.RequestException) as exc:
                independent_cache[site_no] = {
                    "error": f"{type(exc).__name__}: {str(exc)[:150]}"
                }
        snapshot = independent_cache[site_no]
        rows = [
            row for row in snapshot.get("rows", [])
            if row.get("play_date") == str(play_ymd)
        ]
        if rows and not public_structural_valid(
            200, None, True, public_inspect_rows(rows)
        ):
            return {"error": "independent page identity invalid"}, []
        return snapshot, rows
    public_state_changed = False
    movie_code_state_changed = False

    def ensure_browser():
        nonlocal browser
        if browser is None:
            browser = CgvBrowser(timeout=timeout)
        return browser

    try:
        def get_public_sentinel(target):
            nonlocal public_state_changed

            site_no = str(target["theater_code"])
            if site_no in public_sentinel_cache:
                return public_sentinel_cache[site_no]

            if not _public_sentinel_should_check(state, site_no, now):
                result = {
                    "checked": False,
                    "healthy": True,
                    "state": "not_due_no_incident",
                    "reason": None,
                }
                public_sentinel_cache[site_no] = result
                return result

            # 같은 실행에서 같은 극장의 다른 날짜가 이미 비어있지 않은
            # 정상 구조화 응답을 줬다면 그 자체가 source-health의 강한 증거다.
            cached = _public_sentinel_cached_evidence(
                public_cache,
                site_no,
            )
            if cached is not None:
                cached_page = cached["result"]
                cached_ymd = cached["play_ymd"]
                transition_changed = _public_sentinel_transition(
                    state,
                    site_no,
                    True,
                    "same_theater_nonempty_structured",
                    now,
                )
                public_state_changed = (
                    public_state_changed or transition_changed
                )
                result = {
                    "checked": True,
                    "healthy": True,
                    "state": "same_theater_nonempty_structured",
                    "reason": (
                        "같은 극장의 다른 날짜에서 비어있지 않은 "
                        "정상 구조화 응답 확인"
                    ),
                    "rows": len(cached_page.get("rows") or []),
                    "evidence_ymd": cached_ymd,
                }
                public_sentinel_cache[site_no] = result
                print(
                    f"[{target['theater_name']}] 소스 Sentinel 정상 · "
                    f"{cached_ymd} 비어있지 않은 구조화 시간표 "
                    f"{result['rows']}회차로 교차 확인"
                )
                return result

            # 당일은 심야에 모든 회차가 끝나 0건이 될 수 있다.
            # 당일이 신뢰되지 않으면 다음 날까지 한 번 더 교차 확인한다.
            today_ymd = now.strftime("%Y%m%d")
            tomorrow_ymd = (now + timedelta(days=1)).strftime("%Y%m%d")
            sentinel_dates = [today_ymd, tomorrow_ymd]
            checked_pages = []

            for sentinel_ymd in sentinel_dates:
                sentinel_key = (site_no, sentinel_ymd)
                print(
                    f"[{target['theater_name']}] 소스 Sentinel 확인 · "
                    f"{sentinel_ymd} 시간표"
                )

                sentinel_page = public_cache.get(sentinel_key)
                if sentinel_page is None:
                    if not _public_guard_priority_probe_allowed(state, now):
                        # A 429 / Retry-After on the first sentinel date
                        # also governs the next date and all other probes.
                        if not checked_pages:
                            checked_pages.append((sentinel_ymd, {
                                "state": "adaptive_backoff",
                                "error": "제3자 API 호출 제한 보호 대기 중",
                            }))
                        break
                    sentinel_page = _fetch_public_page(
                        state,
                        site_no,
                        sentinel_ymd,
                        now,
                    )
                    public_cache[sentinel_key] = sentinel_page
                    public_state_changed = (
                        public_state_changed
                        or bool(sentinel_page.get("state_changed"))
                        or bool(sentinel_page.get("guard_state_changed"))
                    )

                checked_pages.append((sentinel_ymd, sentinel_page))
                if _public_sentinel_result_healthy(sentinel_page):
                    transition_changed = _public_sentinel_transition(
                        state,
                        site_no,
                        True,
                        "near_term_nonempty_timetable",
                        now,
                    )
                    public_state_changed = (
                        public_state_changed or transition_changed
                    )
                    result = {
                        "checked": True,
                        "healthy": True,
                        "state": sentinel_page.get("state"),
                        "reason": "near_term_nonempty_timetable",
                        "rows": len(sentinel_page.get("rows") or []),
                        "evidence_ymd": sentinel_ymd,
                    }
                    public_sentinel_cache[site_no] = result
                    print(
                        f"[{target['theater_name']}] 소스 Sentinel 정상 · "
                        f"{sentinel_ymd} 시간표 {result['rows']}회차"
                    )
                    return result

            last_ymd, last_page = checked_pages[-1]
            reasons = []
            for checked_ymd, checked_page in checked_pages:
                detail = (
                    checked_page.get("error")
                    or f"sentinel_state={checked_page.get('state')}"
                )
                reasons.append(f"{checked_ymd}:{detail}")
            reason = "; ".join(reasons)

            transition_changed = _public_sentinel_transition(
                state,
                site_no,
                False,
                reason,
                now,
            )
            public_state_changed = (
                public_state_changed or transition_changed
            )

            result = {
                "checked": True,
                "healthy": False,
                "state": last_page.get("state"),
                "reason": reason,
                "rows": 0,
                "evidence_ymd": last_ymd,
            }
            public_sentinel_cache[site_no] = result

            print(
                f"경고: [{target['theater_name']}] 소스 Sentinel 신뢰 실패 · "
                f"{summarize_cgv_error(reason)}"
            )
            return result

        def get_source(target, play_ymd, target_ids=None):
            nonlocal public_state_changed
            key = (str(target["theater_code"]), play_ymd)
            page_id = f"{target['theater_code']}|{play_ymd}"

            if key in page_cache:
                return page_cache[key]

            # Optional permissioned publisher: one request per theater/run,
            # before the existing primary, using the SAME normalized dedup keys.
            # Disabled until a real source passes external authorization and
            # repeated live shadow qualification; never fabricate a feed here.
            site_no = str(target["theater_code"])
            if verified_feed_enabled():
                if site_no not in verified_feed_cache:
                    guard = (state.get("verified_feed_guard") or {}).get(site_no, {})
                    until = guard.get("until")
                    try:
                        if until and datetime.fromisoformat(until) > now:
                            raise FeedError("feed access/rate-limit backoff active")
                        verified_feed_cache[site_no] = read_verified_feed(site_no, now)
                    except FeedError as exc:
                        verified_feed_cache[site_no] = {"error": str(exc)}
                        if exc.retry_after_seconds:
                            state.setdefault("verified_feed_guard", {})[site_no] = {
                                "until": (now + timedelta(seconds=exc.retry_after_seconds)).isoformat()
                            }
                            public_state_changed = True
                        print(f"[{site_no}] permissioned feed unavailable: {exc}")
                feed = verified_feed_cache[site_no] or {}
                if not feed.get("error") and play_ymd in feed.get("complete_dates", set()):
                    rows = [r for r in feed["rows"] if r["play_date"] == play_ymd]
                    page_cache[key] = {"mode": "public", "data": rows}
                    page_results[page_id] = {
                        "ok": True, "source_mode": "verified_feed", "row_count": len(rows),
                        "public_structured": True, "empty_unconfirmed": not rows,
                        "theater_name": target["theater_name"], "play_ymd": play_ymd,
                        "source_id": feed["source_id"], "source_origin": feed["origin"],
                        "source_observed_at": feed["observed_at"],
                        "source_age_seconds": feed["source_age_seconds"],
                    }
                    print(f"[{site_no}] {play_ymd} permissioned feed: {len(rows)} rows, observed {feed['observed_at']}")
                    return page_cache[key]

            priority_for_any = any(
                target_id in target_by_id
                and _is_priority_date(target_by_id[target_id], play_ymd)
                for target_id in (target_ids or {str(target["id"])})
            )

            # Bound sequential non-priority reads so a provider timeout
            # cannot consume the next five-minute core slot. Priority runs
            # first; all remaining pages still use the prefetched snapshot.
            primary_budget_exhausted = (
                not priority_for_any and time.monotonic() >= primary_run_deadline
            )
            guard_active = _public_guard_active(state, now)
            if guard_active or primary_budget_exhausted:
                guard = _public_api_guard(state)
                until = ("per-run primary time budget exhausted"
                         if primary_budget_exhausted
                         else str(guard.get("backoff_until") or "-"))
                if not priority_for_any:
                    # A future-date 502 is date-specific evidence, not proof
                    # that later dates are unavailable. Check EACH due date
                    # once, sharing page_cache across movies. Never add an
                    # immediate retry or bypass 429 / explicit Retry-After.
                    probe_result = None
                    status_code = int(guard.get("last_status") or 0)
                    site_no = str(target["theater_code"])
                    if (
                        not primary_budget_exhausted
                        and 500 <= status_code <= 599
                        and not str(guard.get("retry_after_raw") or "").strip()
                    ):
                        probe_result = _fetch_public_page(
                            state, site_no, play_ymd, now
                        )
                        public_cache[key] = probe_result
                        public_state_changed = (
                            public_state_changed
                            or bool(probe_result.get("state_changed"))
                            or bool(probe_result.get("guard_state_changed"))
                        )
                        print(
                            f"[{target['theater_name']}] {play_ymd} "
                            "5xx 기간 비핵심 날짜 독립 복구 확인 · "
                            f"HTTP {probe_result.get('status')} · "
                            f"신뢰 {'성공' if probe_result.get('accepted') else '실패'}"
                        )
                    if probe_result and probe_result.get("accepted"):
                        public_result = probe_result
                    else:
                        # On a failed 5xx probe, use the independent feed.
                        # With 429, use only the independent feed and respect
                        # the upstream Retry-After request entirely.
                        independent, independent_rows = independent_for_page(
                            str(target["theater_code"]), play_ymd
                        )
                        if independent_rows:
                            page_cache[key] = {
                                "mode": "public", "data": [dict(row, _degraded_source=True) for row in independent_rows],
                            }
                            page_results[page_id] = {
                                "ok": True, "degraded": True,
                                "source_mode": "independent_static",
                                "row_count": len(independent_rows),
                                "public_primary_failed": True,
                                "public_structured": True,
                                "theater_name": target["theater_name"],
                                "play_ymd": play_ymd,
                                "independent_rows": len(independent_rows),
                                "independent_snapshot_age_seconds":
                                    independent.get("snapshot_age_seconds"),
                                "independent_source_age_seconds":
                                    independent.get("source_age_seconds"),
                                "error": (
                                    "주 API 보호 중 독립 시간표로 확인 "
                                    f"(보호 종료 {until}; 실시간성 보장 없음)"
                                ),
                            }
                            print(
                                f"[{target['theater_name']}] {play_ymd} "
                                "주 API 보호 중 독립 조회 성공 · "
                                f"{len(independent_rows)}회차 · "
                                f"원본 갱신 {independent.get('source_age_seconds')}초 전"
                            )
                        else:
                            # No future rows is unconfirmed, not proof of closure.
                            reason = str(
                                independent.get("error") or
                                "해당 날짜 독립 데이터 미게시 (예매 여부 미확정)"
                            )
                            page_cache[key] = None
                            page_results[page_id] = {
                                "ok": False, "degraded": True,
                                "source_mode": "failed",
                                "theater_name": target["theater_name"],
                                "play_ymd": play_ymd,
                                "error": (
                                    f"주 API 보호 중 {until}; "
                                    f"독립 조회 미확정: {reason}"
                                    + (f"; 해당 날짜 주 공급자: {_public_failure_reason(probe_result)}"
                                       if probe_result is not None else "")
                                ),
                            }
                            print(
                                f"[{target['theater_name']}] {play_ymd} "
                                f"주 API 보호 중 독립 조회 미확정 · {reason}"
                            )
                        return page_cache[key]


                elif not _public_guard_priority_probe_allowed(state, now):

                    print(
                        f"[{target['theater_name']}] {play_ymd} "
                        "핵심 날짜지만 공급자 호출 제한/대기 지시 보호 중 · "
                        "제3자 호출은 쉬고 기존 CGV 보조 경로로 확인"
                    )
                    public_result = {
                        "accepted": False,
                        "state": "adaptive_backoff",
                        "status": guard.get("last_status"),
                        "error": (
                            "제3자 API 429 보호 대기 중 "
                            f"(until={until})"
                        ),
                        "state_changed": False,
                        "guard_state_changed": False,
                    }
                else:
                    print(
                        f"[{target['theater_name']}] {play_ymd} "
                        "핵심 날짜 5xx 보호 중 재확인 · "
                        "비핵심은 쉬고 핵심만 제3자 구조화 재시도"
                    )
                    public_result = (
                        _fetch_priority_public_with_retry
                        if priority_for_any
                        else _fetch_public_page
                    )(
                        state,
                        str(target["theater_code"]),
                        play_ymd,
                        now,
                    )
                    public_cache[key] = public_result
                    public_state_changed = (
                        public_state_changed
                        or bool(public_result.get("state_changed"))
                        or bool(public_result.get("guard_state_changed"))
                    )
            else:
                print(
                    f"[{target['theater_name']}] {play_ymd} "
                    "제3자 구조화 시간표 1차 확인"
                )

                public_result = public_cache.get(key)
                if public_result is None:
                    public_result = (
                        _fetch_priority_public_with_retry
                        if priority_for_any
                        else _fetch_public_page
                    )(
                        state,
                        str(target["theater_code"]),
                        play_ymd,
                        now,
                    )
                    public_cache[key] = public_result
                    public_state_changed = (
                        public_state_changed
                        or bool(public_result.get("state_changed"))
                        or bool(public_result.get("guard_state_changed"))
                    )

            if public_result.get("accepted"):
                sentinel = None
                if (
                    public_result.get("empty_unconfirmed")
                    and str(play_ymd) > now.strftime("%Y%m%d")
                ):
                    sentinel = get_public_sentinel(target)
                    if sentinel.get("checked") and not sentinel.get("healthy"):
                        public_result["accepted"] = False
                        public_result["state"] = (
                            "empty_unconfirmed_sentinel_unhealthy"
                        )
                        public_result["error"] = (
                            "미래 날짜 0건이며 극장 Sentinel도 "
                            f"신뢰 실패 ({sentinel.get('reason')})"
                        )

            if public_result.get("accepted"):
                rows = public_result.get("rows") or []
                independent_meta = {}
                # On every due date, cross-check against one validated cinema
                # snapshot cached per execution (never per-date downloads).
                # One verified theater snapshot is cached per run. Use it
                # on all due dates, since a valid HTTP 200 can omit new
                # sessions even when the priority date already failed.
                independent, independent_rows = independent_for_page(
                    str(target["theater_code"]), play_ymd
                )
                independent_meta = {
                    "independent_probe_ok": not bool(independent.get("error")),
                    "independent_probe_error": independent.get("error"),
                    "independent_rows": len(independent_rows),
                    "independent_snapshot_age_seconds": independent.get(
                        "snapshot_age_seconds"
                    ),
                    "independent_source_age_seconds": independent.get(
                        "source_age_seconds"
                    ),
                }
                # Only target-matching differences affect alert routing.
                # Other movies can differ between feeds without treating
                # the watched titles as a degraded primary result.
                monitored = [
                    target_by_id[target_id]
                    for target_id in (target_ids or {str(target["id"])})
                    if target_id in target_by_id
                ]
                def watched_movie(row):
                    name = normalize(row.get("movie_name"))
                    code = str(row.get("movie_code") or "")
                    for watched in monitored:
                        pinned = str(
                            (state.get("public_movie_codes") or {})
                            .get(str(watched["id"]), {})
                            .get("movie_code") or ""
                        )
                        if pinned:
                            if code == pinned:
                                return True
                        elif name in target_aliases(watched):
                            return True
                    return False

                primary_keys = {public_identity_key(row) for row in rows}
                additional = [
                    row for row in independent_rows
                    if public_identity_key(row) not in primary_keys
                    and watched_movie(row)
                ]
                print(
                    f"[{target['theater_name']}] {play_ymd} "
                    f"{'핵심' if priority_for_any else '비핵심'} 날짜 독립 공급자 교차 확인 · "
                    f"조회 {len(independent_rows)}회차 · "
                    f"추가 대상 회차 {len(additional)}개 · "
                    f"원본 갱신 {independent.get('source_age_seconds')}초 전"
                    if not independent.get("error") else
                    f"[{target['theater_name']}] {play_ymd} "
                    f"{'핵심' if priority_for_any else '비핵심'} 날짜 독립 조회 실패: {independent['error']}"
                )
                if additional:
                    merged_rows = rows + [dict(row, _degraded_source=True) for row in additional]
                    if public_structural_valid(
                        200, None, True, public_inspect_rows(merged_rows)
                    ):
                        page_cache[key] = {
                            "mode": "public", "data": merged_rows,
                        }
                        page_results[page_id] = {
                            "ok": True,
                            "degraded": True,
                            "source_mode": "primary_independent_combined",
                            "row_count": len(merged_rows),
                            "public_structured": True,
                            "public_primary_failed": False,
                            "primary_row_count": len(rows),
                            "independent_extra_rows": len(additional),
                            "theater_name": target["theater_name"],
                            "play_ymd": play_ymd,
                            "error": (
                                "주 공급자는 HTTP 200이지만 독립 공급자에 "
                                f"추가 회차 {len(additional)}건 확인 "
                                "(스냅샷 실시간성 보장 없음)"
                            ),
                            **independent_meta,
                        }
                        print(
                            f"[{target['theater_name']}] {play_ymd} "
                            f"{'핵심' if priority_for_any else '비핵심'} 날짜 독립 교차검증 · 주 공급자 "
                            f"{len(rows)}회차, 추가 {len(additional)}회차 · "
                            f"원본 갱신 {independent.get('source_age_seconds')}초 전"
                        )
                        return page_cache[key]
                page_cache[key] = {
                    "mode": "public",
                    "data": rows,
                }
                page_results[page_id] = {
                    "ok": True,
                    "degraded": False,
                    **independent_meta,
                    "source_mode": "public_primary",
                    "row_count": len(rows),
                    "public_state": public_result.get("state"),
                    "public_structured": True,
                    "empty_unconfirmed": bool(
                        public_result.get("empty_unconfirmed")
                    ),
                    "source_sentinel_checked": bool(
                        sentinel and sentinel.get("checked")
                    ),
                    "source_sentinel_healthy": (
                        None
                        if sentinel is None
                        else bool(sentinel.get("healthy"))
                    ),
                    "source_sentinel_state": (
                        None if sentinel is None else sentinel.get("state")
                    ),
                    "theater_name": target["theater_name"],
                    "play_ymd": play_ymd,
                }

                if public_result.get("empty_unconfirmed"):
                    sentinel_text = (
                        " · Sentinel 정상"
                        if sentinel and sentinel.get("checked")
                        else " · Sentinel 주기 사이"
                    )
                    print(
                        f"[{target['theater_name']}] {play_ymd} "
                        "제3자 구조화 응답 0건 · 예매 없음으로 확정하지 않고 "
                        f"다음 주기에도 계속 감시{sentinel_text}"
                    )
                else:
                    inspection = public_result["inspection"]
                    if public_result.get("partial_drop_guarded"):
                        print(
                            f"[{target['theater_name']}] {play_ymd} "
                            "제3자 구조화 일부 회차 누락 방어 적용 · "
                            f"누락 {public_result.get('removed_identity_count', 0)}개 보존 · "
                            f"신규 {public_result.get('added_identity_count', 0)}개 즉시 반영 · "
                            f"현재 확인 {inspection['rows']}회차 · "
                            f"기록 보존 {public_result.get('retained_row_count', 0)}회차"
                        )
                    else:
                        print(
                            f"[{target['theater_name']}] {play_ymd} "
                            "제3자 구조화 1차 감지 정상 · "
                            f"{inspection['rows']}회차 · "
                            f"충돌 {len(inspection['identity_collisions'])} · "
                            f"{public_result.get('elapsed_seconds')}초"
                        )
                return page_cache[key]

            public_message = summarize_cgv_error(
                _public_failure_reason(public_result)
            )
            print(
                f"경고: [{target['theater_name']}] {play_ymd} "
                f"제3자 구조화 1차 감지 신뢰 실패. "
                f"기존 CGV 직접 경로로 재확인: {public_message}"
            )

            # Public structured source가 실패하거나, 직전 정상 회차가 갑자기
            # 0건으로 사라진 경우에만 기존 CGV 직접 구조화/HTML 보조 경로를 쓴다.

            # Independent static CGV timetable feed, only after the live primary
            # has failed. Its data can lag, so empty dates are NEVER trusted.
            # Cache per theater to avoid repeated manifest requests for 14 dates.
            site_no = str(target["theater_code"])
            independent, independent_rows = independent_for_page(
                site_no, play_ymd
            )
            if independent_rows:
                inspection = public_inspect_rows(independent_rows)
                if public_structural_valid(200, None, True, inspection):
                    page_cache[key] = {
                        "mode": "public",
                        "data": [dict(row, _degraded_source=True) for row in independent_rows],
                    }
                    page_results[page_id] = {
                        "ok": True,
                        "degraded": True,
                        "source_mode": "independent_static",
                                "row_count": len(independent_rows),
                        "public_primary_failed": True,
                        "public_structured": True,
                        "theater_name": target["theater_name"],
                        "play_ymd": play_ymd,
                        "independent_rows": len(independent_rows),
                        "independent_snapshot_age_seconds": independent.get(
                            "snapshot_age_seconds"
                        ),
                        "independent_source_age_seconds": independent.get(
                            "source_age_seconds"
                        ),
                        "error": (
                            f"주 공급자 조회 실패: {public_message}; "
                            "공개 독립 스냅샷으로 확인 (실시간 보장 없음)"
                        ),
                    }
                    print(
                        f"[{target['theater_name']}] {play_ymd} "
                        "독립 공개 시간표 보조 수집 성공 · "
                        f"{len(independent_rows)}회차 · "
                        f"스냅샷 {independent.get('snapshot_age_seconds')}초 전 · "
                        "신규 회차는 기존 동일 키로 검사"
                    )
                    return page_cache[key]
            elif independent.get("error"):
                print(
                    f"[{target['theater_name']}] {play_ymd} "
                    f"독립 보조 소스도 실패: {independent['error']}"
                )
            else:
                print(
                    f"[{target['theater_name']}] {play_ymd} "
                    "독립 보조 소스에 해당 날짜 회차 미게시 · "
                    "0건을 예매 없음으로 확정하지 않음"
                )

            if os.getenv("CGV_OFFICIAL_AUTOMATION_AUTHORIZED", "").strip() != "1":
                page_results[page_id] = {
                    "ok": False, "source_mode": "failed",
                    "theater_name": target["theater_name"], "play_ymd": play_ymd,
                    "error": (
                        f"주 공급자 실패: {public_message}; "
                        f"독립 공급자: {independent.get('error') or '해당 날짜 미게시'}; "
                        "CGV 공식 자동 수집 권한 미확인(robots.txt 일반 수집 Disallow /). "
                        "공식 경로를 다른 전송 방식으로 우회하지 않음"
                    ),
                }
                print(f"[{site_no}] {play_ymd} 실제 수집 실패 · {page_results[page_id]['error']}")
                return None

            legacy_browser = ensure_browser()
            try:
                rows = legacy_browser.fetch_schedule(
                    str(target["theater_code"]),
                    page_site_name(target),
                    play_ymd,
                )
                page_cache[key] = {
                    "mode": "api",
                    "data": rows,
                }
                page_results[page_id] = {
                    "ok": True,
                    "degraded": True,
                    "source_mode": "cgv_official",
                    "row_count": len(rows),
                    "public_primary_failed": True,
                    "theater_name": target["theater_name"],
                    "play_ymd": play_ymd,
                    "error": (
                        "제3자 구조화 1차 감지 실패 후 "
                        f"CGV 공식 구조화로 재확인: {public_message}"
                    ),
                }
            except RuntimeError as primary_exc:
                primary_message = summarize_cgv_error(primary_exc)
                if is_access_restriction_error(primary_message):
                    page_results[page_id] = {
                        "ok": False, "source_mode": "failed",
                        "theater_name": target["theater_name"], "play_ymd": play_ymd,
                        "error": f"CGV 접근 제한: {primary_message}; 텍스트/Cloudflare 우회 중단",
                    }
                    return None
                print(
                    f"경고: [{target['theater_name']}] {play_ymd} "
                    f"CGV 공식 구조화도 실패. 보조 감지로 재확인: "
                    f"{primary_message}"
                )
                try:
                    alias_ids = set(
                        target_ids or {str(target["id"])}
                    )
                    alias_map = {
                        target_id: [
                            str(alias)
                            for alias in (
                                target_by_id[target_id].get("movie_aliases")
                                or [target_by_id[target_id].get("label", "")]
                            )
                            if str(alias).strip()
                        ]
                        for target_id in alias_ids
                        if target_id in target_by_id
                    }
                    fallback_data = legacy_browser.fetch_text_fallback(
                        str(target["theater_code"]),
                        page_site_name(target),
                        play_ymd,
                        target_alias_map=alias_map,
                    )
                    page_cache[key] = {
                        "mode": "fallback",
                        "data": fallback_data,
                    }
                    page_results[page_id] = {
                        "ok": True,
                        "degraded": True,
                        "source_mode": "text_fallback",
                        "public_primary_failed": True,
                        "theater_name": target["theater_name"],
                        "play_ymd": play_ymd,
                        "error": (
                            f"제3자 구조화 실패: {public_message}; "
                            f"CGV 공식 구조화 실패 후 보조 감지 사용: "
                            f"{primary_message}"
                        ),
                    }
                    print(
                        f"[{target['theater_name']}] {play_ymd} "
                        "CGV 보조 감지로 확인 계속"
                    )
                except RuntimeError as fallback_exc:
                    fallback_message = summarize_cgv_error(fallback_exc)
                    local_message = (
                        f"제3자 구조화 실패: {public_message}; "
                        f"CGV 구조화 실패: {primary_message}; "
                        f"보조 감지도 실패: {fallback_message}"
                    )

                    if not is_access_restriction_error(
                        primary_message, fallback_message
                    ):
                        try:
                            cloudflare_text = fetch_cloudflare_browser_text(
                                str(target["theater_code"]),
                                page_site_name(target),
                                play_ymd,
                                timeout=max(timeout + 10, 25),
                            )
                            page_cache[key] = {
                                "mode": "fallback",
                                "data": {
                                    "body": cloudflare_text,
                                    "regions": {},
                                },
                            }
                            page_results[page_id] = {
                                "ok": True,
                                "degraded": True,
                                "source_mode": "cloudflare_fallback",
                                "public_primary_failed": True,
                                "theater_name": target["theater_name"],
                                "play_ymd": play_ymd,
                                "error": (
                                    f"{local_message}; "
                                    "Cloudflare Browser Run 비상 확인 사용"
                                ),
                            }
                        except RuntimeError as cloudflare_exc:
                            message = (
                                f"{local_message}; "
                                "Cloudflare 비상 확인도 실패: "
                                f"{summarize_cgv_error(cloudflare_exc)}"
                            )
                            page_cache[key] = None
                            page_results[page_id] = {
                                "ok": False,
                                "source_mode": "failed",
                                "theater_name": target["theater_name"],
                                "play_ymd": play_ymd,
                                "error": message,
                            }
                    else:
                        message = (
                            f"{local_message}; "
                            "명시적 접근 제한이므로 Cloudflare 비상 경로는 "
                            "우회 용도로 사용하지 않음"
                        )
                        page_cache[key] = None
                        page_results[page_id] = {
                            "ok": False,
                            "source_mode": "failed",
                            "theater_name": target["theater_name"],
                            "play_ymd": play_ymd,
                            "error": message,
                        }

            return page_cache[key]

        def deliver_found():
            if merge_emergency_seen_from_worker(state):
                save_state(state)
                write_runtime_status(
                    build_runtime_snapshot(
                        config, state, targets, now, page_results, found=found
                    )
                )
                print(
                    "Cloudflare 비상 감시 알림 키를 seen에 합쳤습니다 · "
                    "GitHub 복구 뒤 중복 알림 방지"
                )

            journal = DeliveryJournal(state, save_state)
            observation_items = []
            for target_id, observations in state.get("notification_observed", {}).items():
                known = set(state.get("seen", {}).get(target_id, []))
                for key, bookable in observations.items():
                    observation_items.append({"key": key, "target_id": target_id,
                                              "bookable": bookable, "delivered": key in known})
            try:
                for start in range(0, len(observation_items), 500):
                    journal.call("observe", observation_items[start:start+500])
            except DeliveryError as exc:
                print(str(exc) + " · 수집 유지, 알림은 다음 실행에서 재시도")
                return

            notification_items = []
            for target_id, target in target_by_id.items():
                by_date = found.get(target_id, {})
                if target.get("require_sale_open"):
                    by_date = {date: [row for row in rows if row.get("_sale_open_evidence")]
                               for date, rows in by_date.items()}
                    by_date = {date: rows for date, rows in by_date.items() if rows}
                if not by_date:
                    print(
                        f"[{target_id}] 이번 실행에서 감지된 예매 가능 회차 없음 "
                        "(조회 실패 또는 미확정 날짜 포함 가능; 조회 상태 별도 확인)"
                    )
                    continue

                seen = set(state["seen"].get(target_id, []))
                fallback_seen = set(
                    state["fallback_seen"].get(target_id, [])
                )
                all_sessions = [
                    row
                    for play_ymd in sorted(by_date)
                    for row in by_date[play_ymd]
                ]
                if target.get("require_sale_open"):
                    all_sessions = [row for row in all_sessions if row.get("_sale_open_evidence")]
                new_sessions = [
                    row
                    for row in all_sessions
                    if state.get("notification_observed", {}).get(target_id, {}).get(row["_key"], True)
                    and not set([row["_key"]] + row.get("_dedup_aliases", [])).intersection(
                        fallback_seen
                        if row.get("_fallback")
                        else seen
                    )
                ]
                structured_count = sum(
                    1 for row in all_sessions if not row.get("_fallback")
                )
                fallback_count = len(all_sessions) - structured_count
                print(
                    f"[{target_id}] 확인 날짜 {len(by_date)}개, "
                    f"구조화 {structured_count}개, 보조 후보 {fallback_count}개, "
                    f"신규 {len(new_sessions)}개"
                )
                if not new_sessions:
                    continue

                notification_items.append(
                    {
                        "target_id": target_id,
                        "target": target,
                        "by_date": by_date,
                        "new_keys": {row["_key"] for row in new_sessions},
                    }
                )

            if not notification_items:
                return

            message = build_hierarchical_message(notification_items)
            print(message)
            embeds = build_alert_embeds(notification_items)
            def persist_delivered_embed(embed):
                receipt = embed.get("_delivery") or {}
                target_id = receipt.get("target_id")
                if not target_id:
                    return
                for category in ("seen", "fallback_seen"):
                    keys = receipt.get(category) or []
                    if keys:
                        known = set(state.setdefault(category, {}).get(target_id) or [])
                        state[category][target_id] = sorted(known | set(keys))
                # Save each confirmed HTTP delivery immediately. If a later
                # message fails, the always-run workflow state save retains this.
                save_state(state)
                write_runtime_status(build_runtime_snapshot(
                    config, state, targets, now, page_results, found=found))

            # Only per-message confirmed receipts can add seen; a reservation is not a receipt.
            send_discord_embeds(embeds, on_delivered=persist_delivered_embed, journal=journal)

        early_delivery_error = None
        for theater_code, dates in scheduled.items():
            had_priority = False
            ordered_dates = _ordered_due_pages(theater_code, dates, target_by_id, state)
            for play_ymd, target_ids in ordered_dates:
                priority = any(_is_priority_date(target_by_id[tid], play_ymd) for tid in target_ids)
                if had_priority and not priority:
                    latency_event('priority_delivery_before_nonpriority')
                    try:
                        deliver_found()
                    except Exception as exc:
                        early_delivery_error = exc
                        latency_event('priority_delivery_deferred', error_type=type(exc).__name__)
                    had_priority = False
                had_priority = had_priority or priority
                latency_event('page_started', date=play_ymd, priority=priority)
                sample_target = target_by_id[next(iter(target_ids))]
                source = get_source(
                    sample_target,
                    play_ymd,
                    target_ids=target_ids,
                )
                latency_event('page_finished', date=play_ymd, priority=priority,
                              source_mode=source.get('mode') if source else None)
                if source is None:
                    continue
                for target_id in target_ids:
                    target = target_by_id[target_id]
                    if source["mode"] == "public":
                        movie_code, learned_code, ambiguous_code = (
                            resolve_public_movie_code(
                                state,
                                target,
                                source["data"],
                                play_ymd,
                                now,
                            )
                        )
                        if learned_code:
                            movie_code_state_changed = True
                            print(
                                f"[{target_id}] movieCode 자동 고정 · "
                                f"{movie_code} · 첫 감지 지연 없음"
                            )
                        elif ambiguous_code:
                            print(
                                f"[{target_id}] movieCode 후보가 여러 개라 "
                                "확정 알림 보류: movieCode 구분 필요"
                            )
                        if ambiguous_code:
                            continue
                        observe_notification_sessions(state, source["data"], target, play_ymd, movie_code)
                        sessions = extract_public_sessions(
                            source["data"],
                            target,
                            play_ymd,
                            pinned_movie_code=movie_code,
                        )
                    elif source["mode"] == "api":
                        sessions = extract_sessions(
                            source["data"], target, play_ymd
                        )
                    else:
                        fallback_data = source["data"] or {}
                        regions = fallback_data.get("regions") or {}
                        scoped_text = str(regions.get(target_id) or "")
                        sessions = extract_sessions_fallback(
                            scoped_text
                            or str(fallback_data.get("body") or ""),
                            target,
                            play_ymd,
                            scoped=bool(scoped_text),
                        )
                    if sessions:
                        latency_event('sessions_detected', target_id=target_id, date=play_ymd,
                                      keys=[row['_key'] for row in sessions],
                                      source_keys={name:[row['_key'] for row in sessions if bool(row.get('_degraded_source')) == flag]
                                                   for name,flag in [('primary',False),('independent',True)]})
                        found[target_id][play_ymd] = sessions

        # 후보가 생기면 그보다 앞선 날짜를 즉시 확인해 감시 범위 내 최초 날짜를 확정한다.
        for target_id, by_date in list(found.items()):
            target = target_by_id[target_id]
            candidate = min(by_date)
            for earlier in [d for d in resolve_target_range(target) if d < candidate]:
                source = get_source(
                    target,
                    earlier,
                    target_ids={target_id},
                )
                if source is None:
                    continue
                if source["mode"] == "public":
                    movie_code, learned_code, ambiguous_code = (
                        resolve_public_movie_code(
                            state,
                            target,
                            source["data"],
                            earlier,
                            now,
                        )
                    )
                    if learned_code:
                        movie_code_state_changed = True
                        print(
                            f"[{target_id}] movieCode 자동 고정 · "
                            f"{movie_code} · 첫 감지 지연 없음"
                        )
                    elif ambiguous_code:
                        print(
                            f"[{target_id}] movieCode 후보가 여러 개라 "
                            "확정 알림 보류: movieCode 구분 필요"
                        )
                    if ambiguous_code:
                        continue
                    observe_notification_sessions(state, source["data"], target, earlier, movie_code)
                    sessions = extract_public_sessions(
                        source["data"],
                        target,
                        earlier,
                        pinned_movie_code=movie_code,
                    )
                elif source["mode"] == "api":
                    sessions = extract_sessions(
                        source["data"], target, earlier
                    )
                else:
                    fallback_data = source["data"] or {}
                    regions = fallback_data.get("regions") or {}
                    scoped_text = str(regions.get(target_id) or "")
                    sessions = extract_sessions_fallback(
                        scoped_text
                        or str(fallback_data.get("body") or ""),
                        target,
                        earlier,
                        scoped=bool(scoped_text),
                    )
                if sessions:
                    by_date[earlier] = sessions

        failed_pages = [
            result for result in page_results.values()
            if not result.get("ok")
        ]
        if failed_pages:
            first = failed_pages[0]
            print(
                "주의: 이번 실행에서 유효 시간표를 확보하지 못한 날짜가 "
                f"{len(failed_pages)}개 있습니다. 날짜별 감시 주기와 공급자 제한에 따라 재시도합니다. "
                f"첫 오류: {first.get('error')}"
            )

        if public_state_changed or movie_code_state_changed:
            save_state(state)
            if public_state_changed:
                print("제3자 구조화 직전 정상 스냅샷 갱신")
            if movie_code_state_changed:
                print("영화 movieCode 자동 고정 상태 저장")

        health_changed = notify_failed_pages(
            state, page_results, now
        )
        health_changed = (
            update_page_health(state, page_results, now)
            or health_changed
        )
        if health_changed:
            save_state(state)

        runtime = build_runtime_snapshot(config, state, targets, now, page_results, found=found)
        runtime["verified_feed"] = {
            "configured": verified_feed_enabled(),
            "sites": {site: {k: v for k, v in feed.items() if k not in {"rows", "complete_dates"}}
                      for site, feed in verified_feed_cache.items()},
        }
        write_runtime_status(runtime)

        deliver_found()
        if early_delivery_error is not None:
            raise early_delivery_error

    finally:
        try:
            if browser is not None:
                browser.close()
        finally:
            independent_executor.shutdown(wait=True)
            # Run after detection/delivery. Reuse the one snapshot per theater;
            # only a missing near-term page adds one request per 30-minute slot.
            try:
                for site, future in independent_futures.items():
                    if site not in independent_cache:
                        try:
                            independent_cache[site] = future.result()
                        except (SnapshotError, requests.RequestException) as exc:
                            independent_cache[site] = {"error": str(exc)[:200]}
                if record_shadow(
                    state, now, independent_cache, public_cache,
                    extract_public_sessions, _production_public_request,
                    RUNTIME_STATUS_PATH.with_name("independent_shadow_sample.json"),
                ):
                    save_state(state)
            except Exception as exc:
                # Diagnostics must never interrupt the next core scan or mask
                # the original detection exception.
                print(f"::warning::Production shadow audit failed: {type(exc).__name__}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--discord-e2e-test", action="store_true")
    args = parser.parse_args()
    config = load_json(CONFIG_PATH, {"request": {}})
    timeout = int(config.get("request", {}).get("timeout_seconds", 15))

    if args.discord_e2e_test:
        try:
            run_discord_e2e_test()
        except Exception as exc:
            print(f"DISCORD_E2E ERROR: {exc}", file=sys.stderr)
            raise SystemExit(1)
        return

    try:
        if args.self_test:
            run_self_test(timeout)
        else:
            force_all = os.getenv("FORCE_ALL_CGV_DATES", "").strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }
            run_checker(force_all=force_all)
    except Exception as exc:
        print(f"오류: {exc}", file=sys.stderr)
        write_runtime_status(
            {
                "last_run_at": datetime.now(KST).isoformat(),
                "health_summary": "error",
                "recent_error": str(exc),
                "targets": [],
                "preserve_targets": True,
            }
        )
        raise SystemExit(1)


if __name__ == "__main__":
    main()

"""KOBIS schedule-only backup, shared cinema sweep and per-showtime alerts.
Never proves booking or modifies main state.
"""
import argparse
import base64
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import time
import unicodedata
from urllib.robotparser import RobotFileParser
from zoneinfo import ZoneInfo

from discord_receipt import post_waited, public_receipt, readback_message, valid_webhook

KST = ZoneInfo("Asia/Seoul")
SOURCE = "https://www.kobis.or.kr/kobis/business/mast/thea/findTheaterSchedule.do"
ROBOTS = "https://www.kobis.or.kr/robots.txt"
OFFICIAL_BOOKING = "https://cgv.co.kr/cnm/bzplcCgv/0128001"
TIME_RE = re.compile(r"(?<!\d)(?:[012]\d):[0-5]\d(?!\d)")
OUTPUT = Path("kobis-schedule-result.json")
HALL_RE = re.compile(r"^(?:\d+층\s+)?(?:\d+관|GOLD CLASS)(?:.*)?$", re.I)
FORMAT_SUFFIX = re.compile(r"\s*\((?:디지털(?:\s+(?:더빙|자막))?|IMAX|4D(?:X)?|SCREENX|2D|3D|DOLBY(?:\s+CINEMA)?)\)\s*$", re.I)


def normalized(s):
    return "".join(c for c in unicodedata.normalize("NFKC", str(s)).casefold() if c.isalnum())


def targets_for(cfg, today):
    """All eligible dates within KOBIS's seven-day window, one cinema only.

    Many targets share the same public schedule traversal; no per-film network
    calls. Reject duplicate target IDs so an ambiguous configuration cannot
    cause a wrong alert. Expired and out-of-window dates are skipped.
    """
    eligible = []
    entries = [t for t in cfg.get("targets", []) if isinstance(t, dict)]
    id_counts = {}
    for target in entries:
        tid = str(target.get("id") or "")
        id_counts[tid] = id_counts.get(tid, 0) + 1
    for target in entries:
        if not target.get("enabled") or target.get("theater_code") != "0128":
            continue
        if target.get("theater_name") != "CGV 울산삼산":
            continue
        if not target.get("id") or id_counts[str(target["id"])] != 1 or not target.get("label"):
            continue
        span = target.get("date_range", {})
        try:
            first = datetime.strptime(span["start"], "%Y%m%d").date()
            last = datetime.strptime(span["end"], "%Y%m%d").date()
        except (KeyError, TypeError, ValueError):
            continue
        for i in range(8):
            day = today + timedelta(days=i)
            if first <= day <= last:
                eligible.append((target, day))
    return sorted(eligible, key=lambda p: (p[1], str(p[0]["id"])))


def target_for(cfg, today):
    """Compatibility helper for callers that require one exact target/date."""
    items = targets_for(cfg, today)
    return items[0] if len(items) == 1 else None


def target_signature(target):
    return (target.get("id"), target.get("theater_code"), target.get("theater_name"),
            normalized(target.get("label")), tuple(sorted(normalized(x) for x in (target.get("movie_aliases") or []))),
            tuple(sorted(normalized(x) for x in (target.get("screen_keywords") or []))))


SCREEN_ALIASES = {
    "아이맥스": "imax", "스크린엑스": "screenx", "포디엑스": "4dx",
    "골드클래스": "goldclass", "4d": "4dx",
}


def screen_token(value):
    token = normalized(value)
    return SCREEN_ALIASES.get(token, token)


def matches_screen(target, hall, title):
    keywords = [screen_token(x) for x in (target.get("screen_keywords") or []) if str(x).strip()]
    if not keywords:
        return True
    fmt = FORMAT_SUFFIX.search(title)
    haystack = normalized(hall + " " + (fmt.group(0) if fmt else ""))
    for old, new in SCREEN_ALIASES.items():
        if old != "4d":
            haystack = haystack.replace(old, new)
    hall_no = re.search(r"(?<!\d)(\d+)관", hall)
    for k in keywords:
        if re.fullmatch(r"\d+관", k):
            if hall_no and int(k[:-1]) == int(hall_no.group(1)):
                return True
        elif k == "4dx":
            if "4dx" in haystack or "4d" in haystack:
                return True
        elif k and k in haystack:
            return True
    return False


def date_label(day):
    return f"{day.month}월 {day.day}일"


def region_for(body, day):
    # Match a standalone visible date marker; a substring match can select the
    # wrong day (e.g. 4 vs 14). Require both known schedule-region boundaries.
    lines = body.splitlines()
    indices = [i for i, line in enumerate(lines) if line.strip() == date_label(day)]
    if len(indices) != 1:
        raise ValueError("schedule date marker missing or ambiguous")
    after = lines[indices[0] + 1:]
    end = next((i for i, line in enumerate(after) if line.strip().startswith("엑셀")), None)
    if end is None:
        raise ValueError("schedule region end missing")
    return "\n".join(after[:end]).strip()


def summarize(region, target):
    aliases = {normalized(target["label"]), *(normalized(a) for a in (target.get("movie_aliases") or []))}
    aliases.discard("")
    # Match actual visible row structure: hall, title(format), then one or
    # more standalone showtimes, as verified on the KOBIS public schedule.
    lines = [line.strip() for line in region.splitlines() if line.strip()]
    matches = []
    for i in range(len(lines) - 2):
        if not HALL_RE.fullmatch(lines[i]):
            continue
        title = FORMAT_SUFFIX.sub("", lines[i + 1]).strip()
        if normalized(title) not in aliases and normalized(lines[i + 1]) not in aliases:
            continue
        if not matches_screen(target, lines[i], lines[i + 1]):
            continue
        for value in lines[i + 2:]:
            if not TIME_RE.fullmatch(value):
                break
            matches.append({"hall": lines[i], "title": lines[i + 1], "time": value})
    count = sum(bool(TIME_RE.fullmatch(line)) for line in lines)
    return {"visible_showtimes": count, "matching_showtimes": matches,
            "target_title_displayed": bool(matches),
            "seat_evidence": False, "booking_open_proven": False}


def positive_control(region):
    """Prove the real visible schedule has at least one parseable hall/title/time.

    This is a live read-only parser sentinel, not a watched target or notification.
    """
    lines = [line.strip() for line in region.splitlines() if line.strip()]
    for i in range(len(lines) - 2):
        if not HALL_RE.fullmatch(lines[i]) or not TIME_RE.fullmatch(lines[i + 2]):
            continue
        title = FORMAT_SUFFIX.sub("", lines[i + 1]).strip()
        if not title or HALL_RE.fullmatch(title) or TIME_RE.fullmatch(title):
            continue
        probe = summarize(region, {"label": title})
        if any(row["hall"] == lines[i] and row["time"] == lines[i + 2]
               for row in probe["matching_showtimes"]):
            return {"hall": lines[i], "title": lines[i + 1], "time": lines[i + 2],
                    "real_schedule_parser_verified": True, "booking_open_proven": False}
    raise ValueError("no parseable real current-day hall/title/time sentinel")


def verify_policy(requests):
    # Only a timeout may be retried once; explicit refusal is never retried.
    for i in range(2):
        try:
            r = requests.get(ROBOTS, timeout=12, allow_redirects=False)
            break
        except requests.exceptions.Timeout:
            if i:
                raise
            time.sleep(5)
    if r.status_code != 200 or "user-agent" not in r.text.lower():
        raise ValueError(f"KOBIS robots policy unavailable (HTTP {r.status_code})")
    policy = RobotFileParser()
    policy.parse(r.text.splitlines())
    if not policy.can_fetch("*", SOURCE) or not policy.can_fetch("CGV-Alert", SOURCE):
        raise ValueError("KOBIS disallows automated schedule lookup")
    if max(policy.crawl_delay("*") or 0, policy.crawl_delay("CGV-Alert") or 0) > 2:
        raise ValueError("KOBIS crawl delay exceeds bounded plan")


def collect_regions(theater_name, today, days):
    import requests
    from selenium import webdriver
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.common.exceptions import TimeoutException
    from selenium.webdriver.support import expected_conditions as EC

    days = sorted(set(days))
    if not days or days[0] < today or (days[-1] - today).days > 7:
        raise ValueError("schedule dates outside bounded seven-day plan")
    verify_policy(requests)
    opts = webdriver.ChromeOptions()
    for flag in ("--headless=new", "--window-size=1440,1100", "--disable-dev-shm-usage", "--no-sandbox"):
        opts.add_argument(flag)
    driver = webdriver.Chrome(options=opts)
    wait = WebDriverWait(driver, 15)

    def visible_text(label):
        xpath = "//*[normalize-space(text())=" + json.dumps(label, ensure_ascii=False) + "]"
        return next((e for e in driver.find_elements(By.XPATH, xpath)
                     if e.is_displayed() and e.is_enabled()), False)

    def select_label(label):
        wait.until(lambda _: visible_text(label)).click()
        time.sleep(2)

    def read_region(d):
        return region_for(driver.find_element(By.TAG_NAME, "body").text, d)

    def wait_region(d, previous=None):
        def ready(_):
            try:
                text = read_region(d)
                # No alert on a stale previous-date rendering.
                return (text,) if text != previous else False
            except ValueError:
                return False
        return wait.until(ready)[0]

    try:
        driver.set_page_load_timeout(35)
        driver.get(SOURCE)
        if "상영스케줄" not in driver.title:
            raise ValueError("public schedule page unavailable or restricted; stop")
        select_label("울산시")
        select_label("남구")
        select_label(theater_name)
        # Confirm real schedule data for the selected cinema before walking dates.
        def today_ready(_):
            try:
                return bool(TIME_RE.search(read_region(today)))
            except ValueError:
                return False
        wait.until(today_ready)
        previous = read_region(today)
        # Preserve raw date regions locally, never mark an unchanged/stale
        # rendering as a validated positive. Only traverse once for all targets.
        if today in days:
            time.sleep(2)
            if read_region(today) != previous:
                raise ValueError("today's schedule changed during observation")
        regions = {today: (previous, False)} if today in days else {}
        print("KOBIS_TODAY", json.dumps({"visible_showtimes": sum(
            bool(TIME_RE.fullmatch(line.strip())) for line in previous.splitlines())}))
        print("KOBIS_REAL_PARSER_CONTROL", json.dumps(positive_control(previous), ensure_ascii=False))
        for n in range(1, (days[-1] - today).days + 1):
            current = today + timedelta(days=n)
            wait.until(EC.element_to_be_clickable((By.LINK_TEXT, "다음"))).click()
            wait.until(lambda _: visible_text(date_label(current)))
            time.sleep(2)
            ambiguous = False
            try:
                next_region = wait_region(current, previous)
            except TimeoutException:
                next_region = read_region(current)
                if next_region != previous:
                    raise ValueError("schedule did not settle")
                ambiguous = True
            if current in days:
                # Re-read the selected date's exact visible region before
                # navigating away. If it changes, fail closed for this sweep.
                time.sleep(2)
                if read_region(current) != next_region:
                    raise ValueError("schedule region changed during observation")
                regions[current] = (next_region, ambiguous)
            previous = next_region
        return regions
    finally:
        driver.quit()


def marker_path(target, day):
    raw = "\0".join((target["id"], target["theater_code"], day.isoformat()))
    return "kobis-alert-ledger/" + hashlib.sha256(raw.encode()).hexdigest() + ".json"


def encoded(data):
    return base64.b64encode(json.dumps(data, ensure_ascii=False, indent=2).encode()).decode()


class Ledger:
    """Atomic GitHub Contents API creation. A claim precedes any webhook send."""
    def __init__(self, requests):
        self.requests = requests
        token = os.environ.get("GITHUB_TOKEN", "")
        repo = os.environ.get("GITHUB_REPOSITORY", "")
        branch = os.environ.get("GITHUB_REF_NAME", "")
        if not token or not repo or branch != "main":
            raise ValueError("ledger credentials/main branch unavailable; no alert sent")
        self.url = "https://api.github.com/repos/" + repo + "/contents/"
        self.headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"}

    def read(self, path):
        r = self.requests.get(self.url + path, headers=self.headers, params={"ref": "main"}, timeout=15)
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise ValueError(f"ledger read HTTP {r.status_code}")
        data = r.json()
        return data["sha"], json.loads(base64.b64decode(data["content"]))

    def write(self, path, data, sha=None):
        payload = {"message": "Record KOBIS schedule-only alert", "content": encoded(data), "branch": "main"}
        if sha:
            payload["sha"] = sha
        r = self.requests.put(self.url + path, headers=self.headers, json=payload, timeout=15)
        if r.status_code in (409, 422):
            return None
        if r.status_code not in (200, 201):
            raise ValueError(f"ledger write HTTP {r.status_code}")
        return r.json()["content"]["sha"]

 
def showtime_key(row):
    # The target/date/movie scope belongs to the ledger. Hall and time identify
    # a screening within that scope. Alias/title-format changes are not new rows.
    return normalized(row["hall"]) + ":" + row["time"]


def reserve_showtimes(ledger, path, target, day, result, now):
    """CAS reservation for just the new sessions; retain claims on ambiguity.

    Explicit rate limits release only the unsent batch and set a retry time.
    Old v1 claims are not replayed: their individual sessions were not stored.
    """
    previous = ledger.read(path)
    old_sha, old = previous if previous else (None, {})
    if old and old.get("schema_version") != 2 and old.get("delivery") != "rate_limited":
        return None, None, [], "legacy_claim_preserved"
    known = set(old.get("claimed_session_keys", []))
    retry_at = old.get("retry_not_before")
    if retry_at:
        try:
            if now < datetime.fromisoformat(retry_at):
                return None, None, [], "rate_limit_backoff"
        except (TypeError, ValueError):
            return None, None, [], "ledger_retry_time_invalid"
    unique = {}
    for row in result["matching_showtimes"]:
        unique.setdefault(showtime_key(row), row)
    new = [row for key, row in sorted(unique.items()) if key not in known]
    if not new:
        return None, None, [], "already_claimed_or_conflict"
    reserved = {showtime_key(row) for row in new}
    record = {"schema_version": 2, "target_id": target["id"],
              "theater_code": target["theater_code"], "date": day.isoformat(),
              "observed_at": result["observed_at"], "source": "kobis_schedule_only",
              "booking_open_proven": False, "delivery": "claimed",
              "claimed_session_keys": sorted(known | reserved),
              "last_batch_keys": sorted(reserved)}
    sha = ledger.write(path, record, old_sha)
    if not sha:
        return None, None, [], "already_claimed_or_conflict"
    return sha, record, new, "claimed"


def message(target, day, observed, matches):
    times = ", ".join(f"{x['hall']} {x['time']}" for x in matches[:12])
    if len(matches) > 12:
        times += f" 외 {len(matches) - 12}회"

    return (
        "⚠️ [보조 감시 · 영진위 상영시간표 발견]\n"
        f"영화: {target['label']}\n극장: {target['theater_name']}\n관람일: {day.isoformat()}\n"
        f"확인 시각: {observed} KST\n"
        f"새로 확인한 시간표: {times}\n"
        "영진위 시간표에 영화 제목이 표시됐습니다. 잔여석·실제 예매 오픈은 확인되지 않았습니다.\n"
        f"CGV 공식 예매 확인: {OFFICIAL_BOOKING}\n"
        "기존 5분 예매 감시는 계속 진행됩니다."
    )


def notify(target, day, result, ledger, requests, webhook):
    if not result["target_title_displayed"] or result["booking_open_proven"]:
        return "not_eligible"
    if not webhook:
        return "webhook_missing"
    if not valid_webhook(webhook):
        return "webhook_invalid"
    current = ledger.read("config.json")
    if not current:
        return "current_config_unavailable"
    now = datetime.now(KST)
    fresh = next((t for t, d in targets_for(current[1], now.date())
                  if d == day and target_signature(t) == target_signature(target)), None)
    if not fresh:
        return "target_changed_no_alert"
    path = marker_path(target, day)
    sha, record, new, reservation = reserve_showtimes(ledger, path, target, day, result, now)
    if not sha:
        return reservation
    content = message(target, day, result["observed_at"], new)
    try:
        r, receipt = post_waited(requests, webhook, {
            "content": content, "allowed_mentions": {"parse": []},
        })
        status = r.status_code
        record.update(public_receipt(receipt))
        record["discord_http_status"] = status
        record["delivery"] = (
            "rate_limited" if status == 429 else
            "accepted_unverified_no_retry" if status in (200, 204) else
            "explicit_or_uncertain_rejection"
        )
        if receipt["message_confirmed"]:
            try:
                record.update(readback_message(requests, webhook, receipt["message_id"], content))
            except (requests.exceptions.RequestException, ValueError):
                record["message_readback_verified"] = False
            record["delivery"] = (
                "delivered_verified" if record.get("message_readback_verified") else
                "acknowledged_readback_unverified_no_retry"
            )
        if status == 429:
            # Explicit rejection is the only safe automatic retry: no message
            # could have been accepted. Honour Retry-After, at least 15 min.
            try:
                seconds = max(900, float(r.headers.get("Retry-After", 900)))
                if not 0 <= seconds < 86400 * 365:
                    raise ValueError("invalid retry interval")
            except (AttributeError, TypeError, ValueError, OverflowError):
                seconds = 3600
            record["retry_not_before"] = (now + timedelta(seconds=seconds)).isoformat()
            record["claimed_session_keys"] = sorted(
                set(record["claimed_session_keys"]) - set(record["last_batch_keys"]))
    except requests.exceptions.RequestException:
        # Transport outcome may be ambiguous. Never replay a possible send.
        record["delivery"] = "uncertain_no_retry"
    try:
        if not ledger.write(path, record, sha):
            return record["delivery"] + "_ledger_update_conflict"
    except Exception:
        return record["delivery"] + "_ledger_update_failed"
    return record["delivery"]


def result_for(target, day, region, ambiguous, observed_at):
    result = {"source": "kobis_schedule_only", "target": target["label"], "target_id": target["id"],
              "date": day.isoformat(), "theater": target["theater_name"],
              "observed_at": observed_at, "delivery": "not_attempted"}
    if ambiguous:
        result.update({"visible_showtimes": 0, "matching_showtimes": [],
                       "target_title_displayed": False, "seat_evidence": False,
                       "booking_open_proven": False, "status": "ambiguous_date_unconfirmed"})
        return result
    result.update(summarize(region, target))
    result["status"] = "schedule_only_observed" if result["visible_showtimes"] else "empty_unconfirmed"
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--notify", action="store_true")
    args = parser.parse_args()
    today = datetime.now(KST).date()
    result = {"source": "kobis_schedule_only", "observed_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
              "target_title_displayed": False, "seat_evidence": False, "booking_open_proven": False,
              "delivery": "not_attempted", "results": []}
    try:
        items = targets_for(json.loads(Path("config.json").read_text(encoding="utf-8")), today)
        if not items:
            result["status"] = "skipped_no_supported_target"
        else:
            days = sorted({d for _, d in items})
            regions = collect_regions(items[0][0]["theater_name"], today, days)
            observed_at = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
            delivery_blocked = False
            for target, day in items:
                page = result_for(target, day, *regions[day], observed_at)
                if args.notify and page["target_title_displayed"] and delivery_blocked:
                    page["delivery"] = "skipped_webhook_rate_limit"
                elif args.notify and page["target_title_displayed"]:
                    import requests
                    try:
                        page["delivery"] = notify(target, day, page, Ledger(requests), requests,
                                                  os.environ.get("DISCORD_WEBHOOK_URL", "").strip())
                    except Exception as exc:
                        # Never print webhook URLs/tokens, nor retry a possibly sent request.
                        page["delivery"] = "notification_error_" + type(exc).__name__
                    if page["delivery"].startswith(("rate_limited", "rate_limit_backoff")):
                        delivery_blocked = True
                result["results"].append(page)
                print("KOBIS_TARGET_RESULT", json.dumps(page, ensure_ascii=False))
            pages = result["results"]
            if len(pages) == 1:
                result.update(pages[0])
            else:
                result.update({"observed_at": observed_at, "status": "multiple_targets_observed",
                               "target_title_displayed": any(p["target_title_displayed"] for p in pages),
                               "delivery": "see_results"})
    except Exception as exc:
        result["status"] = "collection_unknown"
        result["error_type"] = type(exc).__name__
        if isinstance(exc, ValueError):
            result["error"] = str(exc)[:200]
    OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("KOBIS_BACKUP_RESULT", json.dumps(result, ensure_ascii=False))
    print("This run does not modify booking/seen state or mark booking collection successful.")


if __name__ == "__main__":
    main()

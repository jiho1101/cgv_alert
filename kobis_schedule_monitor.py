"""Temporary KOBIS schedule-only monitor. Never proves booking or modifies main state."""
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


def target_for(cfg, today):
    eligible = []
    for target in cfg.get("targets", []):
        if not target.get("enabled") or target.get("theater_code") != "0128":
            continue
        if target.get("theater_name") != "CGV 울산삼산" or target.get("screen_keywords"):
            continue
        span = target.get("date_range", {})
        if span.get("start") != span.get("end"):
            continue
        try:
            day = datetime.strptime(span["start"], "%Y%m%d").date()
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= (day - today).days <= 7 and target.get("id") and target.get("label"):
            eligible.append((target, day))
    # Deliberately bounded to one target, at one cinema and one date.
    return eligible[0] if len(eligible) == 1 else None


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
    aliases = {normalized(target["label"]), *(normalized(a) for a in target.get("movie_aliases", []))}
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
        for value in lines[i + 2:]:
            if not TIME_RE.fullmatch(value):
                break
            matches.append({"hall": lines[i], "title": lines[i + 1], "time": value})
    count = sum(bool(TIME_RE.fullmatch(line)) for line in lines)
    return {"visible_showtimes": count, "matching_showtimes": matches,
            "target_title_displayed": bool(matches),
            "seat_evidence": False, "booking_open_proven": False}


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


def collect(target, today, day):
    import requests
    from selenium import webdriver
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.common.exceptions import TimeoutException
    from selenium.webdriver.support import expected_conditions as EC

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
        select_label(target["theater_name"])
        # Confirm real schedule data for the selected cinema before walking dates.
        def today_ready(_):
            try:
                return bool(TIME_RE.search(read_region(today)))
            except ValueError:
                return False
        wait.until(today_ready)
        previous = read_region(today)
        print("KOBIS_TODAY", json.dumps(summarize(previous, target), ensure_ascii=False))
        ambiguous_target = False
        for n in range(1, (day - today).days + 1):
            current = today + timedelta(days=n)
            wait.until(EC.element_to_be_clickable((By.LINK_TEXT, "다음"))).click()
            wait.until(lambda _: visible_text(date_label(current)))
            time.sleep(2)
            try:
                previous = wait_region(current, previous)
            except TimeoutException:
                # Identical adjacent days can be legitimate. Continue on an
                # exact date but never alert on ambiguous positive evidence.
                unchanged = read_region(current)
                if unchanged != previous:
                    raise ValueError("schedule did not settle")
                if current == day:
                    ambiguous_target = True
                previous = unchanged
        # A second observation of the same visible region guards transient rendering.
        time.sleep(2)
        if read_region(day) != previous:
            raise ValueError("schedule region changed during observation")
        result = summarize(previous, target)
        if ambiguous_target and result["target_title_displayed"]:
            raise ValueError("positive schedule identical to previous-date rendering; unconfirmed")
        return result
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

    def claim(self, path, record):
        previous = self.read(path)
        if previous:
            old_sha, old = previous
            # Retry only after Discord explicitly reported rate limiting, not
            # after ambiguous network errors or a possibly delivered message.
            if old.get("delivery") != "rate_limited":
                return None
            return self.write(path, record, old_sha)
        return self.write(path, record)


def message(target, day, observed, matches):
    times = ", ".join(f"{x['hall']} {x['time']}" for x in matches[:12])
    if len(matches) > 12:
        times += f" 외 {len(matches) - 12}회"

    return (
        "⚠️ [보조 감시 · 영진위 상영시간표 발견]\n"
        f"영화: {target['label']}\n극장: {target['theater_name']}\n관람일: {day.isoformat()}\n"
        f"확인 시각: {observed} KST\n"
        f"시간표: {times}\n"
        "영진위 시간표에 영화 제목이 표시됐습니다. 잔여석·실제 예매 오픈은 확인되지 않았습니다.\n"
        f"CGV 공식 예매 확인: {OFFICIAL_BOOKING}\n"
        "기존 5분 예매 감시는 계속 진행됩니다."
    )


def notify(target, day, result, ledger, requests, webhook):
    if not result["target_title_displayed"] or result["booking_open_proven"]:
        return "not_eligible"
    if not webhook:
        return "webhook_missing"
    current = ledger.read("config.json")
    if not current:
        return "current_config_unavailable"
    fresh = target_for(current[1], datetime.now(KST).date())
    if not fresh or fresh[0]["id"] != target["id"] or fresh[1] != day:
        return "target_changed_no_alert"
    path = marker_path(target, day)
    record = {"target_id": target["id"], "theater_code": target["theater_code"], "date": day.isoformat(),
              "observed_at": result["observed_at"], "source": "kobis_schedule_only",
              "booking_open_proven": False, "delivery": "claimed"}
    sha = ledger.claim(path, record)
    if not sha:
        return "already_claimed_or_conflict"
    try:
        r = requests.post(webhook, params={"wait": "true"}, json={
            "content": message(target, day, result["observed_at"], result["matching_showtimes"]),
            "allowed_mentions": {"parse": []},
        }, timeout=15)
        status = r.status_code
        record["delivery"] = "delivered" if status in (200, 204) else (
            "rate_limited" if status == 429 else "explicit_or_uncertain_rejection")
        record["discord_http_status"] = status
    except requests.exceptions.RequestException:
        # Do not retry a potentially delivered webhook request.
        record["delivery"] = "uncertain_no_retry"
    try:
        if not ledger.write(path, record, sha):
            return record["delivery"] + "_ledger_update_conflict"
    except Exception:
        return record["delivery"] + "_ledger_update_failed"
    return record["delivery"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--notify", action="store_true")
    args = parser.parse_args()
    today = datetime.now(KST).date()
    result = {"source": "kobis_schedule_only", "observed_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
              "target_title_displayed": False, "seat_evidence": False, "booking_open_proven": False,
              "delivery": "not_attempted"}
    try:
        item = target_for(json.loads(Path("config.json").read_text(encoding="utf-8")), today)
        if item is None:
            result["status"] = "skipped_no_single_supported_target"
        else:
            target, day = item
            result.update({"target": target["label"], "date": day.isoformat(), "theater": target["theater_name"]})
            result.update(collect(target, today, day))
            result["observed_at"] = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
            result["status"] = "schedule_only_observed" if result["visible_showtimes"] else "empty_unconfirmed"
            if args.notify and result["target_title_displayed"]:
                import requests
                try:
                    result["delivery"] = notify(target, day, result, Ledger(requests), requests,
                                                os.environ.get("DISCORD_WEBHOOK_URL", "").strip())
                except Exception as exc:
                    # Do not expose webhook credentials or issue a repeat send.
                    result["delivery"] = "notification_error_" + type(exc).__name__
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

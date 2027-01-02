"""One bounded CGV official-public policy check; no schedule requests.

The result describes access-policy evidence, never permission to scrape or
proof that the booking API works. No alternative domains, retries or redirects.
"""
import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.robotparser import RobotFileParser

import requests

POLICY_URL = "https://cgv.co.kr/robots.txt"
BOOKING_URL = "https://cgv.co.kr/cnm/movieBook/cinema"
THEATER_URL = "https://cgv.co.kr/cnm/bzplcCgv/0128001"


def inspect_policy(client=requests):
    out = {"source": "cgv_first_party", "checked_at": datetime.now(timezone.utc).isoformat(),
           "policy_url": POLICY_URL, "automated_schedule_requests_sent": 0,
           "booking_source_qualified": False}
    try:
        response = client.get(POLICY_URL, timeout=12, allow_redirects=False)
    except requests.RequestException as exc:
        return dict(out, status="policy_unverified", error_type=type(exc).__name__)
    out["http_status"] = response.status_code
    if response.status_code != 200:
        return dict(out, status="policy_unverified")
    content = response.text
    if len(content) > 512_000 or not any(
        line.split("#", 1)[0].strip().casefold().startswith("user-agent:")
        for line in content.splitlines()
    ):
        return dict(out, status="policy_unverified")
    policy = RobotFileParser()
    policy.parse(content.splitlines())
    paths = {"booking": BOOKING_URL, "theater": THEATER_URL}
    out["generic_allowed"] = {name: policy.can_fetch("*", url) for name, url in paths.items()}
    out["collector_allowed"] = {name: policy.can_fetch("CGV-Alert", url) for name, url in paths.items()}
    out["crawl_delay_seconds"] = max(policy.crawl_delay("*") or 0, policy.crawl_delay("CGV-Alert") or 0)
    if not all(out["generic_allowed"].values()) or not all(out["collector_allowed"].values()):
        return dict(out, status="robots_disallowed")
    if out["crawl_delay_seconds"] > 300:
        return dict(out, status="crawl_delay_exceeds_monitor_interval")
    return dict(out, status="public_policy_candidate_only")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="official-policy-result.json")
    args = parser.parse_args()
    result = inspect_policy()
    Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("OFFICIAL_POLICY_RESULT", json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()

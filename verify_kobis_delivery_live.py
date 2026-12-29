"""One-time live schedule-to-Discord diagnostic; never a booking-open alert."""
from datetime import datetime
import json
import os
from pathlib import Path

import requests

from discord_receipt import post_waited, public_receipt, readback_message, valid_webhook
from kobis_schedule_monitor import (
    KST, FORMAT_SUFFIX, Ledger, collect_regions, positive_control, result_for,
)

RESULT = Path("kobis-live-delivery-proof.json")
CLAIM = "kobis-diagnostics/live-delivery-20261229-v1.json"


def make_diagnostic(region, day, observed):
    control = positive_control(region)
    title = FORMAT_SUFFIX.sub("", control["title"]).strip()
    target = {"id": "isolated-kobis-diagnostic", "label": title,
              "theater_code": "0128", "theater_name": "CGV 울산삼산"}
    # Run the exact real backup detector on the real observed schedule.
    page = result_for(target, day, region, False, observed)
    if not any(row["hall"] == control["hall"] and row["time"] == control["time"]
               for row in page["matching_showtimes"]):
        raise ValueError("real schedule did not pass the alert parser")
    content = (
        "🧪 [CGV 알리미 전달 검증 · 실제 예매 오픈 알림 아님]\n"
        "영화진흥위원회에서 방금 읽은 공개 상영시간표를 이용한 1회 점검입니다.\n"
        f"CGV 울산삼산 · {day.isoformat()} · {control['title']} · "
        f"{control['hall']} {control['time']}\n"
        f"관측: {observed} KST\n"
        "실제 예매 가능 상태·잔여석은 확인되지 않았습니다. 현재 감시 영화의 오픈 알림이 아닙니다."
    )
    return content, {"source": "kobis_live_schedule", "date": day.isoformat(),
                     "theater": target["theater_name"], "hall": control["hall"],
                     "film": control["title"], "time": control["time"], "observed_at_kst": observed,
                     "actual_schedule_detected": True, "booking_open_proven": False}


def send_once(client, ledger, webhook, content, evidence):
    # Check before POST. Every diagnostic attempt owns an isolated persistent
    # claim. A rerun or ambiguous transmission cannot generate duplicate tests.
    if not valid_webhook(webhook):
        return dict(evidence, status="webhook_missing_or_invalid")
    existing = ledger.read(CLAIM)
    if existing:
        return dict(evidence, status="previous_claim_preserved", previous=existing[1])
    record = dict(evidence, status="claimed")
    claim_sha = ledger.write(CLAIM, record)
    if not claim_sha:
        return dict(evidence, status="claim_conflict_no_post")
    try:
        response, receipt = post_waited(client, webhook, {"content": content, "allowed_mentions": {"parse": []}})
        record.update(public_receipt(receipt))
        if receipt["message_confirmed"]:
            try:
                record.update(readback_message(client, webhook, receipt["message_id"], content))
            except (client.exceptions.RequestException, ValueError):
                record["message_readback_verified"] = False
            record["status"] = ("message_verified" if record.get("message_readback_verified")
                                else "discord_acknowledged_readback_unverified")
        else:
            record["status"] = "message_not_verified"
    except client.exceptions.RequestException:
        record["status"] = "post_outcome_uncertain_no_retry"
    try:
        if not ledger.write(CLAIM, record, claim_sha):
            record["ledger_update"] = "conflict"
    except Exception:
        record["ledger_update"] = "failed"
    return record


def main():
    result = {"source": "kobis_live_schedule", "booking_open_proven": False}
    try:
        today = datetime.now(KST).date()
        ledger = Ledger(requests)
        previous = ledger.read(CLAIM)
        if previous:
            result = dict(previous[1], status="previous_claim_preserved",
                          previous_status=previous[1].get("status"))
        else:
            region, ambiguous = collect_regions("CGV 울산삼산", today, [today])[today]
            if ambiguous:
                raise ValueError("current date not independently confirmed")
            observed = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
            content, evidence = make_diagnostic(region, today, observed)
            result = send_once(requests, ledger, os.environ.get("DISCORD_WEBHOOK_URL", "").strip(),
                               content, evidence)
    except Exception as exc:
        # Never include error text that could contain a secret webhook URL.
        result.update(status="diagnostic_error", error_type=type(exc).__name__)
    RESULT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("KOBIS_LIVE_DELIVERY_PROOF " + json.dumps(result, ensure_ascii=False))
    return 0 if (result.get("status") == "message_verified" or
                 (result.get("status") == "previous_claim_preserved" and
                  result.get("previous_status") == "message_verified")) else 1


if __name__ == "__main__":
    raise SystemExit(main())

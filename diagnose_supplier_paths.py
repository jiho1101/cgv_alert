"""Read-only diagnostics for the active independent CGV snapshot.

The retired mcp.aka.page relay is not contacted. Use the same integrity and
session checks as production, but do not send alerts or change any state.
"""
import argparse
import json
from datetime import datetime, timedelta
from pathlib import Path

import requests

from checker import (
    KST, extract_public_sessions, normalize, resolve_public_movie_code,
    resolve_target_range, target_aliases,
)
from collection_outcome import PRIORITY_SNAPSHOT_MAX_AGE_SECONDS
from moviebara_fallback import SnapshotError, read_cinema_snapshot


def observe_date(snapshot, target, day, now, state):
    rows = [row for row in snapshot["rows"]
            if row.get("play_date") == day
            and row.get("theater_code") == str(target["theater_code"])]
    matching = [row for row in rows
                if normalize(row.get("movie_name", "")) in set(target_aliases(target))]
    code, _, ambiguous = resolve_public_movie_code(state, target, rows, day, now)
    sessions = [] if ambiguous else extract_public_sessions(rows, target, day, code)
    ages = {k: snapshot.get(k) for k in ("snapshot_age_seconds", "source_age_seconds")}
    fresh = all(isinstance(v, (int, float)) and not isinstance(v, bool)
                and -120 <= v <= PRIORITY_SNAPSHOT_MAX_AGE_SECONDS for v in ages.values())
    return {
        "target_id": target["id"], "target_label": target["label"],
        "theater_code": str(target["theater_code"]), "date": day,
        "source": "moviebara_independent_snapshot", **ages,
        "page_rows": len(rows), "page_movie_titles": sorted({row["movie_name"] for row in rows}),
        "exact_target_alias_rows": len(matching), "ambiguous_movie_code": ambiguous,
        "production_bookable_snapshot_rows": len(sessions),
        "snapshot_bookable_showtimes": [
            {"title": row["MovieNmKor"], "start": row["PlayStartTm"],
             "remaining_seats": row["RemainingSeats"], "total_seats": row["TotalSeats"]}
            for row in sessions],
        "priority_freshness_5m": fresh,
        "status": ("empty_unconfirmed" if not rows else
                   "snapshot_stale_for_priority" if not fresh else
                   "snapshot_target_candidate" if sessions else
                   "target_booking_unconfirmed"),
        # Third-party snapshot evidence is not a live CGV booking transaction.
        "official_booking_open_proven": False,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="supplier_path_matrix.json")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    now = datetime.now(KST)
    if args.self_test:
        day = (now + timedelta(days=1)).strftime("%Y%m%d")
        target = {"id": "test", "label": "시험 영화", "theater_code": "0128",
                  "movie_aliases": ["시험 영화"], "require_sale_open": True, "min_remaining_seats": 1}
        row = {"movie_code": "T1", "movie_name": "시험 영화", "theater_code": "0128",
               "play_date": day, "schedule_id": day + "01281", "start_time": "18:00",
               "total_seats": 100, "remaining_seats": 25}
        snapshot = {"rows": [row], "snapshot_age_seconds": 60, "source_age_seconds": 120}
        positive = observe_date(snapshot, target, day, now, {})
        assert positive["production_bookable_snapshot_rows"] == 1
        assert positive["priority_freshness_5m"] and not positive["official_booking_open_proven"]
        stale = observe_date(dict(snapshot, source_age_seconds=301), target, day, now, {})
        assert stale["status"] == "snapshot_stale_for_priority"
        empty = observe_date(dict(snapshot, rows=[]), target, day, now, {})
        assert empty["status"] == "empty_unconfirmed"
        sold = observe_date(dict(snapshot, rows=[dict(row, remaining_seats=0)]), target, day, now, {})
        assert sold["exact_target_alias_rows"] == 1 and sold["production_bookable_snapshot_rows"] == 0
        print("INDEPENDENT_SOURCE_DIAGNOSTIC_SELF_TEST PASS")
        return
    cfg = json.loads(Path("config.json").read_text(encoding="utf-8"))
    state_file = Path("state.json")
    stored = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    state = {"public_movie_codes": stored.get("public_movie_codes", {})}
    cache = {}
    results = []
    for target in cfg.get("targets", []):
        if not target.get("enabled"):
            continue
        days = [date for date in resolve_target_range(target) if date >= now.strftime("%Y%m%d")]
        if not days:
            continue
        site = str(target["theater_code"])
        if site not in cache:
            if len(cache) >= 4:
                raise ValueError("bounded diagnostic supports at most four cinemas")
            try:
                cache[site] = read_cinema_snapshot(site, datetime.now(KST))
            except (SnapshotError, requests.RequestException) as exc:
                cache[site] = {"error": type(exc).__name__,
                               "detail": str(exc)[:150] if isinstance(exc, SnapshotError) else "network failure"}
        result = cache[site]
        for day in days:
            item = ({"target_id": target["id"], "theater_code": site, "date": day,
                     "status": "source_unknown", "official_booking_open_proven": False, **result}
                    if "error" in result else observe_date(result, target, day, now, state))
            results.append(item)
            print("INDEPENDENT_SOURCE_DIAGNOSTIC", json.dumps(item, ensure_ascii=False))
    packet = {"time_kst": now.isoformat(), "results": results,
              "retired_relay_contacted": False, "production_changes": False,
              "discord_called": False, "d1_modified": False}
    Path(args.output).write_text(json.dumps(packet, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("INDEPENDENT_SOURCE_DIAGNOSTIC_COMPLETE", json.dumps({
        "pages": len(results), "source_unknown": sum(x["status"] == "source_unknown" for x in results),
        "priority_fresh_pages": sum(bool(x.get("priority_freshness_5m")) and x.get("page_rows", 0)>0 for x in results),
        "retired_relay_contacted": False,
    }))


if __name__ == "__main__":
    main()

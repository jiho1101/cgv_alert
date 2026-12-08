from test_delivery_support import acknowledge_embeds
"""Production pipeline recovery simulation. No network, secrets, or live Discord."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import checker


class IndependentFailoverTests(unittest.TestCase):
    def test_live_primary_502_independent_alert_once_even_after_seat_change(self):
        target_id = "avengers-doomsday-ulsan-samsan"
        target = {
            "id": target_id,
            "enabled": True,
            "label": "어벤져스: 둠스데이",
            "theater_code": "0128",
            "theater_name": "CGV 울산삼산",
            "date_range": {"start": "20991218", "end": "20991218"},
            "movie_aliases": ["어벤져스: 둠스데이"],
            "screen_keywords": [],
            "require_sale_open": True,
            "min_remaining_seats": 1,
            "scan_strategy": {
                "priority_range": {"start": "20991218", "end": "20991218"},
                "priority_interval_minutes": 5,
                "full_interval_minutes": 30,
            },
        }
        public_row = {
            "movie_code": "30009999",
            "movie_name": "어벤져스: 둠스데이",
            "theater_code": "0128",
            "theater_name": "CGV울산삼산",
            "play_date": "20991218",
            "start_time": "10:20",
            "end_time": "13:15",
            "schedule_id": "2099121801281",
            "screen": "IMAX관",
            "remaining_seats": 439,
            "total_seats": 440,
        }
        failed_primary = {
            "accepted": False,
            "status": 502,
            "state": "invalid_structure",
            "error": "simulated upstream HTTP 502",
            "state_changed": False,
            "guard_state_changed": False,
            "rows": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.json"
            state_path = Path(tmp) / "state.json"
            runtime_path = Path(tmp) / "runtime_status.json"
            config_path.write_text(
                json.dumps({"targets": [target], "request": {"timeout_seconds": 15}}),
                encoding="utf-8",
            )
            state_path.write_text(
                json.dumps({"version": 2, "seen": {}, "fallback_seen": {}}),
                encoding="utf-8",
            )
            snapshot = {
                "rows": [public_row],
                "snapshot_age_seconds": 900,
                "source_age_seconds": 3600,
            }
            with (
                patch.object(checker, "CONFIG_PATH", config_path),
                patch.object(checker, "STATE_PATH", state_path),
                patch.object(checker, "RUNTIME_STATUS_PATH", runtime_path),
                patch.object(checker, "planned_dates", return_value=["20991218"]),
                patch.object(checker, "_fetch_priority_public_with_retry", return_value=failed_primary),
                patch.object(checker, "read_cinema_snapshot", return_value=snapshot),
                patch.object(checker, "merge_emergency_seen_from_worker", return_value=False),
                patch.object(checker, "send_discord_embeds", side_effect=acknowledge_embeds) as send,
                patch.object(checker, "send_health_message", return_value=True),
                patch.object(checker, "CgvBrowser", side_effect=AssertionError("unexpected browser")),
            ):
                checker.run_checker()
                self.assertEqual(send.call_count, 1)
                state = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(len(state["seen"][target_id]), 1)
                self.assertIn("|public|30009999|2099121801281|10:20", state["seen"][target_id][0])
                status = json.loads(runtime_path.read_text(encoding="utf-8"))
                self.assertEqual(status["targets"][0]["detection_mode"], "independent_static")
                self.assertEqual(status["targets"][0]["health_status"], "warning")
                self.assertEqual(status["collection"]["outcome"], "unconfirmed")
                self.assertEqual(status["collection_pages"][0]["row_count"], 1)
                self.assertTrue(status["collection_pages"][0]["priority_fallback_stale"])
                self.assertIsNone(status["last_monitoring_success_at"])
                self.assertEqual(status["priority_target_evidence"]["outcome"], "unproven")

                public_row["remaining_seats"] = 1
                checker.run_checker()
                self.assertEqual(send.call_count, 1, "Seat change must not send duplicate alerts")
                after = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(len(after["seen"][target_id]), 1)


    def test_stale_fallback_zero_does_not_suppress_first_live_opening(self):
        day = "20991218"
        target = {"id": "watch", "enabled": True, "label": "영화 A",
                  "theater_code": "0128", "theater_name": "CGV 울산삼산",
                  "movie_aliases": ["영화 A"], "require_sale_open": True,
                  "min_remaining_seats": 1, "date_range": {"start": day, "end": day},
                  "scan_strategy": {"priority_range": {"start": day, "end": day}}}
        base = {"movie_code": "M1", "movie_name": "영화 A",
                "theater_code": "0128", "play_date": day, "start_time": "10:20",
                "schedule_id": day + "01281", "total_seats": 100}
        stale = {"rows": [{**base, "remaining_seats": 0}],
                 "snapshot_age_seconds": 1849, "source_age_seconds": 2000}
        failed = {"accepted": False, "status": 502, "state": "invalid_structure",
                  "rows": []}
        live_closed = {**base, "schedule_id": day + "01282", "start_time": "12:20",
                       "remaining_seats": 0}
        live_rows = [{**base, "remaining_seats": 80}, live_closed]
        live = {"accepted": True, "status": 200, "rows": live_rows,
                "inspection": checker.public_inspect_rows(live_rows)}
        with tempfile.TemporaryDirectory() as tmp:
            config, state, runtime = (Path(tmp) / x for x in
                                      ("config.json", "state.json", "runtime.json"))
            config.write_text(json.dumps({"targets": [target]}), encoding="utf-8")
            state.write_text(json.dumps({"version": 2, "seen": {}, "fallback_seen": {}}))
            with (
                patch.object(checker, "CONFIG_PATH", config),
                patch.object(checker, "STATE_PATH", state),
                patch.object(checker, "RUNTIME_STATUS_PATH", runtime),
                patch.object(checker, "planned_dates", return_value=[day]),
                patch.object(checker, "_fetch_priority_public_with_retry",
                             side_effect=[failed, live, live]),
                patch.object(checker, "read_cinema_snapshot", return_value=stale),
                patch.object(checker, "merge_emergency_seen_from_worker", return_value=False),
                patch.object(checker, "send_health_message", return_value=False),
                patch.object(checker, "send_discord_embeds", side_effect=acknowledge_embeds) as send,
            ):
                checker.run_checker()
                send.assert_not_called()
                self.assertEqual(json.loads(state.read_text())["notification_observed"]["watch"], {})
                checker.run_checker()
                send.assert_called_once()
                saved = json.loads(state.read_text())
                self.assertEqual(len(saved["seen"]["watch"]), 1)
                self.assertTrue(saved["seen"]["watch"][0].endswith("|10:20"))
                self.assertIn(False, saved["notification_observed"]["watch"].values())
                live_closed["remaining_seats"] = 90
                checker.run_checker()
                send.assert_called_once()  # Live sold-out -> seat-only change still silent.

    def test_http_200_primary_missing_movie_crosschecks_independent_once(self):
        """Primary HTTP 200 is not proof its timetable includes every new session."""
        target_id = "avengers-doomsday-ulsan-samsan"
        target = {
            "id": target_id,
            "enabled": True,
            "label": "어벤져스: 둠스데이",
            "theater_code": "0128",
            "theater_name": "CGV 울산삼산",
            "date_range": {"start": "20991218", "end": "20991218"},
            "movie_aliases": ["어벤져스: 둠스데이"],
            "screen_keywords": [],
            "require_sale_open": True,
            "min_remaining_seats": 1,
            "scan_strategy": {
                "priority_range": {"start": "20991218", "end": "20991218"},
                "priority_interval_minutes": 5,
                "full_interval_minutes": 30,
            },
        }
        independent_movie = {
            "movie_code": "30009999", "movie_name": "어벤져스: 둠스데이",
            "theater_code": "0128", "theater_name": "CGV 울산삼산",
            "play_date": "20991218", "start_time": "10:20",
            "schedule_id": "2099121801281", "screen": "IMAX",
            "total_seats": 440, "remaining_seats": 439,
        }
        primary_other_movie = {
            **independent_movie, "movie_code": "30008888",
            "movie_name": "다른 영화", "schedule_id": "2099121801282",
        }
        accepted_primary = {
            "accepted": True, "status": 200, "state": "nonempty_trusted",
            "rows": [primary_other_movie], "empty_unconfirmed": False,
            "state_changed": False, "guard_state_changed": False,
            "inspection": {"rows": 1, "identity_collisions": []},
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path, state_path = root / "config.json", root / "state.json"
            runtime_path = root / "runtime_status.json"
            config_path.write_text(
                json.dumps({"targets": [target], "request": {"timeout_seconds": 15}}),
                encoding="utf-8",
            )
            state_path.write_text(
                json.dumps({"version": 2, "seen": {}, "fallback_seen": {}}),
                encoding="utf-8",
            )
            snapshot = {
                "rows": [independent_movie],
                "snapshot_age_seconds": 700,
                "source_age_seconds": 900,
            }
            with (
                patch.object(checker, "CONFIG_PATH", config_path),
                patch.object(checker, "STATE_PATH", state_path),
                patch.object(checker, "RUNTIME_STATUS_PATH", runtime_path),
                patch.object(checker, "planned_dates", return_value=["20991218"]),
                patch.object(checker, "_fetch_priority_public_with_retry",
                             return_value=accepted_primary),
                patch.object(checker, "read_cinema_snapshot",
                             return_value=snapshot) as fetch_independent,
                patch.object(checker, "merge_emergency_seen_from_worker",
                             return_value=False),
                patch.object(checker, "send_discord_embeds",
                             side_effect=acknowledge_embeds) as send,
                patch.object(checker, "send_health_message", return_value=True),
                patch.object(checker, "CgvBrowser",
                             side_effect=AssertionError("unexpected browser")),
            ):
                checker.run_checker()
                status = json.loads(runtime_path.read_text(encoding="utf-8"))
                self.assertEqual(
                    status["targets"][0]["detection_mode"],
                    "primary_independent_combined",
                )
                state = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(len(state["seen"][target_id]), 1)
                self.assertEqual(send.call_count, 1)
                self.assertEqual(fetch_independent.call_count, 1)
                independent_movie["remaining_seats"] = 1
                checker.run_checker()
                self.assertEqual(send.call_count, 1, "Seat changes must not re-alert")

                # Even HTTP 200 with [] is not proof that the priority movie
                # is absent: a different new session may appear on the
                # independent feed before the primary publishes it.
                accepted_primary.update({
                    "rows": [], "state": "empty_unconfirmed",
                    "empty_unconfirmed": True,
                })
                independent_movie["schedule_id"] = "2099121801283"
                with patch.object(
                    checker, "_public_sentinel_should_check", return_value=False
                ):
                    checker.run_checker()
                self.assertEqual(send.call_count, 2)
                latest = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(len(latest["seen"][target_id]), 2)


    def test_nonpriority_backoff_probes_once_then_uses_independent_and_honors_429(self):
        """5xx backoff must never suppress independent monitoring on due dates."""
        play_date = "20991219"
        target_id = "avengers-doomsday-ulsan-samsan"
        target = {
            "id": target_id, "enabled": True,
            "label": "어벤져스: 둠스데이",
            "theater_code": "0128", "theater_name": "CGV 울산삼산",
            "date_range": {"start": play_date, "end": play_date},
            "movie_aliases": ["어벤져스: 둠스데이"],
            "screen_keywords": [], "require_sale_open": True,
            "min_remaining_seats": 1,
            "scan_strategy": {
                "priority_range": {"start": "20991218", "end": "20991218"},
                "priority_interval_minutes": 5, "full_interval_minutes": 30,
            },
        }
        show = {
            "movie_code": "30009999", "movie_name": "어벤져스: 둠스데이",
            "theater_code": "0128", "theater_name": "CGV 울산삼산",
            "play_date": play_date, "start_time": "13:20",
            "schedule_id": "2099121901281", "screen": "IMAX",
            "total_seats": 300, "remaining_seats": 299,
        }
        future = (checker.datetime.now(checker.KST) +
                  checker.timedelta(hours=2)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path, state_path = root / "config.json", root / "state.json"
            runtime_path = root / "runtime_status.json"
            config_path.write_text(
                json.dumps({"targets": [target], "request": {"timeout_seconds": 15}}),
                encoding="utf-8",
            )
            state_path.write_text(json.dumps({
                "version": 2, "seen": {}, "fallback_seen": {},
                "public_api_guard": {
                    "version": 1, "failure_count": 1, "last_status": 502,
                    "backoff_until": future,
                },
            }), encoding="utf-8")
            snapshot = {"rows": [show], "snapshot_age_seconds": 600,
                        "source_age_seconds": 900}
            with (
                patch.object(checker, "CONFIG_PATH", config_path),
                patch.object(checker, "STATE_PATH", state_path),
                patch.object(checker, "RUNTIME_STATUS_PATH", runtime_path),
                patch.object(checker, "planned_dates", return_value=[play_date]),
                patch.object(checker, "_fetch_public_page", return_value={
                    "accepted": False, "status": 502,
                    "state_changed": False, "guard_state_changed": False,
                    "error": "simulated 502",
                }) as primary,
                patch.object(checker, "read_cinema_snapshot",
                             return_value=snapshot) as independent,
                patch.object(checker, "merge_emergency_seen_from_worker",
                             return_value=False),
                patch.object(checker, "send_discord_embeds",
                             side_effect=acknowledge_embeds) as send,
                patch.object(checker, "send_health_message", return_value=True),
                patch.object(checker, "CgvBrowser",
                             side_effect=AssertionError("No blocked CGV browser")),
            ):
                checker.run_checker()
                self.assertEqual(send.call_count, 1)
                self.assertEqual(independent.call_count, 1)
                self.assertEqual(primary.call_count, 1,
                                 "At most one probe per theater per scan")
                runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
                self.assertEqual(runtime["targets"][0]["detection_mode"],
                                 "independent_static")
                state = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(len(state["seen"][target_id]), 1)
                show["remaining_seats"] = 1
                checker.run_checker()
                self.assertEqual(send.call_count, 1, "No duplicate on seat change")
                self.assertEqual(primary.call_count, 2,
                                 "One 5xx recovery probe per due scan")
                # Under HTTP 429 we must respect the upstream cooldown.
                stored = json.loads(state_path.read_text(encoding="utf-8"))
                stored["public_api_guard"]["last_status"] = 429
                stored["public_api_guard"]["backoff_until"] = future
                state_path.write_text(json.dumps(stored), encoding="utf-8")
                checker.run_checker()
                self.assertEqual(primary.call_count, 2,
                                 "429 must not trigger a recovery probe")
                self.assertEqual(send.call_count, 1)


    def test_nonpriority_502_guard_probes_date_specific_primary_recovery(self):
        """A non-priority 200 missing the target must merge independent rows."""
        date = "20991219"
        target_id = "avengers-doomsday-ulsan-samsan"
        target = {
            "id": target_id, "enabled": True,
            "label": "어벤져스: 둠스데이",
            "theater_code": "0128", "theater_name": "CGV 울산삼산",
            "date_range": {"start": date, "end": date},
            "movie_aliases": ["어벤져스: 둠스데이"],
            "screen_keywords": [], "require_sale_open": True,
            "min_remaining_seats": 1,
            "scan_strategy": {
                "priority_range": {"start": "20991218", "end": "20991218"},
                "priority_interval_minutes": 5, "full_interval_minutes": 30,
            },
        }
        show = {
            "movie_code": "30009999", "movie_name": target["label"],
            "theater_code": "0128", "theater_name": target["theater_name"],
            "play_date": date, "start_time": "13:20",
            "schedule_id": "2099121901281",
            "total_seats": 300, "remaining_seats": 299,
        }
        unrelated = {**show, "movie_code": "30008888",
                     "movie_name": "Other Movie",
                     "schedule_id": "2099121901283", "start_time": "14:50"}
        response = {
            "accepted": True, "status": 200, "rows": [unrelated],
            "state": "nonempty_trusted", "state_changed": False,
            "guard_state_changed": False,
            "inspection": checker.public_inspect_rows([unrelated]),
        }
        future = (checker.datetime.now(checker.KST) +
                  checker.timedelta(hours=2)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path, state_path = root / "config.json", root / "state.json"
            runtime_path = root / "runtime_status.json"
            config_path.write_text(json.dumps({"targets": [target]}),
                                   encoding="utf-8")
            state_path.write_text(json.dumps({
                "version": 2, "seen": {}, "fallback_seen": {},
                "public_api_guard": {
                    "version": 1, "failure_count": 8, "last_status": 502,
                    "backoff_until": future,
                },
            }), encoding="utf-8")
            with (
                patch.object(checker, "CONFIG_PATH", config_path),
                patch.object(checker, "STATE_PATH", state_path),
                patch.object(checker, "RUNTIME_STATUS_PATH", runtime_path),
                patch.object(checker, "planned_dates", return_value=[date]),
                patch.object(checker, "_fetch_public_page",
                             return_value=response) as primary,
                patch.object(checker, "read_cinema_snapshot",
                             return_value={
                                 "rows": [show], "snapshot_age_seconds": 600,
                                 "source_age_seconds": 900,
                             }) as independent,
                patch.object(checker, "merge_emergency_seen_from_worker",
                             return_value=False),
                patch.object(checker, "send_discord_embeds",
                             side_effect=acknowledge_embeds) as send,
                patch.object(checker, "send_health_message", return_value=True),
                patch.object(checker, "CgvBrowser",
                             side_effect=AssertionError("No restricted browser")),
            ):
                checker.run_checker()
                self.assertEqual(primary.call_count, 1)
                self.assertEqual(send.call_count, 1)
                self.assertEqual(independent.call_count, 1)
                result = json.loads(runtime_path.read_text(encoding="utf-8"))
                self.assertEqual(result["targets"][0]["detection_mode"],
                                 "primary_independent_combined")
                state = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(len(state["seen"][target_id]), 1)


if __name__ == "__main__":
    unittest.main()

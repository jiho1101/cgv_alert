"""Disabled-by-default, first-party CGV source for the production checker.

Never publish or activate a new source without real, externally supported
authorization and a separately recorded live qualification. The normal
booking page initiates requests; no alternate transport or reloading.
"""
from datetime import datetime, timezone
import os

from cgv_first_party_publisher import CollectorError, canonicalize, collect_official_rows
from official_source_policy import inspect_policy
from verified_feed import FeedError, validate_packet

SOURCE_ID = "cgv-official-direct"


def settings_from_env(env=None):
    env = os.environ if env is None else env
    if env.get("CGV_OFFICIAL_DIRECT_ENABLED", "").strip() != "1":
        return None
    if env.get("CGV_OFFICIAL_AUTOMATION_AUTHORIZED", "").strip() != "1":
        return None
    permission = env.get("CGV_OFFICIAL_AUTHORIZATION_REFERENCE", "").strip()
    qualification = env.get("CGV_OFFICIAL_QUALIFICATION_ID", "").strip()
    if not permission or not qualification:
        return None
    return {"permission_reference": permission, "qualification_id": qualification}


class OfficialDirectSource:
    def __init__(self, settings, state, browser_factory, policy_check=None, collector=None, clock=None):
        self.settings = settings
        self.state = state
        self.browser_factory = browser_factory
        self.policy_check = policy_check or inspect_policy
        self.collector = collector or collect_official_rows
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.policy = None
        self.stopped = False
        self.guard_changed = False
        self.attempted_pages = 0

    def _hold(self, reason):
        self.stopped = True
        self.state["official_direct_guard"] = {
            "qualification_id": self.settings["qualification_id"],
            "reason": str(reason)[:160],
            "recorded_at": self.clock().isoformat(),
        }
        self.guard_changed = True
        return {"error": reason, "status": "official_source_held"}

    def fetch_page(self, target, day):
        prior = self.state.get("official_direct_guard") or {}
        if prior.get("qualification_id") == self.settings["qualification_id"]:
            self.stopped = True
            return {"error": "official source held pending new qualification",
                    "status": "official_source_held"}
        if self.stopped:
            return {"error": "official source stopped for this run", "status": "official_source_held"}
        if self.policy is None:
            self.policy = self.policy_check()
            if self.policy.get("status") != "public_policy_candidate_only":
                return self._hold("official access policy not verified or disallowed")
            # Extra constraints are never silently ignored: the current
            # implementation does not deliberately space multiple browser
            # page requests according to a site-specified delay.
            if self.policy.get("crawl_delay_seconds", 0):
                return self._hold("official crawl delay requires qualification")
        site = str(target["theater_code"])
        theater = target["theater_name"]
        began = self.clock()
        self.attempted_pages += 1
        try:
            rows = self.collector(self.browser_factory(), site, theater, day)
            if not isinstance(rows, list):
                raise CollectorError("official response is not a session list")
            if not rows:
                return {"status": "empty_unconfirmed", "rows": [], "error": "official date not established"}
            mapped = [canonicalize(row, site, day) for row in rows]
            published = self.clock()
            packet = {"schema_version": 1, "source_id": SOURCE_ID,
                      "authorization_reference": self.settings["permission_reference"],
                      "origin": "cgv_first_party", "theater_code": site,
                      "theater_name": theater, "observed_at": began.isoformat(),
                      "published_at": published.isoformat(),
                      "complete_dates": [day], "rows": mapped}
            # A separately live-qualified direct page does not need an extra
            # near-term sentinel request on every five-minute production tick.
            # All other identity, age, seat and explicit sale checks are unchanged.
            result = validate_packet(packet, site, published, SOURCE_ID,
                                     self.settings["permission_reference"],
                                     require_near_sentinel=False)
            return dict(result, status="official_direct_observed")
        except (CollectorError, FeedError, RuntimeError) as exc:
            # Do not log potentially sensitive browser exception strings,
            # retry the endpoint, or try a different access path.
            if isinstance(exc, CollectorError) and any(
                mark in str(exc) for mark in ("HTTP 401", "HTTP 403", "HTTP 429", "restricted")
            ):
                return self._hold("official page denied/restricted")
            if "접속을 제한" in str(exc):
                return self._hold("official browser access restricted")
            self.stopped = True
            return {"error": "official direct collection failed: " + type(exc).__name__,
                    "status": "official_source_unknown"}
        except Exception as exc:
            self.stopped = True
            return {"error": "official direct collector unavailable: " + type(exc).__name__,
                    "status": "official_source_unknown"}

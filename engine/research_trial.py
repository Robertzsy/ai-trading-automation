"""Single-run crossover for US closing research. Only the scheduler can assign arms."""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta
from math import isfinite

from engine.paths import runtime_dir
from engine.trading.sessions import close_time, exchange_time

logger = logging.getLogger(__name__)
CONTROL = "consensus-watch-v1"
TREATMENT = "roles-v2"
ARMS = (CONTROL, TREATMENT)


def settings(root):
    path = root / "validation" / "close-trial.json"
    if not path.is_file():
        return None
    value = json.loads(path.read_text(encoding="utf-8"))
    if value.get("enabled") is not True:
        return None
    start = date.fromisoformat(value["first_monday"])
    weeks, baseline = value["weeks"], value["baseline_tokens_per_symbol"]
    if (start.weekday() or type(weeks) is not int or not 2 <= weeks <= 12 or weeks % 2
            or not isfinite(baseline) or baseline <= 0):
        raise ValueError("Invalid closing study settings")
    return dict(start=start, end=start+timedelta(weeks=weeks), baseline=baseline, paths=value.get("paths") is True)


def plan(day, spec):
    if not spec or not spec["start"] <= day < spec["end"] or not close_time("us", day):
        return None
    week = (day - spec["start"]).days // 7
    # Opposite treatment for the same weekday in successive weeks. Holidays never move a slot.
    return dict(arm=TREATMENT if (week + day.weekday()) % 2 == 0 else CONTROL,
                version="close-crossover-1", day=str(day), week=week+1,
                start=str(spec["start"]), end_exclusive=str(spec["end"]), baseline=spec["baseline"])


def protocol(run):
    policy = run.get("research_policy") or {}
    if policy.get("plan_version"):
        revision = f"-r{policy['plan_revision']}" if policy.get("plan_revision") else ""
        return policy["plan_version"] + revision + ("-examples" if policy.get("plan_examples", True) else "-plain")
    return run.get("research_study") or "regular"


def sample(run):
    info = run["close_trial"]
    n = len(run.get("symbols") or [])
    version = protocol(run)
    filtered = {d["symbol"] for d in run.get("decisions") or [] if d.get("screening",{}).get("passed") is False}
    if version.startswith("opportunity-v4-"):
        n -= len(filtered.intersection(run.get("symbols") or []))
    tokens = ((run.get("model_usage") or {}).get("totals") or {}).get("total_tokens") or 0
    return dict(day=info["day"], arm=info["arm"], protocol=version, cycle=run["cycle_id"], status=run["status"],
                retry=bool(run.get("automatic_retry")), symbols=n, tokens=tokens,
                unit=tokens/n if n and tokens else None,
                incident=bool(run.get("decision_fingerprint") or run.get("submit") or
                              (run.get("execution") or {}).get("fills") or run.get("audit_file")))


def trial_runs(root, spec):
    if not spec:
        return
    for p in sorted((root/"analysis_runs").glob("????????T????-us-close.json")):
        if p.name[:8] < spec["start"].strftime("%Y%m%d"):
            continue
        run = json.loads(p.read_text(encoding="utf-8"))
        meta = run.get("close_trial")
        if not meta or meta.get("start") != str(spec["start"]):
            continue
        if (meta != plan(date.fromisoformat(meta["day"]), spec)
                or run.get("research_study") != meta["arm"] or not run.get("scheduled_slot")):
            raise ValueError("Mismatched trial metadata")
        yield run


def guard(samples, spec):
    """Persistent stop within this window. Never compensate for missing or expensive days."""
    seen = set()
    costly = failures = 0
    for s in sorted(samples, key=lambda x: x["day"]):
        if s["incident"] or s["day"] in seen:
            return "isolation_or_duplicate"
        seen.add(s["day"])
        if s["status"] == "running":
            continue
        failures = failures + 1 if s["status"] != "completed" or (s["symbols"] and not s["unit"]) else 0
        costly = costly + 1 if s["unit"] and s["unit"] > 1.10 * spec["baseline"] else 0
        if failures >= 2:
            return "consecutive_failures_or_unknown_cost"
        if costly >= 3:
            return "three_expensive_close_days"
    return None


def assign(market, kind, context, mode):
    if (market != "us" or kind != "close" or mode != "paper" or context.get("label") != "close"
            or context.get("catch_up") or context.get("trigger","scheduled") != "scheduled"):
        return None
    scheduled, now = context.get("scheduled_at"), context.get("now")
    if not all(isinstance(t, datetime) and t.tzinfo for t in (scheduled, now)):
        return None
    local = exchange_time("us", scheduled)
    day = local.date()
    closing = close_time("us", day)
    if not closing or exchange_time("us", now).date() != day:
        return None
    anchor = datetime.combine(day, datetime.strptime(closing, "%H:%M").time(), local.tzinfo)
    if local != anchor + timedelta(minutes=10) or not 0 <= (now-scheduled).total_seconds() < 1800:
        return None
    root = runtime_dir()
    spec = settings(root)
    info = plan(day, spec)
    if not info:
        return None
    samples = [sample(run) for run in trial_runs(root, spec)]
    if any(s["day"] == str(day) for s in samples):
        raise RuntimeError("Closing trial already assigned for this session")
    reason = guard(samples, spec)
    if reason:
        logger.warning("Closing study paused: %s", reason)
        return None
    return info

"""Regular-session clock shared by server scheduling, risk and paper fills."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from engine.trading.exchange_days import CALENDARS


def exchange_time(market, now):
    if now.tzinfo is None:
        raise ValueError("Exchange clock requires a timezone")
    return now.astimezone(ZoneInfo("America/New_York" if market == "us" else "Asia/Shanghai"))


def close_time(market, day):
    calendar = CALENDARS.get("cn" if market == "etf" else market)
    key = day.isoformat()
    if not calendar or day.weekday() >= 5 or not calendar["start"] <= key <= calendar["end"]:
        return None
    return calendar["exceptions"].get(key, calendar["regular"])


def in_session(market, now):
    local = exchange_time(market, now)
    close = close_time(market, local.date())
    clock = local.strftime("%H:%M")
    if not close or not "09:30" <= clock < close:
        return False
    return market == "us" or not ("12:00" if market == "hk" else "11:30") <= clock < "13:00"


def quote_fresh(market, stamp, now):
    local = exchange_time(market, now)
    raw = str(stamp or "").strip()
    try:
        when = datetime.strptime(raw, "%Y%m%d%H%M%S") if raw.isdigit() else datetime.fromisoformat(raw)
    except ValueError:
        return False
    when = when.replace(tzinfo=local.tzinfo) if when.tzinfo is None else when.astimezone(local.tzinfo)
    return (in_session(market, local) and in_session(market, when) and
            -30 <= (local - when).total_seconds() <= 300)


def scheduled_slot(market, configured, now):
    """US opening and closing rounds follow New York. Other slots stay in Beijing."""
    local = exchange_time(market, now)
    close = close_time(market, local.date())
    if not close:
        return None
    if market == "us" and configured in ("21:35", "04:10"):
        hour, minute = map(int, ("09:35" if configured == "21:35" else close).split(":"))
        slot = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if configured == "04:10":
            slot += timedelta(minutes=10)
        return slot.astimezone(now.tzinfo)
    hour, minute = map(int, configured.split(":"))
    slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if market == "us" and configured in ("23:30", "01:30") and not in_session(market, slot):
        return None
    return slot

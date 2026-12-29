"""Independent paper-only stop checks. No agent or model dependency."""
import json
import logging
from datetime import datetime, timedelta

from engine.atomic_write import write_text_atomic
from engine.config import cfg
from engine.investment.mandate import effective_configs, get_mandate
from engine.paths import runtime_dir
from engine.portfolio import account as account_store
from engine.trading import control
from engine.trading.broker import execute_orders
from engine.trading.decision_execution import _fetch_prices, _now
from engine.trading.risk import build_orders
from engine.trading.sessions import exchange_time, in_session

logger = logging.getLogger("ai-trading-automation.protection")


def execution_allowed(market, automatic=True):
    cfg.reload_if_changed()
    state = control.load_state()
    if state.get("kill_switch") or cfg.trading.get("mode", "paper") != "paper":
        return False
    auto = cfg.autonomous
    return not automatic or (market in cfg.enabled_markets and not state.get("paused") and
                             auto.get("enabled") is True and auto.get("auto_execute") is True and
                             auto.get("operation_mode", "automatic") == "automatic" and
                             cfg.schedule.get("auto_rounds_enabled", True) is True)


def check_market(market, now):
    if not execution_allowed(market):
        return {"status": "disabled"}
    if not in_session(market, now):
        return {"status": "closed"}
    account = account_store.account(market)
    symbols = [h["code"] for h in account.get("holdings", []) if h.get("code")]
    if not symbols:
        return {"status": "empty"}
    times = {}
    prices, errors, names = _fetch_prices(symbols, market=market, timestamps=times)
    result = dict(quote_times=times, errors=errors, positions=len(symbols), valid_quotes=len(prices))
    if not prices:
        return dict(result, status="no_fresh_quotes")
    auto, trading, config = effective_configs(cfg.autonomous, cfg.trading, cfg.market_config(market), get_mandate())
    risk = build_orders([], account=account, prices=prices, allowed_symbols=symbols, market_config=config,
                        autonomous_config=auto, trading_config=trading, now=exchange_time(market, now))
    orders = risk["orders"]
    if any(row["side"] != "SELL" or not row.get("protection_stage") for row in orders):
        raise RuntimeError("Non-protective order in protective check")
    key = f"protect-{market}-{int(now.timestamp()) // 300}" if orders else ""
    # Update running highs even on checks without a fill. The broker checks the
    # live account under its portfolio lock and refuses stale orders.
    receipt = execute_orders(market, orders, market_config=config, trading_mode="paper",
                             now=now, expected_account=account, mark_prices=prices, security_names=names,
                             equity_snapshot=None if errors else risk.get("equity"), automatic=True,
                             quote_times=times, idempotency_key=key, decision_fingerprint=key)
    return dict(result, status="partial" if errors else "checked",
                rejected=risk.get("rejected", []) + receipt["rejected"], fills=receipt["fills"])


def protection_gap(market, now, path=None):
    """Suppress increases only. Allow two regular-session ticks to start the monitor."""
    if not in_session(market, now) or not in_session(market, now - timedelta(minutes=10)):
        return False
    path = path or runtime_dir() / "trading" / "protection" / f"latest-{market}.json"
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
        checked = datetime.fromisoformat(row["checked_at"])
        return (row.get("market") != market or row.get("status") not in ("empty", "checked")
                or not in_session(market, checked) or not 0 <= (now - checked).total_seconds() <= 600)
    except (OSError, KeyError, ValueError, TypeError):
        return True


def monitor():
    cfg.reload_if_changed()
    now = _now()
    folder = runtime_dir() / "trading" / "protection"
    folder.mkdir(parents=True, exist_ok=True)
    for market in set(cfg.enabled_markets).intersection({"cn", "hk", "us", "etf"}):
        try:
            result = check_market(market, now)
        except Exception as error:
            logger.exception("Paper check failed for %s", market)
            result = dict(status="error", reason=type(error).__name__)
        record = json.dumps(dict(result, market=market, checked_at=now.isoformat(timespec="seconds")),
                            ensure_ascii=False, default=str)
        write_text_atomic(folder / f"latest-{market}.json", record)
        with (folder / f"{now:%Y%m}-{market}.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(record + "\n")

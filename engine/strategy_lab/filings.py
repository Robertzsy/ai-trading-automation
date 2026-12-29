"""Normalize research-only disclosures, never infer an announcement from a cash flow."""
from __future__ import annotations

from datetime import date, datetime
from math import isfinite
import re
from xml.etree import ElementTree


def number(value):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if isfinite(result) and not isinstance(value, bool) else None


def purchases(rows):
    """Form 4 Table I only. A joint filing can name multiple owners for one line."""
    found = {}
    for r in rows:
        if (r.get("form") != "4" or r.get("table") != "I" or r.get("code") != "P"
                or r.get("side") != "A" or not r.get("source") or not r.get("symbol")
                or not r.get("accession") or not r.get("line") or not r.get("owners")):
            continue
        try:
            accepted = datetime.fromisoformat(r["accepted"])
            trade = date.fromisoformat(r["transaction"])
        except (KeyError, TypeError, ValueError):
            continue
        if accepted.tzinfo is None or trade > accepted.date():
            continue
        qty, price = number(r.get("shares")), number(r.get("price"))
        if not qty or not price or min(qty, price) <= 0:
            continue
        key = r["accession"], str(r["line"])
        if key in found:
            if any(found[key][k] != r[k] for k in ("symbol", "transaction", "shares", "price")):
                raise ValueError("inconsistent Form 4 line")
            found[key]["owners"] = sorted(set(found[key]["owners"]) | set(r["owners"]))
        else:
            found[key] = dict(r, disclosed=accepted.date().isoformat(),
                              estimated_usd=round(price * qty, 2))
    return list(found.values())


def parse_form4(xml, *, accession, accepted, source):
    """Read an EDGAR ownershipDocument and the acceptance timestamp from its index."""
    root = ElementTree.fromstring(xml)
    for node in root.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    owners = [o.text for o in root.findall("./reportingOwner/reportingOwnerId/rptOwnerName")
              if o.text]
    return purchases(dict(
        form=root.findtext("documentType"), table="I", owners=owners,
        symbol=root.findtext("issuer/issuerTradingSymbol"), line=i, source=source,
        accession=accession, accepted=accepted, transaction=t.findtext("transactionDate/value"),
        security=t.findtext("securityTitle/value"), direct=t.findtext("ownershipNature/directOrIndirectOwnership/value"),
        code=t.findtext("transactionCoding/transactionCode"),
        side=t.findtext("transactionAmounts/transactionAcquiredDisposedCode/value"),
        price=number(t.findtext("transactionAmounts/transactionPricePerShare/value")),
        shares=number(t.findtext("transactionAmounts/transactionShares/value")),
    ) for i, t in enumerate(root.findall("./nonDerivativeTable/nonDerivativeTransaction"), 1))


def quarters(symbol, indicators, flows, balances):
    """Eastmoney single-quarter indicators, cash flows and point-in-time balances.

    NOTICE_DATE may be the date of a revision. Preserve it even if it is a year late.
    Supplemental tables have no separate release timestamp. These snapshots are
    suitable for exploratory studies, not a certified historical data feed.
    """
    def matches(r):
        return r.get("SECURITY_CODE") == symbol and r.get("CURRENCY_ABBR", "USD") == "USD"

    cash = {(r["REPORT_DATE"], r["REPORT"], r["STD_ITEM_CODE"]): number(r["AMOUNT"])
            for r in flows if matches(r) and re.fullmatch(r"\d{4}/Q[1-4]", r["REPORT"])}
    assets = {r["REPORT_DATE"]: number(r["AMOUNT"]) for r in balances
              if matches(r) and r["STD_ITEM_CODE"] == "004005999"}
    result = []
    for r in indicators:
        if (not matches(r) or r.get("DATE_TYPE_CODE") not in ("003", "006", "007", "008")
                or not r.get("NOTICE_DATE") or not r.get("START_DATE") or not r.get("REPORT_DATE")):
            continue
        period = r["REPORT_TYPE"]
        if not re.fullmatch(r"\d{4}/Q[1-4]", period):
            continue
        at = r["REPORT_DATE"]
        end, start, notice = at[:10], r["START_DATE"][:10], r["NOTICE_DATE"][:10]
        if not (70 <= (date.fromisoformat(end) - date.fromisoformat(start)).days <= 110
                and date.fromisoformat(end) <= date.fromisoformat(notice)):
            continue
        outflow = cash.get((at, period, "007002"))
        result.append(dict(
            start=start, end=end, disclosed=notice, period=period, symbol=symbol,
            source=f"https://emweb.eastmoney.com/PC_USF10/pages/index.html?code={symbol}&type=web#/cwfx",
            revenue=number(r.get("OPERATE_INCOME")), gross=number(r.get("GROSS_PROFIT")),
            income=number(r.get("PARENT_HOLDER_NETPROFIT")), eps=number(r.get("DILUTED_EPS")),
            leverage=number(r.get("DEBT_ASSET_RATIO")), assets=assets.get(at),
            cfo=cash.get((at, period, "003999")),
            repurchase_cash_usd=-outflow if outflow is not None and outflow <= 0 else None,
        ))
    return sorted(result, key=lambda x: (x["end"], x["disclosed"]))

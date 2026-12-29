"""Build a reproducible snapshot from local caches; never contacts EDGAR or a broker.

Expected per symbol: prices/SYM.json (industry, source, bars), optional nominal/SYM.json
(unadjusted closes), em/SYM-{main,cash,balance}.json (Eastmoney records). The US
common equity universe and issuer identity must be supplied in universe.json. Optional
form4-input.json contains Table I observations or form4-index.json lists local SEC XML
files with source, accession and offset-aware EDGAR acceptance timestamps.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .filings import parse_form4, purchases, quarters


def prepare(cache):
    cache = Path(cache).resolve()

    def read(name, default=None):
        path = (cache / name).resolve()
        if not path.is_relative_to(cache):
            raise ValueError("cache path outside root")
        if not path.exists() and default is not None:
            return default
        return json.loads(path.read_text(encoding="utf-8-sig"))

    universe = read("universe.json")
    stocks = {}
    for symbol, meta in universe["stocks"].items():
        if meta["market"] != "US" or meta["kind"] != "stock":
            continue
        price = read(f"prices/{symbol}.json")
        indicators, flows, assets = [read(f"em/{symbol}-{k}.json", []) for k in ("main", "cash", "balance")]
        stocks[symbol] = dict(price, **meta)
        stocks[symbol].update(quarters=quarters(symbol, indicators, flows, assets),
                              nominal=read(f"nominal/{symbol}.json", {}),
                              events=read(f"events/{symbol}.json", []), insiders=[])
    transactions = read("form4-input.json", [])
    for r in read("form4-index.json", []):
        path = (cache / r["file"]).resolve()
        if not path.is_relative_to(cache):
            raise ValueError("XML path outside root")
        transactions.extend(parse_form4(path.read_bytes(), source=r["source"],
                            accession=r["accession"], accepted=r["accepted"]))
    for t in purchases(transactions):
        if t["symbol"] in stocks:
            stocks[t["symbol"]]["insiders"].append(t)
    return dict(stocks=stocks, sessions=universe["sessions"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = prepare(args.cache)
    with args.output.open("x", encoding="utf-8") as file:
        json.dump(result, file, ensure_ascii=False, allow_nan=False)

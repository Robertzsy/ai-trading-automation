"""Offline replay. See tests/test_strategy_lab.py for the input contract."""
import argparse
import json
from pathlib import Path

from .replay import run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="JSON with sessions and stocks")
    parser.add_argument("--output", required=True, type=Path, help="new directory for simulation artifacts")
    parser.add_argument("--start", required=True, help="first signal day YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="last mark YYYY-MM-DD")
    parser.add_argument("--slippage", type=float, default=.001, help="per side, as fraction")
    args = parser.parse_args()
    if args.output.exists() and any(args.output.iterdir()):
        parser.error("choose an empty output directory")
    data = json.loads(args.input.read_text(encoding="utf-8"))
    summary = run(data, args.output, args.start, args.end, args.slippage)
    print(summary["counts"])
    for k, v in summary["metrics"].items():
        print(f"{k:10s} net {v['net']:+.2%} drawdown {v['max_drawdown']:.2%} "
              f"exposure {v['exposure']:.2%} exits {v['closed']} slippage {v['slippage']:.2f}")


if __name__ == "__main__":
    main()

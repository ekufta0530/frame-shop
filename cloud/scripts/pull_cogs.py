"""Pull cost of goods for a range of Lifesaver Cloud invoices (see lifesaver/cogs.py).

Writes one JSON line per work order (with its components) and prints a summary.
Read-only: it prices work orders, it never saves them.

    export LIFESAVER_USERNAME=... LIFESAVER_PASSWORD=...
    python cloud/scripts/pull_cogs.py --from 1260 --to 1275 --out cogs.jsonl
"""

import argparse
import json
import logging
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from lifesaver.client import LifesaverClient  # noqa: E402
from lifesaver.cogs import CogsPuller  # noqa: E402
from lifesaver.config import Settings  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="start", type=int, required=True)
    ap.add_argument("--to", dest="end", type=int, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--delay", type=float, default=0.5, help="seconds between invoices")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    client = LifesaverClient(Settings())
    puller = CogsPuller(client)
    n_wo = n_err = n_match = 0
    try:
        with open(args.out, "w") as f:
            for num in range(args.start, args.end + 1):
                try:
                    rows = puller.invoice_costs(num)
                except Exception as e:  # one bad invoice doesn't stop the run
                    logging.warning("invoice %s failed: %s", num, e)
                    continue
                for wo in rows:
                    f.write(json.dumps(wo.to_dict()) + "\n")
                    n_wo += 1
                    n_err += bool(wo.error)
                    n_match += wo.pricing_matches
                    print(f"inv {num:>5} wo {wo.work_order_number!s:>5} void={wo.voided!s:5} "
                          f"saved {wo.saved_subtotal:>8.2f} priced {wo.priced_subtotal or 0:>8.2f} "
                          f"cost {wo.cost:>8.2f} {'' if wo.pricing_matches else 'MISMATCH'} {wo.error or ''}")
                time.sleep(args.delay)
    finally:
        client.logout()
    print(f"\n{n_wo} work orders, {n_match} with unchanged pricing, {n_err} errors -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

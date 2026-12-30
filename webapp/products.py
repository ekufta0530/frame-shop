"""Product performance: sales, cost and margin per item (moulding, mat, glazing, ...) per store.

Each store's rows come from its reports DB, in one shape whatever the tier, so the page can facet
by store on the client:

- **on-prem**: ``comp_facts`` (one row per component on a work order, from the POS database).
- **cloud**: the cost-of-goods tables the warehouse fills nightly (cloud/lifesaver/cogs.py):
  ``work_order_cost_components`` joined to ``wo_facts`` for date, status and the test-order filter.
  The pricing engine prices against today's catalog, so an order whose pricing has moved since the
  sale has its component prices and costs scaled by saved/priced (``est_*_at_sale``); orders with
  items no longer in the catalog keep their sales but give no cost.

Only moulding, mat, fillet and fabric carry a real cost in LifeSaver (glazing, mounting and
services record their price as "cost"), so ``cost`` / ``cost_sales`` cover those kinds alone:
margin % is (cost_sales - cost) / cost_sales. Voided work orders are left out.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

MATERIAL = ("Moulding", "Mat", "Fillet", "Fabric")

_ON_PREM_ITEMS = """
SELECT comp_kind AS kind, comp_name AS name, MAX(comp_vendor) AS vendor,
  COUNT(*) AS uses, COUNT(DISTINCT wo_no) AS jobs, ROUND(SUM(comp_feet), 1) AS feet,
  ROUND(SUM(comp_net_price), 2) AS sales,
  ROUND(SUM(CASE WHEN comp_cost > 0 THEN comp_net_price END), 2) AS cost_sales,
  ROUND(SUM(CASE WHEN comp_cost > 0 THEN comp_cost END), 2) AS cost,
  MIN(order_date) AS first, MAX(order_date) AS last
FROM comp_facts
WHERE status != 'Void' AND order_date >= ? AND order_date <= ? AND coalesce(comp_name, '') != ''
GROUP BY comp_kind, comp_name
"""

_ON_PREM_MONTHLY = """
SELECT substr(order_date, 1, 7) AS month, comp_kind AS kind,
  ROUND(SUM(comp_net_price), 2) AS sales,
  ROUND(SUM(CASE WHEN comp_cost > 0 THEN comp_net_price END), 2) AS cost_sales,
  ROUND(SUM(CASE WHEN comp_cost > 0 THEN comp_cost END), 2) AS cost
FROM comp_facts
WHERE status != 'Void' AND order_date >= ? AND order_date <= ?
GROUP BY 1, 2
"""

# f: scales today's price back to the sale (1 when pricing is unchanged or can't be compared)
_CLOUD_BASE = """
WITH k AS (
  SELECT CASE p.kind WHEN 'moulding' THEN 'Moulding' WHEN 'mat' THEN 'Mat' WHEN 'fillet' THEN 'Fillet'
           WHEN 'fabric' THEN 'Fabric' WHEN 'glazing' THEN 'Glazing' ELSE 'Mounting & services' END AS kind,
    p.name, p.cost, p.retail, c.complete, w.wo_no, w.order_date,
    CASE WHEN c.complete AND NOT c.pricing_matches AND c.priced_subtotal > 0
         THEN 1.0 * c.saved_subtotal / c.priced_subtotal ELSE 1.0 END AS f
  FROM work_order_cost_components p
  JOIN work_order_costs c USING (invoice_number, line_item_number)
  JOIN wo_facts w ON w.wo_no = c.work_order_number
  WHERE c.voided = 0 AND w.status != 'Void' AND w.order_date >= ? AND w.order_date <= ?
    AND coalesce(p.name, '') != ''
)
"""
_REAL = f"kind IN ({', '.join(repr(k) for k in MATERIAL)}) AND complete AND cost > 0"

_CLOUD_ITEMS = _CLOUD_BASE + f"""
SELECT kind, name, NULL AS vendor, COUNT(*) AS uses, COUNT(DISTINCT wo_no) AS jobs, NULL AS feet,
  ROUND(SUM(retail * f), 2) AS sales,
  ROUND(SUM(CASE WHEN {_REAL} THEN retail * f END), 2) AS cost_sales,
  ROUND(SUM(CASE WHEN {_REAL} THEN cost * f END), 2) AS cost,
  MIN(order_date) AS first, MAX(order_date) AS last
FROM k GROUP BY kind, name
"""

_CLOUD_MONTHLY = _CLOUD_BASE + f"""
SELECT substr(order_date, 1, 7) AS month, kind,
  ROUND(SUM(retail * f), 2) AS sales,
  ROUND(SUM(CASE WHEN {_REAL} THEN retail * f END), 2) AS cost_sales,
  ROUND(SUM(CASE WHEN {_REAL} THEN cost * f END), 2) AS cost
FROM k GROUP BY 1, 2
"""

ITEM_COLS = ("kind", "name", "vendor", "uses", "jobs", "feet", "sales", "cost_sales", "cost", "first", "last")
MONTH_COLS = ("month", "kind", "sales", "cost_sales", "cost")


def _rows(con: sqlite3.Connection, sql: str, params: tuple, cols: tuple[str, ...]) -> list[dict]:
    return [dict(zip(cols, r)) for r in con.execute(sql, params)]


def store_products(reports_path: Path, on_prem: bool, date_from: str, date_to: str) -> dict:
    """One store's item and monthly rows. ``has_costs`` is False for a cloud store whose cost of
    goods hasn't been captured yet (the tables are missing or empty)."""
    con = sqlite3.connect(f"file:{reports_path}?mode=ro", uri=True)
    try:
        params = (date_from, date_to)
        if on_prem:
            return {"has_costs": True,
                    "items": _rows(con, _ON_PREM_ITEMS, params, ITEM_COLS),
                    "monthly": _rows(con, _ON_PREM_MONTHLY, params, MONTH_COLS)}
        have = con.execute("SELECT count(*) FROM sqlite_master WHERE name = 'work_order_cost_components'").fetchone()[0]
        if not have or not con.execute("SELECT 1 FROM work_order_costs LIMIT 1").fetchone():
            return {"has_costs": False, "items": [], "monthly": []}
        return {"has_costs": True,
                "items": _rows(con, _CLOUD_ITEMS, params, ITEM_COLS),
                "monthly": _rows(con, _CLOUD_MONTHLY, params, MONTH_COLS)}
    finally:
        con.close()

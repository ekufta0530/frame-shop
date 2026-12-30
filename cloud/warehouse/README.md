# cloud/warehouse — main store's KPI ingest (Phase 3)

Accumulates the Work Order List history (pulled from lsscloud.com) into a local
SQLite warehouse and computes the five retention KPIs. Design and rationale:
[`../../docs/kpi-design.md`](../../docs/kpi-design.md).

The raw, line-item and identity layers live here; the visit/KPI layers and the
math behind them are shared with every store and live in [`../../core/`](../../core/).

## Layers

```
raw files (warehouse_raw/*.csv.gz)   every pull, verbatim, immutable — the backup
  -> line_items                      deduped current truth, upserted on a stable key
       + line_item_history           append-only record of every changed field
  -> customers / customer_aliases    resolved identities (exact + normalized match)
  -> visits / customer_lifecycle     "a purchase == a customer on a date"
  -> kpi_monthly                     one row per (metric, month, calc_version)

cost_invoices / work_order_costs     cost of goods per work order (+ _components), see below
```

Everything in `identity.py` here and `core/visits.py`, `core/kpis.py` is a pure
function. `store.py` (`CloudWarehouse`, extending `core.store.Warehouse`) adds the
first three layers; the rest come from the core class.

## CLI

```
python -m cloud.warehouse.job status                 # counts + coverage + checkpoint
python -m cloud.warehouse.job backfill                # full history, month by month, resumable
python -m cloud.warehouse.job backfill --from 2023-01 --to 2023-06
python -m cloud.warehouse.job backfill --restart      # ignore the resume checkpoint
python -m cloud.warehouse.job sync                    # routine trailing-window pull + refresh
python -m cloud.warehouse.job resolve                 # re-run identity resolution only
python -m cloud.warehouse.job rebuild                 # rebuild visits + lifecycle only
python -m cloud.warehouse.job snapshot --all          # (re)compute every KPI month
python -m cloud.warehouse.job snapshot --month 2026-08
python -m cloud.warehouse.job kpis --metric first_to_second_rate
python -m cloud.warehouse.job review                  # aliases flagged for a human (none yet)
python -m cloud.warehouse.job costs                   # cost of goods for new / edited invoices
python -m cloud.warehouse.job costs --status          # what has been captured
```

`backfill`, `sync` and `costs` hit lsscloud.com and hold the single shared LifeSaver
session — do not run them while the MCP server might also be pulling.

Config is env vars (see `../../.env.example`), all optional.

## Cost of goods (`costs`)

Lifesaver Cloud keeps no cost on a saved order and has no cost report. The order screen gets
cost from its pricing engine (`/Ticket/UpdateTicket/`, price-only, never saves), and so does
`cloud/lifesaver/cogs.py`: per invoice it looks up the internal id, fetches the work orders and
prices each one, giving cost and retail per component (moulding, mat, glazing, mounting, ...).

The engine prices against the catalog **as it is today**, so:

- An invoice is priced once and its cost frozen. The nightly run (refresh.yml) prices invoices
  new in `line_items`; one whose line items changed is looked up again and re-priced only if
  Lifesaver's revision number moved. The first run is the backfill.
- `pricing_matches` = the engine's subtotal equals the one saved on the order: catalog unchanged
  since the sale, cost exact. True for orders captured within days of the sale.
- Older orders price higher than they sold for. `est_cost_at_sale` scales today's cost by
  saved/priced (assumes a steady markup).
- `complete = 0`: some items have left the vendor catalog (`missing`), so their cost is unknown and
  `cost` is partial; `est_cost_at_sale` is NULL. Common in the store's first months.
- **COGS = `material_cost`** (moulding, mat, fillet, fabric). Those come back with the vendor
  cost. Glazing, mounting and services (foam, spacers, labor, ...) come back with "cost" equal to
  their undiscounted price -- the store keeps no cost for them -- so they are in `cost` but not in
  `material_cost`. Each component's `kind` says which it is. Same limit as the on-prem data.
- Lines that are not framing orders (art, ready-made, gift cards) are not priced.

## First run

```
export LIFESAVER_USERNAME=... LIFESAVER_PASSWORD=...
python -m cloud.warehouse.job backfill        # takes a while: ~36 pulls, 3s apart
python -m cloud.warehouse.job kpis            # eyeball against the baselines
sqlite3 warehouse.db 'SELECT DISTINCT current_status FROM line_items'   # sanity-check the status filter
```

Then back up: copy `warehouse.db` and sync `warehouse_raw/` to a versioned GCS
bucket.

## Metrics (`core/kpis.py`)

| metric | meaning |
|---|---|
| `first_to_second_rate` | of the first-visit cohort that matured 12 months before the report month, the share who came back within 365 days |
| `repeat_revenue_share` | revenue from non-first visits ÷ total revenue, trailing 12 months |
| `median_days_to_second` | median gap first→second visit, for that cohort's returners |
| `active_customers_ttm` | distinct customers with a visit in the trailing 12 months |
| `reactivation_rate` | of customers 12+ months lapsed at the month's start, the share who bought that month |

Bump `CALC_VERSION` in `core/models.py` when a definition changes — old and new series
then coexist in `kpi_monthly` instead of overwriting.

## Tests

`../../tests/cloud/test_warehouse_*.py` (and `../../tests/core/` for the shared math) — offline, no network, no GCP. Run with the rest:
`.venv/bin/python -m pytest -q`.

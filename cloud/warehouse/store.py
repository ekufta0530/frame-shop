"""The cloud ingest's warehouse: the core tables plus the raw layers behind them.

The Work Order List report arrives as line items keyed by customer *name*, so
this source keeps three layers the core doesn't need:

  raw_pulls / warehouse_raw/  -- every pull, verbatim (rebuild everything from here)
  line_items (+ history)      -- deduped current truth, upserted on a stable key
  customers / aliases         -- resolved identities (exact + normalised match)

``visits`` and the KPI tables come from ``core.store.Warehouse``.
"""

from __future__ import annotations

import gzip
import hashlib
import uuid
from collections.abc import Iterator, Sequence
from datetime import date
from pathlib import Path

from cloud.lifesaver.models import WorkOrder
from core.store import Warehouse, _date, _iso, _now
from core.visits import LineForVisit

from .identity import AliasRow, CustomerRow, ResolutionResult, SeenName
from .models import RawPull, UpsertCounts, content_hash, natural_key

_CLOUD_SCHEMA = """

CREATE TABLE IF NOT EXISTS raw_pulls (
    pull_id      TEXT PRIMARY KEY,
    pulled_at    TEXT NOT NULL,
    range_start  TEXT NOT NULL,
    range_end    TEXT NOT NULL,
    row_count    INTEGER NOT NULL,
    raw_sha256   TEXT NOT NULL,
    raw_filename TEXT
);

CREATE TABLE IF NOT EXISTS line_items (
    work_order_id     INTEGER NOT NULL,
    line_item_number  INTEGER NOT NULL,
    invoice_number    INTEGER,
    work_order_number TEXT,
    customer_raw      TEXT NOT NULL,
    customer_id       TEXT,
    description       TEXT,
    current_status    TEXT,
    retail            REAL,
    discount          REAL,
    order_date        TEXT,
    date_due          TEXT,
    content_hash      TEXT NOT NULL,
    first_seen_at     TEXT NOT NULL,
    last_seen_at      TEXT NOT NULL,
    last_changed_at   TEXT NOT NULL,
    first_pull_id     TEXT NOT NULL,
    last_pull_id      TEXT NOT NULL,
    PRIMARY KEY (work_order_id, line_item_number)
);
CREATE INDEX IF NOT EXISTS ix_line_items_customer_raw ON line_items(customer_raw);
CREATE INDEX IF NOT EXISTS ix_line_items_customer_id ON line_items(customer_id);
CREATE INDEX IF NOT EXISTS ix_line_items_order_date ON line_items(order_date);

CREATE TABLE IF NOT EXISTS line_item_history (
    work_order_id     INTEGER NOT NULL,
    line_item_number  INTEGER NOT NULL,
    observed_at       TEXT NOT NULL,
    pull_id           TEXT NOT NULL,
    content_hash      TEXT NOT NULL,
    invoice_number    INTEGER,
    work_order_number TEXT,
    customer_raw      TEXT,
    description       TEXT,
    current_status    TEXT,
    retail            REAL,
    discount          REAL,
    order_date        TEXT,
    date_due          TEXT,
    PRIMARY KEY (work_order_id, line_item_number, observed_at)
);

CREATE TABLE IF NOT EXISTS customers (
    customer_id     TEXT PRIMARY KEY,
    display_name    TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    is_commercial   INTEGER NOT NULL DEFAULT 0,
    first_seen_at   TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_customers_normalized ON customers(normalized_name);

CREATE TABLE IF NOT EXISTS customer_aliases (
    customer_raw    TEXT PRIMARY KEY,
    normalized_name TEXT NOT NULL,
    customer_id     TEXT NOT NULL,
    match_method    TEXT NOT NULL,
    match_score     REAL,
    needs_review    INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,
    reviewed_at     TEXT,
    reviewed_by     TEXT
);
CREATE INDEX IF NOT EXISTS ix_aliases_customer_id ON customer_aliases(customer_id);

-- Cost of goods (cloud/lifesaver/cogs.py). Lifesaver Cloud stores no cost, so each work order is
-- priced by the ticket's pricing engine against the catalog as it stands when we ask. An invoice
-- is priced once and then frozen; it is priced again only when Lifesaver's revision number moves.
CREATE TABLE IF NOT EXISTS cost_invoices (
    invoice_number  INTEGER PRIMARY KEY,
    invoice_id      INTEGER,              -- Lifesaver's internal id
    revision_number INTEGER,
    voided          INTEGER NOT NULL DEFAULT 0,
    work_orders     INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL,        -- ok | error | not_found
    error           TEXT,
    priced_at       TEXT,                 -- when its costs were last captured
    checked_at      TEXT NOT NULL         -- when we last looked at it
);

CREATE TABLE IF NOT EXISTS work_order_costs (
    invoice_number    INTEGER NOT NULL,
    line_item_number  INTEGER NOT NULL,   -- the line on the invoice
    work_order_number INTEGER,            -- = line_items.work_order_id
    description       TEXT,
    voided            INTEGER NOT NULL DEFAULT 0,
    saved_subtotal    REAL,               -- after discount, before tax, as saved on the order
    priced_subtotal   REAL,               -- what the pricing engine charged when we asked
    pricing_matches   INTEGER NOT NULL,   -- 1: catalog unchanged since the sale, cost is exact
    material_cost     REAL NOT NULL,      -- moulding + mat + fillet + fabric: the real cost (COGS)
    cost              REAL NOT NULL,      -- all components; glazing/services "cost" = their price
    complete          INTEGER NOT NULL,   -- 0: some items have left the catalog (see missing)
    missing           TEXT,               -- comma-separated items that could not be priced
    est_material_cost_at_sale REAL,       -- material_cost scaled by saved/priced; NULL when incomplete
    est_cost_at_sale  REAL,               -- cost scaled the same way
    error             TEXT,
    priced_at         TEXT NOT NULL,
    PRIMARY KEY (invoice_number, line_item_number)
);
CREATE INDEX IF NOT EXISTS ix_wo_costs_wo ON work_order_costs(work_order_number);

CREATE TABLE IF NOT EXISTS work_order_cost_components (
    invoice_number   INTEGER NOT NULL,
    line_item_number INTEGER NOT NULL,
    seq              INTEGER NOT NULL,
    name             TEXT,
    kind             TEXT,                -- moulding | mat | fillet | fabric | glazing | other
    cost             REAL,                -- real cost for moulding/mat/fillet/fabric only
    retail           REAL,                -- after the order's discount
    PRIMARY KEY (invoice_number, line_item_number, seq)
);

"""

_LINE_ITEM_COLS = (
    "work_order_id, line_item_number, invoice_number, work_order_number, "
    "customer_raw, customer_id, description, current_status, retail, discount, "
    "order_date, date_due, content_hash, first_seen_at, last_seen_at, "
    "last_changed_at, first_pull_id, last_pull_id"
)


class CloudWarehouse(Warehouse):
    SCHEMA = _CLOUD_SCHEMA + Warehouse.SCHEMA

    def __init__(self, db_path: str | Path, raw_dir: str | Path | None = None) -> None:
        self._raw_dir = Path(raw_dir) if raw_dir is not None else None
        super().__init__(db_path)

    # --- raw layer ---------------------------------------------------------

    def write_raw_pull(
        self, range_start: date, range_end: date, raw_bytes: bytes, row_count: int
    ) -> RawPull:
        pull_id = uuid.uuid4().hex
        pulled_at = _now()
        sha = hashlib.sha256(raw_bytes).hexdigest()

        filename: str | None = None
        if self._raw_dir is not None:
            self._raw_dir.mkdir(parents=True, exist_ok=True)
            filename = f"{range_start.isoformat()}_{range_end.isoformat()}.{pull_id}.csv.gz"
            (self._raw_dir / filename).write_bytes(gzip.compress(raw_bytes))

        self._conn.execute(
            "INSERT INTO raw_pulls "
            "(pull_id, pulled_at, range_start, range_end, row_count, raw_sha256, raw_filename) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (pull_id, pulled_at, range_start.isoformat(), range_end.isoformat(),
             row_count, sha, filename),
        )
        self._conn.commit()
        return RawPull(pull_id, pulled_at, range_start, range_end, row_count, sha)

    def raw_pull_count(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM raw_pulls").fetchone()[0]

    # --- line_items upsert -------------------------------------------------

    def upsert_line_items(
        self, rows: Sequence[WorkOrder], pull_id: str, observed_at: str
    ) -> UpsertCounts:
        counts = UpsertCounts()
        c = self._conn
        for row in rows:
            key = natural_key(row)
            if key is None:
                counts.skipped_no_key += 1
                continue
            wid, lin = key
            h = content_hash(row)
            existing = c.execute(
                "SELECT content_hash FROM line_items "
                "WHERE work_order_id = ? AND line_item_number = ?",
                (wid, lin),
            ).fetchone()

            fields = (
                row.invoice_number,
                row.work_order_number,
                row.customer,
                row.description,
                row.current_status,
                row.retail,
                row.discount,
                _iso(row.order_date),
                _iso(row.date_due),
                h,
            )

            if existing is None:
                c.execute(
                    f"INSERT INTO line_items ({_LINE_ITEM_COLS}) VALUES "
                    "(?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (wid, lin, row.invoice_number, row.work_order_number, row.customer,
                     row.description, row.current_status, row.retail, row.discount,
                     _iso(row.order_date), _iso(row.date_due), h,
                     observed_at, observed_at, observed_at, pull_id, pull_id),
                )
                counts.inserted += 1
            elif existing["content_hash"] != h:
                c.execute(
                    "INSERT INTO line_item_history "
                    "(work_order_id, line_item_number, observed_at, pull_id, content_hash, "
                    " invoice_number, work_order_number, customer_raw, description, "
                    " current_status, retail, discount, order_date, date_due) "
                    "SELECT work_order_id, line_item_number, ?, ?, content_hash, "
                    " invoice_number, work_order_number, customer_raw, description, "
                    " current_status, retail, discount, order_date, date_due "
                    "FROM line_items WHERE work_order_id = ? AND line_item_number = ?",
                    (observed_at, pull_id, wid, lin),
                )
                c.execute(
                    "UPDATE line_items SET "
                    "invoice_number = ?, work_order_number = ?, customer_raw = ?, "
                    "description = ?, current_status = ?, retail = ?, discount = ?, "
                    "order_date = ?, date_due = ?, content_hash = ?, "
                    "last_seen_at = ?, last_changed_at = ?, last_pull_id = ? "
                    "WHERE work_order_id = ? AND line_item_number = ?",
                    (*fields, observed_at, observed_at, pull_id, wid, lin),
                )
                counts.changed += 1
            else:
                c.execute(
                    "UPDATE line_items SET last_seen_at = ?, last_pull_id = ? "
                    "WHERE work_order_id = ? AND line_item_number = ?",
                    (observed_at, pull_id, wid, lin),
                )
                counts.unchanged += 1

        c.commit()
        return counts

    def line_item_count(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM line_items").fetchone()[0]

    def order_date_coverage(self) -> tuple[date | None, date | None]:
        r = self._conn.execute(
            "SELECT MIN(order_date), MAX(order_date) FROM line_items"
        ).fetchone()
        return _date(r[0]), _date(r[1])

    # --- identity --------------------------------------------------------

    def seen_customer_names(self) -> list[SeenName]:
        rows = self._conn.execute(
            "SELECT customer_raw, "
            "       COALESCE(MIN(order_date), MIN(substr(first_seen_at, 1, 10))) AS first_seen "
            "FROM line_items GROUP BY customer_raw"
        ).fetchall()
        return [SeenName(r["customer_raw"], r["first_seen"] or _now()[:10]) for r in rows]

    def load_aliases(self) -> dict[str, AliasRow]:
        rows = self._conn.execute(
            "SELECT customer_raw, normalized_name, customer_id, match_method, "
            "match_score, needs_review FROM customer_aliases"
        ).fetchall()
        return {
            r["customer_raw"]: AliasRow(
                r["customer_raw"], r["normalized_name"], r["customer_id"],
                r["match_method"], r["match_score"], bool(r["needs_review"]),
            )
            for r in rows
        }

    def load_customers(self) -> dict[str, CustomerRow]:
        rows = self._conn.execute(
            "SELECT customer_id, display_name, normalized_name, is_commercial, "
            "first_seen_at FROM customers"
        ).fetchall()
        return {
            r["customer_id"]: CustomerRow(
                r["customer_id"], r["display_name"], r["normalized_name"],
                bool(r["is_commercial"]), r["first_seen_at"],
            )
            for r in rows
        }

    def save_resolution(self, result: ResolutionResult) -> None:
        now = _now()
        c = self._conn
        c.executemany(
            "INSERT OR IGNORE INTO customers "
            "(customer_id, display_name, normalized_name, is_commercial, "
            " first_seen_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (cu.customer_id, cu.display_name, cu.normalized_name,
                 int(cu.is_commercial), cu.first_seen_at, now, now)
                for cu in result.new_customers
            ],
        )
        c.executemany(
            "INSERT OR IGNORE INTO customer_aliases "
            "(customer_raw, normalized_name, customer_id, match_method, match_score, "
            " needs_review, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (a.customer_raw, a.normalized_name, a.customer_id, a.match_method,
                 a.match_score, int(a.needs_review), now)
                for a in result.new_aliases
            ],
        )
        c.commit()

    def apply_customer_ids(self) -> int:
        cur = self._conn.execute(
            "UPDATE line_items SET customer_id = ("
            "  SELECT a.customer_id FROM customer_aliases a "
            "  WHERE a.customer_raw = line_items.customer_raw) "
            "WHERE EXISTS ("
            "  SELECT 1 FROM customer_aliases a WHERE a.customer_raw = line_items.customer_raw)"
        )
        self._conn.commit()
        return cur.rowcount

    def unresolved_line_item_count(self) -> int:
        return self._conn.execute(
            "SELECT COUNT(*) FROM line_items WHERE customer_id IS NULL"
        ).fetchone()[0]

    def customer_count(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]

    def customers_needing_review(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT customer_raw, normalized_name, customer_id, match_method, match_score "
            "FROM customer_aliases WHERE needs_review = 1 ORDER BY customer_raw"
        ).fetchall()
        return [dict(r) for r in rows]

    # --- cost of goods --------------------------------------------------

    def invoices_to_cost(self, exclude: frozenset[int] = frozenset()) -> list[int]:
        """Invoices seen in line_items that were never priced, or whose last attempt failed."""
        rows = self._conn.execute(
            "SELECT DISTINCT li.invoice_number FROM line_items li "
            "LEFT JOIN cost_invoices ci ON ci.invoice_number = li.invoice_number "
            "WHERE li.invoice_number IS NOT NULL AND (ci.invoice_number IS NULL OR ci.status = 'error') "
            "ORDER BY li.invoice_number"
        ).fetchall()
        return [r[0] for r in rows if r[0] not in exclude]

    def invoices_changed_since_costed(self, exclude: frozenset[int] = frozenset()) -> dict[int, int | None]:
        """Priced invoices whose line_items changed after we last checked them -> stored revision."""
        rows = self._conn.execute(
            "SELECT ci.invoice_number, ci.revision_number FROM cost_invoices ci "
            "JOIN line_items li ON li.invoice_number = ci.invoice_number "
            "WHERE ci.status = 'ok' GROUP BY ci.invoice_number "
            "HAVING MAX(li.last_changed_at) > ci.checked_at"
        ).fetchall()
        return {r[0]: r[1] for r in rows if r[0] not in exclude}

    def save_invoice_costs(self, invoice_number: int, row: dict | None, costs: list,
                           error: str | None = None) -> None:
        """Replace one invoice's costs. ``row`` is the lookup row (None: no such invoice)."""
        now = _now()
        c = self._conn
        c.execute("DELETE FROM work_order_costs WHERE invoice_number = ?", (invoice_number,))
        c.execute("DELETE FROM work_order_cost_components WHERE invoice_number = ?", (invoice_number,))
        for wo in costs:
            c.execute(
                "INSERT INTO work_order_costs (invoice_number, line_item_number, work_order_number, "
                " description, voided, saved_subtotal, priced_subtotal, pricing_matches, material_cost, "
                " cost, complete, missing, est_material_cost_at_sale, est_cost_at_sale, error, priced_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (invoice_number, wo.line_item_number, wo.work_order_number, wo.description,
                 int(wo.voided), wo.saved_subtotal, wo.priced_subtotal, int(wo.pricing_matches),
                 wo.material_cost, wo.cost, int(wo.complete), ",".join(wo.missing) or None,
                 wo.est_material_cost_at_sale, wo.est_cost_at_sale, wo.error, now),
            )
            c.executemany(
                "INSERT INTO work_order_cost_components "
                "(invoice_number, line_item_number, seq, name, kind, cost, retail) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(invoice_number, wo.line_item_number, i, p.name, p.kind, p.cost, p.retail)
                 for i, p in enumerate(wo.components)],
            )
        wo_errors = [wo.error for wo in costs if wo.error]
        error = error or ("; ".join(wo_errors) if wo_errors else None)
        status = "not_found" if row is None and error is None else ("error" if error else "ok")
        c.execute(
            "INSERT OR REPLACE INTO cost_invoices (invoice_number, invoice_id, revision_number, voided, "
            " work_orders, status, error, priced_at, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (invoice_number, (row or {}).get("ID"), (row or {}).get("RevisionNumber"),
             int(bool((row or {}).get("IsVoided"))), len(costs), status, error, now, now),
        )
        c.commit()

    def mark_invoice_checked(self, invoice_number: int, voided: bool) -> None:
        """Looked again, revision unchanged: keep the frozen costs, refresh the voided flag."""
        self._conn.execute(
            "UPDATE cost_invoices SET checked_at = ?, voided = ? WHERE invoice_number = ?",
            (_now(), int(voided), invoice_number),
        )
        self._conn.execute(
            "UPDATE work_order_costs SET voided = ? WHERE invoice_number = ?",
            (int(voided), invoice_number),
        )
        self._conn.commit()

    def retag_glazing(self) -> int:
        """Relabel 'other' components that are glazing by name (rows priced before kinds matched
        loosely). Labels only: glazing carries no real cost either way."""
        from cloud.lifesaver.cogs import component_kind

        rows = self._conn.execute(
            "SELECT DISTINCT name FROM work_order_cost_components WHERE kind = 'other'").fetchall()
        names = [r[0] for r in rows if component_kind(r[0]) == "glazing"]
        self._conn.executemany(
            "UPDATE work_order_cost_components SET kind = 'glazing' WHERE kind = 'other' AND name = ?",
            [(n,) for n in names])
        self._conn.commit()
        return len(names)

    def cost_status(self) -> dict:
        r = self._conn.execute(
            "SELECT COUNT(*) AS invoices, SUM(status = 'ok') AS ok, SUM(status = 'error') AS errors, "
            "SUM(status = 'not_found') AS not_found, MAX(priced_at) AS last_priced FROM cost_invoices"
        ).fetchone()
        w = self._conn.execute(
            "SELECT COUNT(*) AS work_orders, SUM(pricing_matches AND complete) AS exact, "
            "SUM(NOT complete) AS incomplete, ROUND(SUM(saved_subtotal), 2) AS sales, "
            "ROUND(SUM(CASE WHEN complete THEN saved_subtotal END), 2) AS sales_complete, "
            "ROUND(SUM(CASE WHEN complete THEN est_material_cost_at_sale END), 2) AS est_material_cost_complete, "
            "ROUND(SUM(CASE WHEN complete THEN est_cost_at_sale END), 2) AS est_cost_complete "
            "FROM work_order_costs WHERE voided = 0"
        ).fetchone()
        return {"invoices": dict(r), "work_orders_not_voided": dict(w)}

    # --- visits ---------------------------------------------------------

    def lines_for_visits(self, exclude_invoices: frozenset[int] = frozenset()) -> Iterator[LineForVisit]:
        for r in self._conn.execute(
            "SELECT customer_id, work_order_id, invoice_number, order_date, retail, discount, "
            "current_status FROM line_items WHERE customer_id IS NOT NULL"
        ):
            if r["invoice_number"] in exclude_invoices:
                continue
            yield LineForVisit(
                customer_id=r["customer_id"],
                work_order_id=r["work_order_id"],
                order_date=_date(r["order_date"]),
                retail=r["retail"],
                discount=r["discount"],
                current_status=r["current_status"] or "",
            )

    # --- customer drill-down (for the MCP read tool) --------------------

    # --- customer drill-down (for the MCP read tool) --------------------

    def find_customers(self, text: str, limit: int = 10) -> list[dict]:
        like = f"%{text.strip()}%"
        rows = self._conn.execute(
            "SELECT c.customer_id, c.display_name, c.is_commercial, "
            "       lc.first_visit_date, lc.last_visit_date, lc.lifetime_visits, "
            "       lc.lifetime_revenue "
            "FROM customers c LEFT JOIN customer_lifecycle lc USING (customer_id) "
            "WHERE c.customer_id = ? OR c.display_name LIKE ? OR c.normalized_name LIKE ? "
            "ORDER BY lc.lifetime_revenue IS NULL, lc.lifetime_revenue DESC LIMIT ?",
            (text.strip(), like, like.lower(), limit),
        ).fetchall()
        return [dict(r) for r in rows]

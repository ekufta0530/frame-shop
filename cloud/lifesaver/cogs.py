"""Cost of goods for Lifesaver Cloud invoices.

Lifesaver Cloud has no cost report, and a saved invoice stores no cost (line items carry
Cost = 0). The cost a store sees on its ticket comes from the ticket's pricing engine:
the order screen posts the work order to /Ticket/UpdateTicket/, which prices it and answers
with ``costList`` -- one {Name, Cost, Retail} row per component (moulding, mat, glazing,
mounting, ...). UpdateTicket only prices; saving goes through /Ticket/SaveInvoice/, which
this module never calls.

Per invoice the flow is three read-only calls:
  1. POST /Invoice/SearchInvoicesByInvoiceId/ {"invoiceId": "<number>"} -> internal id, voided
  2. GET  /Invoice/GetInvoice/<id>                                      -> framing orders
  3. POST /Ticket/UpdateTicket/ <ticket>  (once per framing order)        -> costList

The engine prices against the catalog as it is *now*. Its retail is checked against the
retail saved on the work order: when they agree the order's pricing is unchanged since it
was sold (``pricing_matches``); when they differ, vendor prices have moved and the cost is
today's, not the cost at sale. A nightly pull of new orders therefore captures cost close
to the sale date; a backfill of old orders gets current costs, flagged by that check.
"""

from __future__ import annotations

import logging
import re

import requests
from dataclasses import asdict, dataclass, field

from .client import _LOGIN_PATH, LifesaverClient

log = logging.getLogger(__name__)

_JSON = {"Content-Type": "application/json; charset=utf-8", "X-Requested-With": "XMLHttpRequest"}


class CogsError(RuntimeError):
    pass


@dataclass
class Component:
    name: str
    cost: float
    retail: float  # after the order's discount, spread across components
    kind: str = "other"  # moulding | mat | fillet | fabric | glazing | other (mounting, services)


# Only these come back with a real cost (vendor price). Glazing, mounting and services come back
# with "cost" equal to their undiscounted price -- no cost is kept for them -- so they are not COGS.
MATERIAL_KINDS = ("moulding", "mat", "fillet", "fabric")


@dataclass
class WorkOrderCost:
    invoice_number: int
    invoice_id: int
    work_order_number: int | None
    line_item_number: int
    description: str
    voided: bool
    saved_subtotal: float          # after-discount, pre-tax subtotal saved on the work order
    priced_subtotal: float | None  # what the pricing engine says today
    pricing_matches: bool
    cost: float                    # sum of component "costs", glazing/services included (see MATERIAL_KINDS)
    components: list[Component] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)  # items no longer in the catalog: cost unknown
    error: str | None = None

    @property
    def material_cost(self) -> float:
        """Real cost: moulding, mat, fillet and fabric only."""
        return round(sum(c.cost for c in self.components if c.kind in MATERIAL_KINDS), 2)

    @property
    def complete(self) -> bool:
        return not self.missing and self.error is None

    def _at_sale(self, value: float) -> float | None:
        if not self.complete:
            return None
        if self.pricing_matches or not self.priced_subtotal or self.saved_subtotal <= 0:
            return value
        return round(value * self.saved_subtotal / self.priced_subtotal, 2)

    @property
    def est_material_cost_at_sale(self) -> float | None:
        """material_cost scaled like est_cost_at_sale."""
        return self._at_sale(self.material_cost)

    @property
    def est_cost_at_sale(self) -> float | None:
        """Today's cost scaled back by how much the order's price has moved since it was sold
        (assumes a steady markup). Equal to ``cost`` when pricing is unchanged; None when part
        of the order could not be priced (scaling a partial cost would overstate it)."""
        return self._at_sale(self.cost)

    def to_dict(self) -> dict:
        return asdict(self) | {"est_cost_at_sale": self.est_cost_at_sale, "complete": self.complete,
                               "material_cost": self.material_cost,
                               "est_material_cost_at_sale": self.est_material_cost_at_sale}


def _ticket_from_framing_order(fo: dict, invoice_id: int, line_item_number: int) -> dict:
    """Shape a saved framing order the way the order screen's getTicketData() does."""
    t = {k: v for k, v in fo.items() if k not in ("GlazingObject", "SvgString", "ImageUrl", "CustomerName")}
    glazing = fo.get("GlazingObject") or {}
    t.update(
        Glazing=glazing.get("Id") or 0,          # the screen sends the selected glazing's id
        GlazingQuantity=fo.get("GlazingQuantity") or 1,
        RevisedDate="01-01-2014",
        RevisionNumber=0,
        ShowOnPickList=False,
        SelectedPackage=fo.get("SelectedPackage") or 0,
        SelectedPackagePrice=fo.get("SelectedPackagePrice") or 0,
        PriceLock=False,
        PriceLockAmount=-1,
        InvoiceId=invoice_id,
        DueDateString=fo.get("DueDate"),
        NewFramingOrder=False,
        OtherInvoiceMouldingFootage=0,
        LineItemNumber=line_item_number,
        taxExempt=False, taxExemptLocal=False, taxExemptRegional=False, taxExemptNational=False,
        TaxLocal=0, TaxRegional=0, TaxNational=0,
        IsMetric=bool(fo.get("IsMetric")),
        PrintServiceRetail=0,
        PrintServiceDiscount=0,
        CustomerFeedback=None,
        EnteredFinishedSizeHeight=fo.get("FinishedHeight"),
        EnteredFinishedSizeWidth=fo.get("FinishedWidth"),
    )
    return t


# The order screen hides this pricing message (TicketViewModel: indexOf('Mat is not large enough...')).
_IGNORED = "Mat is not large enough for finished size"
# "Unable to find moulding related info: Name: L887184" -- the item has left the vendor catalog.
_MISSING = re.compile(r"Unable to find \w+ related info: Name: (\S+)")


def _split_messages(messages: list) -> tuple[list[str], list[str]]:
    """Pricing messages -> (catalog items no longer found, real errors)."""
    missing, errors = [], []
    for m in map(str, messages or []):
        if _IGNORED in m:
            continue
        found = _MISSING.search(m)
        (missing.append(found.group(1)) if found else errors.append(m))
    return missing, errors


def _key(name: str) -> str:
    """Names compared loosely: the engine says "ConservationClear", the cost list "Conservation Clear®"."""
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


_GLAZING_WORDS = re.compile(r"glass|acrylic|plexi|glazing|ultravue|reflection control|conservation clear", re.I)


def component_kind(name: str, kinds: dict[str, str] | None = None) -> str:
    """A cost-list component's kind: from the order's own lists when given, else glazing by name, else other."""
    k = (kinds or {}).get(_key(name))
    if k:
        return k
    return "glazing" if _GLAZING_WORDS.search(name or "") else "other"


def _component_kinds(fo: dict, priced: dict) -> dict[str, str]:
    """Loose name -> kind, from the order's own moulding / mat lists and the priced glazing."""
    kinds: dict[str, str] = {}
    glazing = priced.get("SelectedGlazingName")
    if glazing:
        kinds[_key(glazing)] = "glazing"
    for m in fo.get("Mats") or []:
        if m.get("Name"):
            kinds[_key(m["Name"])] = "fillet" if m.get("IsFillet") else "fabric" if m.get("IsFabric") else "mat"
    for m in fo.get("Mouldings") or []:
        if m.get("Name"):
            kinds[_key(m["Name"])] = "moulding"
    return kinds


def _num(v) -> float:
    try:
        return round(float(v or 0), 2)
    except (TypeError, ValueError):
        return 0.0


class CogsPuller:
    def __init__(self, client: LifesaverClient):
        self._c = client

    def _request(self, method: str, path: str, payload: dict | None = None):
        """One JSON call. A session that expired mid-run lands on the login page: log in again
        and retry once."""
        for attempt in (1, 2):
            self._c._ensure_authenticated()
            try:
                r = self._c._session.request(method, self._c._url(path), json=payload, headers=_JSON,
                                             timeout=self._c._s.lifesaver_http_timeout)
            except requests.RequestException as e:  # timeouts etc.: this invoice fails, the run goes on
                raise CogsError(f"{path}: {type(e).__name__}") from e
            # an expired session either lands on the login page or (after a long idle) answers 403
            if attempt == 1 and (_LOGIN_PATH in r.url or r.status_code in (401, 403)):
                log.info("session expired (HTTP %s); logging in again", r.status_code)
                self._c._authenticated = False
                continue
            if r.status_code != 200 or "json" not in r.headers.get("content-type", ""):
                raise CogsError(f"{path} -> HTTP {r.status_code}")
            return r.json()
        raise CogsError(f"{path}: still not logged in after re-authenticating")

    def lookup(self, invoice_number: int) -> dict | None:
        """The invoice's search row (``ID``, ``RevisionNumber``, ``IsVoided``, ...), or None."""
        rows = self._request("POST", "/Invoice/SearchInvoicesByInvoiceId/",
                             {"invoiceId": str(invoice_number)})
        rows = [r for r in rows or [] if r.get("InvoiceNumber") == invoice_number]
        return rows[0] if rows else None

    def invoice_costs(self, invoice_number: int, row: dict | None = None) -> list[WorkOrderCost]:
        """Price every framing order on one invoice. Pass ``row`` from lookup() to save a call."""
        row = row or self.lookup(invoice_number)
        if row is None:
            return []
        invoice_id, voided = row["ID"], bool(row.get("IsVoided"))
        inv = self._request("GET", f"/Invoice/GetInvoice/{invoice_id}")["invoice"]
        out = []
        for li in inv.get("LineItems") or []:
            if li.get("ItemType") != "FramingOrder" or not li.get("FramingOrder"):
                continue  # art / ready-made / gift-card lines: no framing cost to price
            fo = li["FramingOrder"]
            wo = WorkOrderCost(
                invoice_number=invoice_number, invoice_id=invoice_id,
                work_order_number=fo.get("WorkOrderNumber"),
                line_item_number=li.get("LineItemNumber") or 0,
                description=(li.get("Description") or "").strip(),
                voided=voided, saved_subtotal=_num(fo.get("SubTotal")),
                priced_subtotal=None, pricing_matches=False, cost=0.0,
            )
            try:
                priced = self._request("POST", "/Ticket/UpdateTicket/",
                                       _ticket_from_framing_order(fo, invoice_id, wo.line_item_number))
                if priced.get("Error"):
                    wo.missing, errors = _split_messages(priced.get("ErrorList"))
                    if errors or not wo.missing and not priced.get("costList"):
                        wo.error = "; ".join(errors) or "pricing error"
                kinds = _component_kinds(fo, priced)
                wo.components = [Component(c.get("Name") or "", _num(c.get("Cost")), _num(c.get("Retail")),
                                           component_kind(c.get("Name") or "", kinds))
                                 for c in priced.get("costList") or []]
                wo.cost = round(sum(c.cost for c in wo.components), 2)
                wo.priced_subtotal = _num(priced.get("SubTotal"))
                wo.pricing_matches = abs(wo.priced_subtotal - wo.saved_subtotal) < 0.02
            except CogsError as e:
                wo.error = str(e)
            out.append(wo)
        return out

"""Cost of goods: the lsscloud pricing flow (cloud/lifesaver/cogs.py) and the warehouse step."""

from datetime import date

import pytest

import cloud.lifesaver.cogs as cogs
from cloud.lifesaver.cogs import Component, CogsError, CogsPuller, WorkOrderCost
from cloud.lifesaver.models import WorkOrder
from cloud.warehouse import pipeline
from cloud.warehouse.config import WarehouseSettings
from cloud.warehouse.store import CloudWarehouse

# --- the pricing flow against a fake lsscloud --------------------------------------------

FO = {"WorkOrderNumber": 1271, "SubTotal": 232.1, "DueDate": "1/12/2027", "FinishedHeight": 27.75,
      "FinishedWidth": 15.75, "GlazingObject": {"Id": 61182}, "GlazingQuantity": 0, "SvgString": "<svg/>",
      "Mouldings": [{"Name": "DC11263"}]}


class FakeResp:
    def __init__(self, body, url="https://lsscloud.com/x", status=200, ctype="application/json"):
        self._body, self.url, self.status_code = body, url, status
        self.headers = {"content-type": ctype}

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, priced):
        self.priced, self.calls = priced, []

    def request(self, method, url, json=None, headers=None, timeout=None):
        self.calls.append((method, url.replace("https://lsscloud.com", ""), json))
        if "SearchInvoicesByInvoiceId" in url:
            return FakeResp([{"InvoiceNumber": 1268, "ID": 20546201, "RevisionNumber": 1, "IsVoided": False}])
        if "GetInvoice" in url:
            return FakeResp({"invoice": {"LineItems": [
                {"ItemType": "FramingOrder", "LineItemNumber": 1, "Description": "Beach scene ", "FramingOrder": FO},
                {"ItemType": "ArtSale", "LineItemNumber": 2},
            ]}})
        return FakeResp(self.priced)


class FakeClient:
    def __init__(self, session):
        self._session, self._authenticated = session, True
        self._s = type("S", (), {"lifesaver_http_timeout": 5})()

    def _ensure_authenticated(self):
        self._authenticated = True

    def _url(self, path):
        return "https://lsscloud.com" + path


PRICED = {"Error": False, "SubTotal": 232.1, "SelectedGlazingName": "ConservationClear", "costList": [
    {"Name": "DC11263", "Cost": 45.84, "Retail": 121.78},
    {"Name": "Conservation Clear®", "Cost": 32.5, "Retail": 28.78},
]}


def test_invoice_costs_prices_each_framing_order():
    s = FakeSession(PRICED)
    [wo] = CogsPuller(FakeClient(s)).invoice_costs(1268)
    assert (wo.invoice_id, wo.work_order_number, wo.description) == (20546201, 1271, "Beach scene")
    assert wo.cost == 78.34 and wo.pricing_matches and wo.est_cost_at_sale == 78.34
    assert [(c.name, c.kind) for c in wo.components] == [("DC11263", "moulding"), ("Conservation Clear®", "glazing")]
    assert wo.material_cost == 45.84 and wo.est_material_cost_at_sale == 45.84
    # the ticket is shaped like the order screen's: glazing by id, no image blobs
    ticket = s.calls[-1][2]
    assert s.calls[-1][1] == "/Ticket/UpdateTicket/"
    assert ticket["Glazing"] == 61182 and ticket["GlazingQuantity"] == 1 and ticket["InvoiceId"] == 20546201
    assert "SvgString" not in ticket and "GlazingObject" not in ticket
    # only price calls -- never SaveInvoice
    assert not any("Save" in path for _, path, _ in s.calls)


def test_component_kind_fallbacks():
    from cloud.lifesaver.cogs import component_kind
    assert component_kind("Museum Glass®") == "glazing"
    assert component_kind("Conservation Reflection Control® Acrylic") == "glazing"
    assert component_kind("Center Mount on foam cord") == "other"
    assert component_kind("L887184", {"l887184": "moulding"}) == "moulding"


def test_moved_prices_flag_and_scale_the_cost():
    s = FakeSession(dict(PRICED, SubTotal=250.0))
    [wo] = CogsPuller(FakeClient(s)).invoice_costs(1268)
    assert not wo.pricing_matches
    assert wo.est_cost_at_sale == round(78.34 * 232.1 / 250.0, 2)
    assert wo.est_material_cost_at_sale == round(45.84 * 232.1 / 250.0, 2)


def test_pricing_error_is_recorded():
    s = FakeSession({"Error": True, "ErrorList": ["Mat too small"], "SubTotal": 0, "costList": []})
    [wo] = CogsPuller(FakeClient(s)).invoice_costs(1268)
    assert wo.error == "Mat too small"


def test_item_gone_from_catalog_is_incomplete_not_an_error():
    s = FakeSession({"Error": True, "SubTotal": 150.0, "costList": PRICED["costList"][1:], "ErrorList": [
        "Mat is not large enough for finished size related info: C7315 Layer:1 LargerMat:NA",
        "Unable to find moulding related info: Name: L887184",
    ]})
    [wo] = CogsPuller(FakeClient(s)).invoice_costs(1268)
    assert wo.error is None and wo.missing == ["L887184"] and not wo.complete
    assert wo.cost == 32.5 and wo.est_cost_at_sale is None


def test_hidden_mat_warning_alone_is_ignored():
    s = FakeSession(dict(PRICED, Error=True, ErrorList=["Mat is not large enough for finished size related info: X"]))
    [wo] = CogsPuller(FakeClient(s)).invoice_costs(1268)
    assert wo.error is None and wo.complete and wo.cost == 78.34


def test_expired_session_logs_in_again():
    class Expiring(FakeSession):
        first = True

        def request(self, method, url, **kw):
            if self.first:
                self.first = False
                return FakeResp("<html>", url="https://lsscloud.com/Account/Login", ctype="text/html")
            return super().request(method, url, **kw)

    client = FakeClient(Expiring(PRICED))
    assert CogsPuller(client).lookup(1268)["ID"] == 20546201


def test_403_from_a_dead_session_logs_in_again():
    class Dead(FakeSession):
        first = True

        def request(self, method, url, **kw):
            if self.first:
                self.first = False
                return FakeResp("<html>", status=403, ctype="text/html")
            return super().request(method, url, **kw)

    client = FakeClient(Dead(PRICED))
    assert CogsPuller(client).lookup(1268)["ID"] == 20546201


def test_network_timeout_becomes_cogs_error():
    import requests

    class Slow(FakeSession):
        def request(self, *a, **kw):
            raise requests.exceptions.ReadTimeout("slow")

    with pytest.raises(CogsError, match="ReadTimeout"):
        CogsPuller(FakeClient(Slow(PRICED))).lookup(1268)


def test_html_error_page_raises():
    class Broken(FakeSession):
        def request(self, *a, **kw):
            return FakeResp("<html>", status=500, ctype="text/html")

    with pytest.raises(CogsError):
        CogsPuller(FakeClient(Broken(PRICED))).lookup(1268)


# --- the warehouse step -----------------------------------------------------------------


def line(inv, won, retail=100.0, status="OnOrder"):
    return WorkOrder(invoice_number=inv, work_order_number=won, customer="Alice", line_item_number=1,
                     description="Frame", current_status=status, retail=retail, discount=0.0,
                     order_date=date(2026, 12, 1), date_due=None)


def cost(inv, won, c=40.0, saved=100.0, priced=100.0, error=None):
    return WorkOrderCost(invoice_number=inv, invoice_id=inv * 10, work_order_number=won, line_item_number=1,
                         description="Frame", voided=False, saved_subtotal=saved, priced_subtotal=priced,
                         pricing_matches=abs(saved - priced) < 0.02, cost=c,
                         components=[Component("M1", c, saved, "moulding")], error=error)


class FakePuller:
    """Stands in for CogsPuller: invoices -> (revision, costs); counts the pricing calls."""
    invoices: dict = {}
    fail: set = set()
    priced: list = []

    def __init__(self, client):
        pass

    def lookup(self, n):
        if n in self.fail:
            raise CogsError("boom")
        if n not in self.invoices:
            return None
        rev, _ = self.invoices[n]
        return {"InvoiceNumber": n, "ID": n * 10, "RevisionNumber": rev, "IsVoided": False}

    def invoice_costs(self, n, row=None):
        FakePuller.priced.append(n)
        return self.invoices[n][1]


@pytest.fixture
def wh(tmp_path, monkeypatch):
    monkeypatch.setattr(cogs, "CogsPuller", FakePuller)
    FakePuller.invoices, FakePuller.fail, FakePuller.priced = {}, set(), []
    with CloudWarehouse(tmp_path / "w.db", tmp_path / "raw") as w:
        yield w


def run(wh, excluded=""):
    return pipeline.sync_costs(wh, client=None, settings=WarehouseSettings(warehouse_excluded_invoices=excluded),
                               delay=0)


def test_first_run_prices_everything_then_nothing(wh):
    wh.upsert_line_items([line(10, "11.1"), line(11, "12.1"), line(1, "2.1")], "p1", "2026-12-01T00:00:00Z")
    FakePuller.invoices = {10: (1, [cost(10, 11)]), 11: (1, [cost(11, 12, c=25.0)])}
    r = run(wh, excluded="1")  # a test order is never priced
    assert (r.priced, r.not_found, r.errors, r.work_orders) == (2, 0, 0, 2)
    assert FakePuller.priced == [10, 11]
    st = wh.cost_status()
    assert st["invoices"]["ok"] == 2 and st["work_orders_not_voided"]["est_material_cost_complete"] == 65.0
    assert wh._conn.execute("SELECT COUNT(*) FROM work_order_cost_components").fetchone()[0] == 2

    r2 = run(wh, excluded="1")
    assert (r2.priced, r2.unchanged) == (0, 0) and FakePuller.priced == [10, 11]


def test_changed_line_reprices_only_when_revision_moves(wh):
    wh.upsert_line_items([line(10, "11.1")], "p1", "2000-01-01T00:00:00Z")
    FakePuller.invoices = {10: (1, [cost(10, 11, c=40.0)])}
    run(wh)

    # status changes in the report, Lifesaver revision unchanged -> cost stays frozen
    wh.upsert_line_items([line(10, "11.1", status="Delivered")], "p2", "2999-01-01T00:00:00Z")
    FakePuller.invoices = {10: (1, [cost(10, 11, c=99.0)])}
    r = run(wh)
    assert (r.unchanged, r.priced) == (1, 0)
    assert wh._conn.execute("SELECT cost FROM work_order_costs").fetchone()[0] == 40.0

    # the order is edited (new revision) -> priced again
    wh.upsert_line_items([line(10, "11.2", retail=150.0, status="Delivered")], "p3", "2999-06-01T00:00:00Z")
    FakePuller.invoices = {10: (2, [cost(10, 11, c=60.0)])}
    r = run(wh)
    assert r.priced == 1
    assert wh._conn.execute("SELECT cost FROM work_order_costs").fetchone()[0] == 60.0
    assert wh._conn.execute("SELECT revision_number FROM cost_invoices").fetchone()[0] == 2


def test_failures_retry_and_never_wipe_frozen_costs(wh):
    wh.upsert_line_items([line(10, "11.1"), line(11, "12.1")], "p1", "2000-01-01T00:00:00Z")
    FakePuller.invoices = {10: (1, [cost(10, 11)])}
    FakePuller.fail = {11}
    r = run(wh)
    assert (r.priced, r.errors) == (1, 1)

    # 11 is retried next run; 10's re-check fails but keeps its costs
    wh.upsert_line_items([line(10, "11.1", status="Delivered")], "p2", "2999-01-01T00:00:00Z")
    FakePuller.invoices[11] = (1, [cost(11, 12)])
    FakePuller.fail = {10}
    r = run(wh)
    assert (r.priced, r.errors) == (1, 1)
    assert wh._conn.execute("SELECT cost FROM work_order_costs WHERE invoice_number = 10").fetchone()[0] == 40.0
    assert wh.cost_status()["invoices"]["ok"] == 2


def test_limit_and_missing_invoice(wh):
    wh.upsert_line_items([line(10, "11.1"), line(11, "12.1")], "p1", "2026-12-01T00:00:00Z")
    FakePuller.invoices = {11: (1, [cost(11, 12)])}  # 10 doesn't exist in lsscloud
    r = pipeline.sync_costs(wh, None, WarehouseSettings(), limit=1, delay=0)
    assert (r.priced, r.not_found) == (0, 1)
    r = pipeline.sync_costs(wh, None, WarehouseSettings(), delay=0)
    assert r.priced == 1  # resumes with what is left

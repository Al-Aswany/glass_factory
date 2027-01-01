"""Pure-Python unit tests for UX-1B processing, reports, and cost redaction contracts.

Runs cleanly inside isolated Python 3.12 & 3.14 venvs without ERPNext/MariaDB.
"""

from __future__ import annotations

import datetime
import sys
import types

import pytest


def _install_fake_frappe(monkeypatch):
	class _ValidationError(Exception):
		pass

	class _PermissionError(Exception):
		pass

	class _FakeDict(dict):
		def __getattr__(self, k):
			return self.get(k)

		def __setattr__(self, k, v):
			self[k] = v

	fake_frappe = types.ModuleType("frappe")
	fake_frappe.ValidationError = _ValidationError
	fake_frappe.PermissionError = _PermissionError
	fake_frappe._ = lambda s: s
	fake_frappe._dict = _FakeDict
	fake_frappe.throw = lambda msg, exc=None: (_ for _ in ()).throw((exc or _ValidationError)(msg))
	fake_frappe.whitelist = lambda fn=None, **kw: fn if fn is not None else (lambda f: f)
	fake_frappe.get_precision = lambda *a, **kw: 3
	fake_frappe.session = types.SimpleNamespace(user="Administrator")
	fake_frappe.has_permission = lambda *a, **kw: True
	fake_frappe.get_roles = lambda *a, **kw: ["System Manager"]
	fake_frappe.get_cached_value = lambda *a, **kw: "TZS"
	fake_frappe.db = types.SimpleNamespace(
		exists=lambda *a, **kw: False,
		get_value=lambda *a, **kw: None,
		get_single_value=lambda *a, **kw: None,
		sql=lambda *a, **kw: [],
	)
	fake_frappe.qb = types.SimpleNamespace(DocType=lambda name: None, desc="desc", asc="asc")
	fake_frappe.defaults = types.SimpleNamespace(get_user_default=lambda *a: None)

	fake_utils = types.ModuleType("frappe.utils")
	fake_utils.cint = lambda v: int(v or 0)
	fake_utils.flt = lambda v, prec=None: round(float(v or 0), prec) if prec is not None else float(v or 0)
	fake_utils.now_datetime = lambda: datetime.datetime(2026, 12, 31, 12, 0, 0)
	fake_utils.nowdate = lambda: "2026-12-31"
	fake_utils.nowtime = lambda: "12:00:00"
	fake_utils.getdate = lambda v=None: datetime.date.fromisoformat(str(v)[:10]) if v else datetime.date(2026, 12, 31)

	fake_qb = types.ModuleType("frappe.query_builder")
	fake_qb.DocType = lambda name: None
	fake_qb.Order = types.SimpleNamespace(asc="asc", desc="desc")

	fake_erp_utils = types.ModuleType("erpnext.stock.utils")
	fake_erp_utils.get_incoming_rate = lambda *a, **kw: 0.0

	fake_model = types.ModuleType("frappe.model")
	fake_doc = types.ModuleType("frappe.model.document")
	fake_doc.Document = type("Document", (), {})

	for mod_name, mod_obj in {
		"frappe": fake_frappe,
		"frappe.utils": fake_utils,
		"frappe.query_builder": fake_qb,
		"frappe.model": fake_model,
		"frappe.model.document": fake_doc,
		"erpnext": types.ModuleType("erpnext"),
		"erpnext.stock": types.ModuleType("erpnext.stock"),
		"erpnext.stock.utils": fake_erp_utils,
	}.items():
		monkeypatch.setitem(sys.modules, mod_name, mod_obj)
	return fake_frappe


def _reload(monkeypatch, name: str):
	import importlib

	had_prev = name in sys.modules
	prev = sys.modules.pop(name, None)
	mod = importlib.import_module(name)

	def _restore():
		sys.modules.pop(name, None)
		if had_prev and prev is not None:
			sys.modules[name] = prev

	monkeypatch.addfinalizer(_restore) if hasattr(monkeypatch, "addfinalizer") else None
	return mod


@pytest.fixture(autouse=True)
def _clean_ux1b_reloaded_modules():
	tracked = (
		"glass_factory.glass_factory.processing_ux",
		"glass_factory.glass_factory.cutting_ux",
		"glass_factory.glass_factory.report.glass_production_progress_report.glass_production_progress_report",
		"glass_factory.glass_factory.report.glass_cutting_yield_and_waste_report.glass_cutting_yield_and_waste_report",
		"glass_factory.glass_factory.report.glass_stock_traceability_report.glass_stock_traceability_report",
		"glass_factory.glass_factory.report.remnant_inventory.remnant_inventory",
	)
	saved = {m: sys.modules.get(m) for m in tracked}
	yield
	for m, prev in saved.items():
		if prev is None:
			sys.modules.pop(m, None)
		else:
			sys.modules[m] = prev


def test_strict_confirmed_accepts_only_explicit_truthy_values(monkeypatch):
	fake_frappe = _install_fake_frappe(monkeypatch)
	mod = _reload(monkeypatch, "glass_factory.glass_factory.processing_ux")
	for ok_val in (True, 1, "1", "true", "TRUE", "yes", " Yes "):
		mod._assert_strict_confirmed(ok_val)
	for bad_val in (False, 0, None, "", "0", "false", "no", 2, [], {}):
		with pytest.raises(fake_frappe.ValidationError):
			mod._assert_strict_confirmed(bad_val)


def test_progress_summary_deduplicates_demand_by_sales_order_item(monkeypatch):
	_install_fake_frappe(monkeypatch)
	prog = _reload(
		monkeypatch,
		"glass_factory.glass_factory.report.glass_production_progress_report.glass_production_progress_report",
	)
	rows = [
		{"sales_order": "SO-1", "sales_order_item": "SOI-1", "qty_ordered": 4, "qty_remaining_demand": 1, "qty_awaiting_repack": 0, "qty_ready_for_processing": 3},
		{"sales_order": "SO-1", "sales_order_item": "SOI-1", "qty_ordered": 4, "qty_remaining_demand": 1, "qty_awaiting_repack": 1, "qty_ready_for_processing": 0},
		{"sales_order": "SO-2", "sales_order_item": "SOI-2", "qty_ordered": 2, "qty_remaining_demand": 0, "qty_awaiting_repack": 0, "qty_ready_for_processing": 0},
	]
	summary = {c["label"]: c["value"] for c in prog._summary(rows)}
	assert summary["Ordered (Deduplicated)"] == "6"
	assert summary["Remaining Demand"] == "1"
	assert summary["Awaiting Movement"] == "1"
	assert summary["Ready for Processing"] == "3"


def test_report_priority_columns_and_preserved_fieldnames(monkeypatch):
	_install_fake_frappe(monkeypatch)
	prog = _reload(
		monkeypatch,
		"glass_factory.glass_factory.report.glass_production_progress_report.glass_production_progress_report",
	)
	yld = _reload(
		monkeypatch,
		"glass_factory.glass_factory.report.glass_cutting_yield_and_waste_report.glass_cutting_yield_and_waste_report",
	)
	trc = _reload(
		monkeypatch,
		"glass_factory.glass_factory.report.glass_stock_traceability_report.glass_stock_traceability_report",
	)

	p_cols = [c["fieldname"] for c in prog._columns()]
	assert p_cols[:6] == [
		"sales_order", "cutting_job", "current_stage",
		"qty_remaining_demand", "qty_awaiting_repack", "qty_ready_for_processing",
	]
	for expected in ("customer", "specification", "processing_job", "qty_ordered", "qty_processed", "qty_delivered", "company"):
		assert expected in p_cols

	y_cols_nocost = [c["fieldname"] for c in yld._columns(show_costs=False)]
	assert y_cols_nocost[0] == "cutting_job"
	assert "total_scrap_cost" not in y_cols_nocost
	assert "total_scrap_cost" in [c["fieldname"] for c in yld._columns(show_costs=True)]

	t_cols = [c["fieldname"] for c in trc._columns()]
	assert t_cols[:6] == [
		"sales_order", "cutting_job", "processing_job",
		"status", "posted_cut_wip_qty", "processing_eligible",
	]
	t_summary = {c["label"]: c["value"] for c in trc._summary([
		{"processing_eligible": "Yes", "posted_cut_wip_qty": 4, "posted_remnant_qty": 2, "posted_scrap_area": 0.144},
		{"processing_eligible": "No", "posted_cut_wip_qty": 0, "posted_remnant_qty": 2, "posted_scrap_area": 3.984},
	])}
	assert t_summary["Events Shown"] == 2
	assert t_summary["Historical Cut WIP Receipts"] == 1


def test_remnant_columns_include_availability_and_redact_costs(monkeypatch):
	_install_fake_frappe(monkeypatch)
	rem = _reload(
		monkeypatch,
		"glass_factory.glass_factory.report.remnant_inventory.remnant_inventory",
	)
	nocost = [c["fieldname"] for c in rem._columns(show_costs=False)]
	for f in ("qty_on_hand", "qty_committed", "qty_available", "availability_status", "batch_no", "warehouse", "source_origin"):
		assert f in nocost
	for hidden in ("valuation_rate", "total_value", "valuation_basis"):
		assert hidden not in nocost


def test_batch_valuation_allocation_reconciles_to_bin_total(monkeypatch):
	_install_fake_frappe(monkeypatch)
	rem = _reload(
		monkeypatch,
		"glass_factory.glass_factory.report.remnant_inventory.remnant_inventory",
	)
	allocs = rem.allocate_batch_valuations(
		[{"qty": 1.0, "ledger_stock_value": 38515.25}, {"qty": 1.0, "ledger_stock_value": 5665.00}],
		bin_qty=2.0,
		bin_stock_value=44180.25,
		bin_valuation_rate=22090.13,
	)
	assert round(sum(a["total_value"] for a in allocs), 2) == 44180.25
	assert allocs[0]["valuation_basis"] == "Batch Ledger"


def test_omit_cost_fields_strips_nested_processing_valuation_keys(monkeypatch):
	_install_fake_frappe(monkeypatch)
	cux = _reload(monkeypatch, "glass_factory.glass_factory.cutting_ux")
	payload = {
		"processing_job": "GF-PROC-1",
		"can_view_costs": False,
		"valuation": {"consumed_wip_value": 39077.76, "processing_cost_value": 20352.0},
		"nested": [{"basic_rate": 100, "amount": 400, "qty": 4, "currency": "TZS"}],
	}
	cleaned = cux.omit_cost_fields(payload)
	assert "can_view_costs" not in cleaned
	assert "valuation" not in cleaned
	assert cleaned["nested"] == [{"qty": 4}]


def test_r1_strict_confirmed_accepts_only_explicit_truthy_values(monkeypatch):
	fake_frappe = _install_fake_frappe(monkeypatch)
	cux = _reload(monkeypatch, "glass_factory.glass_factory.cutting_ux")
	for ok_val in (True, 1, "1", "true", "TRUE", "yes", " Yes "):
		cux._assert_strict_confirmed(ok_val)
	for bad_val in (False, 0, None, "", "0", "false", "no", 2, [], {}):
		with pytest.raises(fake_frappe.ValidationError):
			cux._assert_strict_confirmed(bad_val)
	with pytest.raises(fake_frappe.ValidationError):
		cux.submit_reviewed_cutting_stock_movement("GF-CUT-1", "MAT-STE-1", "2026-12-31 12:00:00", "2026-12-31 12:00:00")


def test_r2_pick_warehouse_and_provisional_valuation_before_and_after_draft(monkeypatch):
	fake_frappe = _install_fake_frappe(monkeypatch)
	fake_frappe.get_single = lambda *a, **kw: fake_frappe._dict(capitalize_processing_costs=1)
	fake_frappe.db.exists = lambda dt, dn=None: dt == "DocType" and dn == "Glass Factory Settings"
	fake_frappe.db.get_value = lambda dt, dn, fields=None, as_dict=False: (
		fake_frappe._dict(cut_wip_warehouse="Glass Cut WIP - EML", final_goods_warehouse="Glass Final Goods - EML")
		if dt == "Glass Factory Settings"
		else None
	)
	pux = _reload(monkeypatch, "glass_factory.glass_factory.processing_ux")
	assert pux._pick_warehouse({("GLS-WIP", "SOI-1"): "Glass Cut WIP - EML"}, "GLS-WIP", "SOI-1", "Fallback") == "Glass Cut WIP - EML"
	assert pux._pick_warehouse({}, "GLS-WIP", "SOI-1", "", "Glass Cut WIP - EML") == "Glass Cut WIP - EML"

	job = fake_frappe._dict(
		name="GF-PROC-2027-00001",
		company="Eagle",
		cutting_job="GF-CUT-2027-00001",
		inputs=[fake_frappe._dict(cut_wip_item="GLS-WIP-1", sales_order_item="SOI-1", warehouse="", qty=4.0)],
		outputs=[fake_frappe._dict(final_item="GLS-FIN-1", sales_order_item="SOI-1", warehouse="", qty=4.0)],
		operations=[],
	)
	monkeypatch.setattr(pux, "_lookup_readonly_cut_wip_rate", lambda *_a, **_kw: 8299.06)
	monkeypatch.setattr(pux, "compute_processing_job_internal_cost", lambda *_a, **_kw: 15264.0)
	monkeypatch.setattr(pux, "compute_processing_job_line_costs", lambda *_a, **_kw: {"SOI-1": 15264.0})

	# Before Draft
	pre = pux._compute_read_only_processing_valuation(
		job,
		None,
		None,
		resolved_inputs=[{"cut_wip_item": "GLS-WIP-1", "sales_order_item": "SOI-1", "warehouse": "Glass Cut WIP - EML", "qty": 4.0, "batch_nos": ["B-WIP"]}],
		resolved_outputs=[{"final_item": "GLS-FIN-1", "sales_order_item": "SOI-1", "warehouse": "Glass Final Goods - EML", "qty": 4.0}],
	)
	assert pre["is_provisional"] is True
	assert pre["basis"] == "Provisional Estimate"
	assert pre["consumed_wip_value"] == 33196.24
	assert pre["processing_cost_value"] == 15264.0
	assert pre["finished_goods_value"] == 48460.24
	assert pre["finished_goods_unit_rate"] == 12115.06

	# After Draft (before Submit)
	draft_se = fake_frappe._dict(
		total_outgoing_value=33196.24,
		additional_costs=[fake_frappe._dict(amount=15264.0)],
		items=[
			fake_frappe._dict(item_code="GLS-WIP-1", s_warehouse="Glass Cut WIP - EML", t_warehouse="", qty=4.0, basic_rate=8299.06, basic_amount=33196.24),
			fake_frappe._dict(item_code="GLS-FIN-1", s_warehouse="", t_warehouse="Glass Final Goods - EML", qty=4.0, basic_amount=33196.24, additional_cost=15264.0, amount=48460.24),
		],
	)
	draft_val = pux._compute_read_only_processing_valuation(job, draft_se, 0)
	assert draft_val["is_provisional"] is True
	assert draft_val["basis"] == "Provisional — Draft Voucher"
	assert draft_val["consumed_wip_value"] == 33196.24
	assert draft_val["finished_goods_value"] == 48460.24
	assert draft_val["finished_goods_unit_rate"] == 12115.06

	# After Submit
	posted_val = pux._compute_read_only_processing_valuation(job, draft_se, 1)
	assert posted_val["is_provisional"] is False
	assert posted_val["basis"] == "Posted Voucher"

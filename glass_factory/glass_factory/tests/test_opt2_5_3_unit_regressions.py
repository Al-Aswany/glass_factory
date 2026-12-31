"""OPT-2.5.3 Unit Regression Suite (isolated, zero MariaDB required).

Covers:
- LIVE-001: Shared manufacturing outcome classification and Production Progress Report
  remnant-only / draft / cancelled / total-loss / in-progress / cancelled-CJ stages.
- LIVE-002: Stock Traceability Report separation of posted Cut WIP vs remnant-only
  outputs, and multi-job Sales Orders (Job A remnant-only + Job B replacement WIP).
- LIVE-003: Pure-Python physical Batch-level remnant provenance resolution, transfer
  origin/age preservation, Opening/Imported vs Source Unavailable, valuation allocation
  without duplicating Bin.stock_value, cost redaction, and multi-source HTML tile.
- OPT252-OBS-001: Outstanding soft-allocation math & reference lifecycle.
- A1.4: lock_job() skips frappe.db.rollback() when _disable_transaction_control is set.
"""

from __future__ import annotations

import datetime
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

APP_ROOT = Path(__file__).resolve().parents[2]


def _bootstrap_frappe_shim() -> None:
	# Match existing isolated suites: NEVER inject erpnext or frappe.query_builder
	# globally at import time.
	if "frappe" in sys.modules:
		return
	frappe_mod = types.ModuleType("frappe")
	frappe_mod.ValidationError = type("ValidationError", (Exception,), {})
	frappe_mod.PermissionError = type("PermissionError", (Exception,), {})
	frappe_mod.QueryDeadlockError = type("QueryDeadlockError", (Exception,), {})
	frappe_mod._ = lambda s: s
	frappe_mod._dict = dict
	frappe_mod.throw = lambda msg, exc=None, title=None: (_ for _ in ()).throw(
		(exc or frappe_mod.ValidationError)(msg)
	)
	frappe_mod.whitelist = lambda fn=None, **kw: fn if fn is not None else (lambda f: f)
	frappe_mod.validate_and_sanitize_search_inputs = lambda fn: fn
	frappe_mod.has_permission = lambda *a, **kw: True
	frappe_mod.get_roles = lambda *a, **kw: []
	frappe_mod.session = types.SimpleNamespace(user="Administrator")
	frappe_mod.get_precision = lambda *a, **kw: 3
	frappe_mod.utils = types.SimpleNamespace(escape_html=lambda s: str(s or "").replace("<", "&lt;").replace(">", "&gt;"))
	frappe_mod.db = types.SimpleNamespace(
		exists=lambda *a, **kw: False,
		get_value=lambda *a, **kw: None,
		get_single_value=lambda *a, **kw: None,
		set_value=lambda *a, **kw: None,
		sql=None,
		rollback=lambda: None,
		transaction_writes=0,
		_disable_transaction_control=0,
	)
	utils_mod = types.ModuleType("frappe.utils")
	utils_mod.cint = lambda v: int(v or 0)
	utils_mod.flt = lambda v, prec=None: round(float(v or 0), prec) if prec is not None else float(v or 0)
	utils_mod.nowdate = lambda: "2026-12-31"
	utils_mod.nowtime = lambda: "12:00:00"
	utils_mod.today = lambda: "2026-12-31"
	utils_mod.now_datetime = lambda: datetime.datetime(2026, 12, 31, 12, 0, 0)
	utils_mod.getdate = lambda v: datetime.date.fromisoformat(str(v)[:10]) if isinstance(v, str) else v
	utils_mod.get_time = lambda v: v
	utils_mod.escape_html = lambda s: str(s or "").replace("<", "&lt;").replace(">", "&gt;")
	sys.modules["frappe"] = frappe_mod
	sys.modules["frappe.utils"] = utils_mod


_bootstrap_frappe_shim()


def _install_mock_frappe(monkeypatch):
	import frappe
	import frappe.utils as fu

	monkeypatch.setattr(frappe, "get_all", MagicMock(return_value=[]), raising=False)
	monkeypatch.setattr(frappe, "get_roles", lambda *a, **kw: ["System Manager"], raising=False)
	monkeypatch.setattr(frappe, "has_permission", lambda *a, **kw: True, raising=False)
	if not hasattr(frappe, "QueryDeadlockError"):
		monkeypatch.setattr(frappe, "QueryDeadlockError", type("QueryDeadlockError", (Exception,), {}), raising=False)
	monkeypatch.setattr(
		frappe,
		"db",
		types.SimpleNamespace(
			exists=lambda *a, **kw: False,
			get_value=lambda *a, **kw: None,
			get_single_value=lambda *a, **kw: None,
			set_value=lambda *a, **kw: None,
			sql=MagicMock(return_value=[]),
			rollback=MagicMock(),
			transaction_writes=0,
			_disable_transaction_control=0,
		),
		raising=False,
	)
	monkeypatch.setattr(frappe, "session", types.SimpleNamespace(user="Administrator"), raising=False)
	monkeypatch.setattr(fu, "escape_html", lambda s: str(s or "").replace("<", "&lt;").replace(">", "&gt;"), raising=False)
	monkeypatch.setattr(frappe, "utils", fu, raising=False)
	if "frappe.query_builder" not in sys.modules:
		qb_mod = types.ModuleType("frappe.query_builder")
		qb_mod.DocType = lambda name: MagicMock(name=name)
		monkeypatch.setitem(sys.modules, "frappe.query_builder", qb_mod)
	return frappe


def _sample_remnant_only_headers_and_details():
	headers = [
		{
			"name": "MAT-STE-2026-00027",
			"gf_cutting_job": "GF-CUT-2026-00013",
			"gf_glass_stock_flow": "Raw to Cut WIP",
			"gf_created_by_glass_factory": 1,
			"docstatus": 1,
			"posting_date": "2026-12-30",
		}
	]
	details = [
		{
			"parent": "MAT-STE-2026-00027",
			"item_code": "GLS-CLEAR-8MM-3201X2601",
			"qty": 1.0,
			"transfer_qty": 1.0,
			"basic_amount": 83258.01,
			"s_warehouse": "Glass Raw Stock - EML",
			"t_warehouse": "",
			"gf_source_item_role": "Raw Sheet",
			"gf_sales_order_item": None,
		},
		{
			"parent": "MAT-STE-2026-00027",
			"item_code": "GLS-CLEAR-8MM-1575X2403-REM",
			"qty": 1.0,
			"transfer_qty": 1.0,
			"basic_amount": 38515.25,
			"s_warehouse": "",
			"t_warehouse": "Glass Remnants - EML",
			"gf_source_item_role": "Remnant",
			"gf_sales_order_item": None,
		},
		{
			"parent": "MAT-STE-2026-00027",
			"item_code": "GLS-CLEAR-8MM-3181X175-REM",
			"qty": 1.0,
			"transfer_qty": 1.0,
			"basic_amount": 5665.00,
			"s_warehouse": "",
			"t_warehouse": "Glass Remnants - EML",
			"gf_source_item_role": "Remnant",
			"gf_sales_order_item": None,
		},
		{
			"parent": "MAT-STE-2026-00027",
			"item_code": "Glass Scrap",
			"qty": 3.984,
			"transfer_qty": 3.984,
			"basic_amount": 0.0,
			"s_warehouse": "",
			"t_warehouse": "Glass Scrap - EML",
			"gf_source_item_role": "Scrap",
			"gf_sales_order_item": None,
		},
	]
	return headers, details


# ---------------------------------------------------------------------------
# LIVE-001 — Shared manufacturing outcomes & Production Progress Report
# ---------------------------------------------------------------------------


def test_live001_remnant_only_outcome_and_progress_row(monkeypatch):
	frappe = _install_mock_frappe(monkeypatch)
	from glass_factory.glass_factory.manufacturing_outcomes import (
		classify_cutting_job_outcome,
		get_cutting_job_stock_outcomes,
	)
	from glass_factory.glass_factory.report.report_utils import PRODUCTION_STAGES
	import glass_factory.glass_factory.report.glass_production_progress_report.glass_production_progress_report as pr

	monkeypatch.setattr(pr, "fetch_linked_quotation", lambda *a: "")
	monkeypatch.setattr(pr, "fetch_delivery_note_for_so_item", lambda *a: "")
	monkeypatch.setattr(pr, "_linked_stock_entry", lambda *a: "")
	monkeypatch.setattr(
		frappe,
		"get_all",
		lambda doctype, *a, **kw: [{"name": "GF-CUT-2026-00013", "docstatus": 1}] if doctype == "Cutting Job" else [],
		raising=False,
	)

	headers, details = _sample_remnant_only_headers_and_details()
	outcomes = get_cutting_job_stock_outcomes(
		["GF-CUT-2026-00013"],
		se_headers_override=headers,
		se_details_override=details,
		scrap_item="Glass Scrap",
	)
	oc = outcomes["GF-CUT-2026-00013"]
	assert oc["has_submitted_cutting_repack"] is True
	assert oc["submitted_cutting_stock_entries"] == ["MAT-STE-2026-00027"]
	assert oc["cutting_stock_entry"] == "MAT-STE-2026-00027"
	assert oc["posted_cut_wip_qty"] == 0.0
	assert oc["posted_remnant_qty"] == 2.0
	assert oc["posted_scrap_area"] == 3.984
	assert oc["posted_remnant_items"] == ["GLS-CLEAR-8MM-1575X2403-REM", "GLS-CLEAR-8MM-3181X175-REM"]
	assert oc["raw_source_items"] == ["GLS-CLEAR-8MM-3201X2601"]

	cls = classify_cutting_job_outcome(
		cj_docstatus=1,
		cj_status="Cut Stock Posted",
		execution_status="Confirmed",
		total_planned_qty=4.0,
		total_actual_cut_qty=0.0,
		total_actual_remnant_area_m2=4.342,
		has_submitted_cutting_repack=True,
		posted_cut_wip_qty=0.0,
		posted_remnant_qty=2.0,
	)
	assert cls["outcome_code"] == "remnants_only"
	assert cls["stage_label"] == "Cutting Posted — Remnants Only"
	assert cls["processing_eligible"] is False
	assert cls["is_remnants_only"] is True
	assert cls["stage_label"] in PRODUCTION_STAGES

	# Build Production Progress row mirroring live GF-CUT-2026-00013 / MAT-STE-2026-00027
	spec = {"name": "GF-SPEC-2026-00003", "customer": "UAT-GLASS-261227", "company": "EML"}
	so_row = {
		"name": "h077f3re0c",
		"sales_order": "SAL-ORD-2026-00007",
		"qty": 4.0,
		"stock_qty": 4.0,
		"gf_cut_qty": 0.0,
		"gf_processed_qty": 0.0,
		"gf_delivered_qty": 0.0,
	}
	ds = {
		"ordered_qty": 4.0,
		"total_planned_qty": 4.0,
		"total_accepted_qty": 0.0,
		"total_broken_qty": 4.0,
		"remaining_qty": 4.0,
		"active_cutting_jobs": ["GF-CUT-2026-00013"],
		"has_confirmed_execution": True,
		"has_submitted_cutting_job": True,
		"has_execution_in_progress": False,
		"has_total_material_loss": False,
		"has_cancelled_cutting_job": False,
	}
	ss = pr.get_sales_order_item_stock_progress(
		["h077f3re0c"],
		repack1_rows_override=None,
		repack2_rows_override=[],
		processing_input_rows_override=[],
		cutting_jobs_by_soi={"h077f3re0c": ["GF-CUT-2026-00013"]},
		cutting_outcomes_by_cj=outcomes,
	)["h077f3re0c"]
	row = pr.build_progress_row(spec, so_row, {}, demand_summary=ds, stock_summary=ss)
	assert row["qty_accepted"] == 0.0
	assert row["qty_broken"] == 4.0
	assert row["qty_posted_cut_wip"] == 0.0
	assert row["qty_posted_remnants"] == 2.0
	assert row["qty_ready_for_processing"] == 0.0
	assert row["qty_awaiting_repack"] == 0.0
	assert row["qty_remaining_demand"] == 4.0
	assert row["cutting_stock_entry"] == "MAT-STE-2026-00027"
	assert row["current_stage"] == "Cutting Posted — Remnants Only"


@pytest.mark.parametrize(
	"kwargs,expected_stage",
	[
		({"has_cutting_job": True}, "Planned"),
		({"has_execution_in_progress": True, "has_cutting_job": True}, "Execution In Progress"),
		({"has_confirmed_execution": True, "has_cutting_job": True}, "Execution Confirmed — Awaiting Repack"),
		({"has_submitted_cutting_job": True, "has_confirmed_execution": True}, "Cutting Submitted — Awaiting Repack"),
		({"has_submitted_cutting_job": True, "has_draft_cutting_repack": True}, "Cutting Repack Draft"),
		({"has_submitted_cutting_job": True, "has_cancelled_cutting_repack": True}, "Cutting Repack Cancelled"),
		({"has_submitted_cutting_job": True, "has_submitted_cutting_repack": True, "posted_cut_wip_qty": 0, "posted_remnant_qty": 2}, "Cutting Posted — Remnants Only"),
		({"has_submitted_cutting_job": True, "has_submitted_cutting_repack": True, "posted_cut_wip_qty": 0, "posted_remnant_qty": 0}, "Cutting Posted — No Usable Output"),
		({"has_confirmed_execution": True, "has_total_material_loss": True}, "Total Material Loss — Awaiting Finance"),
		({"has_cancelled_cutting_job": True, "sales_order": "SO-1"}, "Cutting Job Cancelled"),
		({"has_submitted_cutting_repack": True, "posted_cut_wip_qty": 4, "cut_qty": 4, "qty_ordered": 4}, "Cut WIP"),
		({"has_submitted_cutting_repack": True, "posted_cut_wip_qty": 4, "processed_qty": 2, "qty_ordered": 4}, "Partially Processed"),
		({"has_submitted_cutting_repack": True, "posted_cut_wip_qty": 4, "processed_qty": 4, "qty_ordered": 4}, "Processed"),
		({"has_submitted_cutting_repack": True, "posted_cut_wip_qty": 4, "processed_qty": 4, "delivered_qty": 4, "qty_ordered": 4}, "Delivered"),
	],
)
def test_live001_all_derived_production_stages(monkeypatch, kwargs, expected_stage):
	_install_mock_frappe(monkeypatch)
	from glass_factory.glass_factory.report.report_utils import PRODUCTION_STAGES, derive_production_stage

	assert expected_stage in PRODUCTION_STAGES
	stage = derive_production_stage(use_detailed_stages=True, **kwargs)
	assert stage == expected_stage


def test_live002_legacy_stage_flag_never_fakes_cut_wip_for_remnants_only(monkeypatch):
	_install_mock_frappe(monkeypatch)
	from glass_factory.glass_factory.report.report_utils import derive_production_stage

	stage = derive_production_stage(
		has_submitted_cutting_job=True,
		has_submitted_cutting_repack=True,
		posted_cut_wip_qty=0.0,
		posted_remnant_qty=2.0,
		use_detailed_stages=False,
	)
	assert stage == "Cutting Posted — Remnants Only"


def test_live002_multi_job_remnant_only_plus_replacement_wip(monkeypatch):
	frappe = _install_mock_frappe(monkeypatch)
	from glass_factory.glass_factory.manufacturing_outcomes import (
		classify_cutting_job_outcome,
		get_cutting_job_stock_outcomes,
	)
	import glass_factory.glass_factory.report.glass_production_progress_report.glass_production_progress_report as pr

	monkeypatch.setattr(pr, "fetch_linked_quotation", lambda *a: "")
	monkeypatch.setattr(pr, "fetch_delivery_note_for_so_item", lambda *a: "")
	monkeypatch.setattr(pr, "_linked_stock_entry", lambda *a: "")
	monkeypatch.setattr(
		frappe,
		"get_all",
		lambda doctype, *a, **kw: [
			{"name": "GF-CUT-2026-00013", "docstatus": 1},
			{"name": "GF-CUT-2026-00014", "docstatus": 1},
		] if doctype == "Cutting Job" else [],
		raising=False,
	)

	headers_a, details_a = _sample_remnant_only_headers_and_details()
	headers = headers_a + [
		{
			"name": "MAT-STE-2026-00028",
			"gf_cutting_job": "GF-CUT-2026-00014",
			"gf_glass_stock_flow": "Raw to Cut WIP",
			"gf_created_by_glass_factory": 1,
			"docstatus": 1,
			"posting_date": "2026-12-31",
		}
	]
	details = details_a + [
		{
			"parent": "MAT-STE-2026-00028",
			"item_code": "GLS-CLEAR-8MM-3201X2601",
			"qty": 1.0,
			"transfer_qty": 1.0,
			"s_warehouse": "Glass Raw Stock - EML",
			"t_warehouse": "",
			"gf_source_item_role": "Raw Sheet",
			"gf_sales_order_item": None,
		},
		{
			"parent": "MAT-STE-2026-00028",
			"item_code": "CUT-1200X800",
			"qty": 4.0,
			"transfer_qty": 4.0,
			"s_warehouse": "",
			"t_warehouse": "Glass Cut WIP - EML",
			"gf_source_item_role": "Cut WIP",
			"gf_sales_order_item": "h077f3re0c",
		},
	]
	outcomes = get_cutting_job_stock_outcomes(
		["GF-CUT-2026-00013", "GF-CUT-2026-00014"],
		se_headers_override=headers,
		se_details_override=details,
		scrap_item="Glass Scrap",
	)
	oc_a = outcomes["GF-CUT-2026-00013"]
	oc_b = outcomes["GF-CUT-2026-00014"]
	assert oc_a["posted_cut_wip_qty"] == 0.0 and oc_a["posted_remnant_qty"] == 2.0
	assert oc_b["posted_cut_wip_qty"] == 4.0 and oc_b["posted_remnant_qty"] == 0.0

	cls_a = classify_cutting_job_outcome(
		cj_docstatus=1,
		cj_status="Cut Stock Posted",
		has_submitted_cutting_repack=True,
		posted_cut_wip_qty=oc_a["posted_cut_wip_qty"],
		posted_remnant_qty=oc_a["posted_remnant_qty"],
	)
	cls_b = classify_cutting_job_outcome(
		cj_docstatus=1,
		cj_status="Cut Stock Posted",
		has_submitted_cutting_repack=True,
		posted_cut_wip_qty=oc_b["posted_cut_wip_qty"],
		posted_remnant_qty=oc_b["posted_remnant_qty"],
	)
	assert cls_a["stage_label"] == "Cutting Posted — Remnants Only"
	assert cls_a["processing_eligible"] is False
	assert cls_b["stage_label"] == "Cut WIP"
	assert cls_b["processing_eligible"] is True

	# Aggregated Production Progress row must show 4 accepted, 0 remaining, 4 WIP — no duplication!
	spec = {"name": "GF-SPEC-2026-00003", "customer": "UAT", "company": "EML"}
	so_row = {"name": "h077f3re0c", "sales_order": "SO-7", "qty": 4.0, "stock_qty": 4.0, "gf_cut_qty": 4.0, "gf_processed_qty": 0.0, "gf_delivered_qty": 0.0}
	ds = {
		"ordered_qty": 4.0,
		"total_planned_qty": 8.0,
		"total_accepted_qty": 4.0,
		"total_broken_qty": 4.0,
		"remaining_qty": 0.0,
		"active_cutting_jobs": ["GF-CUT-2026-00013", "GF-CUT-2026-00014"],
		"has_confirmed_execution": True,
		"has_submitted_cutting_job": True,
	}
	ss = pr.get_sales_order_item_stock_progress(
		["h077f3re0c"],
		repack1_rows_override=None,
		repack2_rows_override=[],
		processing_input_rows_override=[],
		cutting_jobs_by_soi={"h077f3re0c": ["GF-CUT-2026-00013", "GF-CUT-2026-00014"]},
		cutting_outcomes_by_cj=outcomes,
	)["h077f3re0c"]
	row = pr.build_progress_row(spec, so_row, {}, demand_summary=ds, stock_summary=ss)
	assert row["qty_ordered"] == 4.0
	assert row["qty_accepted"] == 4.0
	assert row["qty_broken"] == 4.0
	assert row["qty_remaining_demand"] == 0.0
	assert row["qty_posted_cut_wip"] == 4.0
	assert row["qty_posted_remnants"] == 2.0
	assert row["qty_ready_for_processing"] == 4.0
	assert row["current_stage"] == "Cut WIP"


def test_live001_yield_and_waste_ignores_draft_and_cancelled_repack(monkeypatch):
	_install_mock_frappe(monkeypatch)
	from glass_factory.glass_factory.manufacturing_outcomes import get_cutting_job_stock_outcomes

	headers = [
		{"name": "SE-DRAFT", "gf_cutting_job": "CJ-1", "gf_glass_stock_flow": "Raw to Cut WIP", "gf_created_by_glass_factory": 1, "docstatus": 0},
		{"name": "SE-CANCEL", "gf_cutting_job": "CJ-1", "gf_glass_stock_flow": "Raw to Cut WIP", "gf_created_by_glass_factory": 1, "docstatus": 2},
	]
	details = [
		{"parent": "SE-DRAFT", "item_code": "CUT-1", "qty": 4.0, "t_warehouse": "WIP", "gf_source_item_role": "Cut WIP"},
		{"parent": "SE-CANCEL", "item_code": "CUT-1", "qty": 4.0, "t_warehouse": "WIP", "gf_source_item_role": "Cut WIP"},
	]
	oc = get_cutting_job_stock_outcomes(["CJ-1"], se_headers_override=headers, se_details_override=details)["CJ-1"]
	assert oc["has_submitted_cutting_repack"] is False
	assert oc["has_draft_cutting_repack"] is True
	assert oc["has_cancelled_cutting_repack"] is True
	assert oc["posted_cut_wip_qty"] == 0.0
	assert oc["posted_remnant_qty"] == 0.0
	assert oc["posted_scrap_area"] == 0.0


# ---------------------------------------------------------------------------
# LIVE-003 — Physical Batch-level remnant provenance & valuation allocation
# ---------------------------------------------------------------------------


def test_live003_batch_provenance_ignores_cancelled_and_preserves_transfer_origin(monkeypatch):
	_install_mock_frappe(monkeypatch)
	from glass_factory.glass_factory.report.remnant_inventory.remnant_inventory import (
		resolve_remnant_batch_provenance,
	)

	# Valid origin from GF-CUT-2026-00006 on 2026-12-20, then transferred on 2026-12-28,
	# plus a cancelled movement from GF-CUT-2026-00013 on 2026-12-30.
	prov = resolve_remnant_batch_provenance(
		"GF-CUT-2026-00006-f2i5di5g98-REM",
		inward_movements=[
			{
				"voucher_type": "Stock Entry",
				"voucher_no": "MAT-STE-2026-00027",
				"posting_date": "2026-12-30",
				"posting_time": "10:00:00",
				"qty": 1.0,
				"is_cancelled": 1,
				"se_docstatus": 2,
				"sabb_docstatus": 2,
				"gf_glass_stock_flow": "Raw to Cut WIP",
				"gf_cutting_job": "GF-CUT-2026-00013",
			},
			{
				"voucher_type": "Stock Entry",
				"voucher_no": "MAT-STE-TRANSFER-1",
				"posting_date": "2026-12-28",
				"posting_time": "09:00:00",
				"qty": 1.0,
				"is_cancelled": 0,
				"se_docstatus": 1,
				"sabb_docstatus": 1,
				"se_purpose": "Material Transfer",
				"gf_glass_stock_flow": "",
				"gf_cutting_job": "",
			},
			{
				"voucher_type": "Stock Entry",
				"voucher_no": "MAT-STE-2026-00018",
				"posting_date": "2026-12-20",
				"posting_time": "08:00:00",
				"qty": 1.0,
				"is_cancelled": 0,
				"se_docstatus": 1,
				"sabb_docstatus": 1,
				"se_purpose": "Repack",
				"gf_glass_stock_flow": "Raw to Cut WIP",
				"gf_cutting_job": "GF-CUT-2026-00006",
			},
		],
		batch_meta={"gf_cutting_job": "GF-CUT-2026-00013"},
		cutting_job_meta={
			"GF-CUT-2026-00006": {"docstatus": 1, "status": "Cut Stock Posted"},
			"GF-CUT-2026-00013": {"docstatus": 2, "status": "Cancelled"},
		},
		has_cancelled_cutting_receipt=True,
	)
	assert prov["cutting_job"] == "GF-CUT-2026-00006"
	assert prov["source_voucher"] == "MAT-STE-2026-00018"
	assert prov["receipt_date"] == "2026-12-20"
	assert prov["origin_type"] == "Cutting Job"


def test_live003_batch_provenance_opening_and_source_unavailable(monkeypatch):
	_install_mock_frappe(monkeypatch)
	from glass_factory.glass_factory.report.remnant_inventory.remnant_inventory import (
		resolve_remnant_batch_provenance,
	)

	opening = resolve_remnant_batch_provenance(
		"LEGACY-REM-1",
		inward_movements=[
			{
				"voucher_type": "Stock Reconciliation",
				"voucher_no": "MAT-RECO-1",
				"posting_date": "2026-11-01",
				"qty": 1.0,
				"is_cancelled": 0,
				"sabb_docstatus": 1,
			}
		],
	)
	assert opening["cutting_job"] == ""
	assert opening["source_origin"] == "Opening / Imported"
	assert opening["source_voucher"] == "MAT-RECO-1"
	assert opening["receipt_date"] == "2026-11-01"

	unavail = resolve_remnant_batch_provenance(
		"ORPHAN-REM-1",
		inward_movements=[],
		batch_meta={"gf_cutting_job": "GF-CUT-CANCELLED", "manufacturing_date": "2026-10-05"},
		cutting_job_meta={"GF-CUT-CANCELLED": {"docstatus": 2, "status": "Cancelled"}},
		has_cancelled_cutting_receipt=True,
	)
	assert unavail["cutting_job"] == ""
	assert unavail["source_origin"] == "Source Unavailable"
	assert unavail["receipt_date"] == "2026-10-05"


def test_live003_allocate_batch_valuations_never_duplicates_bin_value(monkeypatch):
	_install_mock_frappe(monkeypatch)
	from glass_factory.glass_factory.report.remnant_inventory.remnant_inventory import (
		allocate_batch_valuations,
	)

	# Single batch matching Bin
	single = allocate_batch_valuations(
		[{"batch_no": "B1", "qty": 1.0, "ledger_stock_value": 38515.25}],
		bin_qty=1.0,
		bin_stock_value=38515.25,
		bin_valuation_rate=38515.25,
	)
	assert single == [{"valuation_rate": 38515.25, "total_value": 38515.25, "valuation_basis": "Batch Ledger"}]

	# Multiple batches reconciling to Bin.stock_value -> exact Batch Ledger
	multi_ledger = allocate_batch_valuations(
		[
			{"batch_no": "B1", "qty": 1.0, "ledger_stock_value": 40000.0},
			{"batch_no": "B2", "qty": 1.0, "ledger_stock_value": 25000.0},
		],
		bin_qty=2.0,
		bin_stock_value=65000.0,
		bin_valuation_rate=32500.0,
	)
	assert sum(r["total_value"] for r in multi_ledger) == 65000.0
	assert [r["valuation_basis"] for r in multi_ledger] == ["Batch Ledger", "Batch Ledger"]

	# Multiple batches with unreconciled ledger -> Warehouse Average split summing to exact Bin.stock_value
	multi_avg = allocate_batch_valuations(
		[
			{"batch_no": "B1", "qty": 1.0, "ledger_stock_value": 0.0},
			{"batch_no": "B2", "qty": 2.0, "ledger_stock_value": 0.0},
		],
		bin_qty=3.0,
		bin_stock_value=100.0,
		bin_valuation_rate=33.33,
	)
	assert round(sum(r["total_value"] for r in multi_avg), 2) == 100.0
	assert all(r["valuation_basis"] == "Warehouse Average" for r in multi_avg)


def test_live003_remnant_html_multi_source_badge_and_cost_redaction(monkeypatch):
	_install_mock_frappe(monkeypatch)
	import glass_factory.glass_factory.report.remnant_inventory.remnant_inventory as ri

	data = [
		{
			"item_code": "GLS-CLEAR-8MM-1575X2403-REM",
			"batch_no": "B-A",
			"parent_item": "GLS-CLEAR-8MM-1575X2403",
			"size_label": "XL",
			"length_mm": 1575,
			"width_mm": 2403,
			"area_m2": 3.785,
			"qty_on_hand": 1.0,
			"warehouse": "Glass Remnants - EML",
			"company": "EML",
			"cutting_job": "CJ-A",
			"source_origin": "CJ-A",
			"total_value": 38515.25,
		},
		{
			"item_code": "GLS-CLEAR-8MM-1575X2403-REM",
			"batch_no": "B-B",
			"parent_item": "GLS-CLEAR-8MM-1575X2403",
			"size_label": "XL",
			"length_mm": 1575,
			"width_mm": 2403,
			"area_m2": 3.785,
			"qty_on_hand": 1.0,
			"warehouse": "Glass Remnants - EML",
			"company": "EML",
			"cutting_job": "CJ-B",
			"source_origin": "CJ-B",
			"total_value": 39000.00,
		},
	]
	html_hidden = ri._message(data, {}, show_costs=False)
	assert "Multiple Sources (2 batches)" in html_hidden
	assert "38,515.25" not in html_hidden
	assert "39,000.00" not in html_hidden

	html_shown = ri._message(data, {}, show_costs=True)
	assert "Multiple Sources (2 batches)" in html_shown
	assert "77,515.25" in html_shown

	# Columns redact valuation fields when show_costs=False
	cols_hidden = {c["fieldname"] for c in ri._columns(show_costs=False)}
	assert "valuation_rate" not in cols_hidden
	assert "total_value" not in cols_hidden
	assert "valuation_basis" not in cols_hidden


# ---------------------------------------------------------------------------
# OPT252-OBS-001 — Outstanding soft allocation math & reference lifecycle
# ---------------------------------------------------------------------------


def test_obs001_outstanding_allocation_reference_lifecycle():
	from glass_factory.glass_factory.optimization.lifecycle import compute_outstanding_allocation_qty

	# Initial: Phys=3, Alloc=0 -> Avail=3
	assert compute_outstanding_allocation_qty(0.0, 0.0) == 0.0
	assert 3.0 - compute_outstanding_allocation_qty(0.0, 0.0) == 3.0

	# Approved/applied plan: Phys=3, Alloc=1, Consumed=0 -> Outstanding=1, Avail=2
	out_applied = compute_outstanding_allocation_qty(1.0, 0.0)
	assert out_applied == 1.0
	assert 3.0 - out_applied == 2.0

	# Draft Repack #1: still Phys=3, Consumed=0 -> Outstanding=1, Avail=2
	assert 3.0 - compute_outstanding_allocation_qty(1.0, 0.0) == 2.0

	# Submitted Repack #1 consuming 1: Phys=2, Consumed=1 -> Outstanding=0, Avail=2 (NO double deduction!)
	out_posted = compute_outstanding_allocation_qty(1.0, 1.0)
	assert out_posted == 0.0
	assert 2.0 - out_posted == 2.0

	# After Repack #1 cancelled (CJ still active): Phys=3, Consumed=0 -> Outstanding=1, Avail=2
	out_repack_cancel = compute_outstanding_allocation_qty(1.0, 0.0)
	assert out_repack_cancel == 1.0
	assert 3.0 - out_repack_cancel == 2.0

	# Over-consumption clamps cleanly to 0 (never negative)
	assert compute_outstanding_allocation_qty(1.0, 2.0) == 0.0


# ---------------------------------------------------------------------------
# A1.4 — lock_job() respects _disable_transaction_control
# ---------------------------------------------------------------------------


def test_a14_lock_job_skips_rollback_when_transaction_control_disabled(monkeypatch):
	frappe = _install_mock_frappe(monkeypatch)
	import glass_factory.glass_factory.stock_movements as sm
	from glass_factory.glass_factory.stock_movements import lock_job

	monkeypatch.setattr(sm, "frappe", frappe)
	rollback_mock = MagicMock()
	frappe.db.rollback = rollback_mock
	frappe.db.transaction_writes = 0
	frappe.db._disable_transaction_control = 1

	sentinel = object()
	monkeypatch.setattr(frappe, "get_doc", lambda dt, name, for_update=False: sentinel, raising=False)

	assert lock_job("Cutting Job", "GF-CUT-TEST") is sentinel
	rollback_mock.assert_not_called()

	# Deadlock retry must also NOT call rollback when transaction control is disabled
	def _raise_deadlock(dt, name, for_update=False):
		raise frappe.QueryDeadlockError("1020")

	monkeypatch.setattr(frappe, "get_doc", _raise_deadlock, raising=False)
	with pytest.raises(frappe.QueryDeadlockError):
		lock_job("Cutting Job", "GF-CUT-TEST")
	rollback_mock.assert_not_called()

	# Normal path (transaction control enabled, 0 writes) DOES start fresh snapshot
	frappe.db._disable_transaction_control = 0
	monkeypatch.setattr(frappe, "get_doc", lambda dt, name, for_update=False: sentinel, raising=False)
	assert lock_job("Cutting Job", "GF-CUT-TEST") is sentinel
	rollback_mock.assert_called_once()

"""OPT-2.5.1 Hotfix Regression Suite (isolated, zero DB required).

Covers:
- P1 (OPT25-LIVE-001): Field-aware server-controlled execution metadata guards,
  exact microsecond preservation, proven Desk whole-second string handling, and
  strict rejection of tampering/clearing/submit-time child edits.
- P2 (OPT25-LIVE-002): Production Progress Report separation of confirmed physical
  acceptance vs posted Cut WIP vs ready-for-processing, full lifecycle table,
  multi-SO/multi-CJ, identical item codes, zero accepted output, legacy compatibility,
  stage filtering, export columns, and GlassProcessingJob posted Cut WIP gating.
- P3.1: Clear Plan area refresh for empty drafts and restored manual source rows.
- P3.2: Sales Order duplication hygiene (`no_copy=1` + `before_insert` reset).
- OPT-2.5 reference reconciliation & three-way KPIs preservation.
"""

from __future__ import annotations

import datetime
import json
import sys
import types
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest

APP_ROOT = Path(__file__).resolve().parents[2]


def _bootstrap_frappe_shim() -> None:
	# Match test_opt2_5_actual_cutting_execution.py: NEVER inject erpnext or
	# frappe.query_builder globally at import time (breaks pytest.importorskip).
	if "frappe" in sys.modules:
		return
	frappe_mod = types.ModuleType("frappe")
	frappe_mod.ValidationError = type("ValidationError", (Exception,), {})
	frappe_mod.PermissionError = type("PermissionError", (Exception,), {})
	frappe_mod._ = lambda s: s
	frappe_mod._dict = dict
	frappe_mod.throw = lambda msg, exc=None, title=None: (_ for _ in ()).throw((exc or frappe_mod.ValidationError)(msg))
	frappe_mod.whitelist = lambda fn=None, **kw: fn if fn is not None else (lambda f: f)
	frappe_mod.validate_and_sanitize_search_inputs = lambda fn: fn
	frappe_mod.has_permission = lambda *a, **kw: True
	frappe_mod.get_roles = lambda *a, **kw: []
	frappe_mod.session = types.SimpleNamespace(user="Administrator")
	frappe_mod.get_precision = lambda *a, **kw: 3
	frappe_mod.db = types.SimpleNamespace(
		exists=lambda *a, **kw: False,
		get_value=lambda *a, **kw: None,
		get_single_value=lambda *a, **kw: None,
		set_value=lambda *a, **kw: None,
		sql=None,
	)
	utils_mod = types.ModuleType("frappe.utils")
	utils_mod.cint = lambda v: int(v or 0)
	utils_mod.flt = lambda v, prec=None: round(float(v or 0), prec) if prec is not None else float(v or 0)
	utils_mod.nowdate = lambda: "2026-12-29"
	utils_mod.nowtime = lambda: "15:00:00"
	utils_mod.today = lambda: "2026-12-29"
	utils_mod.now_datetime = lambda: datetime.datetime(2026, 12, 29, 15, 0, 0, 504016)
	utils_mod.getdate = lambda v: v
	utils_mod.get_time = lambda v: v
	sys.modules["frappe"] = frappe_mod
	sys.modules["frappe.utils"] = utils_mod


_bootstrap_frappe_shim()

from glass_factory.glass_factory.cutting_execution import (
	EXECUTION_STATUS_CONFIRMED,
	EXECUTION_STATUS_IN_PROGRESS,
	EXECUTION_STATUS_LEGACY,
	EXECUTION_STATUS_NOT_STARTED,
	REMNANT_STATUS_DAMAGED_LOST,
	REMNANT_STATUS_MODIFIED,
	_server_datetime_matches_persisted,
	get_sales_order_item_demand_summary,
	guard_server_managed_execution_fields,
	initialize_execution_on_job,
	sync_execution_totals_on_job,
)
from glass_factory.glass_factory.optimization.lifecycle import (
	_opt2_field_matches,
	clear_plan_from_job_object,
	compute_source_row_digest,
)


class _DocLike(dict):
	def __init__(self, *args, is_new_doc: bool = False, before: dict | None = None, **kwargs):
		super().__init__(*args, **kwargs)
		self._is_new = is_new_doc
		self._before = before
		self.flags = types.SimpleNamespace(gf_exec_server_write=False, gf_opt2_server_write=False)
		self.meta = MagicMock()
		self.meta.has_field.return_value = True

	def is_new(self) -> bool:
		return self._is_new

	def get_doc_before_save(self):
		return self._before

	def set(self, k, v):
		self[k] = v

	def append(self, k, row):
		self.setdefault(k, []).append(_DocLike(row))

	def __getattr__(self, k):
		return self.get(k)

	def __setattr__(self, k, v):
		if k.startswith("_") or k in ("flags", "meta"):
			object.__setattr__(self, k, v)
		else:
			self[k] = v


class _FakeFrappeDoc:
	"""Non-dict Document stand-in so `isinstance(doc, dict)` is False (matches real Frappe)."""

	def __init__(self, **kwargs):
		object.__setattr__(self, "_data", dict(kwargs))
		object.__setattr__(self, "flags", types.SimpleNamespace(gf_exec_server_write=False, gf_opt2_server_write=False))
		meta = MagicMock()
		meta.has_field.return_value = True
		object.__setattr__(self, "meta", meta)

	def get(self, key, default=None):
		return self._data.get(key, default)

	def set(self, key, val):
		self._data[key] = list(val) if isinstance(val, list) else val

	def append(self, key, row):
		rows = self._data.setdefault(key, [])
		rows.append(_DocLike(row) if isinstance(row, dict) else row)

	def __getattr__(self, key):
		return self._data.get(key)

	def __setattr__(self, key, val):
		self._data[key] = val


def _install_mock_frappe(monkeypatch):
	fake_frappe = types.ModuleType("frappe")
	fake_frappe.__path__ = []
	fake_frappe.ValidationError = type("ValidationError", (Exception,), {})
	fake_frappe.PermissionError = type("PermissionError", (Exception,), {})
	fake_frappe._ = lambda s: s
	fake_frappe._dict = _DocLike
	fake_frappe.throw = lambda msg, exc=None, title=None: (_ for _ in ()).throw((exc or fake_frappe.ValidationError)(msg))
	fake_frappe.whitelist = lambda fn=None, **kw: fn if fn is not None else (lambda f: f)
	fake_frappe.validate_and_sanitize_search_inputs = lambda fn: fn
	fake_frappe.has_permission = lambda *a, **kw: True
	fake_frappe.get_roles = lambda *a, **kw: []
	fake_frappe.get_precision = lambda *a, **kw: 3
	fake_frappe.session = types.SimpleNamespace(user="op@example.com")
	fake_frappe.get_all = lambda *a, **kw: []
	fake_frappe.db = types.SimpleNamespace(
		exists=lambda *a, **kw: False,
		get_value=lambda *a, **kw: None,
		get_single_value=lambda *a, **kw: None,
		set_value=lambda *a, **kw: None,
		sql=None,
	)

	fake_utils = types.ModuleType("frappe.utils")
	fake_utils.cint = lambda v: int(v or 0)
	fake_utils.flt = lambda v, prec=None: round(float(v or 0), prec) if prec is not None else float(v or 0)
	fake_utils.get_datetime = lambda v: datetime.datetime.now() if v is None else (
		v if isinstance(v, datetime.datetime) else datetime.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
	)
	fake_utils.get_system_timezone = lambda: "UTC"
	fake_utils.now_datetime = lambda: datetime.datetime(2026, 12, 29, 15, 0, 0, 504016)
	fake_utils.getdate = lambda v: v
	fake_utils.today = lambda: "2026-12-29"
	fake_utils.nowdate = lambda: "2026-12-29"
	fake_utils.nowtime = lambda: "15:00:00"
	fake_utils.get_time = lambda v: v
	fake_frappe.utils = fake_utils

	fake_qb = types.ModuleType("frappe.query_builder")
	fake_qb.__path__ = []
	fake_qb.DocType = lambda name: MagicMock()
	fake_qb.Order = types.SimpleNamespace(asc="ASC", desc="DESC")
	fake_qb_fns = types.ModuleType("frappe.query_builder.functions")
	fake_qb_fns.Sum = lambda *a, **kw: MagicMock()
	fake_qb.functions = fake_qb_fns
	fake_frappe.query_builder = fake_qb

	fake_model = types.ModuleType("frappe.model")
	fake_model.__path__ = []
	fake_doc_mod = types.ModuleType("frappe.model.document")
	fake_doc_mod.Document = type("Document", (), {})

	modules = {
		"frappe": fake_frappe,
		"frappe.utils": fake_utils,
		"frappe.query_builder": fake_qb,
		"frappe.query_builder.functions": fake_qb_fns,
		"frappe.model": fake_model,
		"frappe.model.document": fake_doc_mod,
	}
	for name in (
		"erpnext",
		"erpnext.stock",
		"erpnext.stock.utils",
		"erpnext.stock.doctype",
		"erpnext.stock.doctype.item",
		"erpnext.stock.doctype.item.item",
		"erpnext.stock.doctype.batch",
		"erpnext.stock.doctype.batch.batch",
	):
		m = types.ModuleType(name)
		m.__path__ = []
		modules[name] = m
	modules["erpnext.stock.doctype.item.item"].get_item_defaults = lambda *a, **kw: {}
	modules["erpnext.stock.utils"].get_incoming_rate = lambda *a, **kw: 0.0
	modules["erpnext.stock.doctype.batch.batch"].get_batch_qty = lambda *a, **kw: 0.0

	for name, mod in modules.items():
		monkeypatch.setitem(sys.modules, name, mod)

	for mod_name, mod in list(sys.modules.items()):
		if (
			mod is not None
			and mod_name.startswith("glass_factory.")
			and ".tests" not in mod_name
			and isinstance(getattr(mod, "frappe", None), types.ModuleType)
		):
			monkeypatch.setattr(mod, "frappe", fake_frappe)
	return fake_frappe


def _confirmed_pair(**overrides):
	persisted_ts = datetime.datetime(2026, 12, 29, 18, 58, 2, 504016)
	base = {
		"name": "GF-CUT-1",
		"docstatus": 0,
		"execution_status": EXECUTION_STATUS_CONFIRMED,
		"execution_confirmed_by": "op@example.com",
		"execution_confirmed_on": persisted_ts,
		"execution_fingerprint": "a" * 64,
		"pieces": [_DocLike(name="P1", sales_order="SO-1", sales_order_item="SOI-1", raw_sheet_item="RAW", cut_wip_item="WIP", final_item="FIN", length_mm=1200.0, width_mm=800.0, qty_required=4.0, qty_assigned=4.0, qty_planned=4.0, qty_cut=3.0, qty_broken=1.0, broken_reason="snap", execution_notes="")],
		"source_sheets": [_DocLike(name="S1", item_code="RAW", source_role="Raw Sheet", warehouse="WH", batch_no="B1", length_mm=3201.0, width_mm=2601.0, qty_consumed=1.0)],
		"actual_remnants": [],
		"piece_sheet_allocations": [],
	}
	inc = {k: (list(v) if isinstance(v, list) else v) for k, v in base.items()}
	inc["pieces"] = [_DocLike(dict(p)) for p in base["pieces"]]
	inc["source_sheets"] = [_DocLike(dict(s)) for s in base["source_sheets"]]
	inc.update(overrides)
	return _DocLike(inc, before=_DocLike(base)), persisted_ts


# ---------------------------------------------------------------------------
# P1 — Server-controlled datetime comparison & Submit immutability
# ---------------------------------------------------------------------------


def test_p1_legitimate_datetime_representations_preserve_microseconds(monkeypatch):
	_install_mock_frappe(monkeypatch)
	persisted = datetime.datetime(2026, 12, 29, 18, 58, 2, 504016)

	for incoming in (
		persisted,
		"2026-12-29 18:58:02.504016",
		"2026-12-29T18:58:02.504016",
		" 2026-12-29 18:58:02.504016 ",
		"2026-12-29 18:58:02",  # exact Desk moment.js whole-second string
		"2026-12-29T18:58:02",
		"2026-12-29T18:58:02Z",  # UTC aware whole-second ISO (sys_tz=UTC)
		"2026-12-29T18:58:02.504016+00:00",
	):
		ok, auth_val = _server_datetime_matches_persisted(incoming, persisted)
		assert ok is True, f"Expected legitimate format {incoming!r} to pass"
		assert auth_val == persisted and auth_val.microsecond == 504016

	# Both empty (None vs "") allowed and retains persisted value
	ok_empty, auth_empty = _server_datetime_matches_persisted("", None)
	assert ok_empty is True and auth_empty is None


def test_p1_unauthorized_datetime_and_metadata_changes_rejected(monkeypatch):
	ff = _install_mock_frappe(monkeypatch)
	persisted = datetime.datetime(2026, 12, 29, 18, 58, 2, 504016)

	for bad in (
		"2026-12-29 18:58:03.504016",  # +1s
		"2026-12-29 18:58:03",         # +1s whole second
		"2026-12-29 18:58:02.504017",  # +1us
		"2026-12-29 18:58:02.000000",  # explicit .000000 mismatch
		datetime.datetime(2026, 12, 29, 18, 58, 2, 0),  # mutated Python datetime object
		datetime.date(2026, 12, 29),   # bare date rejected
		"2026-12-29",                  # date-only string rejected
		None,
		"",
		12345,
		"not-a-date",
	):
		ok, _ = _server_datetime_matches_persisted(bad, persisted)
		assert ok is False, f"Expected tampered value {bad!r} to be rejected"

	# Guard rejects unauthorized identity / status / fingerprint / timestamp edits
	for field, bad_val in [
		("execution_confirmed_on", "2026-12-29 18:58:03.504016"),
		("execution_confirmed_on", ""),
		("execution_confirmed_by", "attacker@example.com"),
		("execution_status", EXECUTION_STATUS_IN_PROGRESS),
		("execution_status", EXECUTION_STATUS_LEGACY),
		("execution_fingerprint", "b" * 64),
	]:
		doc, _ = _confirmed_pair(**{field: bad_val})
		with pytest.raises(ff.PermissionError):
			guard_server_managed_execution_fields(doc)

	# Guard preserves authoritative persisted timestamp when valid Desk JSON arrives on Submit
	doc_ok, orig_ts = _confirmed_pair(docstatus=1, execution_confirmed_on="2026-12-29 18:58:02")
	guard_server_managed_execution_fields(doc_ok)
	assert doc_ok.execution_confirmed_on == orig_ts

	# Guard catches physical quantity tamper even during Draft -> Submit (docstatus=1)!
	doc_tampered, _ = _confirmed_pair(docstatus=1)
	doc_tampered.pieces[0]["qty_cut"] = 4.0
	doc_tampered.pieces[0]["qty_broken"] = 0.0
	with pytest.raises(ff.ValidationError, match="Reopen Execution"):
		guard_server_managed_execution_fields(doc_tampered)

	# Decimal vs float equivalence in _rows_signature prevents false mismatches
	doc_dec, _ = _confirmed_pair(docstatus=1)
	doc_dec.pieces[0]["qty_cut"] = Decimal("3.000000")
	doc_dec.pieces[0]["qty_broken"] = Decimal("1.000000")
	guard_server_managed_execution_fields(doc_dec)


def test_p1_opt2_field_matches_prevents_none_vs_empty_and_float_false_mismatch():
	assert _opt2_field_matches("", None, "cutting_plan_fingerprint") is True
	assert _opt2_field_matches(None, "", "gf_reconciled_sources_snapshot_json") is True
	assert _opt2_field_matches("abc", "def", "cutting_plan_fingerprint") is False
	assert _opt2_field_matches("1", 1, "applied_plan_revision") is True
	assert _opt2_field_matches(34.59, Decimal("34.590000"), "cutting_plan_yield_pct") is True
	assert _opt2_field_matches(34.59, 34.60, "cutting_plan_yield_pct") is False


# ---------------------------------------------------------------------------
# P2 — Progress Report lifecycle, attribution & Processing Job eligibility
# ---------------------------------------------------------------------------


def test_p2_full_lifecycle_table_and_stage_transitions(monkeypatch):
	_install_mock_frappe(monkeypatch)
	from glass_factory.glass_factory.report.report_utils import PRODUCTION_STAGES
	import glass_factory.glass_factory.report.glass_production_progress_report.glass_production_progress_report as pr

	monkeypatch.setattr(pr, "fetch_linked_quotation", lambda *a: "")
	monkeypatch.setattr(pr, "fetch_delivery_note_for_so_item", lambda *a: "")
	monkeypatch.setattr(pr, "_linked_stock_entry", lambda *a: "")

	# Verify export column names expose distinct manufacturing metrics
	col_names = {c["fieldname"]: c["label"] for c in pr._columns()}
	assert col_names["qty_accepted"] == "Accepted Qty"
	assert col_names["qty_awaiting_repack"] == "Awaiting Repack Qty"
	assert col_names["qty_posted_cut_wip"] == "Posted Cut WIP Qty"
	assert col_names["qty_ready_for_processing"] == "Ready for Processing Qty"

	spec = {"name": "GF-SPEC-1", "customer": "Acme", "company": "EML"}
	so_row = {"name": "SOI-1", "sales_order": "SO-1", "qty": 4, "stock_qty": 4, "gf_cut_qty": 0, "gf_processed_qty": 0, "gf_delivered_qty": 0}

	cases = [
		("Planned", {"total_planned_qty": 4, "total_accepted_qty": 0, "total_broken_qty": None, "remaining_qty": 0, "active_cutting_jobs": ["CJ-1"], "has_confirmed_execution": False, "has_submitted_cutting_job": False}, [], [], [], 0, 0, 0, 0, 0, "Planned"),
		("Execution confirmed", {"total_planned_qty": 4, "total_accepted_qty": 3, "total_broken_qty": 1, "remaining_qty": 1, "active_cutting_jobs": ["CJ-1"], "has_confirmed_execution": True, "has_submitted_cutting_job": False}, [], [], [], 3, 3, 0, 0, 0, "Execution Confirmed — Awaiting Repack"),
		("CJ submitted", {"total_planned_qty": 4, "total_accepted_qty": 3, "total_broken_qty": 1, "remaining_qty": 1, "active_cutting_jobs": ["CJ-1"], "has_confirmed_execution": True, "has_submitted_cutting_job": True}, [], [], [], 3, 3, 0, 0, 0, "Cutting Submitted — Awaiting Repack"),
		("Repack #1 draft", {"total_planned_qty": 4, "total_accepted_qty": 3, "total_broken_qty": 1, "remaining_qty": 1, "active_cutting_jobs": ["CJ-1"], "has_confirmed_execution": True, "has_submitted_cutting_job": True}, [{"docstatus": 0, "sales_order_item": "SOI-1", "qty": 3}], [], [], 3, 3, 0, 0, 0, "Cutting Submitted — Awaiting Repack"),
		("Repack #1 submitted", {"total_planned_qty": 4, "total_accepted_qty": 3, "total_broken_qty": 1, "remaining_qty": 1, "active_cutting_jobs": ["CJ-1"], "has_confirmed_execution": True, "has_submitted_cutting_job": True}, [{"docstatus": 1, "sales_order_item": "SOI-1", "qty": 3, "stock_entry": "SE-1"}], [], [], 3, 0, 3, 3, 0, "Cut WIP"),
		("Two consumed (PJ)", {"total_planned_qty": 4, "total_accepted_qty": 3, "total_broken_qty": 1, "remaining_qty": 1, "active_cutting_jobs": ["CJ-1"], "has_confirmed_execution": True, "has_submitted_cutting_job": True}, [{"docstatus": 1, "sales_order_item": "SOI-1", "qty": 3, "stock_entry": "SE-1"}], [], [{"docstatus": 1, "parent": "PJ-1", "sales_order_item": "SOI-1", "qty": 2, "status": "Processing In Progress"}], 3, 0, 3, 1, 0, "Processing Pending"),
		("Two processed (Repack #2)", {"total_planned_qty": 4, "total_accepted_qty": 3, "total_broken_qty": 1, "remaining_qty": 1, "active_cutting_jobs": ["CJ-1"], "has_confirmed_execution": True, "has_submitted_cutting_job": True}, [{"docstatus": 1, "sales_order_item": "SOI-1", "qty": 3, "stock_entry": "SE-1"}], [{"docstatus": 1, "sales_order_item": "SOI-1", "qty": 2, "gf_source_item_role": "Cut WIP", "processing_job": "PJ-1", "s_warehouse": "WIP"}, {"docstatus": 1, "sales_order_item": "SOI-1", "qty": 2, "gf_source_item_role": "Final", "processing_job": "PJ-1", "t_warehouse": "FG"}], [{"docstatus": 1, "parent": "PJ-1", "sales_order_item": "SOI-1", "qty": 2, "status": "Final Stock Posted"}], 3, 0, 3, 1, 2, "Partially Processed"),
		("All 3 consumed", {"total_planned_qty": 4, "total_accepted_qty": 3, "total_broken_qty": 1, "remaining_qty": 1, "active_cutting_jobs": ["CJ-1"], "has_confirmed_execution": True, "has_submitted_cutting_job": True}, [{"docstatus": 1, "sales_order_item": "SOI-1", "qty": 3, "stock_entry": "SE-1"}], [{"docstatus": 1, "sales_order_item": "SOI-1", "qty": 3, "gf_source_item_role": "Final", "processing_job": "PJ-1", "t_warehouse": "FG"}], [{"docstatus": 1, "parent": "PJ-1", "sales_order_item": "SOI-1", "qty": 3, "status": "Completed"}], 3, 0, 3, 0, 3, "Partially Processed"),
		("Repack #1 cancelled", {"total_planned_qty": 4, "total_accepted_qty": 3, "total_broken_qty": 1, "remaining_qty": 1, "active_cutting_jobs": ["CJ-1"], "has_confirmed_execution": True, "has_submitted_cutting_job": True}, [{"docstatus": 2, "sales_order_item": "SOI-1", "qty": 3, "stock_entry": "SE-1"}], [], [], 3, 3, 0, 0, 0, "Cutting Submitted — Awaiting Repack"),
		("Zero accepted output", {"total_planned_qty": 4, "total_accepted_qty": 0, "total_broken_qty": 4, "remaining_qty": 4, "active_cutting_jobs": ["CJ-1"], "has_confirmed_execution": True, "has_submitted_cutting_job": True}, [], [], [], 0, 0, 0, 0, 0, "Cutting Submitted — Awaiting Repack"),
	]

	for label, ds, r1, r2, pji, e_acc, e_await, e_wip, e_ready, e_proc, e_stage in cases:
		ss = pr.get_sales_order_item_stock_progress(
			["SOI-1"],
			repack1_rows_override=r1,
			repack2_rows_override=r2,
			processing_input_rows_override=pji,
		)["SOI-1"]
		row = pr.build_progress_row(spec, so_row, {}, demand_summary=ds, stock_summary=ss)
		assert row["qty_accepted"] == e_acc, label
		assert row["qty_awaiting_repack"] == e_await, label
		assert row["qty_posted_cut_wip"] == e_wip, label
		assert row["qty_ready_for_processing"] == e_ready, label
		assert row["qty_processed"] == e_proc, label
		assert row["current_stage"] == e_stage, f"{label}: got {row['current_stage']!r}"
		assert row["current_stage"] in PRODUCTION_STAGES


def test_p2_mixed_jobs_multi_so_identical_items_legacy_and_delivered(monkeypatch):
	_install_mock_frappe(monkeypatch)
	from glass_factory.glass_factory.report.report_utils import derive_production_stage
	import glass_factory.glass_factory.report.glass_production_progress_report.glass_production_progress_report as pr

	monkeypatch.setattr(pr, "fetch_linked_quotation", lambda *a: "")
	monkeypatch.setattr(pr, "fetch_delivery_note_for_so_item", lambda *a: "")
	monkeypatch.setattr(pr, "_linked_stock_entry", lambda *a: "")

	# Unconfirmed In Progress draft qty_cut MUST NOT be counted as accepted!
	ds_unconf = get_sales_order_item_demand_summary(
		["SOI-A"],
		records_override=[{
			"parent": "CJ-IP", "sales_order_item": "SOI-A", "docstatus": 0, "status": "Planned",
			"execution_status": EXECUTION_STATUS_IN_PROGRESS, "qty_required": 4, "qty_assigned": 4,
			"qty_planned": 4, "qty_cut": 3, "qty_broken": 0,
		}],
		ordered_qty_override={"SOI-A": 4.0},
	)["SOI-A"]
	assert ds_unconf["total_accepted_qty"] == 0.0

	# Mixed posted (3) + unposted replacement confirmed (1) -> Accepted=4, Awaiting=1, Posted=3, Ready=3, Rem=0
	ds_mix = get_sales_order_item_demand_summary(
		["SOI-A"],
		records_override=[
			{"parent": "CJ-1", "sales_order_item": "SOI-A", "docstatus": 1, "status": "Cut Stock Posted", "execution_status": EXECUTION_STATUS_CONFIRMED, "qty_required": 4, "qty_assigned": 4, "qty_planned": 4, "qty_cut": 3, "qty_broken": 1},
			{"parent": "CJ-2", "sales_order_item": "SOI-A", "docstatus": 0, "status": "Planned", "execution_status": EXECUTION_STATUS_CONFIRMED, "qty_required": 1, "qty_assigned": 1, "qty_planned": 1, "qty_cut": 1, "qty_broken": 0},
		],
		ordered_qty_override={"SOI-A": 4.0},
	)["SOI-A"]
	assert ds_mix["total_accepted_qty"] == 4.0
	assert ds_mix["total_broken_qty"] == 1.0
	assert ds_mix["remaining_qty"] == 0.0

	# Multiple Sales Orders in one Cutting Job + identical item_code on separate SO lines
	ds_multi = get_sales_order_item_demand_summary(
		["SOI-1", "SOI-2"],
		records_override=[
			{"parent": "CJ-SHARED", "sales_order_item": "SOI-1", "docstatus": 1, "status": "Cut Stock Posted", "execution_status": EXECUTION_STATUS_CONFIRMED, "qty_required": 3, "qty_assigned": 3, "qty_planned": 3, "qty_cut": 3, "qty_broken": 0},
			{"parent": "CJ-SHARED", "sales_order_item": "SOI-2", "docstatus": 1, "status": "Cut Stock Posted", "execution_status": EXECUTION_STATUS_CONFIRMED, "qty_required": 2, "qty_assigned": 2, "qty_planned": 2, "qty_cut": 2, "qty_broken": 0},
		],
		ordered_qty_override={"SOI-1": 3.0, "SOI-2": 2.0},
	)
	assert ds_multi["SOI-1"]["total_accepted_qty"] == 3.0
	assert ds_multi["SOI-2"]["total_accepted_qty"] == 2.0

	stock = pr.get_sales_order_item_stock_progress(
		["SOI-1", "SOI-2"],
		repack1_rows_override=[
			{"docstatus": 1, "sales_order_item": "SOI-1", "qty": 3, "stock_entry": "SE-1"},
			{"docstatus": 1, "sales_order_item": "SOI-2", "qty": 2, "stock_entry": "SE-2"},
		],
		repack2_rows_override=[],
		processing_input_rows_override=[],
	)
	assert stock["SOI-1"]["posted_cut_wip_qty"] == 3.0
	assert stock["SOI-2"]["posted_cut_wip_qty"] == 2.0

	# Processed and Delivered stages + stage filter
	assert derive_production_stage(sales_order="SO-1", qty_ordered=4, posted_cut_wip_qty=4, processed_qty=4, use_detailed_stages=True) == "Processed"
	assert derive_production_stage(sales_order="SO-1", qty_ordered=4, posted_cut_wip_qty=4, processed_qty=4, delivered_qty=4, use_detailed_stages=True) == "Delivered"

	spec = {"name": "GF-SPEC-1", "customer": "C", "company": "EML"}
	so_row = {"name": "SOI-A", "sales_order": "SO-1", "qty": 4, "stock_qty": 4, "gf_delivered_qty": 0}
	filtered_out = pr.build_progress_row(spec, so_row, {"stage": "Cut WIP"}, demand_summary=ds_unconf, stock_summary={"posted_cut_wip_qty": 0, "processed_qty": 0, "ready_for_processing_qty": 0})
	assert filtered_out == {}

	# Legacy row preserves qty_broken=None (never fabricated 0)
	ds_leg = get_sales_order_item_demand_summary(
		["SOI-L"],
		records_override=[{"parent": "CJ-L", "sales_order_item": "SOI-L", "docstatus": 1, "status": "Cut Stock Posted", "execution_status": EXECUTION_STATUS_LEGACY, "qty_required": 2, "qty_assigned": 2, "qty_planned": 2, "qty_cut": 2, "qty_broken": None}],
		ordered_qty_override={"SOI-L": 2.0},
	)["SOI-L"]
	assert ds_leg["total_broken_qty"] is None


def test_p2_processing_job_rejects_unsubmitted_or_unposted_cutting_job(monkeypatch):
	ff = _install_mock_frappe(monkeypatch)
	import glass_factory.glass_factory.doctype.glass_processing_job.glass_processing_job as gpj_mod

	cj_draft = _DocLike(
		name="CJ-DRAFT", docstatus=0, execution_status=EXECUTION_STATUS_CONFIRMED,
		pieces=[_DocLike(sales_order_item="SOI-1", qty_cut=3.0)],
	)
	cj_sub_unposted = _DocLike(
		name="CJ-SUB", docstatus=1, execution_status=EXECUTION_STATUS_CONFIRMED,
		pieces=[_DocLike(sales_order_item="SOI-1", qty_cut=3.0)],
	)
	ff.db.exists = lambda dt, name=None: dt == "Cutting Job" and name in ("CJ-DRAFT", "CJ-SUB")
	ff.db.get_value = lambda dt, name, fields=None, as_dict=False: (
		_DocLike(item_code="FIN", gf_final_item="FIN") if dt == "Sales Order Item" else None
	)
	ff.get_doc = lambda dt, name: cj_draft if name == "CJ-DRAFT" else cj_sub_unposted
	monkeypatch.setattr(gpj_mod, "sales_order_item_pieces", lambda soi: 4.0)
	monkeypatch.setattr(gpj_mod, "accepted_cut_wip_qty_by_so_item", lambda cj: {"SOI-1": 3.0})
	monkeypatch.setattr(gpj_mod, "allocated_processing_qty_by_so_item", lambda *a, **kw: {})
	monkeypatch.setattr(gpj_mod, "output_qty_by_sales_order_item", lambda **kw: {})

	doc1 = gpj_mod.GlassProcessingJob()
	doc1.name = None
	doc1.cutting_job = "CJ-DRAFT"
	doc1.inputs = [_DocLike(idx=1, sales_order_item="SOI-1", qty=1)]
	doc1.outputs = [_DocLike(idx=1, sales_order_item="SOI-1", final_item="FIN", qty=1)]
	with pytest.raises(ff.ValidationError, match="must be submitted"):
		doc1._validate_inputs_outputs()

	doc2 = gpj_mod.GlassProcessingJob()
	doc2.name = None
	doc2.cutting_job = "CJ-SUB"
	doc2.inputs = [_DocLike(idx=1, sales_order_item="SOI-1", qty=1)]
	doc2.outputs = [_DocLike(idx=1, sales_order_item="SOI-1", final_item="FIN", qty=1)]
	with pytest.raises(ff.ValidationError, match="no submitted cutting stock movement"):
		doc2._validate_inputs_outputs()


# ---------------------------------------------------------------------------
# P3.1 — Clear Plan area refresh & replaced row name stripping
# ---------------------------------------------------------------------------


def test_p3_1_clear_plan_refreshes_areas_and_strips_deleted_row_names(monkeypatch):
	_install_mock_frappe(monkeypatch)
	# Empty source-less draft after clear -> total_raw_area_m2 == 0.0
	job_empty = _DocLike(
		name="GF-CUT-CLR-1",
		company="EML",
		docstatus=0,
		status="Planned",
		execution_status=EXECUTION_STATUS_NOT_STARTED,
		applied_cutting_plan="GF-CPLAN-1",
		active_cutting_plan="GF-CPLAN-1",
		optimization_status="Imported",
		total_raw_area_m2=8.325801,
		total_produced_area_m2=3.84,
		total_remnant_area_m2=4.3432,
		calculated_waste_area_m2=0.142601,
		pieces=[_DocLike(name="P1", length_mm=1200.0, width_mm=800.0, qty_required=4.0, qty_assigned=4.0, qty_planned=4.0, qty_cut=0.0, qty_broken=0.0)],
		source_sheets=[_DocLike(name="gen1", item_code="RAW", source_role="Raw Sheet", warehouse="WH", batch_no="B1", length_mm=3201.0, width_mm=2601.0, qty_consumed=1.0, gf_generated_by_plan="GF-CPLAN-1", gf_source_ownership="generated", gf_plan_row_digest="")],
		optimization_used_sheets=[_DocLike(sheet_id="SHEET-001", used_qty=1.0)],
		optimization_placed_pieces=[],
		optimization_remnants=[],
	)
	job_empty.source_sheets[0]["gf_plan_row_digest"] = compute_source_row_digest(job_empty.source_sheets[0])
	clear_plan_from_job_object(job_empty)
	assert job_empty.source_sheets == []
	assert job_empty.total_raw_area_m2 == 0.0
	assert job_empty.calculated_waste_area_m2 == 0.0
	assert job_empty.total_required_area_m2 == 3.84

	# Restored replaced manual row on non-dict Frappe Document drops deleted DB `name` & refreshes raw area
	replaced_snap = {
		"name": "deleted_orig_row_id",
		"idx": 1,
		"item_code": "RAW",
		"source_role": "Raw Sheet",
		"warehouse": "WH",
		"batch_no": "",
		"length_mm": 3201.0,
		"width_mm": 2601.0,
		"qty_consumed": 1.0,
		"remnant_item": "",
		"remnant_length_mm": 0.0,
		"remnant_width_mm": 0.0,
		"remnant_qty": 0.0,
		"calculated_waste_area_m2": 8.325801,
		"scrap_qty": 8.325801,
	}
	gen_row = _DocLike(
		name="gen2",
		item_code="RAW",
		source_role="Raw Sheet",
		warehouse="WH",
		batch_no="B1",
		length_mm=3201.0,
		width_mm=2601.0,
		qty_consumed=1.0,
		gf_generated_by_plan="GF-CPLAN-2",
		gf_source_ownership="generated",
		gf_plan_row_digest="",
	)
	gen_row["gf_plan_row_digest"] = compute_source_row_digest(gen_row)
	job_restored = _FakeFrappeDoc(
		name="GF-CUT-CLR-2",
		company="EML",
		docstatus=0,
		status="Planned",
		execution_status=EXECUTION_STATUS_NOT_STARTED,
		applied_cutting_plan="GF-CPLAN-2",
		active_cutting_plan="GF-CPLAN-2",
		optimization_status="Imported",
		gf_reconciled_sources_snapshot_json=json.dumps({"replaced_manual_rows": [replaced_snap], "piece_qty_assigned_before_apply": {}}),
		total_raw_area_m2=0.0,
		pieces=[_DocLike(name="P1", length_mm=1200.0, width_mm=800.0, qty_required=4.0, qty_assigned=4.0, qty_planned=4.0, qty_cut=0.0, qty_broken=0.0)],
		source_sheets=[gen_row],
		optimization_used_sheets=[],
		optimization_placed_pieces=[],
		optimization_remnants=[],
	)
	clear_plan_from_job_object(job_restored)
	assert len(job_restored.source_sheets) == 1
	assert not job_restored.source_sheets[0].get("name")
	assert job_restored.total_raw_area_m2 == 8.325801


# ---------------------------------------------------------------------------
# P3.2 — Sales Order duplication hygiene
# ---------------------------------------------------------------------------


def test_p3_2_so_item_no_copy_fields_and_before_insert_reset(monkeypatch):
	_install_mock_frappe(monkeypatch)
	install_src = (APP_ROOT / "install.py").read_text(encoding="utf-8")
	for fieldname in ("gf_cutting_job", "gf_processing_job", "gf_cut_qty", "gf_processed_qty", "gf_delivered_qty"):
		assert f'"{fieldname}"' in install_src
		assert '"no_copy": 1' in install_src
	patches_txt = (APP_ROOT / "patches.txt").read_text(encoding="utf-8")
	assert "glass_factory.patches.v0_0.set_no_copy_on_so_item_production_fields" in patches_txt

	import glass_factory.glass_factory.selling_validations as sv

	so_doc = _FakeFrappeDoc(
		doctype="Sales Order",
		items=[
			_DocLike(
				item_code="GLS-CLEAR-8MM-1200X800-POL",
				gf_glass_specification="GF-SPEC-001",
				gf_length_mm=1200.0,
				gf_width_mm=800.0,
				gf_area_m2=0.96,
				gf_cutting_job="GF-CUT-OLD",
				gf_processing_job="GF-PROC-OLD",
				gf_cut_qty=4.0,
				gf_processed_qty=4.0,
				gf_delivered_qty=2.0,
			)
		],
	)
	sv.reset_new_sales_order_production_fields(so_doc)
	row = so_doc.items[0]
	assert row.gf_glass_specification == "GF-SPEC-001"
	assert row.gf_length_mm == 1200.0
	assert row.gf_cutting_job is None
	assert row.gf_processing_job is None
	assert row.gf_cut_qty == 0.0
	assert row.gf_processed_qty == 0.0
	assert row.gf_delivered_qty == 0.0


# ---------------------------------------------------------------------------
# OPT-2.5 Reference Reconciliation Preservation (Section 6.1)
# ---------------------------------------------------------------------------


def test_opt2_5_reference_reconciliation_and_three_way_kpis(monkeypatch):
	_install_mock_frappe(monkeypatch)
	payload = {
		"groups": [{
			"input": {"constraints": {"min_remnant_width_mm": 100.0, "min_remnant_height_mm": 100.0, "min_remnant_area_m2": 0.1}},
			"result": {
				"used_sheets": [{
					"sheet_instance_id": "S1#1", "sheet_instance_uid": "S1#1", "source_sheet_id": "SHEET-001",
					"item_code": "RAW", "warehouse": "WH", "batch_no": "B1",
					"original_width_mm": 3201.0, "original_height_mm": 2601.0, "original_area_m2": 8.325801,
					"used_piece_area_m2": 3.84, "reusable_remnant_area_m2": 4.3432,
					"kerf_loss_area_m2": 0.026961, "trim_loss_area_m2": 0.115640,
					"other_unusable_area_m2": 0.0, "scrap_area_m2": 0.0,
				}],
				"placements": [
					{"placement_id": f"PL-{i}", "piece_id": "P1", "sheet_instance_id": "S1#1", "source_sheet_id": "SHEET-001", "cutting_job_row_ref": "PIECE-1", "sales_order_item": "SOI-1"}
					for i in range(1, 5)
				],
				"remaining_rectangles": [
					{"rect_id": "REM-0001", "sheet_instance_id": "S1#1", "source_sheet_id": "SHEET-001", "width_mm": 2403.0, "height_mm": 975.0, "area_m2": 2.342925, "reusable": True},
					{"rect_id": "REM-0002", "sheet_instance_id": "S1#1", "source_sheet_id": "SHEET-001", "width_mm": 775.0, "height_mm": 2581.0, "area_m2": 2.000275, "reusable": True},
				],
			},
		}]
	}
	monkeypatch.setattr("glass_factory.glass_factory.cutting_execution._load_plan_payload_for_job", lambda cj, pp=None: payload if pp is None else pp)
	job = _DocLike(
		name="GF-CUT-REF",
		docstatus=0,
		status="Planned",
		execution_status=EXECUTION_STATUS_NOT_STARTED,
		applied_cutting_plan="GF-CPLAN-REF",
		optimization_status="Imported",
		optimization_used_sheets=[_DocLike(sheet_id="SHEET-001", used_qty=1.0)],
		source_sheets=[_DocLike(name="src1", item_code="RAW", source_role="Raw Sheet", warehouse="WH", batch_no="B1", length_mm=3201.0, width_mm=2601.0, qty_consumed=1.0)],
		pieces=[_DocLike(name="PIECE-1", sales_order_item="SOI-1", length_mm=1200.0, width_mm=800.0, qty_required=4.0, qty_assigned=4.0, qty_planned=4.0, qty_cut=0.0, qty_broken=0.0)],
		actual_remnants=[],
		piece_sheet_allocations=[],
	)
	initialize_execution_on_job(job, use_planned_as_actual=False, plan_payload=payload)
	job.pieces[0]["qty_cut"] = 3.0
	job.pieces[0]["qty_broken"] = 1.0
	job.pieces[0]["broken_reason"] = "edge break"
	job.actual_remnants[0].update({"recovery_status": REMNANT_STATUS_MODIFIED, "length_mm": 2403.0, "width_mm": 900.0, "qty": 1.0, "variance_reason": "trimmed"})
	job.actual_remnants[1].update({"recovery_status": REMNANT_STATUS_DAMAGED_LOST, "variance_reason": "cracked"})
	rec = sync_execution_totals_on_job(job, plan_payload=payload, strict_for_confirm=True)
	assert rec["ok"] is True
	assert rec["total_raw_area_m2"] == 8.325801
	assert rec["total_actual_cut_area_m2"] == 2.88
	assert rec["total_actual_remnant_area_m2"] == 2.1627
	assert rec["total_broken_area_m2"] == 0.96
	assert rec["total_lost_remnant_area_m2"] == 2.1805
	assert rec["total_kerf_trim_waste_m2"] == 0.142601
	assert rec["total_irrecoverable_waste_m2"] == 3.283101
	assert round(rec["total_actual_cut_area_m2"] / rec["total_raw_area_m2"] * 100, 2) == 34.59
	assert round(rec["total_actual_remnant_area_m2"] / rec["total_raw_area_m2"] * 100, 2) == 25.98
	assert round(rec["total_irrecoverable_waste_m2"] / rec["total_raw_area_m2"] * 100, 2) == 39.43
	assert rec["expected_posted_scrap_m2"] == 3.283
	assert rec["expected_rounding_diff_m2"] == 0.000101

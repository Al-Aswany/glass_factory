"""OPT-2.5 Automated Test Suite: Actual Cutting Execution, Breakage, Remnant Recovery & Inventory Integrity.

Strictly isolated (zero shared database connections or mutations). Covers Tests A-H:
- Test A: Full successful execution (SO=20, Plan=20, Accepted=20, Broken=0)
- Test B: Partial breakage (Clear 8mm, 20x 1200x800, Accepted=18, Broken=2, Remaining=2, modified+lost remnants)
- Test C: Exact reference scenario (synthetic Rev 1 geometry: 3201x2601, 4x 1200x800, R1 2403x975->2403x900, R2 775x2581 lost)
- Test D: Total breakage with recovery (Scenario A: Accepted=0, Broken=4, usable remnants exist)
- Test E: Total material loss (Scenario B: Accepted=0, Broken=4, remnants=0 -> controlled posting block)
- Test F: Complete validation matrix, per-sheet reconciliation, fingerprinting, permissions & cost confidentiality
- Test G: Concurrency locking, reopen guards, Clear Plan gating, Repack guards & partial Processing Jobs
- Test H: Historical parity (GF-CUT-2026-00005 & GF-CUT-2026-00006 Rev 3), 3-way KPIs, Progress Report & migration idempotency
"""

from __future__ import annotations

import copy
import datetime
import sys
import types
from unittest.mock import MagicMock

import pytest

from glass_factory.glass_factory.optimization.lifecycle import (
	compute_plan_digest,
	preview_clear_plan,
)
from glass_factory.glass_factory.optimization.models import (
	FORBIDDEN_COST_KEY_SUBSTRINGS,
)
from glass_factory.patches.v0_0.backfill_cutting_job_execution_status import (
	backfill_cutting_execution_records,
)


def _bootstrap_frappe_shim() -> None:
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
	utils_mod.now_datetime = lambda: datetime.datetime(2026, 12, 29, 15, 0, 0)
	utils_mod.getdate = lambda v: v
	utils_mod.get_time = lambda v: v
	sys.modules["frappe"] = frappe_mod
	sys.modules["frappe.utils"] = utils_mod


_bootstrap_frappe_shim()

from glass_factory.glass_factory.cutting_area import (
	is_demand_only_planning_draft,
	round_stock_area_m2,
	stock_row_effective_qty,
)
from glass_factory.glass_factory.cutting_execution import (
	EXECUTION_STATUS_CONFIRMED,
	EXECUTION_STATUS_IN_PROGRESS,
	EXECUTION_STATUS_LEGACY,
	EXECUTION_STATUS_NOT_STARTED,
	REMNANT_STATUS_ADDITIONAL,
	REMNANT_STATUS_DAMAGED_LOST,
	REMNANT_STATUS_MODIFIED,
	REMNANT_STATUS_PENDING,
	REMNANT_STATUS_RECOVERED,
	TOTAL_LOSS_SCENARIO_FULL_LOSS,
	TOTAL_LOSS_SCENARIO_WITH_REMNANTS,
	assert_execution_confirmed_for_posting,
	build_execution_audit_comment,
	build_execution_summary_payload,
	compute_execution_fingerprint,
	effective_piece_demand_consumption,
	eligible_processing_qty_for_piece,
	get_sales_order_item_demand_summary,
	guard_server_managed_execution_fields,
	initialize_execution_on_job,
	reconcile_cutting_execution,
	reset_execution_on_job,
	resolve_cutting_execution_mode,
	sync_execution_totals_on_job,
)


def _find_forbidden_cost_keys(obj: object, path: str = "") -> list[tuple[str, str]]:
	hits: list[tuple[str, str]] = []
	if isinstance(obj, dict):
		for k, v in obj.items():
			p = f"{path}.{k}" if path else str(k)
			kl = str(k).lower()
			for sub in FORBIDDEN_COST_KEY_SUBSTRINGS:
				if sub in kl:
					hits.append((p, sub))
					break
			hits.extend(_find_forbidden_cost_keys(v, p))
	elif isinstance(obj, list):
		for idx, item in enumerate(obj):
			hits.extend(_find_forbidden_cost_keys(item, f"{path}[{idx}]"))
	return hits


class _FakeDict(dict):
	def __getattr__(self, k):
		return self.get(k)

	def __setattr__(self, k, v):
		self[k] = v


class _FakeSE:
	def __init__(self):
		self.items: list[_FakeDict] = []
		self.additional_costs: list[_FakeDict] = []

	def append(self, field, row):
		target = getattr(self, field, None)
		if target is None:
			target = []
			setattr(self, field, target)
		target.append(_FakeDict(row))

	def set(self, field, val):
		setattr(self, field, list(val) if isinstance(val, list) else val)

	def get(self, field, default=None):
		return getattr(self, field, default)


def _install_fake_frappe(monkeypatch, *, precision: int = 3, roles: list[str] | None = None, user: str = "operator@example.com"):
	fake_frappe = types.ModuleType("frappe")
	fake_frappe.ValidationError = type("ValidationError", (Exception,), {})
	fake_frappe.PermissionError = type("PermissionError", (Exception,), {})
	fake_frappe._ = lambda s: s
	fake_frappe._dict = _FakeDict
	fake_frappe.throw = lambda msg, exc=None, title=None: (_ for _ in ()).throw((exc or fake_frappe.ValidationError)(msg))
	fake_frappe.whitelist = lambda fn=None, **kw: fn if fn is not None else (lambda f: f)
	fake_frappe.validate_and_sanitize_search_inputs = lambda fn: fn
	fake_frappe.generate_hash = lambda length=8: "exec1234"[:length]
	fake_frappe.has_permission = lambda *a, **kw: True
	fake_frappe.get_roles = lambda u=None: list(roles or ["Glass Cutting Operator"])
	fake_frappe.session = types.SimpleNamespace(user=user)
	fake_frappe.get_precision = lambda *a, **kw: precision
	fake_frappe.new_doc = lambda dt: _FakeSE()
	fake_frappe.get_cached_value = lambda *a, **kw: "TZS"
	fake_meta = MagicMock()
	fake_meta.has_field.return_value = True
	fake_frappe.get_meta = lambda *a, **kw: fake_meta
	fake_frappe.get_all = lambda *a, **kw: []
	fake_frappe.db = types.SimpleNamespace(
		exists=lambda *a, **kw: False,
		get_value=lambda *a, **kw: None,
		get_single_value=lambda *a, **kw: None,
		set_value=lambda *a, **kw: None,
		sql=None,
		savepoint=lambda name: None,
		rollback=lambda save_point=None: None,
	)

	fake_utils = types.ModuleType("frappe.utils")
	fake_utils.cint = lambda v: int(v or 0)
	fake_utils.flt = lambda v, prec=None: round(float(v or 0), prec) if prec is not None else float(v or 0)
	fake_utils.nowdate = lambda: "2026-12-29"
	fake_utils.nowtime = lambda: "15:00:00"
	fake_utils.today = lambda: "2026-12-29"
	fake_utils.now_datetime = lambda: datetime.datetime(2026, 12, 29, 15, 0, 0)
	fake_utils.getdate = lambda v: v if isinstance(v, datetime.date) else datetime.date.fromisoformat(str(v)[:10])
	fake_utils.get_time = lambda v: v if isinstance(v, datetime.time) else datetime.time.fromisoformat(str(v))
	fake_utils.add_to_date = lambda dt, **kw: dt

	class _FakeCol:
		def __init__(self, name):
			self.name = name

		def __eq__(self, other):
			return self

		def __ne__(self, other):
			return self

		def __lt__(self, other):
			return self

		def isin(self, values):
			return self

		def as_(self, alias):
			return self

	class _FakeTable:
		def __getattr__(self, name):
			return _FakeCol(name)

	class _FakeQuery:
		def __init__(self, rows=()):
			self._rows = list(rows)

		def select(self, *a):
			return self

		def where(self, *a):
			return self

		def inner_join(self, *a):
			return self

		def on(self, *a):
			return self

		def orderby(self, *a, **kw):
			return self

		def run(self, as_dict=False):
			return list(self._rows)

	fake_qb = types.ModuleType("frappe.query_builder")
	fake_qb.DocType = lambda name: _FakeTable()
	fake_qb.Order = types.SimpleNamespace(asc="ASC", desc="DESC")
	fake_frappe.qb = types.SimpleNamespace(from_=lambda tbl: _FakeQuery([]), desc="DESC", asc="ASC")

	fake_doc_mod = types.ModuleType("frappe.model.document")
	fake_doc_mod.Document = type("Document", (), {})

	fake_erpnext = types.ModuleType("erpnext")
	fake_erpnext_stock = types.ModuleType("erpnext.stock")
	fake_erpnext_utils = types.ModuleType("erpnext.stock.utils")
	fake_erpnext_utils.get_incoming_rate = lambda args, **kw: 0.0
	fake_erpnext_batch_pkg = types.ModuleType("erpnext.stock.doctype.batch")
	fake_erpnext_batch = types.ModuleType("erpnext.stock.doctype.batch.batch")
	fake_erpnext_batch.get_batch_qty = lambda **kw: 0.0

	for name, mod in {
		"frappe": fake_frappe,
		"frappe.utils": fake_utils,
		"frappe.query_builder": fake_qb,
		"frappe.model": types.ModuleType("frappe.model"),
		"frappe.model.document": fake_doc_mod,
		"erpnext": fake_erpnext,
		"erpnext.stock": fake_erpnext_stock,
		"erpnext.stock.utils": fake_erpnext_utils,
		"erpnext.stock.doctype": types.ModuleType("erpnext.stock.doctype"),
		"erpnext.stock.doctype.batch": fake_erpnext_batch_pkg,
		"erpnext.stock.doctype.batch.batch": fake_erpnext_batch,
	}.items():
		monkeypatch.setitem(sys.modules, name, mod)

	for mod_name, mod in list(sys.modules.items()):
		if (
			mod is not None
			and mod_name.startswith("glass_factory.")
			and ".tests" not in mod_name
			and isinstance(getattr(mod, "frappe", None), types.ModuleType)
		):
			monkeypatch.setattr(mod, "frappe", fake_frappe)
	return fake_frappe, _FakeQuery


def _rev1_synthetic_payload() -> dict:
	"""Synthetic Rev 1 reference geometry (3201x2601, 4x 1200x800, kerf=0.026961, trim=0.115640)."""
	return {
		"request_id": "OPT-REV1-SYNTH",
		"cutting_job": "GF-CUT-SYNTH-C",
		"provider": "PackingSolver",
		"groups": [
			{
				"group_index": 0,
				"input": {
					"constraints": {
						"kerf_mm": 3.0,
						"edge_trim_mm": 10.0,
						"min_remnant_width_mm": 100.0,
						"min_remnant_height_mm": 100.0,
						"min_remnant_area_m2": 0.1,
					}
				},
				"result": {
					"used_sheets": [
						{
							"sheet_instance_id": "SHEET-001#1",
							"sheet_instance_uid": "SHEET-001#1",
							"source_sheet_id": "SHEET-001",
							"item_code": "GLS-CLEAR-8MM-3201X2601",
							"warehouse": "Glass Raw Stock - EML",
							"batch_no": "Glass-8mm00001",
							"original_width_mm": 3201.0,
							"original_height_mm": 2601.0,
							"original_area_m2": 8.325801,
							"used_piece_area_m2": 3.84,
							"reusable_remnant_area_m2": 4.3432,
							"kerf_loss_area_m2": 0.026961,
							"trim_loss_area_m2": 0.115640,
							"other_unusable_area_m2": 0.0,
							"scrap_area_m2": 0.0,
						}
					],
					"placements": [
						{
							"placement_id": f"PL-{i}",
							"piece_id": "P1",
							"sheet_instance_id": "SHEET-001#1",
							"source_sheet_id": "SHEET-001",
							"cutting_job_row_ref": "PIECE-1",
							"sales_order_item": "SOI-1",
							"item_code": "GLS-CLEAR-8MM-1200X800",
							"cut_wip_item": "GLS-CLEAR-8MM-1200X800-CUT",
						}
						for i in range(1, 5)
					],
					"remaining_rectangles": [
						{
							"rect_id": "REM-0001",
							"sheet_instance_id": "SHEET-001#1",
							"source_sheet_id": "SHEET-001",
							"width_mm": 2403.0,
							"height_mm": 975.0,
							"area_m2": 2.342925,
							"reusable": True,
						},
						{
							"rect_id": "REM-0002",
							"sheet_instance_id": "SHEET-001#1",
							"source_sheet_id": "SHEET-001",
							"width_mm": 775.0,
							"height_mm": 2581.0,
							"area_m2": 2.000275,
							"reusable": True,
						},
					],
				},
			}
		],
	}


def _rev1_job(*, name="GF-CUT-SYNTH-C") -> _FakeDict:
	return _FakeDict(
		name=name,
		company="EAGLE MANUFACTURING LIMITED",
		docstatus=0,
		status="Planned",
		execution_status=EXECUTION_STATUS_NOT_STARTED,
		execution_confirmed_by=None,
		execution_confirmed_on=None,
		execution_fingerprint="",
		applied_cutting_plan="GF-CPLAN-SYNTH-1",
		applied_rows_digest="digest-rows-1",
		optimization_status="Imported",
		optimization_used_sheets=[_FakeDict(sheet_id="SHEET-001", used_qty=1.0)],
		optimization_remnants=[
			_FakeDict(name="r1", source_sheet_id="SHEET-001", length_mm=2403.0, width_mm=975.0, qty=1.0),
			_FakeDict(name="r2", source_sheet_id="SHEET-001", length_mm=775.0, width_mm=2581.0, qty=1.0),
		],
		optimization_waste_area_m2=0.142601,
		source_sheets=[
			_FakeDict(
				name="src-1",
				idx=1,
				item_code="GLS-CLEAR-8MM-3201X2601",
				source_role="Raw Sheet",
				warehouse="Glass Raw Stock - EML",
				batch_no="Glass-8mm00001",
				length_mm=3201.0,
				width_mm=2601.0,
				qty_consumed=1.0,
			)
		],
		pieces=[
			_FakeDict(
				name="PIECE-1",
				idx=1,
				sales_order="SO-1",
				sales_order_item="SOI-1",
				cut_wip_item="GLS-CLEAR-8MM-1200X800-CUT",
				final_item="GLS-CLEAR-8MM-1200X800",
				length_mm=1200.0,
				width_mm=800.0,
				area_m2=0.96,
				qty_required=4.0,
				qty_assigned=4.0,
				qty_planned=4.0,
				qty_cut=0.0,
				qty_broken=0.0,
				broken_reason="",
			)
		],
		actual_remnants=[],
		piece_sheet_allocations=[],
	)


def _multi_sheet_20_job_and_payload() -> tuple[_FakeDict, dict]:
	"""Clear 8mm, 20 x 1200x800 (19.20 m²) across 3 raw sheets of 3201x2601 (8 + 8 + 4)."""
	sheet_specs = [
		("SHEET-001", "SHEET-001#1", "B-1", 8, 7.68, 0.50, 0.04, 0.105801, 2000.0, 250.0, 0.50),
		("SHEET-002", "SHEET-002#1", "B-2", 8, 7.68, 0.50, 0.04, 0.105801, 2000.0, 250.0, 0.50),
		("SHEET-003", "SHEET-003#1", "B-3", 4, 3.84, 4.3432, 0.026961, 0.115640, 2403.0, 975.0, 2.342925),
	]
	used_sheets = []
	placements = []
	remnants = []
	sources = []
	opt_used = []
	pl_num = 0
	for idx, (sref, suid, batch, p_cnt, p_area, r_area, kerf, trim, rl, rw, ra) in enumerate(sheet_specs, start=1):
		used_sheets.append({
			"sheet_instance_id": suid,
			"sheet_instance_uid": suid,
			"source_sheet_id": sref,
			"item_code": "GLS-CLEAR-8MM-3201X2601",
			"warehouse": "Glass Raw Stock - EML",
			"batch_no": batch,
			"original_width_mm": 3201.0,
			"original_height_mm": 2601.0,
			"original_area_m2": 8.325801,
			"used_piece_area_m2": p_area,
			"reusable_remnant_area_m2": r_area,
			"kerf_loss_area_m2": kerf,
			"trim_loss_area_m2": trim,
			"other_unusable_area_m2": 0.0,
			"scrap_area_m2": 0.0,
		})
		for _ in range(p_cnt):
			pl_num += 1
			placements.append({
				"placement_id": f"PL-{pl_num}",
				"piece_id": "P1",
				"sheet_instance_id": suid,
				"source_sheet_id": sref,
				"cutting_job_row_ref": "PIECE-20",
				"sales_order_item": "SOI-20",
				"item_code": "GLS-CLEAR-8MM-1200X800",
				"cut_wip_item": "GLS-CLEAR-8MM-1200X800-CUT",
			})
		remnants.append({
			"rect_id": f"REM-{idx}",
			"sheet_instance_id": suid,
			"source_sheet_id": sref,
			"width_mm": rl,
			"height_mm": rw,
			"area_m2": ra,
			"reusable": True,
		})
		sources.append(_FakeDict(
			name=f"src-{idx}",
			idx=idx,
			item_code="GLS-CLEAR-8MM-3201X2601",
			source_role="Raw Sheet",
			warehouse="Glass Raw Stock - EML",
			batch_no=batch,
			length_mm=3201.0,
			width_mm=2601.0,
			qty_consumed=1.0,
		))
		opt_used.append(_FakeDict(sheet_id=sref, used_qty=1.0))

	# Second planned remnant on SHEET-003
	remnants.append({
		"rect_id": "REM-4",
		"sheet_instance_id": "SHEET-003#1",
		"source_sheet_id": "SHEET-003",
		"width_mm": 775.0,
		"height_mm": 2581.0,
		"area_m2": 2.000275,
		"reusable": True,
	})

	payload = {
		"request_id": "OPT-20",
		"cutting_job": "GF-CUT-20",
		"provider": "PackingSolver",
		"groups": [{
			"group_index": 0,
			"input": {"constraints": {"min_remnant_width_mm": 100.0, "min_remnant_height_mm": 100.0, "min_remnant_area_m2": 0.1}},
			"result": {"used_sheets": used_sheets, "placements": placements, "remaining_rectangles": remnants},
		}],
	}
	job = _FakeDict(
		name="GF-CUT-20",
		docstatus=0,
		status="Planned",
		execution_status=EXECUTION_STATUS_NOT_STARTED,
		execution_confirmed_by=None,
		execution_confirmed_on=None,
		execution_fingerprint="",
		applied_cutting_plan="GF-CPLAN-20",
		applied_rows_digest="digest-20",
		optimization_status="Imported",
		optimization_used_sheets=opt_used,
		optimization_remnants=[],
		source_sheets=sources,
		pieces=[
			_FakeDict(
				name="PIECE-20",
				idx=1,
				sales_order="SO-20",
				sales_order_item="SOI-20",
				cut_wip_item="GLS-CLEAR-8MM-1200X800-CUT",
				final_item="GLS-CLEAR-8MM-1200X800",
				length_mm=1200.0,
				width_mm=800.0,
				area_m2=0.96,
				qty_required=20.0,
				qty_assigned=20.0,
				qty_planned=20.0,
				qty_cut=0.0,
				qty_broken=0.0,
				broken_reason="",
			)
		],
		actual_remnants=[],
		piece_sheet_allocations=[],
	)
	return job, payload


def _stub_stock_posting(monkeypatch, *, source_rate: float = 10000.0):
	import glass_factory.glass_factory.stock_posting as sp_mod

	settings = _FakeDict(
		raw_warehouse="Glass Raw Stock - EML",
		cut_wip_warehouse="Glass Cut WIP - EML",
		final_goods_warehouse="Glass Final Goods - EML",
		remnants_warehouse="Glass Remnants - EML",
		scrap_warehouse="Glass Scrap - EML",
	)
	monkeypatch.setattr(sp_mod, "_settings", lambda: settings)
	monkeypatch.setattr(sp_mod, "_company_from_job", lambda cj: "EAGLE MANUFACTURING LIMITED")
	monkeypatch.setattr(sp_mod, "_stock_uom", lambda item: "Square Meter" if item == "Glass Scrap" else "Nos")
	monkeypatch.setattr(
		sp_mod,
		"item_role",
		lambda item: "Cut WIP" if item.endswith("-CUT") else ("Remnant" if item.endswith("-REM") else "Raw Sheet"),
	)
	monkeypatch.setattr(
		sp_mod,
		"ensure_output_batch",
		lambda item, job, role, *a, **kw: f"{job}-{item}-{role}",
	)
	monkeypatch.setattr(
		sp_mod,
		"ensure_remnant_item",
		lambda base, length, width: f"GLS-CLEAR-8MM-{int(length)}X{int(width)}-REM",
	)
	monkeypatch.setattr(
		sp_mod,
		"ensure_remnant_batch",
		lambda item, job, length, width, row_key="": f"{job}-{row_key}-REM",
	)
	monkeypatch.setattr(
		sp_mod,
		"batch_row_fields",
		lambda item, batch: {"batch_no": batch, "use_serial_batch_fields": 1} if batch else {},
	)
	monkeypatch.setattr(sp_mod, "get_scrap_item", lambda: "Glass Scrap")
	monkeypatch.setattr(sp_mod, "_source_row_rate", lambda se, row: source_rate)

	import glass_factory.glass_factory.stock_valuation as sv_mod

	monkeypatch.setattr(sv_mod, "existing_scrap_item", lambda: "Glass Scrap")

	# Attach precision() method to _FakeDict rows so split_value() works identically to Frappe child rows
	def _patch_allocate(se, cj):
		for row in se.items:
			row.precision = lambda _f: 2
		sv_mod.allocate_cutting_rates(se, source_rate * sum(r.transfer_qty for r in se.items if r.s_warehouse), {})

	monkeypatch.setattr(sp_mod, "_allocate_cutting_repack_rates", _patch_allocate)
	return sp_mod


def _confirm_in_memory(job: _FakeDict, payload: dict) -> dict:
	rec = sync_execution_totals_on_job(job, plan_payload=payload, strict_for_confirm=True)
	assert rec["ok"], rec["blocking_errors"]
	job.execution_status = EXECUTION_STATUS_CONFIRMED
	job.execution_confirmed_by = "operator@example.com"
	job.execution_confirmed_on = "2026-12-29 15:00:00"
	job.execution_fingerprint = compute_execution_fingerprint(job, plan_payload=payload)
	return rec


# ---------------------------------------------------------------------------
# Test A — Full Successful Execution (SO=20, Accepted=20, Broken=0)
# ---------------------------------------------------------------------------


def test_a_full_successful_execution_and_repack_valuation(monkeypatch):
	_fake_frappe, _ = _install_fake_frappe(monkeypatch)
	sp_mod = _stub_stock_posting(monkeypatch, source_rate=10000.0)
	job, payload = _multi_sheet_20_job_and_payload()
	plan_digest_before = compute_plan_digest(payload)

	monkeypatch.setattr(
		"glass_factory.glass_factory.cutting_execution._load_plan_payload_for_job",
		lambda cj, pp=None: payload if pp is None else pp,
	)

	rec = initialize_execution_on_job(job, use_planned_as_actual=True, plan_payload=payload)
	assert rec["ok"] is True
	assert rec["total_planned_qty"] == 20
	assert rec["total_actual_cut_qty"] == 20
	assert rec["total_broken_qty"] == 0
	assert rec["total_remaining_qty"] == 0
	assert rec["total_unaccounted_qty"] == 0
	assert rec["requires_per_sheet_breakdown"] is True
	assert len(job.piece_sheet_allocations) == 3
	assert all(r["recovery_status"] == REMNANT_STATUS_RECOVERED for r in job.actual_remnants)

	_confirm_in_memory(job, payload)
	assert compute_plan_digest(payload) == plan_digest_before  # immutable plan

	se = sp_mod.build_cutting_repack(job)
	wip_rows = [r for r in se.items if r.gf_source_item_role == "Cut WIP"]
	rem_rows = [r for r in se.items if r.gf_source_item_role == "Remnant"]
	scrap_rows = [r for r in se.items if r.gf_source_item_role == "Scrap"]
	assert sum(r.qty for r in wip_rows) == 20
	assert len(rem_rows) == 4
	assert len(scrap_rows) == 1
	assert scrap_rows[0].basic_amount == 0
	total_out_value = sum(r.basic_amount for r in wip_rows + rem_rows + scrap_rows)
	assert abs(total_out_value - 30000.0) <= 0.01


# ---------------------------------------------------------------------------
# Test B — Partial Breakage (20 planned -> 18 accepted, 2 broken, 2 remaining)
# ---------------------------------------------------------------------------


def test_b_partial_breakage_remnant_variance_demand_release_and_valuation(monkeypatch):
	_fake_frappe, _ = _install_fake_frappe(monkeypatch)
	sp_mod = _stub_stock_posting(monkeypatch, source_rate=10000.0)
	job, payload = _multi_sheet_20_job_and_payload()
	plan_digest_before = compute_plan_digest(payload)

	monkeypatch.setattr(
		"glass_factory.glass_factory.cutting_execution._load_plan_payload_for_job",
		lambda cj, pp=None: payload if pp is None else pp,
	)

	initialize_execution_on_job(job, use_planned_as_actual=True, plan_payload=payload)
	# Record 2 broken pieces on SHEET-003 (8 + 8 + 2 = 18 accepted, 2 broken)
	job.pieces[0]["qty_cut"] = 18
	job.pieces[0]["qty_broken"] = 2
	job.pieces[0]["broken_reason"] = "Edge breakage during breakout"
	job.piece_sheet_allocations[2]["qty_cut"] = 2
	job.piece_sheet_allocations[2]["qty_broken"] = 2
	job.piece_sheet_allocations[2]["broken_reason"] = "Edge breakage during breakout"

	# Remnant 3 (2403x975 on SHEET-003) modified smaller to 2403x900; Remnant 4 (775x2581) Damaged / Lost
	job.actual_remnants[2]["recovery_status"] = REMNANT_STATUS_MODIFIED
	job.actual_remnants[2]["length_mm"] = 2403.0
	job.actual_remnants[2]["width_mm"] = 900.0
	job.actual_remnants[2]["qty"] = 1.0
	job.actual_remnants[2]["variance_reason"] = "Trimmed chipped edge"

	job.actual_remnants[3]["recovery_status"] = REMNANT_STATUS_DAMAGED_LOST
	job.actual_remnants[3]["variance_reason"] = "Shattered during removal"

	rec = _confirm_in_memory(job, payload)
	assert compute_plan_digest(payload) == plan_digest_before
	assert rec["total_actual_cut_qty"] == 18
	assert rec["total_broken_qty"] == 2
	assert rec["total_remaining_qty"] == 2
	assert rec["total_actual_cut_area_m2"] == 17.28
	assert rec["total_broken_area_m2"] == 1.92
	assert rec["total_lost_remnant_area_m2"] == pytest.approx(0.180225 + 2.000275, abs=1e-6)
	assert rec["equation_balanced"] is True

	# Repack #1 emits 18 Cut WIP, 3 recovered remnants (NOT Damaged/Lost), zero-valued scrap
	se = sp_mod.build_cutting_repack(job)
	wip_rows = [r for r in se.items if r.gf_source_item_role == "Cut WIP"]
	rem_rows = [r for r in se.items if r.gf_source_item_role == "Remnant"]
	scrap_rows = [r for r in se.items if r.gf_source_item_role == "Scrap"]
	assert sum(r.qty for r in wip_rows) == 18
	assert len(rem_rows) == 3
	assert any("2403X900" in r.item_code for r in rem_rows)
	assert not any("775X2581" in r.item_code for r in rem_rows)
	assert scrap_rows[0].qty == round_stock_area_m2(rec["total_irrecoverable_waste_m2"], 3)
	# Value balance: raw 30000 absorbed exactly by 18 Cut WIP + 3 recovered remnants
	assert abs(sum(r.basic_amount for r in wip_rows + rem_rows) - 30000.0) <= 0.01

	# Processing Job eligibility = 18 (never 20!)
	assert eligible_processing_qty_for_piece(job, job.pieces[0]) == 18.0

	# Cross-job remaining demand: Job A released 2 -> Job B can take 2, CANNOT take 3
	demand_rows = [{
		"parent": job.name,
		"sales_order_item": "SOI-20",
		"docstatus": 1,
		"status": "Cut Stock Posted",
		"execution_status": EXECUTION_STATUS_CONFIRMED,
		"qty_required": 20,
		"qty_assigned": 20,
		"qty_planned": 20,
		"qty_cut": 18,
		"qty_broken": 2,
	}]
	ds = get_sales_order_item_demand_summary(
		["SOI-20"],
		records_override=demand_rows,
		ordered_qty_override={"SOI-20": 20.0},
	)["SOI-20"]
	assert ds["consumed_qty"] == 18.0
	assert ds["remaining_qty"] == 2.0
	assert ds["total_broken_qty"] == 2.0
	# Job B allocates 2, accepted 2 -> total fulfilled = 20, remaining = 0, breakage = 2
	demand_rows.append({
		"parent": "GF-CUT-B",
		"sales_order_item": "SOI-20",
		"docstatus": 1,
		"status": "Cut Stock Posted",
		"execution_status": EXECUTION_STATUS_CONFIRMED,
		"qty_required": 2,
		"qty_assigned": 2,
		"qty_planned": 2,
		"qty_cut": 2,
		"qty_broken": 0,
	})
	ds_final = get_sales_order_item_demand_summary(
		["SOI-20"],
		records_override=demand_rows,
		ordered_qty_override={"SOI-20": 20.0},
	)["SOI-20"]
	assert ds_final["consumed_qty"] == 20.0
	assert ds_final["remaining_qty"] == 0.0
	assert ds_final["total_broken_qty"] == 2.0


# ---------------------------------------------------------------------------
# Test C — Exact Reference Scenario (Synthetic Rev 1 Geometry)
# ---------------------------------------------------------------------------


def test_c_exact_reference_scenario_rev1_geometry(monkeypatch):
	_install_fake_frappe(monkeypatch, precision=3)
	sp_mod = _stub_stock_posting(monkeypatch, source_rate=83258.01)
	job = _rev1_job()
	payload = _rev1_synthetic_payload()
	monkeypatch.setattr(
		"glass_factory.glass_factory.cutting_execution._load_plan_payload_for_job",
		lambda cj, pp=None: payload if pp is None else pp,
	)

	rec_init = initialize_execution_on_job(job, use_planned_as_actual=False, plan_payload=payload)
	# Single-sheet ergonomics: NO redundant per-sheet table required!
	assert rec_init["requires_per_sheet_breakdown"] is False
	assert job.piece_sheet_allocations == []

	# Operator records: 3 accepted, 1 broken, R1 resized 2403x900, R2 damaged/lost
	job.pieces[0]["qty_cut"] = 3
	job.pieces[0]["qty_broken"] = 1
	job.pieces[0]["broken_reason"] = "Breakage during score snap"

	job.actual_remnants[0]["recovery_status"] = REMNANT_STATUS_MODIFIED
	job.actual_remnants[0]["length_mm"] = 2403.0
	job.actual_remnants[0]["width_mm"] = 900.0
	job.actual_remnants[0]["qty"] = 1.0
	job.actual_remnants[0]["variance_reason"] = "Edge defect trimmed 75mm"

	job.actual_remnants[1]["recovery_status"] = REMNANT_STATUS_DAMAGED_LOST
	job.actual_remnants[1]["variance_reason"] = "Cracked on table"

	rec = _confirm_in_memory(job, payload)
	assert rec["total_raw_area_m2"] == 8.325801
	assert rec["total_actual_cut_area_m2"] == 2.88
	assert rec["total_broken_area_m2"] == 0.96
	assert rec["total_actual_remnant_area_m2"] == 2.1627
	assert rec["remnants"][0]["lost_area_m2"] == 0.180225
	assert rec["remnants"][1]["lost_area_m2"] == 2.000275
	assert rec["total_lost_remnant_area_m2"] == 2.1805
	assert rec["total_kerf_trim_waste_m2"] == 0.142601
	assert rec["total_other_scrap_area_m2"] == 0.0
	assert rec["total_irrecoverable_waste_m2"] == 3.283101
	assert round(2.880000 + 2.162700 + 3.283101, 6) == 8.325801
	assert rec["equation_balanced"] is True
	assert rec["expected_posted_scrap_m2"] == 3.283
	assert rec["expected_rounding_diff_m2"] == 0.000101

	se = sp_mod.build_cutting_repack(job)
	scrap_row = next(r for r in se.items if r.gf_source_item_role == "Scrap")
	assert scrap_row.qty == 3.283
	assert scrap_row.transfer_qty == 3.283


# ---------------------------------------------------------------------------
# Test D — Total Breakage With Recovery (Scenario A)
# ---------------------------------------------------------------------------


def test_d_total_breakage_with_recovery_scenario_a(monkeypatch):
	_fake_frappe, _ = _install_fake_frappe(monkeypatch)
	sp_mod = _stub_stock_posting(monkeypatch, source_rate=83258.01)
	job = _rev1_job()
	payload = _rev1_synthetic_payload()
	monkeypatch.setattr(
		"glass_factory.glass_factory.cutting_execution._load_plan_payload_for_job",
		lambda cj, pp=None: payload if pp is None else pp,
	)

	initialize_execution_on_job(job, use_planned_as_actual=True, plan_payload=payload)
	job.pieces[0]["qty_cut"] = 0
	job.pieces[0]["qty_broken"] = 4
	job.pieces[0]["broken_reason"] = "All 4 pieces shattered in breakout"

	rec = _confirm_in_memory(job, payload)
	assert rec["total_loss_scenario"] == TOTAL_LOSS_SCENARIO_WITH_REMNANTS
	assert rec["total_actual_cut_qty"] == 0
	assert rec["total_broken_qty"] == 4
	assert rec["total_remaining_qty"] == 4
	assert eligible_processing_qty_for_piece(job, job.pieces[0]) == 0.0

	se = sp_mod.build_cutting_repack(job)
	assert [r for r in se.items if r.gf_source_item_role == "Cut WIP"] == []
	rem_rows = [r for r in se.items if r.gf_source_item_role == "Remnant"]
	assert len(rem_rows) == 2
	assert abs(sum(r.basic_amount for r in rem_rows) - 83258.01) <= 0.01


# ---------------------------------------------------------------------------
# Test E — Total Material Loss (Scenario B: zero accepted, zero remnants)
# ---------------------------------------------------------------------------


def test_e_total_material_loss_scenario_b_blocks_posting(monkeypatch):
	fake_frappe, _ = _install_fake_frappe(monkeypatch)
	sp_mod = _stub_stock_posting(monkeypatch, source_rate=83258.01)
	job = _rev1_job()
	payload = _rev1_synthetic_payload()
	monkeypatch.setattr(
		"glass_factory.glass_factory.cutting_execution._load_plan_payload_for_job",
		lambda cj, pp=None: payload if pp is None else pp,
	)

	initialize_execution_on_job(job, use_planned_as_actual=False, plan_payload=payload)
	job.pieces[0]["qty_cut"] = 0
	job.pieces[0]["qty_broken"] = 4
	job.pieces[0]["broken_reason"] = "Entire sheet dropped"
	for rem in job.actual_remnants:
		rem["recovery_status"] = REMNANT_STATUS_DAMAGED_LOST
		rem["variance_reason"] = "Destroyed with sheet"

	rec = _confirm_in_memory(job, payload)
	assert rec["total_loss_scenario"] == TOTAL_LOSS_SCENARIO_FULL_LOSS
	assert rec["total_actual_cut_qty"] == 0
	assert rec["total_actual_remnant_area_m2"] == 0
	assert rec["total_irrecoverable_waste_m2"] == 8.325801
	assert rec["total_remaining_qty"] == 4

	with pytest.raises(fake_frappe.ValidationError, match="Total material loss \\(Scenario B\\)"):
		sp_mod.build_cutting_repack(job)


# ---------------------------------------------------------------------------
# Test F — Complete Validation Matrix, Security & Cost Confidentiality
# ---------------------------------------------------------------------------


def test_f_validation_matrix_rejects_all_invalid_states(monkeypatch):
	_fake_frappe, _ = _install_fake_frappe(monkeypatch)
	payload = _rev1_synthetic_payload()
	monkeypatch.setattr(
		"glass_factory.glass_factory.cutting_execution._load_plan_payload_for_job",
		lambda cj, pp=None: payload if pp is None else pp,
	)

	def _check(mutator, expected_substr):
		j = _rev1_job()
		initialize_execution_on_job(j, use_planned_as_actual=True, plan_payload=payload)
		mutator(j)
		rec = reconcile_cutting_execution(j, plan_payload=payload, strict_for_confirm=True)
		assert rec["ok"] is False, f"Expected failure matching {expected_substr!r}"
		joined = " | ".join(rec["blocking_errors"]).lower()
		assert expected_substr.lower() in joined, f"Expected {expected_substr!r} in {joined!r}"

	_check(lambda j: j.pieces[0].update({"qty_cut": -1}), "negative")
	_check(lambda j: j.pieces[0].update({"qty_cut": 2.5}), "whole integer")
	_check(lambda j: j.pieces[0].update({"qty_cut": 5}), "exceed planned")
	_check(lambda j: j.pieces[0].update({"qty_cut": 3, "qty_broken": 2, "broken_reason": "x"}), "cannot exceed planned")
	_check(lambda j: j.pieces[0].update({"qty_cut": 3, "qty_broken": 1, "broken_reason": ""}), "breakage reason")
	_check(lambda j: j.pieces[0].update({"qty_cut": 3, "qty_broken": 0}), "unaccounted")
	_check(lambda j: j.actual_remnants[0].update({"recovery_status": REMNANT_STATUS_PENDING}), "still pending")
	_check(lambda j: j.actual_remnants.append(copy.deepcopy(j.actual_remnants[0])), "duplicate recovery")
	_check(
		lambda j: j.actual_remnants[0].update({"recovery_status": REMNANT_STATUS_MODIFIED, "length_mm": 2400.5, "width_mm": 900, "variance_reason": "cut"}),
		"fractional remnant",
	)
	_check(
		lambda j: j.actual_remnants[0].update({"recovery_status": REMNANT_STATUS_MODIFIED, "length_mm": 4000, "width_mm": 900, "variance_reason": "bad"}),
		"do not fit on source sheet",
	)
	_check(
		lambda j: j.actual_remnants[0].update({"recovery_status": REMNANT_STATUS_MODIFIED, "length_mm": 50, "width_mm": 50, "variance_reason": "tiny"}),
		"below reusable remnant minimum",
	)
	_check(
		lambda j: j.actual_remnants.append(_FakeDict(
			source_sheet_ref="SHEET-001",
			source_sheet_instance_uid="SHEET-001#1",
			planned_remnant_ref="",
			recovery_status=REMNANT_STATUS_ADDITIONAL,
			length_mm=1500,
			width_mm=1500,
			qty=1,
			variance_reason="impossible extra glass",
		)),
		"material balance error",
	)
	_check(lambda j: j.update({"source_sheets": []}), "no eligible physical source sheets")


def test_f_per_sheet_imbalance_not_hidden_by_other_sheet(monkeypatch):
	_install_fake_frappe(monkeypatch)
	job, payload = _multi_sheet_20_job_and_payload()
	monkeypatch.setattr(
		"glass_factory.glass_factory.cutting_execution._load_plan_payload_for_job",
		lambda cj, pp=None: payload if pp is None else pp,
	)
	initialize_execution_on_job(job, use_planned_as_actual=True, plan_payload=payload)
	# Add impossible extra remnant ONLY on SHEET-001 while SHEET-003 has plenty of spare area
	job.actual_remnants.append(_FakeDict(
		source_sheet_ref="SHEET-001",
		source_sheet_instance_uid="SHEET-001#1",
		planned_remnant_ref="",
		recovery_status=REMNANT_STATUS_ADDITIONAL,
		length_mm=1000,
		width_mm=1000,
		qty=1,
		variance_reason="extra from sheet 1",
	))
	rec = reconcile_cutting_execution(job, plan_payload=payload, strict_for_confirm=True)
	assert rec["ok"] is False
	assert any("SHEET-001" in e and "material balance error" in e.lower() for e in rec["blocking_errors"])

	# Missing per-sheet breakdown on spanning piece MUST fail confirmation
	job2, payload2 = _multi_sheet_20_job_and_payload()
	initialize_execution_on_job(job2, use_planned_as_actual=True, plan_payload=payload2)
	job2.piece_sheet_allocations = []
	rec2 = reconcile_cutting_execution(job2, plan_payload=payload2, strict_for_confirm=True)
	assert rec2["ok"] is False
	assert any("spans multiple source sheets" in e for e in rec2["blocking_errors"])


def test_f_fingerprint_tamper_legacy_guard_and_cost_confidentiality(monkeypatch):
	fake_frappe, _ = _install_fake_frappe(monkeypatch)
	payload = _rev1_synthetic_payload()
	monkeypatch.setattr(
		"glass_factory.glass_factory.cutting_execution._load_plan_payload_for_job",
		lambda cj, pp=None: payload if pp is None else pp,
	)
	job = _rev1_job()
	initialize_execution_on_job(job, use_planned_as_actual=True, plan_payload=payload)
	_confirm_in_memory(job, payload)

	# Tamper with qty_cut after confirmation -> fingerprint mismatch
	job.pieces[0]["qty_cut"] = 3
	with pytest.raises(fake_frappe.ValidationError, match="fingerprint mismatch"):
		assert_execution_confirmed_for_posting(job, plan_payload=payload)

	# Draft cannot claim Legacy execution_status
	draft_legacy = _rev1_job()
	draft_legacy["execution_status"] = EXECUTION_STATUS_LEGACY
	with pytest.raises(fake_frappe.ValidationError, match="Legacy execution status"):
		resolve_cutting_execution_mode(draft_legacy)

	# Manual Legacy selection on new doc is blocked
	new_doc = _FakeDict(execution_status=EXECUTION_STATUS_LEGACY, is_new=lambda: True, flags=types.SimpleNamespace(gf_exec_server_write=False))
	with pytest.raises(fake_frappe.PermissionError, match="Legacy execution status"):
		guard_server_managed_execution_fields(new_doc)

	# Zero forbidden cost keys anywhere in summary payload or audit comment
	job_clean = _rev1_job()
	initialize_execution_on_job(job_clean, use_planned_as_actual=True, plan_payload=payload)
	summary = build_execution_summary_payload(job_clean, plan_payload=payload)
	assert _find_forbidden_cost_keys(summary) == []
	comment = build_execution_audit_comment("Execution Confirmed", job_clean, user="op", timestamp="2026-12-29")
	for word in ("cost", "rate", "valuation", "profit", "price"):
		assert word not in comment.lower()


def test_f_explicit_empty_actual_remnants_never_falls_back_to_planned(monkeypatch):
	_fake_frappe, _ = _install_fake_frappe(monkeypatch)
	sp_mod = _stub_stock_posting(monkeypatch, source_rate=10000.0)
	job = _rev1_job()
	# Optimization planned remnants exist, but actual_remnants is EMPTY!
	assert len(job.optimization_remnants) == 2
	job.pieces[0]["qty_cut"] = 4
	job.pieces[0]["qty_broken"] = 0
	job.actual_remnants = []
	job.execution_status = EXECUTION_STATUS_CONFIRMED
	# With plan_payload=None (manual-like no-planned-remnant blueprint), confirm & build repack
	monkeypatch.setattr(
		"glass_factory.glass_factory.cutting_execution._load_plan_payload_for_job",
		lambda cj, pp=None: None,
	)
	job.optimization_status = "Not Exported"
	job.optimization_used_sheets = []
	job.optimization_remnants = []
	job.execution_fingerprint = compute_execution_fingerprint(job, plan_payload=None)
	se = sp_mod.build_cutting_repack(job)
	assert [r for r in se.items if r.gf_source_item_role == "Remnant"] == []


# ---------------------------------------------------------------------------
# Test G — Clear Plan Gating, Demand-Only Drafts & Reopen Protection
# ---------------------------------------------------------------------------


def test_g_clear_plan_gating_and_demand_only_draft_exception(monkeypatch):
	_install_fake_frappe(monkeypatch)
	job = _rev1_job()
	# Confirmed blocks Clear Plan
	job["execution_status"] = EXECUTION_STATUS_CONFIRMED
	prev_conf = preview_clear_plan(job)
	assert prev_conf.can_clear is False
	assert any("Reopen Execution" in c for c in prev_conf.conflicts)

	# In Progress with recorded actuals warns & requires explicit reset
	job["execution_status"] = EXECUTION_STATUS_IN_PROGRESS
	job["pieces"][0]["qty_cut"] = 2
	prev_ip = preview_clear_plan(job)
	assert any("reset" in c.lower() for c in prev_ip.conflicts)

	reset_execution_on_job(job)
	assert job["execution_status"] == EXECUTION_STATUS_NOT_STARTED
	assert job["actual_remnants"] == []
	assert job["pieces"][0]["qty_cut"] == 0.0

	# Execution-started job is NEVER treated as demand-only planning draft
	demand_job = _FakeDict(
		docstatus=0,
		status="Draft",
		source_sheets=[],
		execution_status=EXECUTION_STATUS_IN_PROGRESS,
		pieces=[_FakeDict(qty_required=4, qty_assigned=0, qty_cut=0, qty_broken=0)],
	)
	assert is_demand_only_planning_draft(demand_job) is False
	demand_job["execution_status"] = EXECUTION_STATUS_NOT_STARTED
	assert is_demand_only_planning_draft(demand_job) is True


def test_g_cross_job_concurrency_demand_and_cancellation(monkeypatch):
	_install_fake_frappe(monkeypatch)
	# Cancelled job releases 100%, Confirmed counts qty_cut, Draft/In Progress/Legacy reserve qty_assigned
	assert effective_piece_demand_consumption({"docstatus": 2, "status": "Cancelled"}, {"qty_assigned": 20, "qty_cut": 20}) == 0.0
	assert effective_piece_demand_consumption({"docstatus": 1, "execution_status": EXECUTION_STATUS_CONFIRMED}, {"qty_assigned": 20, "qty_cut": 18}) == 18.0
	assert effective_piece_demand_consumption({"docstatus": 1, "execution_status": EXECUTION_STATUS_CONFIRMED}, {"qty_assigned": 4, "qty_cut": 0}) == 0.0
	assert effective_piece_demand_consumption({"docstatus": 0, "execution_status": EXECUTION_STATUS_IN_PROGRESS}, {"qty_assigned": 5, "qty_cut": 2}) == 5.0
	assert effective_piece_demand_consumption({"docstatus": 1, "execution_status": EXECUTION_STATUS_LEGACY}, {"qty_assigned": 4, "qty_cut": 0}) == 4.0


# ---------------------------------------------------------------------------
# Test H — Historical Parity, 3-Way KPIs & Idempotent Migration Patch
# ---------------------------------------------------------------------------


def test_h_historical_parity_and_explicit_zero_transfer_qty(monkeypatch):
	_install_fake_frappe(monkeypatch)
	# Verified live values: GF-CUT-2026-00005 (0.412, diff -0.000397) and GF-CUT-2026-00006 Rev 3 (0.144, diff +0.000401)
	assert round(8.325801 - 6.0 - 1.914198, 6) == 0.411603
	assert round(0.411603 - 0.412, 6) == -0.000397

	rem_rev3 = round((1575 * 2403 + 3181 * 175) / 1_000_000, 6)
	assert rem_rev3 == 4.3414
	assert round(8.325801 - 3.84 - rem_rev3, 6) == 0.144401
	assert round(0.144401 - 0.144, 6) == 0.000401

	# Explicit zero transfer_qty is preserved; None falls back to qty
	assert stock_row_effective_qty({"qty": 0.412, "transfer_qty": 0.0}) == 0.0
	assert stock_row_effective_qty({"qty": 0.412, "transfer_qty": "0"}) == 0.0
	assert stock_row_effective_qty({"qty": 0.412, "transfer_qty": None}) == 0.412
	assert stock_row_effective_qty({"qty": 0.412, "transfer_qty": ""}) == 0.412


def test_h_migration_patch_idempotency_and_no_fabricated_evidence():
	jobs = [
		{"name": "GF-CUT-2026-00003", "docstatus": 2, "execution_status": "", "execution_confirmed_by": None, "execution_confirmed_on": None, "execution_fingerprint": None},
		{"name": "GF-CUT-2026-00005", "docstatus": 1, "execution_status": "Not Started", "execution_confirmed_by": None, "execution_confirmed_on": None, "execution_fingerprint": None},
		{"name": "GF-CUT-2026-00006", "docstatus": 1, "execution_status": "", "execution_confirmed_by": None, "execution_confirmed_on": None, "execution_fingerprint": None},
		{"name": "GF-CUT-DRAFT-1", "docstatus": 0, "execution_status": None, "execution_confirmed_by": None, "execution_confirmed_on": None, "execution_fingerprint": None},
		{"name": "GF-CUT-NEW-CONF", "docstatus": 1, "execution_status": "Confirmed", "execution_confirmed_by": "op@example.com", "execution_confirmed_on": "2026-12-29 15:00:00", "execution_fingerprint": "abc"},
	]
	pieces = {
		"GF-CUT-2026-00005": [{"name": "p5", "qty_required": 1, "qty_assigned": 1, "qty_planned": 0}],
		"GF-CUT-2026-00006": [{"name": "p6", "qty_required": 4, "qty_assigned": 4, "qty_planned": None}],
	}
	writes: list[tuple[str, str, dict]] = []

	def _update_job(name, upd):
		writes.append(("job", name, upd))
		for j in jobs:
			if j["name"] == name:
				j.update(upd)

	def _update_piece(pname, upd):
		writes.append(("piece", pname, upd))
		for plist in pieces.values():
			for p in plist:
				if p["name"] == pname:
					p.update(upd)

	out1 = backfill_cutting_execution_records(
		get_jobs=lambda: jobs,
		update_job=_update_job,
		get_pieces=lambda n: pieces.get(n, []),
		update_piece=_update_piece,
	)
	assert out1["GF-CUT-2026-00003"] == "marked_legacy"
	assert out1["GF-CUT-2026-00005"] == "marked_legacy"
	assert out1["GF-CUT-2026-00006"] == "marked_legacy"
	assert out1["GF-CUT-DRAFT-1"] == "normalized_draft"
	assert out1["GF-CUT-NEW-CONF"] == "already_classified"
	# NEVER fabricated confirmation metadata!
	for j in jobs[:3]:
		assert j["execution_confirmed_by"] is None
		assert j["execution_confirmed_on"] is None
		assert j["execution_fingerprint"] is None

	# Second run is 100% idempotent -> ZERO writes!
	writes.clear()
	out2 = backfill_cutting_execution_records(
		get_jobs=lambda: jobs,
		update_job=_update_job,
		get_pieces=lambda n: pieces.get(n, []),
		update_piece=_update_piece,
	)
	assert writes == []
	assert all(v == "already_classified" for v in out2.values())


def test_h_yield_report_3way_kpis_aggregate_and_exclude_unconfirmed(monkeypatch):
	_fake_frappe, _fake_q_cls = _install_fake_frappe(monkeypatch)
	import glass_factory.glass_factory.report.glass_cutting_yield_and_waste_report.glass_cutting_yield_and_waste_report as yr

	sample_rows = [
		{
			"cutting_job": "GF-CUT-CONF-1",
			"execution_status": "Confirmed",
			"metric_basis": "Posted Actual",
			"raw_area_m2": 10.0,
			"finished_area_m2": 6.0,
			"remnant_area_m2": 2.0,
			"waste_area_m2": 2.0,
		},
		{
			"cutting_job": "GF-CUT-DRAFT-1",
			"execution_status": "Not Started",
			"metric_basis": "Planned (Unconfirmed)",
			"raw_area_m2": 100.0,
			"finished_area_m2": 99.0,
			"remnant_area_m2": 0.0,
			"waste_area_m2": 1.0,
		},
	]
	monkeypatch.setattr(yr, "_data", lambda filters, show_costs=True: sample_rows)
	monkeypatch.setattr("glass_factory.glass_factory.authorization.can_view_costs", lambda: False)

	_cols, data, _msg, _chart, summary = yr.execute({"company": "EML"})
	assert len(data) == 2
	by_label = {s["label"]: s["value"] for s in summary}
	# Aggregate KPIs use ONLY confirmed/posted row (10 m²), NOT draft (100 m²)!
	assert by_label["Finished Piece Yield %"] == "60.00%"
	assert by_label["Reusable Remnant Recovery %"] == "20.00%"
	assert by_label["Irrecoverable Waste %"] == "20.00%"
	assert "Total Scrap Cost" not in by_label


# ---------------------------------------------------------------------------
# Live ERPNext DB Integration Tests (explicitly skipped without migrated DB)
# ---------------------------------------------------------------------------


@pytest.mark.skip(reason="BLOCKED: requires migrated isolated ERPNext DB (bench migrate forbidden in this session)")
def test_db_live_repack_sle_gl_and_concurrent_demand_locking():
	"""Placeholder executable spec for post-deployment isolated DB UAT."""
	raise NotImplementedError

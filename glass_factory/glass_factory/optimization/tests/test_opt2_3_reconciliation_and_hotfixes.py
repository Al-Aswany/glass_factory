"""OPT-2.3 live UAT regression tests:
- Demand-only pre-planning drafts & explicit zero semantics
- Explicit atomic manual source reconciliation, ownership & Clear Plan restoration
- Idempotency, concurrency locking, rollback & audit comments (zero costs)
- Print Format safe wrappers, eligibility states, sync patch idempotency
- Remnant physical cutting suitability & rotation/trim checks
- Exact recorded reference geometry regression fixture (GF-CPLAN-2026-00001)
- Historical Yield & Waste Report area consistency (I02)
- Settings normalization without spurious mutations (B09)
"""

from __future__ import annotations

import copy
import datetime
import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from glass_factory.glass_factory.optimization.exceptions import (
	OptimizationConflictError,
	OptimizationStaleError,
)
from glass_factory.glass_factory.optimization.input_builder import build_optimization_inputs
from glass_factory.glass_factory.optimization.lifecycle import (
	_build_projected_rows,
	apply_plan_to_job_object,
	build_apply_audit_comment,
	clear_plan_from_job_object,
	compute_job_demand_fingerprint,
	compute_plan_digest,
	preview_apply_plan,
	preview_clear_plan,
	validate_reconciliation_confirmation,
)
from glass_factory.glass_factory.optimization.models import (
	CuttingConstraints,
	CuttingTreeNode,
	GuillotineCut,
	MaterialSpec,
	OptimalityStatus,
	OptimizationResult,
	OptimizationStatus,
	OptimizationSummary,
	PieceInput,
	PiecePlacement,
	PlanStatus,
	Rect,
	RemainingRectangle,
	SheetInput,
	UsedSheet,
)
from glass_factory.glass_factory.optimization.print_renderer import (
	render_cut_map_pack_html,
	render_piece_labels_html,
)
from glass_factory.glass_factory.optimization.providers.packingsolver_provider import (
	PackingSolverProvider,
)
from glass_factory.glass_factory.optimization.stock_selector import (
	evaluate_source_piece_fit,
	suggest_available_sources,
)
from glass_factory.glass_factory.optimization.svg_renderer import (
	format_cut_instruction_row,
	render_interactive_sheet_svg,
	render_plan_sheets_html,
)
from glass_factory.glass_factory.optimization.tests.test_opt2_stock_selector import (
	FakeStockBackend,
)
from glass_factory.glass_factory.optimization.validator import validate_optimization_result
from glass_factory.patches.v0_0.sync_workshop_print_formats import (
	sync_workshop_print_formats,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
PRINT_FMT_CUT_MAP = (
	REPO_ROOT
	/ "glass_factory"
	/ "glass_factory"
	/ "print_format"
	/ "cutting_job_cut_map_pack"
	/ "cutting_job_cut_map_pack.json"
)
PRINT_FMT_LABELS = (
	REPO_ROOT
	/ "glass_factory"
	/ "glass_factory"
	/ "print_format"
	/ "cutting_job_piece_labels"
	/ "cutting_job_piece_labels.json"
)

CLEAR_8 = MaterialSpec("CLEAR", 8.0)


def _install_fake_frappe(monkeypatch, *, extra_attrs=None):
	class _FakePermError(Exception):
		pass

	class _FakeValidationError(Exception):
		pass

	class _FakeDict(dict):
		def __getattr__(self, k):
			try:
				return self[k]
			except KeyError as exc:
				raise AttributeError(k) from exc

		def __setattr__(self, k, v):
			self[k] = v

	fake_frappe = types.ModuleType("frappe")
	fake_frappe.PermissionError = _FakePermError
	fake_frappe.ValidationError = _FakeValidationError
	fake_frappe._ = lambda s: s
	fake_frappe._dict = _FakeDict

	def _throw(msg, exc=None, title=None):
		raise (exc or _FakeValidationError)(f"{title}: {msg}" if title else str(msg))

	fake_frappe.throw = _throw
	fake_frappe.whitelist = lambda fn=None, **kw: fn if fn is not None else (lambda f: f)
	fake_frappe.validate_and_sanitize_search_inputs = lambda fn: fn
	fake_frappe.generate_hash = lambda length=8: "a1b2c3d4"[:length]
	fake_frappe.session = types.SimpleNamespace(user="planner@example.com")
	fake_frappe.db = types.SimpleNamespace(
		exists=lambda *a, **kw: False,
		get_value=lambda *a, **kw: None,
		get_single_value=lambda *a, **kw: None,
		set_value=lambda *a, **kw: None,
		savepoint=lambda name: None,
		rollback=lambda save_point=None: None,
	)
	fake_meta = MagicMock()
	fake_meta.has_field.return_value = True
	fake_frappe.get_meta = lambda *a, **kw: fake_meta
	fake_frappe.get_all = lambda *a, **kw: []
	fake_frappe.has_permission = lambda *a, **kw: True
	fake_frappe.get_cached_value = lambda *a, **kw: "TZS"
	if extra_attrs:
		for k, v in extra_attrs.items():
			setattr(fake_frappe, k, v)

	fake_utils = types.ModuleType("frappe.utils")
	fake_utils.now_datetime = lambda: datetime.datetime(2026, 12, 29, 12, 0, 0)
	fake_utils.getdate = lambda v: v if isinstance(v, datetime.date) else datetime.date.fromisoformat(str(v)[:10])
	fake_utils.get_time = lambda v: v if isinstance(v, datetime.time) else datetime.time.fromisoformat(str(v))
	fake_utils.cint = lambda v: int(v or 0)
	fake_utils.flt = lambda v, precision=None: round(float(v or 0), precision) if precision is not None else float(v or 0)
	fake_utils.today = lambda: "2026-12-29"
	fake_utils.nowdate = lambda: "2026-12-29"
	fake_utils.nowtime = lambda: "12:00:00"
	fake_utils.add_to_date = lambda dt, **kw: dt

	fake_qb = types.ModuleType("frappe.query_builder")
	fake_qb.DocType = lambda name: name
	fake_qb.Order = types.SimpleNamespace(asc="ASC", desc="DESC")
	fake_doc_mod = types.ModuleType("frappe.model.document")

	class _FakeDoc:
		pass

	fake_doc_mod.Document = _FakeDoc

	fake_erpnext = types.ModuleType("erpnext")
	fake_erpnext_stock = types.ModuleType("erpnext.stock")
	fake_erpnext_utils = types.ModuleType("erpnext.stock.utils")
	fake_erpnext_utils.get_incoming_rate = lambda args, **kw: 0.0
	fake_erpnext_utils.get_stock_balance = lambda **kw: 0.0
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
	return fake_frappe


def _uat_reference_fixture():
	"""Synthetic mirror of live GF-CUT-2026-00006 (read-only reproduction scenario)."""
	items = {
		"GLS-CLEAR-8MM-3201X2601": {
			"item_code": "GLS-CLEAR-8MM-3201X2601",
			"gf_glass_item_role": "Raw Sheet",
			"gf_base_glass_type": "CLEAR",
			"gf_thickness_mm": 8.0,
			"gf_length_mm": 3201.0,
			"gf_width_mm": 2601.0,
			"stock_uom": "Nos",
			"is_stock_item": 1,
			"has_batch_no": 1,
			"disabled": 0,
		},
		"GLS-CLEAR-8MM-3201X598-REM": {
			"item_code": "GLS-CLEAR-8MM-3201X598-REM",
			"gf_glass_item_role": "Remnant",
			"gf_base_glass_type": "CLEAR",
			"gf_thickness_mm": 8.0,
			"gf_length_mm": 3201.0,
			"gf_width_mm": 598.0,
			"stock_uom": "Nos",
			"is_stock_item": 1,
			"has_batch_no": 1,
			"disabled": 0,
		},
	}
	batches = {
		"Glass-8mm00001": {"item": "GLS-CLEAR-8MM-3201X2601", "disabled": 0},
		"Glass-8mm00002": {"item": "GLS-CLEAR-8MM-3201X2601", "disabled": 0},
		"REM-3201X598-01": {
			"item": "GLS-CLEAR-8MM-3201X598-REM",
			"disabled": 0,
			"gf_length_mm": 3201.0,
			"gf_width_mm": 598.0,
		},
	}
	batch_qty = {
		("GLS-CLEAR-8MM-3201X2601", "Glass Raw Stock - EML", "Glass-8mm00001"): 1.0,
		("GLS-CLEAR-8MM-3201X2601", "Glass Raw Stock - EML", "Glass-8mm00002"): 1.0,
		("GLS-CLEAR-8MM-3201X598-REM", "Glass Remnants - EML", "REM-3201X598-01"): 1.0,
	}
	incoming_rates = {
		("GLS-CLEAR-8MM-3201X2601", "Glass Raw Stock - EML", "Glass-8mm00001"): 83258.01,
		("GLS-CLEAR-8MM-3201X2601", "Glass Raw Stock - EML", "Glass-8mm00002"): 83258.01,
	}
	backend = FakeStockBackend(
		company="EAGLE MANUFACTURING LIMITED",
		currency="TZS",
		items=items,
		batches=batches,
		batch_qty=batch_qty,
		incoming_rates=incoming_rates,
		warehouses={
			"Raw Sheet": "Glass Raw Stock - EML",
			"Remnant": "Glass Remnants - EML",
		},
		wh_companies={
			"Glass Raw Stock - EML": "EAGLE MANUFACTURING LIMITED",
			"Glass Remnants - EML": "EAGLE MANUFACTURING LIMITED",
		},
	)
	job = {
		"name": "GF-CUT-SYNTH-00006",
		"company": "EAGLE MANUFACTURING LIMITED",
		"docstatus": 0,
		"status": "Planned",
		"modified": "2026-12-29 12:00:00.000000",
		"linked_stock_entry": None,
		"linked_processing_job": None,
		"optimization_status": "Not Exported",
		"optimization_provider": "PackingSolver",
		"pieces": [
			{
				"name": "PIECE-SYNTH-1",
				"sales_order": "SAL-ORD-SYNTH-00005",
				"sales_order_item": "SOI-SYNTH-1",
				"customer": "UAT-GLASS-SYNTH",
				"customer_name": "UAT-GLASS-SYNTH",
				"glass_specification": "GF-SPEC-SYNTH-00003",
				"raw_sheet_item": "GLS-CLEAR-8MM-3201X2601",
				"cut_wip_item": "GLS-CLEAR-8MM-1200X800-CUT",
				"final_item": "GLS-CLEAR-8MM-1200X800-POL-HOL02-TMP",
				"glass_type": "CLEAR",
				"thickness_mm": 8.0,
				"length_mm": 1200.0,
				"width_mm": 800.0,
				"area_m2": 0.96,
				"total_area_m2": 3.84,
				"qty_required": 4.0,
				"qty_assigned": 4.0,
				"qty_cut": 4.0,
				"processing_flags": "POL-HOL02-TMP",
			}
		],
		"source_sheets": [
			{
				"name": "row_src_001",
				"idx": 1,
				"item_code": "GLS-CLEAR-8MM-3201X2601",
				"source_role": "Raw Sheet",
				"warehouse": "Glass Raw Stock - EML",
				"batch_no": "Glass-8mm00001",
				"length_mm": 3201.0,
				"width_mm": 2601.0,
				"qty_consumed": 1.0,
				"remnant_qty": 0.0,
				"calculated_waste_area_m2": 4.485801,
				"scrap_qty": 4.485801,  # Auto-calculated waste matching GF-CUT-2026-00006
			}
		],
		"optimization_used_sheets": [],
		"optimization_placed_pieces": [],
		"optimization_remnants": [],
	}
	constraints = CuttingConstraints(
		kerf_mm=3.0,
		edge_trim_mm=10.0,
		guillotine_stages=3,
		allow_rotation=True,
		time_limit_sec=5.0,
		cut_type="Exact",
	)
	opt_in = build_optimization_inputs(
		job_reference=job["name"],
		company=job["company"],
		provider="PackingSolver",
		sheets=[
			SheetInput(
				sheet_id="SHEET-001",
				item_code="GLS-CLEAR-8MM-3201X2601",
				material=CLEAR_8,
				width_mm=3201.0,
				height_mm=2601.0,
				available_qty=1,
				source_type="Raw Sheet",
				warehouse="Glass Raw Stock - EML",
				batch_no="Glass-8mm00001",
				material_cost=83258.01,
			)
		],
		pieces=[
			PieceInput(
				piece_id="P1",
				width_mm=1200.0,
				height_mm=800.0,
				qty=4,
				material=CLEAR_8,
				cutting_job_row_ref="PIECE-SYNTH-1",
				sales_order="SAL-ORD-SYNTH-00005",
				sales_order_item="SOI-SYNTH-1",
				glass_specification="GF-SPEC-SYNTH-00003",
				item_code="GLS-CLEAR-8MM-1200X800-POL-HOL02-TMP",
				cut_wip_item="GLS-CLEAR-8MM-1200X800-CUT",
				customer="UAT-GLASS-SYNTH",
				customer_name="UAT-GLASS-SYNTH",
				operations_summary="POL-HOL02-TMP",
				deterministic_unit_ids=(
					"SAL-ORD-SYNTH-00005:SOI-SYNTH-1:PIECE-SYNTH-1-U001",
					"SAL-ORD-SYNTH-00005:SOI-SYNTH-1:PIECE-SYNTH-1-U002",
					"SAL-ORD-SYNTH-00005:SOI-SYNTH-1:PIECE-SYNTH-1-U003",
					"SAL-ORD-SYNTH-00005:SOI-SYNTH-1:PIECE-SYNTH-1-U004",
				),
			)
		],
		constraints=constraints,
	)[0]
	res = PackingSolverProvider().optimize(opt_in)
	assert res.status == OptimizationStatus.VALID_COMPLETE
	payload = {
		"request_id": "OPT-SYNTH-1",
		"cutting_job": job["name"],
		"company": job["company"],
		"provider": "PackingSolver",
		"cut_type": "Exact",
		"groups": [
			{
				"group_index": 0,
				"material_key": "CLEAR-8MM",
				"input": opt_in.to_dict(include_costs=False),
				"result": res.to_dict(include_costs=False),
			}
		],
		"summary": res.summary.to_dict(),
	}
	fp = compute_job_demand_fingerprint(
		job,
		selected_sources=[
			{
				"item_code": "GLS-CLEAR-8MM-3201X2601",
				"warehouse": "Glass Raw Stock - EML",
				"batch_no": "Glass-8mm00001",
				"source_role": "Raw Sheet",
				"qty_consumed": 1,
			}
		],
		provider="PackingSolver",
		constraints=constraints,
	)
	plan = {
		"name": "GF-CPLAN-SYNTH-00001",
		"cutting_job": job["name"],
		"company": job["company"],
		"revision_number": 1,
		"plan_status": PlanStatus.APPROVED.value,
		"provider": "PackingSolver",
		"is_valid": 1,
		"is_complete": 1,
		"shop_floor_ready": 1,
		"yield_percent": res.summary.production_yield_percent,
		"utilization_percent": res.summary.material_utilization_percent,
		"input_fingerprint": fp,
		"plan_digest": compute_plan_digest(payload),
		"plan_payload_json": json.dumps(payload),
	}
	return job, plan, payload, constraints, backend


def _build_confirm_payload(preview, job):
	return {
		"cutting_job": job["name"],
		"plan_name": preview.plan_name,
		"revision_number": preview.revision_number,
		"plan_digest": preview.plan_digest,
		"doc_modified": preview.doc_modified,
		"source_sheets_fingerprint": preview.source_sheets_fingerprint,
		"preview_fingerprint": preview.preview_fingerprint,
		"confirmed_actions": [
			{
				"existing_row": r["existing_row"],
				"planned_sheet": r["planned_sheet"],
				"proposed_action": r["proposed_action"],
			}
			for r in preview.reconciliation_rows
			if r.get("requires_confirmation")
		],
	}


# ---------------------------------------------------------------------------
# 14. Exact Geometry Regression Fixture (live GF-CPLAN-2026-00001)
# ---------------------------------------------------------------------------


class TestExactGeometryReferenceFixture:
	def test_recorded_live_geometry_passes_independent_validator_and_distinguishes_c4_c5(self):
		constraints = CuttingConstraints(
			kerf_mm=3.0,
			edge_trim_mm=10.0,
			guillotine_stages=3,
			allow_rotation=True,
			min_remnant_width_mm=100.0,
			min_remnant_height_mm=100.0,
			min_remnant_area_m2=0.1,
			time_limit_sec=5.0,
			cut_type="Exact",
		)
		opt_in = build_optimization_inputs(
			job_reference="GF-CUT-2026-00006",
			company="EAGLE MANUFACTURING LIMITED",
			provider="PackingSolver",
			sheets=[
				SheetInput(
					sheet_id="SHEET-001",
					item_code="GLS-CLEAR-8MM-3201X2601",
					material=CLEAR_8,
					width_mm=3201.0,
					height_mm=2601.0,
					available_qty=1,
					warehouse="Glass Raw Stock - EML",
					batch_no="Glass-8mm00001",
				)
			],
			pieces=[
				PieceInput(
					piece_id="P1",
					width_mm=1200.0,
					height_mm=800.0,
					qty=4,
					material=CLEAR_8,
					sales_order="SAL-ORD-2026-00005",
					item_code="GLS-CLEAR-8MM-1200X800-POL-HOL02-TMP",
				)
			],
			constraints=constraints,
		)[0]

		tree_nodes = [
			CuttingTreeNode(0, None, 0, "sheet", 0, 0, 3201, 2601, [], "SHEET-001"),
			CuttingTreeNode(1, 0, -1, "trim", 0, 0, 10, 10),
			CuttingTreeNode(2, 0, -1, "trim", 0, 2591, 10, 10),
			CuttingTreeNode(3, 0, -1, "trim", 3191, 0, 10, 10),
			CuttingTreeNode(4, 0, -1, "trim", 3191, 2591, 10, 10),
			CuttingTreeNode(5, 0, -1, "trim", 0, 10, 10, 2581),
			CuttingTreeNode(6, 0, -1, "trim", 10, 0, 3181, 10),
			CuttingTreeNode(7, 0, -1, "trim", 3191, 10, 10, 2581),
			CuttingTreeNode(8, 0, -1, "trim", 10, 2591, 3181, 10),
			CuttingTreeNode(9, 0, 0, "usable", 10, 10, 3181, 2581, [10, 18], "SHEET-001#1"),
			CuttingTreeNode(10, 9, 1, "cut", 10, 10, 2403, 2581, [11, 14, 17]),
			CuttingTreeNode(11, 10, 2, "cut", 10, 10, 2403, 800, [12, 13]),
			CuttingTreeNode(12, 11, 3, "piece", 10, 10, 1200, 800, [], "P1#1"),
			CuttingTreeNode(13, 11, 3, "piece", 1213, 10, 1200, 800, [], "P1#2"),
			CuttingTreeNode(14, 10, 2, "cut", 10, 813, 2403, 800, [15, 16]),
			CuttingTreeNode(15, 14, 3, "piece", 10, 813, 1200, 800, [], "P1#3"),
			CuttingTreeNode(16, 14, 3, "piece", 1213, 813, 1200, 800, [], "P1#4"),
			CuttingTreeNode(17, 10, 2, "remnant", 10, 1616, 2403, 975, [], "REM-0001"),
			CuttingTreeNode(18, 9, 1, "remnant", 2416, 10, 775, 2581, [], "REM-0002"),
		]
		cuts = [
			GuillotineCut("SHEET-001#1", 1, 1, "vertical", 2413, 3, 9, Rect(10, 10, 3181, 2581), [Rect(10, 10, 2403, 2581), Rect(2416, 10, 775, 2581)], [10, 18]),
			GuillotineCut("SHEET-001#1", 2, 2, "horizontal", 810, 3, 10, Rect(10, 10, 2403, 2581), [Rect(10, 10, 2403, 800), Rect(10, 813, 2403, 800), Rect(10, 1616, 2403, 975)], [11, 14, 17]),
			GuillotineCut("SHEET-001#1", 3, 2, "horizontal", 1613, 3, 10, Rect(10, 10, 2403, 2581), [Rect(10, 10, 2403, 800), Rect(10, 813, 2403, 800), Rect(10, 1616, 2403, 975)], [11, 14, 17]),
			GuillotineCut("SHEET-001#1", 4, 3, "vertical", 1210, 3, 11, Rect(10, 10, 2403, 800), [Rect(10, 10, 1200, 800), Rect(1213, 10, 1200, 800)], [12, 13]),
			GuillotineCut("SHEET-001#1", 5, 3, "vertical", 1210, 3, 14, Rect(10, 813, 2403, 800), [Rect(10, 813, 1200, 800), Rect(1213, 813, 1200, 800)], [15, 16]),
		]
		res = OptimizationResult(
			request_id="OPT-REF",
			provider="PackingSolver",
			solver_version="0.1.1492",
			input_fingerprint=opt_in.input_fingerprint,
			status=OptimizationStatus.VALID_COMPLETE,
			optimality_status=OptimalityStatus.PROVEN_OPTIMAL,
			used_sheets=[
				UsedSheet(
					sheet_instance_id="SHEET-001#1",
					source_sheet_id="SHEET-001",
					item_code="GLS-CLEAR-8MM-3201X2601",
					batch_no="Glass-8mm00001",
					warehouse="Glass Raw Stock - EML",
					original_width_mm=3201.0,
					original_height_mm=2601.0,
					usable_x_mm=10.0,
					usable_y_mm=10.0,
					usable_width_mm=3181.0,
					usable_height_mm=2581.0,
					original_area_m2=8.325801,
					usable_area_m2=8.210161,
					used_piece_area_m2=3.84,
					reusable_remnant_area_m2=4.3432,
					scrap_area_m2=0.0,
					kerf_loss_area_m2=0.026961,
					trim_loss_area_m2=0.11564,
					other_unusable_area_m2=0.0,
					remaining_area_m2=4.485801,
					first_cut_orientation="vertical",
					guillotine_stages_used=3,
				)
			],
			placements=[
				PiecePlacement("P1#1", "P1", 1, "SHEET-001#1", "SHEET-001", 10, 10, 1200, 800, 1200, 800, sales_order="SAL-ORD-2026-00005", item_code="GLS-CLEAR-8MM-1200X800-POL-HOL02-TMP", deterministic_piece_uid="REF-U001"),
				PiecePlacement("P1#2", "P1", 2, "SHEET-001#1", "SHEET-001", 1213, 10, 1200, 800, 1200, 800, sales_order="SAL-ORD-2026-00005", item_code="GLS-CLEAR-8MM-1200X800-POL-HOL02-TMP", deterministic_piece_uid="REF-U002"),
				PiecePlacement("P1#3", "P1", 3, "SHEET-001#1", "SHEET-001", 10, 813, 1200, 800, 1200, 800, sales_order="SAL-ORD-2026-00005", item_code="GLS-CLEAR-8MM-1200X800-POL-HOL02-TMP", deterministic_piece_uid="REF-U003"),
				PiecePlacement("P1#4", "P1", 4, "SHEET-001#1", "SHEET-001", 1213, 813, 1200, 800, 1200, 800, sales_order="SAL-ORD-2026-00005", item_code="GLS-CLEAR-8MM-1200X800-POL-HOL02-TMP", deterministic_piece_uid="REF-U004"),
			],
			cutting_trees={"SHEET-001#1": tree_nodes},
			cutting_instructions=cuts,
			remaining_rectangles=[
				RemainingRectangle("REM-0001", "SHEET-001#1", "SHEET-001", 10, 1616, 2403, 975, 2.342925, "reusable_remnant", True),
				RemainingRectangle("REM-0002", "SHEET-001#1", "SHEET-001", 2416, 10, 775, 2581, 2.000275, "reusable_remnant", True),
			],
			summary=OptimizationSummary(
				total_required_pieces=4,
				total_placed_pieces=4,
				total_unplaced_pieces=0,
				sheets_consumed=1,
				total_source_area_m2=8.325801,
				total_usable_area_m2=8.210161,
				total_useful_piece_area_m2=3.84,
				total_reusable_remnant_area_m2=4.3432,
				total_scrap_area_m2=0.0,
				total_kerf_loss_area_m2=0.026961,
				total_trim_loss_area_m2=0.11564,
				total_other_unusable_area_m2=0.0,
				total_cutting_losses_area_m2=0.142601,
				total_waste_area_m2=0.142601,
				production_yield_percent=46.1217,
				material_utilization_percent=98.2872,
				waste_percent=1.7128,
			),
		)

		report = validate_optimization_result(opt_in, res)
		assert report.is_valid is True, report.errors
		assert report.is_complete is True
		assert report.shop_floor_ready is True
		assert report.area_reconciliation_diff_m2 == pytest.approx(0.0, abs=1e-6)

		# Cut instructions C4 & C5 share position 1210 mm but clearly identify different parent rects!
		c4_info = format_cut_instruction_row(cuts[3].to_dict())
		c5_info = format_cut_instruction_row(cuts[4].to_dict())
		assert c4_info["cut_id"] == "C4" and c5_info["cut_id"] == "C5"
		assert c4_info["position_mm"] == c5_info["position_mm"] == 1210.0
		assert c4_info["parent_rect_label"] != c5_info["parent_rect_label"]
		assert "@ (10, 10)" in c4_info["parent_rect_label"]
		assert "@ (10, 813)" in c5_info["parent_rect_label"]

		# SVG includes parent highlight rects, unique placement IDs, and zoom toolbar
		payload = {
			"provider": "PackingSolver",
			"cut_type": "Exact",
			"summary": res.summary.to_dict(),
			"groups": [{"material_key": "CLEAR-8MM", "input": opt_in.to_dict(include_costs=False), "result": res.to_dict(include_costs=False)}],
		}
		svg, _ = render_interactive_sheet_svg(
			sheet=res.used_sheets[0].to_dict(include_costs=False),
			placements=[p.to_dict() for p in res.placements],
			remaining_rectangles=[r.to_dict() for r in res.remaining_rectangles],
			cuts=[c.to_dict() for c in res.cutting_instructions],
		)
		assert 'data-base-width="' in svg
		assert 'class="gf-cut-parent-highlight"' in svg
		assert "P1#1" in svg and "P1#4" in svg
		html_view, _ = render_plan_sheets_html(payload, title="Ref", revision_number=1)
		assert 'data-zoom-action="reset"' in html_view
		assert 'data-zoom-label' in html_view
		assert 'class="gf-cut-row"' in html_view
		cut_map = render_cut_map_pack_html(job_name="GF-CUT-2026-00006", revision_number=1, plan_name="GF-CPLAN-1", plan_payload=payload)
		assert "@ (10, 10)" in cut_map and "@ (10, 813)" in cut_map
		labels = render_piece_labels_html(job_name="GF-CUT-2026-00006", revision_number=1, plan_name="GF-CPLAN-1", plan_payload=payload, include_qr_if_available=False)
		assert "REF-U001" in labels and "P1#4" in labels


# ---------------------------------------------------------------------------
# 15.1 Demand-Only Draft Validation & Explicit Zero Semantics
# ---------------------------------------------------------------------------


class TestDemandOnlyDraftValidation:
	def test_demand_only_draft_preserves_explicit_zeros_and_validates_strictly(self, monkeypatch):
		fake_frappe = _install_fake_frappe(monkeypatch)
		import glass_factory.glass_factory.cutting_area as ca_mod
		import glass_factory.glass_factory.doctype.cutting_job.cutting_job as cj_mod

		monkeypatch.setattr(cj_mod, "sales_order_item_pieces", lambda soi: 10.0)
		monkeypatch.setattr(cj_mod, "assert_operating_company", lambda *a, **kw: None)

		def _make_cj(doc_dict):
			cj = cj_mod.CuttingJob()
			cj.meta = MagicMock()
			cj.meta.has_field.return_value = True
			cj.get = doc_dict.get
			cj.set = doc_dict.__setitem__
			for k, v in doc_dict.items():
				setattr(cj, k, v)
			return cj

		piece_zero = fake_frappe._dict(
			name="P-1",
			idx=1,
			sales_order="SO-1",
			sales_order_item="SOI-1",
			cut_wip_item="GLS-CLEAR-8MM-1200X800-CUT",
			final_item="GLS-CLEAR-8MM-1200X800-POL-HOL02-TMP",
			length_mm=1200.0,
			width_mm=800.0,
			area_m2=0.96,
			total_area_m2=3.84,
			qty_required=4.0,
			qty_assigned=0.0,
			qty_cut=0.0,
		)
		demand_doc = {
			"name": "GF-CUT-DEMAND-1",
			"company": "EAGLE MANUFACTURING LIMITED",
			"docstatus": 0,
			"status": "Draft",
			"source_sheets": [],
			"pieces": [piece_zero],
			"optimization_status": "Not Exported",
			"optimization_used_sheets": [],
			"optimization_placed_pieces": [],
			"optimization_remnants": [],
			"optimization_waste_area_m2": 0.0,
			"posted_scrap_area_m2": 0.0,
			"applied_cutting_plan": None,
			"linked_stock_entry": None,
			"linked_processing_job": None,
		}
		cj = _make_cj(demand_doc)
		assert ca_mod.is_demand_only_planning_draft(cj) is True
		cj._validate_pieces()
		cj._validate_assignment_limits()
		cj._sync_area_reconciliation()
		assert cj.total_required_area_m2 == 3.84
		assert cj.total_produced_area_m2 == 0.0
		assert cj.total_raw_area_m2 == 0.0
		assert piece_zero["qty_assigned"] == 0.0
		assert piece_zero["qty_cut"] == 0.0

		# Submission without source sheets must fail!
		with pytest.raises(fake_frappe.ValidationError, match="source sheet"):
			cj.before_submit()

		# Actual production (qty_cut > 0) without source sheets must fail!
		prod_piece = fake_frappe._dict({**piece_zero, "qty_assigned": 4.0, "qty_cut": 4.0})
		cj_prod = _make_cj({**demand_doc, "pieces": [prod_piece]})
		assert ca_mod.is_demand_only_planning_draft(cj_prod) is False
		with pytest.raises(fake_frappe.ValidationError, match="Area balance error"):
			cj_prod._sync_area_reconciliation()

		# Applied plan without source sheets cannot bypass material validation!
		cj_applied = _make_cj({**demand_doc, "applied_cutting_plan": "GF-CPLAN-1", "optimization_status": "Imported"})
		assert ca_mod.is_demand_only_planning_draft(cj_applied) is False
		with pytest.raises(fake_frappe.ValidationError, match="Area balance error"):
			cj_applied._sync_area_reconciliation()

		# Invalid area balance with source rows fails!
		cj_bad_src = _make_cj({
			**demand_doc,
			"pieces": [fake_frappe._dict({**piece_zero, "qty_assigned": 4.0, "qty_cut": 4.0})],
			"source_sheets": [
				fake_frappe._dict(
					item_code="GLS-SMALL",
					length_mm=1000.0,
					width_mm=1000.0,
					qty_consumed=1.0,
					remnant_qty=0.0,
					scrap_qty=0.0,
					calculated_waste_area_m2=0.0,
				)
			],
		})
		with pytest.raises(fake_frappe.ValidationError, match="Area balance error"):
			cj_bad_src._sync_area_reconciliation()


# ---------------------------------------------------------------------------
# 15.2 & 15.3 Manual Source Reconciliation, Restoration, Idempotency & Rollback
# ---------------------------------------------------------------------------


class TestManualSourceReconciliationAndClear:
	def test_exact_match_src_001_adoption_idempotency_and_clear_restoration(self):
		job, plan, payload, _constraints, backend = _uat_reference_fixture()

		# Unconfirmed preview blocks with actionable reconciliation summary (leaves manual rows unchanged)
		prev_unconfirmed = preview_apply_plan(job, plan, backend=backend, reconcile_manual_sources=False)
		assert prev_unconfirmed.can_apply is False
		assert prev_unconfirmed.can_apply_directly is False
		assert prev_unconfirmed.can_apply_with_reconciliation is True
		assert prev_unconfirmed.requires_confirmation is True
		assert prev_unconfirmed.summary["exact_matches"] == 1
		assert prev_unconfirmed.summary["sources_requiring_replacement"] == 0
		assert prev_unconfirmed.reconciliation_rows[0]["proposed_action"] == "adopt_manual"
		assert prev_unconfirmed.reconciliation_rows[0]["planned_sheet"] == "SHEET-001"

		# Boolean-only bypass without structured confirmation payload must be rejected!
		prev_confirmed = preview_apply_plan(job, plan, backend=backend, reconcile_manual_sources=True)
		assert prev_confirmed.can_apply is True
		with pytest.raises(OptimizationConflictError):
			validate_reconciliation_confirmation(prev_confirmed, job, plan, None)
		with pytest.raises(OptimizationConflictError):
			validate_reconciliation_confirmation(prev_confirmed, job, plan, {**_build_confirm_payload(prev_confirmed, job), "confirmed_actions": []})

		# Stale source/preview fingerprint must be rejected!
		bad_rec = _build_confirm_payload(prev_confirmed, job)
		bad_rec["source_sheets_fingerprint"] = "0" * 64
		with pytest.raises(OptimizationStaleError):
			validate_reconciliation_confirmation(prev_confirmed, job, plan, bad_rec)

		# Valid structured confirmation passes!
		good_rec = _build_confirm_payload(prev_confirmed, job)
		validate_reconciliation_confirmation(prev_confirmed, job, plan, good_rec)

		projected = _build_projected_rows(plan["name"], payload)
		digest_1 = apply_plan_to_job_object(job, plan, projected=projected, preview=prev_confirmed)
		plan["plan_status"] = PlanStatus.APPLIED.value
		assert job["docstatus"] == 0
		assert len(job["source_sheets"]) == 1
		src = job["source_sheets"][0]
		assert src["name"] == "row_src_001"  # Business identity preserved!
		assert src["gf_source_ownership"] == "adopted_manual"
		assert src["gf_generated_by_plan"] == plan["name"]
		assert src["batch_no"] == "Glass-8mm00001"

		# Cost-free audit comment check
		audit_txt = build_apply_audit_comment(job, plan, prev_confirmed, user="planner@example.com", timestamp="2026-12-29 12:00:00")
		assert plan["name"] in audit_txt and "row_src_001" in audit_txt
		assert "83258" not in audit_txt

		# Re-apply is idempotent (same digest, no duplicates)
		prev_reapply = preview_apply_plan(job, plan, backend=backend, prior_applied_plan_name=plan["name"])
		assert prev_reapply.requires_confirmation is False
		digest_2 = apply_plan_to_job_object(job, plan, projected=projected, preview=prev_reapply)
		assert digest_1 == digest_2 and len(job["source_sheets"]) == 1

		# Clear Plan restores original adopted manual row including original scrap_qty=4.485801!
		clr_prev = preview_clear_plan(job)
		assert len(clr_prev.rows_to_restore) == 1
		assert len(clr_prev.rows_to_remove) == 0
		clear_plan_from_job_object(job)
		assert job["applied_cutting_plan"] is None
		assert len(job["source_sheets"]) == 1
		restored = job["source_sheets"][0]
		assert restored["name"] == "row_src_001"
		assert restored["batch_no"] == "Glass-8mm00001"
		assert restored["scrap_qty"] == 4.485801
		assert restored["gf_generated_by_plan"] == ""
		assert restored["gf_source_ownership"] == ""

	def test_mismatching_batch_warehouse_dims_extra_rows_ambiguous_and_cop_blocked(self):
		job, plan, payload, _constraints, backend = _uat_reference_fixture()

		# Different batch -> replacement required + snapshot backed up & restored on Clear!
		j_batch = copy.deepcopy(job)
		j_batch["source_sheets"][0]["batch_no"] = "Glass-8mm00002"
		p_batch = preview_apply_plan(j_batch, plan, backend=backend, reconcile_manual_sources=True)
		assert p_batch.can_apply_with_reconciliation is True
		assert p_batch.summary["sources_requiring_replacement"] == 1
		assert p_batch.summary["new_sources"] == 1
		assert p_batch.reconciliation_rows[0]["proposed_action"] == "replace_manual"
		projected = _build_projected_rows(plan["name"], payload)
		apply_plan_to_job_object(j_batch, plan, projected=projected, preview=p_batch)
		# Zero leftover unmapped rows!
		assert len(j_batch["source_sheets"]) == 1
		assert j_batch["source_sheets"][0]["batch_no"] == "Glass-8mm00001"
		# Clear removes generated row and restores replaced manual batch Glass-8mm00002!
		clear_plan_from_job_object(j_batch)
		assert len(j_batch["source_sheets"]) == 1
		assert j_batch["source_sheets"][0]["batch_no"] == "Glass-8mm00002"

		# Different warehouse -> replacement required
		j_wh = copy.deepcopy(job)
		j_wh["source_sheets"][0]["warehouse"] = "Other WH - EML"
		p_wh = preview_apply_plan(j_wh, plan, backend=backend)
		assert p_wh.summary["sources_requiring_replacement"] == 1
		assert "Warehouse mismatch" in p_wh.reconciliation_rows[0]["reason"]

		# Different dimensions -> replacement required
		j_dim = copy.deepcopy(job)
		j_dim["source_sheets"][0]["length_mm"] = 3000.0
		p_dim = preview_apply_plan(j_dim, plan, backend=backend)
		assert p_dim.summary["sources_requiring_replacement"] == 1
		assert "Dimensions mismatch" in p_dim.reconciliation_rows[0]["reason"]

		# Extra manual row listed & backed up
		j_extra = copy.deepcopy(job)
		j_extra["source_sheets"].append({
			"name": "row_src_002",
			"idx": 2,
			"item_code": "GLS-CLEAR-8MM-3201X2601",
			"source_role": "Raw Sheet",
			"warehouse": "Glass Raw Stock - EML",
			"batch_no": "Glass-8mm00002",
			"length_mm": 3201.0,
			"width_mm": 2601.0,
			"qty_consumed": 1.0,
		})
		p_extra = preview_apply_plan(j_extra, plan, backend=backend, reconcile_manual_sources=True)
		assert p_extra.summary["exact_matches"] == 1
		assert p_extra.summary["sources_requiring_replacement"] == 1
		apply_plan_to_job_object(j_extra, plan, projected=projected, preview=p_extra)
		assert len(j_extra["source_sheets"]) == 1  # Zero leftover unmapped rows!
		clear_plan_from_job_object(j_extra)
		assert {r["batch_no"] for r in j_extra["source_sheets"]} == {"Glass-8mm00001", "Glass-8mm00002"}

		# Ambiguous duplicate matches blocked!
		j_dup = copy.deepcopy(job)
		j_dup["source_sheets"].append({**copy.deepcopy(job["source_sheets"][0]), "name": "row_src_dup", "idx": 2})
		p_dup = preview_apply_plan(j_dup, plan, backend=backend, reconcile_manual_sources=True)
		assert p_dup.can_apply_with_reconciliation is False
		assert p_dup.summary["unresolved_conflicts"] == 2
		assert any("Ambiguous" in b for b in p_dup.blockers)

		# COP-controlled row blocked!
		j_cop = copy.deepcopy(job)
		j_cop["cop_files"] = [{"attached_file": "/private/files/sheet1.xlsx"}]
		p_cop = preview_apply_plan(j_cop, plan, backend=backend, reconcile_manual_sources=True)
		assert p_cop.can_apply_with_reconciliation is False
		assert any("COP" in b for b in p_cop.blockers)

		# Manual row with physical remnant output blocked!
		j_rem = copy.deepcopy(job)
		j_rem["source_sheets"][0]["remnant_qty"] = 1.0
		p_rem = preview_apply_plan(j_rem, plan, backend=backend, reconcile_manual_sources=True)
		assert p_rem.can_apply_with_reconciliation is False
		assert any("remnant" in b.lower() for b in p_rem.blockers)

	def test_api_apply_rollback_and_clear_rollback_and_idempotency(self, monkeypatch):
		job, plan, _payload, _constraints, backend = _uat_reference_fixture()
		fake_frappe = _install_fake_frappe(monkeypatch)
		import glass_factory.glass_factory.optimization.api as api_mod

		rollbacks: list[str] = []
		comments: list[str] = []
		save_calls = {"fail_job": False, "fail_clear": False}

		class _FakeJob(dict):
			def __getattr__(self, k):
				return self.get(k)

			def __setattr__(self, k, v):
				self[k] = v

			def append(self, field, row):
				self.setdefault(field, []).append(_FakeRow(row))

			def set(self, field, rows):
				self[field] = [_FakeRow(r) for r in rows]

			def save(self, **kw):
				if save_calls["fail_job"]:
					raise RuntimeError("simulated DB write failure")
				if save_calls["fail_clear"]:
					raise RuntimeError("simulated Clear write failure")

			def add_comment(self, ctype, text):
				comments.append(text)

		class _FakeRow(dict):
			def __getattr__(self, k):
				return self.get(k)

			def __setattr__(self, k, v):
				self[k] = v

		class _FakePlan(dict):
			def __getattr__(self, k):
				return self.get(k)

			def __setattr__(self, k, v):
				self[k] = v

			def save(self, **kw):
				pass

		job_obj = _FakeJob(copy.deepcopy(job))
		job_obj["flags"] = types.SimpleNamespace()
		job_obj["source_sheets"] = [_FakeRow(job["source_sheets"][0])]
		plan_obj = _FakePlan(copy.deepcopy(plan))
		plan_obj["flags"] = types.SimpleNamespace()
		plan_obj["allocations"] = [_FakeRow({"item_code": "GLS-CLEAR-8MM-3201X2601", "warehouse": "Glass Raw Stock - EML", "batch_no": "Glass-8mm00001", "qty_allocated": 1, "is_active": 1})]

		fake_frappe.db.rollback = lambda save_point=None: rollbacks.append(save_point)
		fake_frappe.db.exists = lambda dt, name=None: name == plan_obj["name"] if dt == "Glass Cutting Plan" else False
		fake_frappe.get_doc = lambda dt, name, **kw: job_obj if dt == "Cutting Job" else plan_obj
		fake_frappe.get_all = lambda *a, **kw: []

		monkeypatch.setattr(api_mod, "require_optimization_planner_access", lambda *a, **kw: None)
		monkeypatch.setattr(api_mod, "FrappeStockBackend", lambda: backend)
		monkeypatch.setattr(api_mod, "lock_cutting_job_and_competing_plans", lambda *a, **kw: job_obj)

		preview = preview_apply_plan(job_obj, plan_obj, backend=backend, reconcile_manual_sources=True)
		rec_payload = _build_confirm_payload(preview, job_obj)

		# 1. Failed apply triggers savepoint rollback
		save_calls["fail_job"] = True
		with pytest.raises(RuntimeError, match="simulated DB write failure"):
			api_mod.apply_cutting_plan(job_obj["name"], plan_obj["name"], expected_modified=job_obj["modified"], reconcile_manual_sources=1, reconciliation=json.dumps(rec_payload))
		assert len(rollbacks) == 1
		save_calls["fail_job"] = False

		# 2. Successful apply populates tables, keeps Draft, adds cost-free comment
		res1 = api_mod.apply_cutting_plan(job_obj["name"], plan_obj["name"], expected_modified=job_obj["modified"], reconcile_manual_sources=1, reconciliation=json.dumps(rec_payload))
		assert res1["ok"] is True and res1["idempotent"] is False
		assert len(comments) == 1 and "83258" not in comments[0]

		# 3. Repeat apply is idempotent (no duplicate comment or rows)
		res2 = api_mod.apply_cutting_plan(job_obj["name"], plan_obj["name"], expected_modified=job_obj["modified"])
		assert res2["ok"] is True and res2["idempotent"] is True
		assert len(comments) == 1 and len(job_obj["source_sheets"]) == 1

		# 4. Failed Clear triggers savepoint rollback
		save_calls["fail_clear"] = True
		with pytest.raises(RuntimeError, match="simulated Clear write failure"):
			api_mod.clear_cutting_plan(job_obj["name"], confirmed=1, expected_modified=job_obj["modified"])
		assert len(rollbacks) == 2


# ---------------------------------------------------------------------------
# 15.4 Workshop Print Format Wrappers & Sync Patch Idempotency
# ---------------------------------------------------------------------------


class TestWorkshopPrintWrappersAndSyncPatch:
	def test_print_format_jsons_bumped_and_invoke_safe_wrappers(self):
		cm = json.loads(PRINT_FMT_CUT_MAP.read_text(encoding="utf-8"))
		lb = json.loads(PRINT_FMT_LABELS.read_text(encoding="utf-8"))
		assert cm["standard"] == "Yes" and lb["standard"] == "Yes"
		assert "render_cut_map_pack_print_format" in cm["html"]
		assert "render_piece_labels_print_format" in lb["html"]
		assert cm["modified"] > "2026-12-28 23:25:00.000000"
		assert lb["modified"] > "2026-12-28 23:25:00.000000"

	def test_sync_patch_handles_missing_legacy_current_customized_and_idempotency(self):
		cm_def = json.loads(PRINT_FMT_CUT_MAP.read_text(encoding="utf-8"))
		lb_def = json.loads(PRINT_FMT_LABELS.read_text(encoding="utf-8"))
		store = {
			"Cutting Job Cut Map Pack": {
				"name": "Cutting Job Cut Map Pack",
				"standard": "Yes",
				"custom_format": 1,
				"disabled": 0,
				"html": "{% set res = frappe.call('glass_factory.glass_factory.optimization.api.render_cut_map_pack', cutting_job_name=doc.name, plan_name=(doc.applied_cutting_plan or ''), preview_draft=0) %}{{ res.html }}",
			},
			"Cutting Job Piece Labels": {
				"name": "Cutting Job Piece Labels",
				"standard": "Yes",
				"custom_format": 1,
				"disabled": 0,
				"html": "<div>CUSTOM CUSTOMER TEMPLATE</div>",
			},
			"Unrelated Format": {"name": "Unrelated Format", "html": "<p>Keep me</p>"},
		}
		warnings: list[str] = []

		out1 = sync_workshop_print_formats(
			get_record=store.get,
			upsert_record=lambda n, d, is_new: store.__setitem__(n, {**(store.get(n) or {}), **d}),
			log_warning=warnings.append,
		)
		assert out1["Cutting Job Cut Map Pack"] == "updated"
		assert out1["Cutting Job Piece Labels"] == "skipped_customized"
		assert store["Cutting Job Cut Map Pack"]["html"] == cm_def["html"]
		assert store["Cutting Job Piece Labels"]["html"] == "<div>CUSTOM CUSTOMER TEMPLATE</div>"
		assert store["Unrelated Format"]["html"] == "<p>Keep me</p>"
		assert len(warnings) == 1

		# Second run is completely idempotent!
		out2 = sync_workshop_print_formats(
			get_record=store.get,
			upsert_record=lambda n, d, is_new: store.__setitem__(n, {**(store.get(n) or {}), **d}),
			log_warning=warnings.append,
		)
		assert out2["Cutting Job Cut Map Pack"] == "already_current"
		assert out2["Cutting Job Piece Labels"] == "skipped_customized"

		# Missing record gets created cleanly
		store.pop("Cutting Job Piece Labels")
		out3 = sync_workshop_print_formats(
			get_record=store.get,
			upsert_record=lambda n, d, is_new: store.__setitem__(n, dict(d)),
			log_warning=warnings.append,
		)
		assert out3["Cutting Job Piece Labels"] == "created"
		assert store["Cutting Job Piece Labels"]["html"] == lb_def["html"]

	def test_approved_unapplied_cleared_superseded_and_error_propagation(self, monkeypatch):
		job, plan, payload, _constraints, _backend = _uat_reference_fixture()
		fake_frappe = _install_fake_frappe(monkeypatch)
		import glass_factory.glass_factory.optimization.api as api_mod

		plans = {plan["name"]: plan}

		class _Doc(dict):
			def __getattr__(self, k):
				return self.get(k)

			def __setattr__(self, k, v):
				self[k] = v

		job_state = _Doc(copy.deepcopy(job))
		fake_frappe.db.exists = lambda dt, name=None: name in plans if dt == "Glass Cutting Plan" else False
		fake_frappe.get_doc = lambda dt, name, **kw: job_state if dt == "Cutting Job" else _Doc(plans[name])
		monkeypatch.setattr(api_mod, "require_doc_permission", lambda *a, **kw: None)

		# Approved but unapplied (active_cutting_plan = Approved, applied_cutting_plan = None)
		job_state["active_cutting_plan"] = plan["name"]
		job_state["applied_cutting_plan"] = None
		for fn in (api_mod.render_cut_map_pack_print_format, api_mod.render_piece_labels_print_format):
			r = fn(job_state["name"])
			assert r["blocked"] is True and r["reason_code"] == "approved_unapplied"
			assert "Workshop documents are unavailable" in r["html"]
			assert "<svg" not in r["html"].lower() and "gf-barcode-svg" not in r["html"]

		# Cleared & Superseded statuses
		for st, expected_code in ((PlanStatus.CLEARED.value, "cleared_plan"), (PlanStatus.SUPERSEDED.value, "superseded_plan"), (PlanStatus.CANDIDATE.value, "candidate_plan")):
			plans[plan["name"]]["plan_status"] = st
			r = api_mod.render_cut_map_pack_print_format(job_state["name"])
			assert r["blocked"] is True and r["reason_code"] == expected_code

		# Genuine PermissionError must propagate!
		def _deny(*a, **kw):
			raise fake_frappe.PermissionError("No print permission")

		monkeypatch.setattr(api_mod, "require_doc_permission", _deny)
		with pytest.raises(fake_frappe.PermissionError, match="No print permission"):
			api_mod.render_cut_map_pack_print_format(job_state["name"])

		# Unexpected rendering error must propagate (never swallowed)!
		monkeypatch.setattr(api_mod, "require_doc_permission", lambda *a, **kw: None)
		plans[plan["name"]]["plan_status"] = PlanStatus.APPLIED.value
		apply_plan_to_job_object(job_state, plans[plan["name"]], projected=_build_projected_rows(plan["name"], payload))
		import glass_factory.glass_factory.optimization.print_renderer as pr_mod
		monkeypatch.setattr(pr_mod, "render_cut_map_pack_html", lambda **kw: (_ for _ in ()).throw(ZeroDivisionError("render bug")))
		with pytest.raises(ZeroDivisionError, match="render bug"):
			api_mod.render_cut_map_pack_print_format(job_state["name"])


# ---------------------------------------------------------------------------
# 15.6 Remnant Suitability & B09 Settings Normalization
# ---------------------------------------------------------------------------


class TestRemnantSuitabilityAndSettingsB09:
	def test_remnant_3201x598_marked_cannot_fit_1200x800_and_partial_fit_kept(self):
		pieces = [{"material_key": "CLEAR-8MM", "length_mm": 1200.0, "width_mm": 800.0}]
		# Exact live UAT remnant: 3201 x 598 mm cannot fit 1200 x 800 in either orientation
		r_narrow = evaluate_source_piece_fit(3201, 598, "CLEAR-8MM", pieces, edge_trim_mm=0, allow_rotation=True)
		assert r_narrow["material_compatible"] is True
		assert r_narrow["physically_suitable"] is False
		assert r_narrow["suitability_note"] == "Cannot fit any required piece."

		# Direct fit
		assert evaluate_source_piece_fit(1220, 820, "CLEAR-8MM", pieces, edge_trim_mm=10, allow_rotation=False)["physically_suitable"] is True
		# Trim prevents fit
		assert evaluate_source_piece_fit(1218, 820, "CLEAR-8MM", pieces, edge_trim_mm=10, allow_rotation=False)["physically_suitable"] is False
		# Rotated fit allowed vs disabled
		assert evaluate_source_piece_fit(800, 1200, "CLEAR-8MM", pieces, edge_trim_mm=0, allow_rotation=True)["physically_suitable"] is True
		assert evaluate_source_piece_fit(800, 1200, "CLEAR-8MM", pieces, edge_trim_mm=0, allow_rotation=False)["physically_suitable"] is False
		# Multi-piece partial fit stays eligible & suitable
		multi_pieces = [
			{"material_key": "CLEAR-8MM", "length_mm": 1200.0, "width_mm": 800.0},
			{"material_key": "CLEAR-8MM", "length_mm": 500.0, "width_mm": 400.0},
		]
		r_part = evaluate_source_piece_fit(3201, 598, "CLEAR-8MM", multi_pieces, edge_trim_mm=0, allow_rotation=True)
		assert r_part["physically_suitable"] is True and r_part["suitability_status"] == "fits_partial"

		# suggest_available_sources ranks suitable raw sheet ahead of unsuitable remnant
		job, _plan, _payload, _constraints, backend = _uat_reference_fixture()
		res = suggest_available_sources(job, backend=backend, include_remnants=True, edge_trim_mm=10.0, allow_rotation=True)
		by_item = {c.item_code: c for c in res.candidates}
		assert by_item["GLS-CLEAR-8MM-3201X598-REM"].physically_suitable is False
		assert by_item["GLS-CLEAR-8MM-3201X598-REM"].suitability_note == "Cannot fit any required piece."
		assert res.candidates[0].physically_suitable is True

	def test_settings_validation_preserves_none_and_explicit_zero(self, monkeypatch):
		_install_fake_frappe(monkeypatch)
		import glass_factory.glass_factory.settings_validation as sv_mod

		class _FakeSettings(dict):
			def __getattr__(self, k):
				return self.get(k)

			def __setattr__(self, k, v):
				self[k] = v

		s = _FakeSettings(default_sheet_length_mm=None, default_sheet_width_mm=None, default_sheet_area_m2=None, default_waste_percent=None)
		assert sv_mod._validate_raw_sheet_defaults(s) == []
		assert sv_mod._validate_default_waste_percent(s) == []
		# Untouched None values must NOT be mutated into explicit 0.0!
		assert s["default_sheet_area_m2"] is None
		assert s["default_waste_percent"] is None

		s_zero = _FakeSettings(default_sheet_length_mm=0, default_sheet_width_mm=0, default_sheet_area_m2=0, default_waste_percent=0)
		assert sv_mod._validate_raw_sheet_defaults(s_zero) == []
		assert sv_mod._validate_default_waste_percent(s_zero) == []
		assert s_zero["default_waste_percent"] == 0

"""OPT-2 lifecycle, integrity, tamper, Repack #1 contract, and print-gating tests."""

from __future__ import annotations

import copy
import json

from glass_factory.glass_factory.optimization.input_builder import build_optimization_inputs
from glass_factory.glass_factory.optimization.lifecycle import (
	_build_projected_rows,
	apply_plan_to_job_object,
	check_applied_job_integrity,
	check_expected_modified,
	check_print_eligibility,
	check_repack_contract_compatibility,
	clear_plan_from_job_object,
	compare_plans,
	compute_job_demand_fingerprint,
	compute_plan_digest,
	preview_apply_plan,
)
from glass_factory.glass_factory.optimization.models import (
	CuttingConstraints,
	MaterialSpec,
	PieceInput,
	PlanStatus,
	SheetInput,
)
from glass_factory.glass_factory.optimization.providers.packingsolver_provider import (
	PackingSolverProvider,
)
from glass_factory.glass_factory.optimization.tests.test_opt2_stock_selector import (
	FakeStockBackend,
)

CLEAR_8 = MaterialSpec("CLEAR", 8.0)


def _make_job():
	return {
		"name": "GF-CUT-LIFE-1",
		"company": "Eagle Glass",
		"docstatus": 0,
		"linked_stock_entry": None,
		"remarks": "initial note",
		"pieces": [
			{
				"name": "ROW-1",
				"sales_order": "SO-1",
				"sales_order_item": "SOI-1",
				"raw_sheet_item": "GLS-CLEAR-8MM-3200X2600",
				"cut_wip_item": "GLS-CLEAR-8MM-1200X800-CUT",
				"final_item": "GLS-CLEAR-8MM-1200X800",
				"glass_type": "CLEAR",
				"thickness_mm": 8.0,
				"length_mm": 1200.0,
				"width_mm": 800.0,
				"qty_required": 2,
				"qty_assigned": 2,
				"qty_cut": 0,
			}
		],
		"source_sheets": [],
		"optimization_used_sheets": [],
		"optimization_placed_pieces": [],
		"optimization_remnants": [],
	}


def _make_plan_and_backend(job):
	items = {
		"GLS-CLEAR-8MM-3200X2600": {
			"item_code": "GLS-CLEAR-8MM-3200X2600",
			"gf_glass_item_role": "Raw Sheet",
			"gf_base_glass_type": "CLEAR",
			"gf_thickness_mm": 8.0,
			"gf_length_mm": 3200.0,
			"gf_width_mm": 2600.0,
			"stock_uom": "Nos",
			"is_stock_item": 1,
			"has_batch_no": 1,
			"disabled": 0,
		}
	}
	batches = {"B-1": {"item": "GLS-CLEAR-8MM-3200X2600", "disabled": 0}}
	batch_qty = {("GLS-CLEAR-8MM-3200X2600", "Raw Glass - EG", "B-1"): 2.0}
	backend = FakeStockBackend(items=items, batches=batches, batch_qty=batch_qty)

	constraints = CuttingConstraints(kerf_mm=3.0, edge_trim_mm=0.0, guillotine_stages=3, cut_type="Exact", time_limit_sec=1.0)
	opt_in = build_optimization_inputs(
		job_reference=job["name"],
		company=job["company"],
		provider="PackingSolver",
		sheets=[SheetInput("SHEET-001", "GLS-CLEAR-8MM-3200X2600", CLEAR_8, 3200, 2600, 2, batch_no="B-1", warehouse="Raw Glass - EG")],
		pieces=[PieceInput("P1", 1200, 800, 2, CLEAR_8, cutting_job_row_ref="ROW-1", sales_order="SO-1", sales_order_item="SOI-1", item_code="GLS-CLEAR-8MM-1200X800")],
		constraints=constraints,
	)[0]
	res = PackingSolverProvider().optimize(opt_in)
	payload = {
		"request_id": "REQ-1",
		"cutting_job": job["name"],
		"provider": "PackingSolver",
		"cut_type": "Exact",
		"groups": [{"group_index": 0, "material_key": "CLEAR-8MM", "input": opt_in.to_dict(include_costs=False), "result": res.to_dict(include_costs=False)}],
		"summary": res.summary.to_dict(),
	}
	fp = compute_job_demand_fingerprint(
		job,
		selected_sources=[{"item_code": "GLS-CLEAR-8MM-3200X2600", "warehouse": "Raw Glass - EG", "batch_no": "B-1", "source_role": "Raw Sheet", "qty_consumed": 2}],
		provider="PackingSolver",
		constraints=constraints,
	)
	plan = {
		"name": "GF-CPLAN-2026-00001",
		"cutting_job": job["name"],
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
	return plan, payload, constraints, backend


def test_fingerprint_ignores_remarks_and_apply_is_idempotent_without_self_staleness():
	job = _make_job()
	plan, payload, constraints, backend = _make_plan_and_backend(job)
	sources = [{"item_code": "GLS-CLEAR-8MM-3200X2600", "warehouse": "Raw Glass - EG", "batch_no": "B-1", "source_role": "Raw Sheet", "qty_consumed": 2}]

	fp_before = compute_job_demand_fingerprint(job, selected_sources=sources, provider="PackingSolver", constraints=constraints)
	job["remarks"] = "updated comment only"
	fp_remarks = compute_job_demand_fingerprint(job, selected_sources=sources, provider="PackingSolver", constraints=constraints)
	assert fp_before == fp_remarks

	prev = preview_apply_plan(job, plan, backend=backend)
	assert prev.can_apply is True, prev.blockers
	assert prev.repack_compatible is True

	projected = _build_projected_rows(plan["name"], payload)
	digest_1 = apply_plan_to_job_object(job, plan, projected=projected)
	plan["plan_status"] = PlanStatus.APPLIED.value
	assert job["docstatus"] == 0  # MUST stay draft!
	assert job["optimization_status"] == "Imported"
	assert len(job["source_sheets"]) == 1

	# Re-applying does not duplicate rows and preserves identical digest
	digest_2 = apply_plan_to_job_object(job, plan, projected=projected)
	assert digest_1 == digest_2
	assert len(job["source_sheets"]) == 1

	# Applying does NOT make its own demand fingerprint stale!
	ok, issues = check_applied_job_integrity(
		job,
		stored_plan_fingerprint=plan["input_fingerprint"],
		stored_plan_status=plan["plan_status"],
		stored_constraints=constraints,
		stored_sources=sources,
	)
	assert ok is True, issues

	# Operational print allowed for exact applied fresh revision
	allowed, is_draft, _ = check_print_eligibility(job, plan, preview_draft=False, can_preview_draft=False)
	assert allowed is True and is_draft is False


def test_demand_edit_row_tamper_and_payload_tamper_block_apply_and_print():
	job = _make_job()
	plan, payload, constraints, backend = _make_plan_and_backend(job)
	sources = [{"item_code": "GLS-CLEAR-8MM-3200X2600", "warehouse": "Raw Glass - EG", "batch_no": "B-1", "source_role": "Raw Sheet", "qty_consumed": 2}]
	projected = _build_projected_rows(plan["name"], payload)
	apply_plan_to_job_object(job, plan, projected=projected)
	plan["plan_status"] = PlanStatus.APPLIED.value

	# Tamper generated source row qty
	tampered_job = copy.deepcopy(job)
	tampered_job["source_sheets"][0]["qty_consumed"] = 99
	ok, issues = check_applied_job_integrity(tampered_job, stored_plan_fingerprint=plan["input_fingerprint"], stored_plan_status=plan["plan_status"], stored_constraints=constraints, stored_sources=sources)
	assert ok is False and any("modified" in i.lower() for i in issues)
	allowed, _, _ = check_print_eligibility(tampered_job, plan)
	assert allowed is False

	# Edit demand piece qty -> stale fingerprint
	demand_job = copy.deepcopy(job)
	demand_job["pieces"][0]["qty_assigned"] = 5
	ok2, issues2 = check_applied_job_integrity(demand_job, stored_plan_fingerprint=plan["input_fingerprint"], stored_plan_status=plan["plan_status"], stored_constraints=constraints, stored_sources=sources)
	assert ok2 is False and any("stale" in i.lower() for i in issues2)

	# Tamper plan payload JSON -> digest mismatch blocks Apply
	bad_plan = copy.deepcopy(plan)
	bad_plan["plan_status"] = PlanStatus.APPROVED.value
	bad_payload = copy.deepcopy(payload)
	bad_payload["provider"] = "Evil"
	bad_plan["plan_payload_json"] = json.dumps(bad_payload)
	prev = preview_apply_plan(_make_job(), bad_plan, backend=backend)
	assert prev.can_apply is False
	assert any("digest" in b.lower() for b in prev.blockers)


def test_manual_row_blocks_apply_and_clear_preserves_human_edits():
	job = _make_job()
	plan, payload, _constraints, backend = _make_plan_and_backend(job)

	# Unmapped manual row blocks positional SHEET-001..NNN Apply
	job_with_manual = copy.deepcopy(job)
	job_with_manual["source_sheets"] = [{"item_code": "GLS-CLEAR-8MM-3200X2600", "batch_no": "B-MAN", "qty_consumed": 1}]
	prev = preview_apply_plan(job_with_manual, plan, backend=backend)
	assert prev.can_apply is False
	assert any("manual/unmapped" in b.lower() for b in prev.blockers)

	# Clear removes unchanged generated rows but preserves human-edited generated row
	projected = _build_projected_rows(plan["name"], payload)
	apply_plan_to_job_object(job, plan, projected=projected)
	job["source_sheets"][0]["qty_consumed"] = 2.0  # human edit!
	clr = clear_plan_from_job_object(job)
	assert len(clr.conflicts) == 1
	assert len(job["source_sheets"]) == 1  # edited row preserved!
	assert job["applied_cutting_plan"] is None
	assert job["optimization_status"] == "Not Exported"


def test_fractional_remnant_blocks_repack1_apply_and_stock_change_blocks():
	job = _make_job()
	plan, payload, _constraints, backend = _make_plan_and_backend(job)
	# Inject a fractional-mm reusable remnant
	payload_frac = copy.deepcopy(payload)
	payload_frac["groups"][0]["result"]["remaining_rectangles"].append(
		{
			"rect_id": "REM-FRAC",
			"sheet_instance_id": "SHEET-001#1",
			"source_sheet_id": "SHEET-001",
			"width_mm": 500.5,
			"height_mm": 400.0,
			"area_m2": 0.2002,
			"classification": "reusable_remnant",
			"reusable": True,
		}
	)
	ok, gaps = check_repack_contract_compatibility(job, payload_frac)
	assert ok is False
	assert any("ensure_remnant_batch" in g for g in gaps)

	# Stock vanishes between Approve and Apply
	backend.batch_qty[("GLS-CLEAR-8MM-3200X2600", "Raw Glass - EG", "B-1")] = 0.0
	prev = preview_apply_plan(job, plan, backend=backend)
	assert prev.can_apply is False
	assert any("no physical stock" in b.lower() for b in prev.blockers)


def test_compare_plans_flags_demand_and_cost_basis_changes_and_manual_untouched():
	cmp = compare_plans(
		{"name": "P1", "revision_number": 1, "cost_basis": "area", "input_fingerprint": "fp-1", "sheets_consumed": 3, "yield_percent": 70.0},
		{"name": "P2", "revision_number": 2, "cost_basis": "valuation", "input_fingerprint": "fp-2", "sheets_consumed": 2, "yield_percent": 82.0},
	)
	assert cmp.demand_changed is True
	assert cmp.cost_basis_changed is True
	assert cmp.deltas["sheets_consumed"] == -1

	# Purely Manual job passes untouched
	manual_job = _make_job()
	ok, issues = check_applied_job_integrity(manual_job)
	assert ok is True and not issues

	# Stale browser timestamp raises
	try:
		check_expected_modified("2026-12-28 10:05:00", "2026-12-28 10:00:00")
		raise AssertionError("Expected stale error")
	except Exception as exc:
		assert "modified in another session" in str(exc)

	# Unapproved print blocked for operators, draft watermark only for planners with preview_draft=True
	cand_plan = {"name": "P-CAND", "plan_status": PlanStatus.CANDIDATE.value, "is_valid": 1, "shop_floor_ready": 1}
	assert check_print_eligibility(manual_job, cand_plan, preview_draft=True, can_preview_draft=False)[0] is False
	allowed, wm, msg = check_print_eligibility(manual_job, cand_plan, preview_draft=True, can_preview_draft=True)
	assert allowed is True and wm is True and "DO NOT CUT" in msg

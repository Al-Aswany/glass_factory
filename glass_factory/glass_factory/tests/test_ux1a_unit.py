"""Isolated Python unit tests for UX-1A (no ERPNext database required).

Runs under both Python 3.12 and Python 3.14:
- Precision fixture math (3201x2601 sheet, 4x1200x800 pieces, 1575x2403 + 3181x175 off-cuts)
  for 4/0, 3/1, 0/4, resized off-cut, and lost off-cut
- Overlay row-identity validation (foreign/duplicate row rejection, editable allowlist, explicit zero)
- Recursive cost-field omission
- Processing start eligibility classifier (Defect 2B)
- Guided Cutting Job primary action map & precedence (Section 3)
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
	fake_frappe.db = types.SimpleNamespace(
		exists=lambda *a, **kw: False,
		get_value=lambda *a, **kw: None,
		get_single_value=lambda *a, **kw: None,
		sql=lambda *a, **kw: [],
	)

	fake_utils = types.ModuleType("frappe.utils")
	fake_utils.cint = lambda v: int(v or 0)
	fake_utils.flt = lambda v, prec=None: round(float(v or 0), prec) if prec is not None else float(v or 0)
	fake_utils.now_datetime = lambda: datetime.datetime(2026, 12, 31, 12, 0, 0)
	fake_utils.nowdate = lambda: "2026-12-31"
	fake_utils.nowtime = lambda: "12:00:00"

	for mod_name, mod_obj in {
		"frappe": fake_frappe,
		"frappe.utils": fake_utils,
		"frappe.model": types.ModuleType("frappe.model"),
		"frappe.model.document": types.SimpleNamespace(Document=type("Document", (), {})),
	}.items():
		monkeypatch.setitem(sys.modules, mod_name, mod_obj)
	return fake_frappe


def _precision_job_dict(*, qty_cut=4.0, qty_broken=0.0, rem1_status="Recovered", rem1_dims=(1575.0, 2403.0), rem2_status="Recovered", rem2_dims=(3181.0, 175.0)):
	"""Construct the exact UX-1A precision fixture:
	1 x 3201x2601 mm sheet (8.325801 m²)
	4 x 1200x800 mm pieces (3.840000 m²)
	2 off-cuts: 1575x2403 mm (3.784725 m²) + 3181x175 mm (0.556675 m²) = 4.341400 m²
	Kerf/trim = 8.325801 - 3.840000 - 4.341400 = 0.144401 m²
	"""
	rem1_area = round(rem1_dims[0] * rem1_dims[1] / 1_000_000.0, 6)
	rem2_area = round(rem2_dims[0] * rem2_dims[1] / 1_000_000.0, 6)
	return {
		"name": "GF-CUT-PREC-001",
		"docstatus": 0,
		"status": "Planned",
		"execution_status": "In Progress",
		"modified": "2026-12-31 10:00:00",
		"applied_cutting_plan": "",
		"optimization_status": "Not Exported",
		"source_sheets": [
			{
				"name": "SRC-1",
				"item_code": "GLS-CLEAR-8MM-3201X2601",
				"source_role": "Raw Sheet",
				"warehouse": "Glass Raw Stock - Co",
				"batch_no": "BATCH-PREC-1",
				"length_mm": 3201.0,
				"width_mm": 2601.0,
				"qty_consumed": 1.0,
				"remnant_qty": 0.0,
			}
		],
		"pieces": [
			{
				"name": "PIECE-1",
				"sales_order": "SO-PREC-1",
				"sales_order_item": "SOI-PREC-1",
				"cut_wip_item": "GLS-CUT-WIP-PREC",
				"final_item": "GLS-FINAL-PREC",
				"length_mm": 1200.0,
				"width_mm": 800.0,
				"qty_required": 4.0,
				"qty_assigned": 4.0,
				"qty_planned": 4.0,
				"qty_cut": qty_cut,
				"qty_broken": qty_broken,
				"broken_reason": "Edge chip" if qty_broken > 0 else "",
				"execution_notes": "Keep original note",
			}
		],
		"actual_remnants": [
			{
				"name": "REM-1",
				"source_sheet_ref": "SHEET-001",
				"source_sheet_instance_uid": "SHEET-001#ROW",
				"source_item_code": "GLS-CLEAR-8MM-3201X2601",
				"planned_remnant_ref": "SHEET-001#REM-1",
				"recovery_status": rem1_status,
				"planned_length_mm": 1575.0,
				"planned_width_mm": 2403.0,
				"planned_qty": 1.0,
				"planned_area_m2": 3.784725,
				"length_mm": rem1_dims[0] if rem1_status != "Damaged / Lost" else 0.0,
				"width_mm": rem1_dims[1] if rem1_status != "Damaged / Lost" else 0.0,
				"qty": 1.0 if rem1_status != "Damaged / Lost" else 0.0,
				"variance_reason": "Adjusted" if rem1_status != "Recovered" else "",
				"notes": "Legacy note",
			},
			{
				"name": "REM-2",
				"source_sheet_ref": "SHEET-001",
				"source_sheet_instance_uid": "SHEET-001#ROW",
				"source_item_code": "GLS-CLEAR-8MM-3201X2601",
				"planned_remnant_ref": "SHEET-001#REM-2",
				"recovery_status": rem2_status,
				"planned_length_mm": 3181.0,
				"planned_width_mm": 175.0,
				"planned_qty": 1.0,
				"planned_area_m2": 0.556675,
				"length_mm": rem2_dims[0] if rem2_status != "Damaged / Lost" else 0.0,
				"width_mm": rem2_dims[1] if rem2_status != "Damaged / Lost" else 0.0,
				"qty": 1.0 if rem2_status != "Damaged / Lost" else 0.0,
				"variance_reason": "Destroyed" if rem2_status == "Damaged / Lost" else ("Trimmed" if rem2_status == "Modified" else ""),
				"notes": "",
			},
		],
		"piece_sheet_allocations": [],
		"_rem_areas": (rem1_area, rem2_area),
	}


def _plan_payload_with_kerf():
	return {
		"groups": [
			{
				"input": {"constraints": {"min_remnant_width_mm": 100.0, "min_remnant_height_mm": 100.0, "min_remnant_area_m2": 0.1}},
				"result": {
					"used_sheets": [
						{
							"sheet_instance_id": "S1",
							"sheet_instance_uid": "SHEET-001#ROW",
							"source_sheet_id": "SHEET-001",
							"item_code": "GLS-CLEAR-8MM-3201X2601",
							"warehouse": "Glass Raw Stock - Co",
							"batch_no": "BATCH-PREC-1",
							"original_width_mm": 3201.0,
							"original_height_mm": 2601.0,
							"original_area_m2": 8.325801,
							"kerf_loss_area_m2": 0.144401,
							"trim_loss_area_m2": 0.0,
							"other_unusable_area_m2": 0.0,
							"scrap_area_m2": 0.0,
							"used_piece_area_m2": 3.84,
							"reusable_remnant_area_m2": 4.3414,
						}
					],
					"placements": [
						{"placement_id": f"PL-{i}", "sheet_instance_id": "S1", "source_sheet_id": "SHEET-001", "cutting_job_row_ref": "PIECE-1", "sales_order_item": "SOI-PREC-1"}
						for i in range(4)
					],
					"remaining_rectangles": [
						{"rect_id": "REM-1", "reusable": True, "sheet_instance_id": "S1", "source_sheet_id": "SHEET-001", "width_mm": 1575.0, "height_mm": 2403.0, "area_m2": 3.784725},
						{"rect_id": "REM-2", "reusable": True, "sheet_instance_id": "S1", "source_sheet_id": "SHEET-001", "width_mm": 3181.0, "height_mm": 175.0, "area_m2": 0.556675},
					],
				},
			}
		]
	}


@pytest.mark.parametrize(
	("good", "broken", "exp_good_m2", "exp_brk_m2", "exp_waste_m2", "exp_scrap_3dec", "exp_diff"),
	[
		(4, 0, 3.840000, 0.000000, 0.144401, 0.144, 0.000401),
		(3, 1, 2.880000, 0.960000, 1.104401, 1.104, 0.000401),
		(0, 4, 0.000000, 3.840000, 3.984401, 3.984, 0.000401),
	],
)
def test_precision_fixture_exact_reconciliation(monkeypatch, good, broken, exp_good_m2, exp_brk_m2, exp_waste_m2, exp_scrap_3dec, exp_diff):
	_install_fake_frappe(monkeypatch)
	from glass_factory.glass_factory.cutting_execution import reconcile_cutting_execution

	job = _precision_job_dict(qty_cut=float(good), qty_broken=float(broken))
	job["actual_remnants"][0]["planned_remnant_ref"] = "SHEET-001#ROW:REM-1"
	job["actual_remnants"][1]["planned_remnant_ref"] = "SHEET-001#ROW:REM-2"
	rec = reconcile_cutting_execution(job, plan_payload=_plan_payload_with_kerf(), strict_for_confirm=True)
	assert rec["ok"] is True, rec["blocking_errors"]
	assert rec["total_raw_area_m2"] == pytest.approx(8.325801, abs=1e-6)
	assert rec["total_actual_remnant_area_m2"] == pytest.approx(4.341400, abs=1e-6)
	assert rec["total_actual_cut_area_m2"] == pytest.approx(exp_good_m2, abs=1e-6)
	assert rec["total_broken_area_m2"] == pytest.approx(exp_brk_m2, abs=1e-6)
	assert rec["total_irrecoverable_waste_m2"] == pytest.approx(exp_waste_m2, abs=1e-6)
	assert rec["expected_posted_scrap_m2"] == pytest.approx(exp_scrap_3dec, abs=1e-6)
	assert rec["expected_rounding_diff_m2"] == pytest.approx(exp_diff, abs=1e-6)


def test_precision_fixture_resized_and_lost_offcuts(monkeypatch):
	_install_fake_frappe(monkeypatch)
	from glass_factory.glass_factory.cutting_execution import reconcile_cutting_execution

	# Resize REM-1 from 1575x2403 (3.784725) -> 1500x2200 (3.300000); lose REM-2 (0.556675)
	job = _precision_job_dict(
		qty_cut=4.0,
		qty_broken=0.0,
		rem1_status="Modified",
		rem1_dims=(1500.0, 2200.0),
		rem2_status="Damaged / Lost",
	)
	job["actual_remnants"][0]["planned_remnant_ref"] = "SHEET-001#ROW:REM-1"
	job["actual_remnants"][1]["planned_remnant_ref"] = "SHEET-001#ROW:REM-2"
	rec = reconcile_cutting_execution(job, plan_payload=_plan_payload_with_kerf(), strict_for_confirm=True)
	assert rec["ok"] is True, rec["blocking_errors"]
	assert rec["total_actual_remnant_area_m2"] == pytest.approx(3.300000, abs=1e-6)
	lost_expected = (3.784725 - 3.300000) + 0.556675
	assert rec["total_lost_remnant_area_m2"] == pytest.approx(lost_expected, abs=1e-6)
	assert rec["total_irrecoverable_waste_m2"] == pytest.approx(0.144401 + lost_expected, abs=1e-6)
	assert rec["expected_posted_scrap_m2"] == pytest.approx(1.186, abs=1e-6)


def test_overlay_rejects_foreign_duplicate_fractional_and_preserves_untouched_notes(monkeypatch):
	_install_fake_frappe(monkeypatch)
	from glass_factory.glass_factory import cutting_ux

	base = _precision_job_dict(qty_cut=4.0, qty_broken=0.0)
	base["pieces"][0]["broken_reason"] = "Legacy unfamiliar note"

	# Foreign row
	_, errs = cutting_ux._validate_and_apply_overlay(base, {"pieces": [{"name": "FOREIGN-ROW", "qty_cut": 4, "qty_broken": 0}]})
	assert any("does not belong" in e for e in errs)

	# Duplicate row
	_, errs = cutting_ux._validate_and_apply_overlay(base, {"pieces": [{"name": "PIECE-1", "qty_cut": 4}, {"name": "PIECE-1", "qty_cut": 3}]})
	assert any("Duplicate" in e for e in errs)

	# Fractional / negative
	_, errs = cutting_ux._validate_and_apply_overlay(base, {"pieces": [{"name": "PIECE-1", "qty_cut": 1.5, "qty_broken": -1}]})
	assert any("whole integer" in e for e in errs)
	assert any("negative" in e for e in errs)

	# Explicit zero preserved & untouched reason/notes preserved verbatim
	ov, errs = cutting_ux._validate_and_apply_overlay(base, {"pieces": [{"name": "PIECE-1", "qty_cut": 0, "qty_broken": 4}]})
	assert errs == []
	assert ov["pieces"][0]["qty_cut"] == 0.0
	assert ov["pieces"][0]["qty_broken"] == 4.0
	assert ov["pieces"][0]["broken_reason"] == "Legacy unfamiliar note"
	assert ov["pieces"][0]["execution_notes"] == "Keep original note"


def test_incomplete_blank_counts_allowed_on_draft_save_and_never_classified_as_broken(monkeypatch):
	_install_fake_frappe(monkeypatch)
	from glass_factory.glass_factory import cutting_ux
	from glass_factory.glass_factory.cutting_execution import reconcile_cutting_execution

	base = _precision_job_dict(qty_cut=4.0, qty_broken=0.0)
	base["actual_remnants"][0]["planned_remnant_ref"] = "SHEET-001#ROW:REM-1"
	base["actual_remnants"][1]["planned_remnant_ref"] = "SHEET-001#ROW:REM-2"

	ov, errs = cutting_ux._validate_and_apply_overlay(base, {"pieces": [{"name": "PIECE-1", "qty_cut": "", "qty_broken": ""}]})
	assert errs == []
	assert ov["pieces"][0]["qty_cut"] is None
	assert ov["pieces"][0]["qty_broken"] is None

	rec_draft = reconcile_cutting_execution(ov, plan_payload=_plan_payload_with_kerf(), strict_for_confirm=False)
	assert rec_draft["ok"] is True, rec_draft["blocking_errors"]
	assert rec_draft["total_unaccounted_qty"] == pytest.approx(4.0)
	assert rec_draft["total_broken_qty"] == pytest.approx(0.0)
	assert rec_draft["total_actual_cut_qty"] == pytest.approx(0.0)

	rec_confirm = reconcile_cutting_execution(ov, plan_payload=_plan_payload_with_kerf(), strict_for_confirm=True)
	assert rec_confirm["ok"] is False
	assert any("unaccounted" in e.lower() for e in rec_confirm["blocking_errors"])

	# Explicit zero for good and blank for broken: preserves 0.0 and leaves 4 unaccounted, 0 broken
	ov_zero, errs_zero = cutting_ux._validate_and_apply_overlay(base, {"pieces": [{"name": "PIECE-1", "qty_cut": "0", "qty_broken": ""}]})
	assert errs_zero == []
	assert ov_zero["pieces"][0]["qty_cut"] == 0.0
	assert ov_zero["pieces"][0]["qty_broken"] is None


def test_omit_cost_fields_recursive(monkeypatch):
	_install_fake_frappe(monkeypatch)
	from glass_factory.glass_factory.cutting_ux import omit_cost_fields

	raw = {
		"item_code": "GLS-1",
		"qty": 4,
		"area_m2": 3.84,
		"basic_rate": 100.0,
		"valuation_summary": {"total_input_value": 83258.01, "currency": "TZS"},
		"nested": [{"length_mm": 1200, "cost_amount": 500, "profit_margin": 12.5, "price_list_rate": 99}],
	}
	cleaned = omit_cost_fields(raw)
	assert "basic_rate" not in cleaned
	assert "valuation_summary" not in cleaned
	assert cleaned["area_m2"] == 3.84
	assert cleaned["nested"] == [{"length_mm": 1200}]


def test_processing_eligibility_classifier_matrix(monkeypatch):
	_install_fake_frappe(monkeypatch)
	from glass_factory.glass_factory.cutting_ux import classify_processing_eligibility

	base = {
		"cj_docstatus": 1,
		"cj_status": "Cut Stock Posted",
		"movement_docstatus": 1,
		"has_submitted_repack": True,
		"posted_cut_wip_qty": 4.0,
		"posted_remnant_qty": 2.0,
		"ready_to_process_qty": 4.0,
		"processed_qty": 0.0,
		"delivered_qty": 0.0,
		"ordered_qty_for_job_lines": 4.0,
		"remaining_order_demand_qty": 0.0,
		"active_processing_jobs_count": 0,
		"can_start_permission": True,
	}

	assert classify_processing_eligibility(**base)["can_start_now"] is True
	# GF-CUT-2026-00005 (Delivered)
	d = classify_processing_eligibility(**{**base, "cj_status": "Completed", "posted_cut_wip_qty": 1.0, "ready_to_process_qty": 0.0, "processed_qty": 1.0, "delivered_qty": 1.0, "ordered_qty_for_job_lines": 1.0})
	assert d["can_start_now"] is False and d["state"] == "delivered" and d["ui_action"] == "view_history"
	# GF-CUT-2026-00006 (Processed)
	p = classify_processing_eligibility(**{**base, "ready_to_process_qty": 0.0, "processed_qty": 4.0})
	assert p["can_start_now"] is False and p["state"] == "processed" and p["ui_action"] == "view_existing_work"
	# GF-CUT-2026-00014 (Remnants only)
	r = classify_processing_eligibility(**{**base, "posted_cut_wip_qty": 0.0, "ready_to_process_qty": 0.0, "remaining_order_demand_qty": 4.0})
	assert r["can_start_now"] is False and r["state"] == "remnants_only" and "4 piece" in r["blocking_reason"]
	# Permission blocked
	pb = classify_processing_eligibility(**{**base, "can_start_permission": False})
	assert pb["can_start_now"] is False and pb["state"] == "permission_blocked"


def test_action_map_precedence(monkeypatch):
	_install_fake_frappe(monkeypatch)
	from glass_factory.glass_factory.cutting_ux import resolve_cutting_job_primary_action

	# Cancelled beats everything
	assert resolve_cutting_job_primary_action({"docstatus": 2, "is_total_material_loss": True})["situation"] == "cancelled"
	# Total material loss beats generic confirmed submit
	tl = resolve_cutting_job_primary_action({"docstatus": 0, "execution_status": "Confirmed", "is_total_material_loss": True, "can_submit_cutting_job": True})
	assert tl["key"] == "awaiting_finance" and tl["enabled"] is False
	# Running optimization prevents duplicate runs
	ro = resolve_cutting_job_primary_action({"docstatus": 0, "has_sales_orders": True, "has_pieces": True, "run_status": "Running", "can_manage_optimization": True})
	assert ro["key"] == "view_optimization_progress" and ro["enabled"] is False
	# Complete saved results -> Review & Confirm
	rc = resolve_cutting_job_primary_action({"docstatus": 0, "has_sales_orders": True, "has_pieces": True, "has_sources": True, "execution_status": "In Progress", "execution_summary_ok": True, "can_record_execution": True})
	assert rc["key"] == "review_and_confirm"
	# Confirmed draft -> Submit Cutting Job
	sd = resolve_cutting_job_primary_action({"docstatus": 0, "has_sales_orders": True, "has_pieces": True, "has_sources": True, "execution_status": "Confirmed", "can_submit_cutting_job": True})
	assert sd["key"] == "submit_cutting_job"
	# Submitted without movement -> Review Cutting Output
	sm = resolve_cutting_job_primary_action({"docstatus": 1, "linked_stock_entry": "", "can_post_cutting_stock": False})
	assert sm["key"] == "review_cutting_output"
	# Remnants only with authorized replacement -> Plan Replacement
	rp = resolve_cutting_job_primary_action({"docstatus": 1, "linked_stock_entry": "SE-1", "movement_docstatus": 1, "is_remnants_only": True, "remaining_order_demand_qty": 4, "can_create_cutting_job": True, "processing_eligibility": {"state": "remnants_only"}})
	assert rp["key"] == "plan_replacement"


def test_clear_plan_resets_stale_qty_planned_and_preserves_qty_assigned(monkeypatch):
	_install_fake_frappe(monkeypatch)
	from glass_factory.glass_factory.optimization.lifecycle import (
		clear_plan_from_job_object,
		compute_source_row_digest,
	)

	gen_row = {
		"name": "gen1",
		"item_code": "RAW-1",
		"source_role": "Raw Sheet",
		"warehouse": "Raw - Co",
		"batch_no": "B-1",
		"length_mm": 3201.0,
		"width_mm": 2601.0,
		"qty_consumed": 1.0,
		"gf_generated_by_plan": "GF-CPLAN-1",
		"gf_source_ownership": "generated",
		"gf_plan_row_digest": "",
	}
	gen_row["gf_plan_row_digest"] = compute_source_row_digest(gen_row)

	job = {
		"name": "GF-CUT-UX1A1-CLR",
		"company": "EML",
		"docstatus": 0,
		"status": "Planned",
		"execution_status": "Not Started",
		"applied_cutting_plan": "GF-CPLAN-1",
		"active_cutting_plan": "GF-CPLAN-1",
		"optimization_status": "Imported",
		"source_sheets": [gen_row],
		"pieces": [
			{
				"name": "P1",
				"length_mm": 1200.0,
				"width_mm": 800.0,
				"qty_required": 4.0,
				"qty_assigned": 4.0,
				"qty_planned": 4.0,
				"qty_cut": 0.0,
				"qty_broken": 0.0,
				"qty_remaining": 4.0,
				"qty_unaccounted": 4.0,
			}
		],
		"optimization_used_sheets": [{"sheet_id": "SHEET-001", "used_qty": 1.0}],
		"optimization_placed_pieces": [],
		"optimization_remnants": [],
	}
	clear_plan_from_job_object(job)
	# Physical sheet removed, assignment retained for re-optimization, stale plan-derived qty_planned cleared!
	assert job["source_sheets"] == []
	assert job["pieces"][0]["qty_assigned"] == 4.0
	assert job["pieces"][0]["qty_planned"] == 0.0
	assert job["pieces"][0]["qty_remaining"] == 4.0
	assert job["pieces"][0]["qty_unaccounted"] == 0.0

	# Explicit zero qty_assigned stays 0.0 (never falls back to qty_required)
	job_zero = {
		**job,
		"applied_cutting_plan": "GF-CPLAN-2",
		"active_cutting_plan": "GF-CPLAN-2",
		"pieces": [
			{
				"name": "P1",
				"length_mm": 1200.0,
				"width_mm": 800.0,
				"qty_required": 4.0,
				"qty_assigned": 0.0,
				"qty_planned": 4.0,
				"qty_cut": 0.0,
				"qty_broken": 0.0,
			}
		],
	}
	clear_plan_from_job_object(job_zero)
	assert job_zero["pieces"][0]["qty_assigned"] == 0.0
	assert job_zero["pieces"][0]["qty_planned"] == 0.0
	assert job_zero["pieces"][0]["qty_remaining"] == 0.0
	assert job_zero["pieces"][0]["qty_unaccounted"] == 0.0


def test_build_cutting_piece_from_so_item_initializes_qty_planned_zero(monkeypatch):
	ff = _install_fake_frappe(monkeypatch)
	from glass_factory.glass_factory.spec_production import build_cutting_piece_from_so_item

	so = types.SimpleNamespace(name="SAL-ORD-TEST", customer="CUST-1", customer_name="Test Customer")
	item = ff._dict(
		{
			"name": "SOI-1",
			"idx": 1,
			"item_code": "GLS-FINAL",
			"gf_final_item": "GLS-FINAL",
			"gf_cut_wip_item": "GLS-WIP",
			"gf_raw_sheet_item": "GLS-RAW",
			"gf_from_glass_specification": 0,
			"gf_length_mm": 1200.0,
			"gf_width_mm": 800.0,
			"gf_thickness_mm": 8.0,
			"gf_area_m2": 0.96,
			"gf_total_area_m2": 0.96,
			"rate": 50000.0,
		}
	)
	row = build_cutting_piece_from_so_item(so, item, 4.0)
	assert row["qty_required"] == 4.0
	assert row["qty_assigned"] == 4.0
	assert row["qty_planned"] == 0.0
	assert row["qty_remaining"] == 4.0
	assert row["qty_unaccounted"] == 0.0

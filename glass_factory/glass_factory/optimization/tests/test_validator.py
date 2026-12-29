"""Negative and positive tests for the independent optimization validator."""

from __future__ import annotations

import copy

from glass_factory.glass_factory.optimization.input_builder import build_optimization_inputs
from glass_factory.glass_factory.optimization.models import (
	CuttingConstraints,
	CuttingTreeNode,
	MaterialSpec,
	OptimizationResult,
	OptimizationStatus,
	OptimizationSummary,
	PieceInput,
	PiecePlacement,
	RemainingRectangle,
	SheetInput,
	UsedSheet,
)
from glass_factory.glass_factory.optimization.validator import validate_optimization_result


def _valid_fixture(kerf_mm: float = 0.0, trim_mm: float = 0.0, allow_rotation: bool = True):
	mat = MaterialSpec("CLEAR", 8.0)
	opt_in = build_optimization_inputs(
		job_reference="CJ-VAL",
		company="Eagle Glass",
		provider="PackingSolver",
		sheets=[SheetInput("S1", "GLS-CLEAR-8MM-2000X1000", mat, 2000, 1000, 1)],
		pieces=[
			PieceInput("P1", 1000, 800, 1, mat, cutting_job_row_ref="R1", sales_order="SO1", sales_order_item="SOI1"),
			PieceInput("P2", 500, 800, 1, mat, cutting_job_row_ref="R2", sales_order="SO1", sales_order_item="SOI2"),
		],
		constraints=CuttingConstraints(
			kerf_mm=kerf_mm, edge_trim_mm=trim_mm, guillotine_stages=3, allow_rotation=allow_rotation,
			min_remnant_width_mm=200, min_remnant_height_mm=200, min_remnant_area_m2=0.1,
		),
		request_id="REQ-VAL",
	)[0]
	us = UsedSheet(
		sheet_instance_id="S1#1",
		source_sheet_id="S1",
		original_width_mm=2000,
		original_height_mm=1000,
		usable_x_mm=trim_mm,
		usable_y_mm=trim_mm,
		usable_width_mm=2000 - 2 * trim_mm,
		usable_height_mm=1000 - 2 * trim_mm,
		original_area_m2=2.0,
		usable_area_m2=2.0,
		used_piece_area_m2=1.2,
		reusable_remnant_area_m2=0.5,
		scrap_area_m2=0.3,
		kerf_loss_area_m2=0.0,
		trim_loss_area_m2=0.0,
		remaining_area_m2=0.8,
		first_cut_orientation="vertical",
		guillotine_stages_used=2,
	)
	placements = [
		PiecePlacement("P1#1", "P1", 1, "S1#1", "S1", 0, 0, 1000, 800, 1000, 800, False, 1, "R1", "SO1", "SOI1"),
		PiecePlacement("P2#1", "P2", 1, "S1#1", "S1", 1000, 0, 500, 800, 500, 800, False, 2, "R2", "SO1", "SOI2"),
	]
	rems = [
		RemainingRectangle("REM-1", "S1#1", "S1", 1500, 0, 500, 1000, 0.5, "reusable_remnant", True),
		RemainingRectangle("SCR-1", "S1#1", "S1", 0, 800, 1500, 200, 0.3, "scrap", False),
	]
	tree = {
		"S1#1": [
			CuttingTreeNode(0, None, 0, "sheet", 0, 0, 2000, 1000, [1, 4]),
			CuttingTreeNode(1, 0, 1, "cut", 0, 0, 1500, 1000, [2, 3]),
			CuttingTreeNode(2, 1, 2, "cut", 0, 0, 1500, 800, [5, 6]),
			CuttingTreeNode(3, 1, 2, "scrap", 0, 800, 1500, 200, []),
			CuttingTreeNode(4, 0, 1, "remnant", 1500, 0, 500, 1000, []),
			CuttingTreeNode(5, 2, 3, "piece", 0, 0, 1000, 800, [], ref_id="P1#1"),
			CuttingTreeNode(6, 2, 3, "piece", 1000, 0, 500, 800, [], ref_id="P2#1"),
		]
	}
	summary = OptimizationSummary(
		total_required_pieces=2, total_placed_pieces=2, total_unplaced_pieces=0, sheets_consumed=1,
		total_source_area_m2=2.0, total_usable_area_m2=2.0, total_useful_piece_area_m2=1.2,
		total_reusable_remnant_area_m2=0.5, total_scrap_area_m2=0.3, total_kerf_loss_area_m2=0.0,
		total_trim_loss_area_m2=0.0, total_other_unusable_area_m2=0.0, total_cutting_losses_area_m2=0.0,
		total_waste_area_m2=0.3, production_yield_percent=60.0, material_utilization_percent=85.0,
		waste_percent=15.0,
	)
	res = OptimizationResult(
		request_id="REQ-VAL", provider="PackingSolver", solver_version="test",
		input_fingerprint=opt_in.input_fingerprint, status=OptimizationStatus.VALID_COMPLETE,
		used_sheets=[us], placements=placements, cutting_trees=tree, remaining_rectangles=rems,
		summary=summary, approved=False,
	)
	return opt_in, res


def _codes(report) -> set[str]:
	return {e.code for e in report.errors}


def test_valid_complete_solution_passes_and_is_shop_floor_ready():
	opt_in, res = _valid_fixture()
	report = validate_optimization_result(opt_in, res)
	assert report.is_valid, report.errors
	assert report.is_complete
	assert report.has_guillotine_evidence
	assert report.shop_floor_ready
	assert report.recommended_status == OptimizationStatus.VALID_COMPLETE


def test_no_cut_tree_is_not_shop_floor_ready():
	opt_in, res = _valid_fixture()
	res.cutting_trees = {}
	report = validate_optimization_result(opt_in, res)
	assert report.is_valid
	assert report.is_complete
	assert not report.has_guillotine_evidence
	assert not report.shop_floor_ready


def test_overlapping_placements_rejected():
	opt_in, res = _valid_fixture()
	res.placements[1].x_mm = 900
	assert "PIECE_OVERLAP" in _codes(validate_optimization_result(opt_in, res))


def test_kerf_violation_rejected():
	opt_in, res = _valid_fixture(kerf_mm=4.0)
	assert "KERF_VIOLATION" in _codes(validate_optimization_result(opt_in, res))


def test_out_of_usable_bounds_rejected():
	opt_in, res = _valid_fixture()
	res.placements[0].x_mm = -5
	assert "OUT_OF_USABLE_BOUNDS" in _codes(validate_optimization_result(opt_in, res))


def test_missing_piece_and_unplaced_mismatch_rejected():
	opt_in, res = _valid_fixture()
	res.placements.pop()
	assert "UNPLACED_RECONCILIATION_MISMATCH" in _codes(validate_optimization_result(opt_in, res))


def test_duplicate_placement_rejected():
	opt_in, res = _valid_fixture()
	dup = copy.deepcopy(res.placements[0])
	res.placements.append(dup)
	codes = _codes(validate_optimization_result(opt_in, res))
	assert "DUPLICATE_PLACEMENT_ID" in codes
	assert "PIECE_QTY_EXCEEDED" in codes


def test_rotation_forbidden_rejected():
	opt_in, res = _valid_fixture(allow_rotation=False)
	p = res.placements[0]
	p.width_mm, p.height_mm, p.rotated = 800, 1000, True
	assert "ROTATION_FORBIDDEN" in _codes(validate_optimization_result(opt_in, res))


def test_fingerprint_mismatch_and_auto_approval_rejected():
	opt_in, res = _valid_fixture()
	res.input_fingerprint = "deadbeef"
	res.approved = True
	codes = _codes(validate_optimization_result(opt_in, res))
	assert "FINGERPRINT_MISMATCH" in codes
	assert "AUTO_APPROVED" in codes


def test_remnant_overlap_and_below_threshold_rejected():
	opt_in, res = _valid_fixture()
	res.remaining_rectangles[0].x_mm = 1200  # overlaps P2 at [1000, 1500]
	res.remaining_rectangles.append(
		RemainingRectangle("REM-BAD", "S1#1", "S1", 0, 800, 100, 100, 0.01, "reusable_remnant", True)
	)
	codes = _codes(validate_optimization_result(opt_in, res))
	assert "REMNANT_PIECE_OVERLAP" in codes
	assert "REMNANT_OVERLAP" in codes
	assert "REMNANT_BELOW_THRESHOLD" in codes


def test_area_reconciliation_mismatch_rejected():
	opt_in, res = _valid_fixture()
	res.summary.total_scrap_area_m2 = 0.99
	assert "GLOBAL_AREA_RECONCILIATION_ERROR" in _codes(validate_optimization_result(opt_in, res))


def test_invalid_guillotine_tree_rejected():
	opt_in, res = _valid_fixture()
	# Break node 5 height so it no longer spans parent strip full height
	res.cutting_trees["S1#1"][5].height_mm = 700
	assert "GUILLOTINE_NON_EDGE_TO_EDGE" in _codes(validate_optimization_result(opt_in, res))


def test_sheet_qty_exceeded_rejected():
	opt_in, res = _valid_fixture()
	us2 = copy.deepcopy(res.used_sheets[0])
	us2.sheet_instance_id = "S1#2"
	res.used_sheets.append(us2)
	assert "SHEET_QTY_EXCEEDED" in _codes(validate_optimization_result(opt_in, res))

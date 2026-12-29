"""Real PackingSolver 0.1.1492 integration tests (no mocks)."""

from __future__ import annotations

import pytest

from glass_factory.glass_factory.optimization.exceptions import OptimizationInputError
from glass_factory.glass_factory.optimization.input_builder import build_optimization_inputs
from glass_factory.glass_factory.optimization.models import (
	CuttingConstraints,
	MaterialSpec,
	OptimalityStatus,
	OptimizationStatus,
	PieceInput,
	ProviderType,
	SheetInput,
)
from glass_factory.glass_factory.optimization.providers.packingsolver_provider import (
	PackingSolverProvider,
)
from glass_factory.glass_factory.optimization.registry import ProviderRegistry
from glass_factory.glass_factory.optimization.service import OptimizationService

CLEAR_8 = MaterialSpec("CLEAR", 8.0)


def _service(*, objective_override: str | None = None) -> OptimizationService:
	reg = ProviderRegistry()
	reg.register(PackingSolverProvider(objective_override=objective_override))
	return OptimizationService(
		registry=reg,
		settings={
			"enable_builtin_optimization": 1,
			"default_optimization_provider": ProviderType.PACKINGSOLVER.value,
			"allow_provider_override": 1,
			"optimization_time_limit_sec": 10,
		},
	)


def test_packingsolver_is_available_and_pinned():
	provider = PackingSolverProvider()
	avail, reason = provider.is_available()
	assert avail is True, reason


def test_basic_packing_and_cut_tree_validation():
	opt_in = build_optimization_inputs(
		job_reference="INT-A", company="Eagle Glass", provider="PackingSolver",
		sheets=[SheetInput("S1", "GLS-CLEAR-8MM-3200X2600", CLEAR_8, 3200, 2600, 5)],
		pieces=[
			PieceInput("P1", 1200, 800, 4, CLEAR_8, cutting_job_row_ref="R1", sales_order="SO1"),
			PieceInput("P2", 900, 600, 6, CLEAR_8, cutting_job_row_ref="R2", sales_order="SO1"),
			PieceInput("P3", 1500, 1000, 2, CLEAR_8, cutting_job_row_ref="R3", sales_order="SO1"),
			PieceInput("P4", 500, 400, 8, CLEAR_8, cutting_job_row_ref="R4", sales_order="SO1"),
		],
		constraints=CuttingConstraints(kerf_mm=3, edge_trim_mm=0, guillotine_stages=3, time_limit_sec=2.0),
	)[0]
	res = _service().optimize_input(opt_in)
	assert res.validation_report is not None
	assert res.validation_report.is_valid, res.validation_report.errors
	assert res.validation_report.is_complete
	assert res.validation_report.has_guillotine_evidence
	assert res.validation_report.shop_floor_ready
	assert res.summary.total_placed_pieces == 20
	assert res.summary.sheets_consumed == 2
	assert res.approved is False
	assert res.cutting_instructions, "Real guillotine cut instructions must be extracted"
	# Verify business references survive round-trip
	assert all(p.sales_order == "SO1" for p in res.placements)


def test_kerf_and_edge_trim_zero_and_nonzero_and_fractional():
	for kerf, trim in ((0, 0), (4, 0), (0, 15), (4, 15), (3.5, 10.5)):
		opt_in = build_optimization_inputs(
			job_reference="INT-KT", company="Eagle Glass", provider="PackingSolver",
			sheets=[SheetInput("S1", "GLS-CLEAR-8MM-3200X2600", CLEAR_8, 3200, 2600, 3)],
			pieces=[
				PieceInput("P1", 1200, 800, 3, CLEAR_8),
				PieceInput("P2", 900, 600, 3, CLEAR_8),
			],
			constraints=CuttingConstraints(kerf_mm=kerf, edge_trim_mm=trim, guillotine_stages=3, time_limit_sec=1.5),
		)[0]
		res = _service().optimize_input(opt_in)
		assert res.validation_report is not None and res.validation_report.is_valid, res.validation_report.errors
		assert res.validation_report.shop_floor_ready
		if trim > 0:
			assert res.summary.total_trim_loss_area_m2 > 0
		else:
			assert res.summary.total_trim_loss_area_m2 == 0.0
		if kerf == 0:
			assert res.summary.total_kerf_loss_area_m2 == 0.0
		else:
			assert res.summary.total_kerf_loss_area_m2 > 0.0


def test_finer_than_tenth_mm_rejected_without_silent_truncation():
	with pytest.raises(OptimizationInputError, match=r"finer than 0\.1 mm"):
		build_optimization_inputs(
			job_reference="INT-FRAC", company="Eagle Glass", provider="PackingSolver",
			sheets=[SheetInput("S1", "GLS-CLEAR-8MM-3200X2600", CLEAR_8, 3200, 2600, 1)],
			pieces=[PieceInput("P1", 1200.25, 800, 1, CLEAR_8)],
			constraints=CuttingConstraints(kerf_mm=3, time_limit_sec=1.0),
		)


def test_rotation_allowed_vs_forbidden():
	sheet = [SheetInput("S1", "GLS-CLEAR-8MM-2000X1200", CLEAR_8, 2000, 1200, 1)]
	# Piece 1100 x 1500 fits ONLY when rotated to 1500 x 1100
	in_ok = build_optimization_inputs(
		job_reference="INT-ROT-OK", company="Eagle Glass", provider="PackingSolver",
		sheets=sheet,
		pieces=[PieceInput("P_ROT", 1100, 1500, 1, CLEAR_8, allow_rotation=True)],
		constraints=CuttingConstraints(kerf_mm=0, allow_rotation=False, time_limit_sec=1.5),
	)[0]
	res_ok = _service().optimize_input(in_ok)
	assert res_ok.validation_report is not None and res_ok.validation_report.shop_floor_ready
	assert res_ok.placements[0].rotated is True

	in_no = build_optimization_inputs(
		job_reference="INT-ROT-NO", company="Eagle Glass", provider="PackingSolver",
		sheets=sheet,
		pieces=[PieceInput("P_ROT", 1100, 1500, 1, CLEAR_8, allow_rotation=False)],
		constraints=CuttingConstraints(kerf_mm=0, allow_rotation=True, time_limit_sec=1.5),
	)[0]
	res_no = _service().optimize_input(in_no)
	assert res_no.status == OptimizationStatus.INFEASIBLE
	assert res_no.optimality_status == OptimalityStatus.PROVEN_INFEASIBLE


def test_mixed_sheets_and_existing_remnants_across_all_sheets():
	opt_in = build_optimization_inputs(
		job_reference="INT-REM", company="Eagle Glass", provider="PackingSolver",
		sheets=[
			SheetInput("REM-1", "GLS-CLEAR-8MM-1500X1100-REM", CLEAR_8, 1500, 1100, 1, source_type="Remnant"),
			SheetInput("RAW-1", "GLS-CLEAR-8MM-2440X1830", CLEAR_8, 2440, 1830, 2, source_type="Raw Sheet"),
			SheetInput("RAW-2", "GLS-CLEAR-8MM-3200X2600", CLEAR_8, 3200, 2600, 2, source_type="Raw Sheet"),
		],
		pieces=[
			PieceInput("P1", 1200, 800, 1, CLEAR_8),
			PieceInput("P2", 1400, 1000, 1, CLEAR_8),
		],
		constraints=CuttingConstraints(
			kerf_mm=3, min_remnant_width_mm=200, min_remnant_height_mm=200, min_remnant_area_m2=0.1,
			prefer_existing_remnants=True, time_limit_sec=2.0,
		),
	)[0]
	res = _service().optimize_input(opt_in)
	assert res.raw_solver_metadata["objective"] == "VariableSizedBinPacking"
	assert res.validation_report is not None and res.validation_report.shop_floor_ready
	# Multiple sheets used or remnant chosen cleanly with zero area error
	assert abs(res.validation_report.area_reconciliation_diff_m2) <= 1e-4
	# Check remnant classification covers all used sheets (not just the last)
	rect_sheets = {r.sheet_instance_id for r in res.remaining_rectangles}
	assert rect_sheets.issubset({u.sheet_instance_id for u in res.used_sheets})


def test_infeasible_oversized_stock_and_material_mismatch():
	s_small = [SheetInput("S1", "GLS-CLEAR-8MM-2440X1830", CLEAR_8, 2440, 1830, 1)]

	# Oversized
	in_over = build_optimization_inputs(
		job_reference="INF-1", company="Eagle Glass", provider="PackingSolver",
		sheets=s_small, pieces=[PieceInput("P1", 3000, 2000, 1, CLEAR_8)],
		constraints=CuttingConstraints(time_limit_sec=1.0),
	)[0]
	assert _service().optimize_input(in_over).status == OptimizationStatus.INFEASIBLE

	# Insufficient stock
	in_stock = build_optimization_inputs(
		job_reference="INF-2", company="Eagle Glass", provider="PackingSolver",
		sheets=s_small, pieces=[PieceInput("P1", 1200, 1000, 5, CLEAR_8)],
		constraints=CuttingConstraints(time_limit_sec=1.0),
	)[0]
	assert _service().optimize_input(in_stock).status == OptimizationStatus.INFEASIBLE

	# Incompatible material
	bronze_10 = MaterialSpec("BRONZE", 10.0)
	in_mat = build_optimization_inputs(
		job_reference="INF-3", company="Eagle Glass", provider="PackingSolver",
		sheets=s_small, pieces=[PieceInput("P1", 800, 600, 1, bronze_10)],
		constraints=CuttingConstraints(time_limit_sec=1.0),
	)[0]
	assert _service().optimize_input(in_mat).status == OptimizationStatus.INFEASIBLE


def test_guillotine_stage_modes_and_bin_copies_expansion():
	for stages in (2, 3, 4, None):
		opt_in = build_optimization_inputs(
			job_reference=f"INT-STG-{stages}", company="Eagle Glass", provider="PackingSolver",
			sheets=[SheetInput("S1", "GLS-CLEAR-8MM-1000X1000", CLEAR_8, 1000, 1000, 5)],
			pieces=[PieceInput("P1", 500, 500, 12, CLEAR_8)],  # forces 3 identical bins (copies=3!)
			constraints=CuttingConstraints(kerf_mm=0, guillotine_stages=stages, time_limit_sec=1.5),
		)[0]
		res = _service().optimize_input(opt_in)
		assert res.validation_report is not None and res.validation_report.shop_floor_ready
		assert res.summary.sheets_consumed == 3
		assert len({u.sheet_instance_id for u in res.used_sheets}) == 3
		assert res.summary.total_placed_pieces == 12

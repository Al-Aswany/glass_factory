"""OPT-2 geometry tests: CutType.Exact stage enforcement, trailing trims, and tampering."""

from __future__ import annotations

import copy

import pytest

from glass_factory.glass_factory.optimization.exceptions import OptimizationInputError
from glass_factory.glass_factory.optimization.input_builder import build_optimization_inputs
from glass_factory.glass_factory.optimization.models import (
	CuttingConstraints,
	MaterialSpec,
	PieceInput,
	SheetInput,
)
from glass_factory.glass_factory.optimization.providers.packingsolver_provider import (
	PackingSolverProvider,
)
from glass_factory.glass_factory.optimization.validator import validate_optimization_result

CLEAR_8 = MaterialSpec("CLEAR", 8.0)


@pytest.mark.parametrize("stages", [2, 3, 4])
@pytest.mark.parametrize("kerf,trim", [(0.0, 0.0), (3.0, 0.0), (4.0, 15.0)])
def test_opt1_baseline_exact_stages_and_area_reconciliation(stages: int, kerf: float, trim: float):
	opt_in = build_optimization_inputs(
		job_reference="OPT2-BASE",
		company="Eagle Glass",
		provider="PackingSolver",
		sheets=[SheetInput("SHEET-001", "GLS-CLEAR-8MM-3200X2600", CLEAR_8, 3200, 2600, 5, batch_no="B-001", warehouse="Raw Glass - EG", sheet_instance_uid="UID-001")],
		pieces=[
			PieceInput("P1", 1200, 800, 4, CLEAR_8, sales_order="SO-1"),
			PieceInput("P2", 900, 600, 6, CLEAR_8, sales_order="SO-1"),
			PieceInput("P3", 1500, 1000, 2, CLEAR_8, sales_order="SO-1"),
			PieceInput("P4", 500, 400, 8, CLEAR_8, sales_order="SO-1"),
		],
		constraints=CuttingConstraints(
			kerf_mm=kerf,
			edge_trim_mm=trim,
			guillotine_stages=stages,
			cut_type="Exact",
			time_limit_sec=1.5,
			min_remnant_width_mm=300,
			min_remnant_height_mm=300,
			min_remnant_area_m2=0.25,
		),
	)[0]
	assert opt_in.total_required_pieces == 20
	assert round(sum(p.width_mm * p.height_mm * p.qty / 1e6 for p in opt_in.pieces), 6) == 11.68

	prov = PackingSolverProvider()
	res = prov.optimize(opt_in)
	report = validate_optimization_result(opt_in, res)
	assert report.is_valid, report.errors
	assert report.is_complete
	assert report.shop_floor_ready
	assert abs(report.area_reconciliation_diff_m2) <= 1e-4
	assert all(s.guillotine_stages_used <= stages for s in res.used_sheets)
	assert all(n.stage <= stages for nodes in res.cutting_trees.values() for n in nodes)
	# Exact physical identity preserved
	assert all(s.batch_no == "B-001" and s.sheet_instance_uid == "UID-001" for s in res.used_sheets)


def test_exact_validator_rejects_stage_plus_one_and_batch_substitution():
	opt_in = build_optimization_inputs(
		job_reference="OPT2-TAMPER",
		company="Eagle Glass",
		provider="PackingSolver",
		sheets=[SheetInput("SHEET-001", "GLS-CLEAR-8MM-3200X2600", CLEAR_8, 3200, 2600, 2, batch_no="B-ORIG", warehouse="Raw Glass - EG")],
		pieces=[PieceInput("P1", 1200, 800, 2, CLEAR_8)],
		constraints=CuttingConstraints(kerf_mm=3.0, guillotine_stages=2, cut_type="Exact", time_limit_sec=1.0),
	)[0]
	res = PackingSolverProvider().optimize(opt_in)
	assert validate_optimization_result(opt_in, res).shop_floor_ready is True

	# Mutate stages_used to max_stages + 1 -> MUST be rejected under Exact!
	bad_stage = copy.deepcopy(res)
	bad_stage.used_sheets[0].guillotine_stages_used = 3
	rep_stage = validate_optimization_result(opt_in, bad_stage)
	assert not rep_stage.is_valid
	assert any(e.code == "GUILLOTINE_STAGE_EXCEEDED" for e in rep_stage.errors)

	# Mutate batch_no (post-solve batch substitution) -> MUST be rejected!
	bad_batch = copy.deepcopy(res)
	bad_batch.used_sheets[0].batch_no = "B-CHEAPER"
	rep_batch = validate_optimization_result(opt_in, bad_batch)
	assert not rep_batch.is_valid
	assert any(e.code == "SHEET_BATCH_SUBSTITUTION" for e in rep_batch.errors)

	# Mutate cut instruction outside parent rect -> MUST be rejected!
	bad_cut = copy.deepcopy(res)
	if bad_cut.cutting_instructions:
		bad_cut.cutting_instructions[0].position_mm = 99999.0
		rep_cut = validate_optimization_result(opt_in, bad_cut)
		assert not rep_cut.is_valid
		assert any(e.code == "CUT_INSTRUCTION_OUT_OF_PARENT" for e in rep_cut.errors)


def test_decimal_precision_0_1mm_and_reject_finer():
	opt_in = build_optimization_inputs(
		job_reference="OPT2-PREC",
		company="Eagle Glass",
		provider="PackingSolver",
		sheets=[SheetInput("SHEET-001", "GLS-CLEAR-8MM-3200X2600", CLEAR_8, 3200.5, 2600.5, 2)],
		pieces=[PieceInput("P1", 1000.2, 800.4, 2, CLEAR_8)],
		constraints=CuttingConstraints(kerf_mm=3.5, edge_trim_mm=10.5, guillotine_stages=3, cut_type="Exact", time_limit_sec=1.0),
	)[0]
	res = PackingSolverProvider().optimize(opt_in)
	rep = validate_optimization_result(opt_in, res)
	assert rep.is_valid, rep.errors
	assert rep.shop_floor_ready

	with pytest.raises(OptimizationInputError):
		build_optimization_inputs(
			job_reference="OPT2-BAD-PREC",
			company="Eagle Glass",
			provider="PackingSolver",
			sheets=[SheetInput("SHEET-001", "GLS-CLEAR-8MM-3200X2600", CLEAR_8, 3200, 2600, 1)],
			pieces=[PieceInput("P1", 1000.25, 800, 1, CLEAR_8)],
			constraints=CuttingConstraints(kerf_mm=3.0, time_limit_sec=1.0),
		)

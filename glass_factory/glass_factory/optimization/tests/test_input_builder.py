"""Tests for optimization input building, material grouping, and fractional mm scaling."""

from __future__ import annotations

import pytest

from glass_factory.glass_factory.optimization.exceptions import OptimizationInputError
from glass_factory.glass_factory.optimization.input_builder import (
	build_inputs_from_cutting_job,
	build_optimization_inputs,
	determine_geometry_scale,
)
from glass_factory.glass_factory.optimization.models import (
	CuttingConstraints,
	MaterialSpec,
	PieceInput,
	SheetInput,
)


def test_determine_geometry_scale_integer_and_tenth_mm():
	assert determine_geometry_scale([3200, 2600, 3.0, 0]) == 1
	assert determine_geometry_scale([3200, 2600, 3.5, 1200.2]) == 10
	with pytest.raises(OptimizationInputError, match=r"finer than 0\.1 mm"):
		determine_geometry_scale([1200.25, 800])
	with pytest.raises(OptimizationInputError, match="boolean"):
		determine_geometry_scale([True, 800])
	with pytest.raises(OptimizationInputError, match="finite"):
		determine_geometry_scale([float("inf"), 800])


def test_cutting_job_normalization_and_axis_mapping():
	job = {
		"name": "GF-CUT-2026-0001",
		"company": "Eagle Glass",
		"source_sheets": [
			{
				"name": "SRC-1",
				"item_code": "GLS-CLEAR-8MM-3200X2600",
				"source_role": "Raw Sheet",
				"warehouse": "Glass Raw Stock - EG",
				"batch_no": "B-001",
				"length_mm": 3200,
				"width_mm": 2600,
				"qty_consumed": 2,
			},
			{
				"name": "SRC-2",
				"item_code": "GLS-CLEAR-8MM-1500X900-REM",
				"source_role": "Remnant",
				"warehouse": "Glass Remnants - EG",
				"batch_no": "B-REM-1",
				"length_mm": 1500,
				"width_mm": 900,
				"qty_consumed": 1,
			},
		],
		"pieces": [
			{
				"name": "P-ROW-1",
				"sales_order": "SO-001",
				"sales_order_item": "SOI-001",
				"glass_specification": "SPEC-001",
				"raw_sheet_item": "GLS-CLEAR-8MM-3200X2600",
				"cut_wip_item": "GLS-CLEAR-8MM-1200X800-CUT",
				"final_item": "GLS-CLEAR-8MM-1200X800-POL",
				"length_mm": 1200,
				"width_mm": 800,
				"qty_required": 4,
				"qty_assigned": 3,
				"processing_flags": "POL",
			}
		],
	}
	inputs = build_inputs_from_cutting_job(
		job,
		settings={
			"enable_builtin_optimization": 1,
			"default_optimization_provider": "PackingSolver",
			"optimization_time_limit_sec": 10,
		},
	)
	assert len(inputs) == 1
	opt_in = inputs[0]
	assert opt_in.material.material_key == "CLEAR-8MM"
	# length_mm -> width_mm (X), width_mm -> height_mm (Y)
	assert opt_in.sheets[0].width_mm == 3200
	assert opt_in.sheets[0].height_mm == 2600
	assert opt_in.sheets[1].source_type == "Remnant"
	assert opt_in.pieces[0].width_mm == 1200
	assert opt_in.pieces[0].height_mm == 800
	assert opt_in.pieces[0].qty == 3  # uses qty_assigned over qty_required
	assert opt_in.pieces[0].cutting_job_row_ref == "P-ROW-1"
	assert opt_in.pieces[0].sales_order == "SO-001"
	assert opt_in.pieces[0].glass_specification == "SPEC-001"


def test_material_grouping_separates_incompatible_materials():
	clear_8 = MaterialSpec("CLEAR", 8.0)
	bronze_8 = MaterialSpec("BRONZE", 8.0)
	clear_10 = MaterialSpec("CLEAR", 10.0)
	groups = build_optimization_inputs(
		job_reference="CJ-GRP",
		company="Eagle Glass",
		provider="PackingSolver",
		sheets=[
			SheetInput("S-C8", "GLS-CLEAR-8MM-3200X2600", clear_8, 3200, 2600, 2),
			SheetInput("S-B8", "GLS-BRONZE-8MM-3200X2600", bronze_8, 3200, 2600, 1),
		],
		pieces=[
			PieceInput("P-C8", 1000, 800, 2, clear_8),
			PieceInput("P-B8", 900, 600, 1, bronze_8),
			PieceInput("P-C10", 800, 500, 1, clear_10),
		],
		constraints=CuttingConstraints(),
	)
	by_mat = {g.material.material_key: g for g in groups}
	assert set(by_mat.keys()) == {"CLEAR-8MM", "BRONZE-8MM", "CLEAR-10MM"}
	assert len(by_mat["CLEAR-8MM"].sheets) == 1
	assert len(by_mat["BRONZE-8MM"].sheets) == 1
	assert by_mat["CLEAR-10MM"].sheets == []
	# Fingerprints are distinct per group
	assert len({g.input_fingerprint for g in groups}) == 3


def test_fingerprint_deterministic_and_sensitive():
	mat = MaterialSpec("CLEAR", 8.0)
	kw = dict(
		job_reference="CJ-FP",
		company="Eagle Glass",
		provider="PackingSolver",
		sheets=[SheetInput("S1", "GLS-CLEAR-8MM-3200X2600", mat, 3200, 2600, 2)],
		pieces=[PieceInput("P1", 1200, 800, 2, mat)],
	)
	i1 = build_optimization_inputs(**kw, constraints=CuttingConstraints(kerf_mm=3))[0]
	i2 = build_optimization_inputs(**kw, constraints=CuttingConstraints(kerf_mm=3))[0]
	i3 = build_optimization_inputs(**kw, constraints=CuttingConstraints(kerf_mm=4))[0]
	assert i1.input_fingerprint == i2.input_fingerprint
	assert i1.input_fingerprint != i3.input_fingerprint


def test_rejects_fractional_qty_and_duplicate_ids():
	mat = MaterialSpec("CLEAR", 8.0)
	with pytest.raises(OptimizationInputError, match="whole-number integer"):
		build_optimization_inputs(
			job_reference="CJ-BAD",
			company="Eagle Glass",
			provider="PackingSolver",
			sheets=[SheetInput("S1", "GLS-CLEAR-8MM-3200X2600", mat, 3200, 2600, 1)],
			pieces=[PieceInput("P1", 1000, 500, 1.5, mat)],  # type: ignore[arg-type]
			constraints=CuttingConstraints(),
		)
	with pytest.raises(OptimizationInputError, match="Duplicate piece_id"):
		build_optimization_inputs(
			job_reference="CJ-DUP",
			company="Eagle Glass",
			provider="PackingSolver",
			sheets=[SheetInput("S1", "GLS-CLEAR-8MM-3200X2600", mat, 3200, 2600, 1)],
			pieces=[
				PieceInput("P1", 1000, 500, 1, mat),
				PieceInput("P1", 800, 400, 1, mat),
			],
			constraints=CuttingConstraints(),
		)

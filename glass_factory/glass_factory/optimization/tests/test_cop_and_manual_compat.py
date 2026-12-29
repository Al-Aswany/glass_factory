"""Compatibility tests verifying existing COP / GlassOptimizer contracts are preserved."""

from __future__ import annotations

import json
from pathlib import Path

from glass_factory.glass_factory.cop_parser import cross_validate, parse_stock_diff, parse_tabular_files
from glass_factory.glass_factory.optimization.input_builder import build_optimization_inputs
from glass_factory.glass_factory.optimization.models import (
	CuttingConstraints,
	MaterialSpec,
	OptimizationStatus,
	PieceInput,
	ProviderType,
	SheetInput,
)
from glass_factory.glass_factory.optimization.providers.cop_provider import COPProvider
from glass_factory.glass_factory.optimization.registry import get_default_registry
from glass_factory.glass_factory.optimization.service import OptimizationService

REPO_ROOT = Path(__file__).resolve().parents[4]


def _cj0001_input():
	mat = MaterialSpec("CLEAR", 8.0)
	return build_optimization_inputs(
		job_reference="CJ-0001",
		company="Eagle Glass",
		provider=ProviderType.COP.value,
		sheets=[SheetInput("SHEET-001", "GLS-CLEAR-8MM-3660X2440", mat, 3660, 2440, 2)],
		pieces=[
			PieceInput(
				"P1", 1200, 800, 5, mat,
				item_code="GLS-CLEAR-8MM-1200X800-POL",
				processing_flags="POLISHED",
			)
		],
		constraints=CuttingConstraints(kerf_mm=3, edge_trim_mm=0, time_limit_sec=5.0),
		request_id="REQ-COP-001",
	)[0]


def test_cop_disabled_by_default():
	provider = COPProvider(enable_cop=False)
	avail, reason = provider.is_available()
	assert avail is False
	assert "disabled" in reason.lower()


def test_cop_export_matches_sample_phase_a_job_json_exact():
	expected = json.loads((REPO_ROOT / "samples" / "CJ-0001-optimization-job.json").read_text(encoding="utf-8"))
	service = OptimizationService(
		registry=get_default_registry(enable_cop=True),
		settings={
			"enable_cop": 1,
			"default_optimization_provider": "COP",
			"allow_provider_override": 0,
		},
	)
	res = service.optimize_input(_cj0001_input())
	assert res.status == OptimizationStatus.AWAITING_EXTERNAL_RESULT
	assert res.external_request is not None
	assert res.external_request.payload == expected
	assert res.approved is False
	assert res.validation_report is not None
	assert res.validation_report.shop_floor_ready is False


def test_cop_normalizes_sample_phase_a_result_json():
	sample_result = json.loads(
		(REPO_ROOT / "samples" / "CJ-0001-optimization-result.json").read_text(encoding="utf-8")
	)
	service = OptimizationService(
		registry=get_default_registry(enable_cop=True),
		settings={"enable_cop": 1, "default_optimization_provider": "COP"},
	)
	res = service.import_external_result(_cj0001_input(), sample_result, provider_name="COP")
	assert res.validation_report is not None
	assert res.validation_report.is_valid, res.validation_report.errors
	assert res.validation_report.is_complete
	assert res.validation_report.has_guillotine_evidence is False
	assert res.validation_report.shop_floor_ready is False
	assert res.summary.total_placed_pieces == 5
	assert res.summary.sheets_consumed == 2
	assert res.approved is False


def test_cop_parser_regression_and_tabular_normalization():
	consumed, remnants = parse_stock_diff(
		[{"Material": "CLEAR-8MM", "Length": 3660, "Width": 2440, "Quantity": 5}],
		[
			{"Material": "CLEAR-8MM", "Length": 3660, "Width": 2440, "Quantity": 4},
			{"Material": "CLEAR-8MM", "Length": 1200, "Width": 800, "Quantity": 1},
		],
	)
	assert consumed == [("CLEAR-8MM", 3660.0, 2440.0, 1.0)]
	assert remnants == [("CLEAR-8MM", 1200.0, 800.0, 1.0)]

	sheets = parse_tabular_files([{
		"rows": [
			{"Label": "Glass A | SO-001-1", "Length": 1200, "Width": 800, "Left": 0, "Top": 0, "Rotated": 0, "Customer name": "Acme"},
			{"Label": "Glass A | SO-001-1", "Length": 1200, "Width": 800, "Left": 1210, "Top": 0, "Rotated": 0, "Customer name": "Acme"},
		]
	}])
	warnings = cross_validate(consumed, sheets, [{"qty": 2}])
	assert warnings == []

	mat = MaterialSpec("CLEAR", 8.0)
	opt_in = build_optimization_inputs(
		job_reference="CJ-TAB", company="Eagle Glass", provider="COP",
		sheets=[SheetInput("S1", "GLS-CLEAR-8MM-3660X2440", mat, 3660, 2440, 2)],
		pieces=[PieceInput("P1", 1200, 800, 2, mat, sales_order_item="1")],
		constraints=CuttingConstraints(kerf_mm=3),
	)[0]
	service = OptimizationService(
		registry=get_default_registry(enable_cop=True),
		settings={"enable_cop": 1, "default_optimization_provider": "COP"},
	)
	res = service.import_external_result(opt_in, {"sheets": sheets}, provider_name="COP")
	assert res.validation_report is not None and res.validation_report.is_valid, res.validation_report.errors
	assert res.validation_report.shop_floor_ready is False
	assert res.summary.total_placed_pieces == 2

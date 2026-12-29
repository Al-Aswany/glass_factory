"""OPT-2 execution tests: multi-group, partial failure, cancellation, bounds, and 20/100/500-piece runs."""

from __future__ import annotations

import pytest

from glass_factory.glass_factory.optimization.config import (
	OptimizationSettings,
	ServerOptimizationConfig,
)
from glass_factory.glass_factory.optimization.input_builder import build_optimization_inputs
from glass_factory.glass_factory.optimization.models import (
	CuttingConstraints,
	MaterialSpec,
	OptimizationStatus,
	PieceInput,
	ProviderType,
	SheetInput,
)
from glass_factory.glass_factory.optimization.providers.packingsolver_provider import (
	PackingSolverProvider,
)
from glass_factory.glass_factory.optimization.registry import ProviderRegistry
from glass_factory.glass_factory.optimization.runner import (
	check_input_size_limits,
	clamp_request_time_budget,
	compute_idempotency_key,
	execute_multi_group_inputs,
)

CLEAR_8 = MaterialSpec("CLEAR", 8.0)
BRONZE_10 = MaterialSpec("BRONZE", 10.0)


def _settings():
	return OptimizationSettings(
		enable_builtin_optimization=True,
		default_optimization_provider=ProviderType.PACKINGSOLVER.value,
		allow_provider_override=True,
		optimization_time_limit_sec=10.0,
	)


def _registry():
	reg = ProviderRegistry()
	reg.register(PackingSolverProvider())
	return reg


def test_multi_group_partial_infeasible_blocks_whole_plan():
	inputs = build_optimization_inputs(
		job_reference="OPT2-MG",
		company="Eagle Glass",
		provider="PackingSolver",
		sheets=[
			SheetInput("S1", "GLS-CLEAR-8MM-3200X2600", CLEAR_8, 3200, 2600, 2),
			# Bronze sheet intentionally too small -> group fails
			SheetInput("S2", "GLS-BRONZE-10MM-1000X1000", BRONZE_10, 1000, 1000, 1),
		],
		pieces=[
			PieceInput("P1", 1200, 800, 2, CLEAR_8),
			PieceInput("P2", 1800, 1200, 1, BRONZE_10),
		],
		constraints=CuttingConstraints(kerf_mm=3.0, guillotine_stages=3, cut_type="Exact", time_limit_sec=2.0),
	)
	multi = execute_multi_group_inputs(
		request_id="REQ-MG-1",
		cutting_job="OPT2-MG",
		company="Eagle Glass",
		provider_name="PackingSolver",
		opt_inputs=inputs,
		input_fingerprint="fp-mg-1",
		settings=_settings(),
		registry=_registry(),
	)
	assert len(multi.groups) == 2
	assert multi.is_complete is False
	assert multi.shop_floor_ready is False
	assert multi.status == OptimizationStatus.INFEASIBLE


def test_cancellation_before_and_after_solve_discards_late_result():
	inputs = build_optimization_inputs(
		job_reference="OPT2-CANCEL",
		company="Eagle Glass",
		provider="PackingSolver",
		sheets=[SheetInput("S1", "GLS-CLEAR-8MM-3200X2600", CLEAR_8, 3200, 2600, 2)],
		pieces=[PieceInput("P1", 1000, 800, 2, CLEAR_8)],
		constraints=CuttingConstraints(kerf_mm=3.0, guillotine_stages=3, cut_type="Exact", time_limit_sec=1.0),
	)
	# Cancelled immediately before start
	res_pre = execute_multi_group_inputs(
		request_id="REQ-C1",
		cutting_job="OPT2-CANCEL",
		company="Eagle Glass",
		provider_name="PackingSolver",
		opt_inputs=inputs,
		input_fingerprint="fp-c1",
		settings=_settings(),
		registry=_registry(),
		cancel_check=lambda: True,
	)
	assert res_pre.status == OptimizationStatus.CANCELLED
	assert not res_pre.groups

	# Cancelled during/after native solve -> late result discarded!
	calls = {"n": 0}

	def _cancel_late():
		calls["n"] += 1
		return calls["n"] >= 3

	res_late = execute_multi_group_inputs(
		request_id="REQ-C2",
		cutting_job="OPT2-CANCEL",
		company="Eagle Glass",
		provider_name="PackingSolver",
		opt_inputs=inputs,
		input_fingerprint="fp-c2",
		settings=_settings(),
		registry=_registry(),
		cancel_check=_cancel_late,
	)
	assert res_late.status == OptimizationStatus.CANCELLED
	assert not res_late.groups


def test_server_caps_and_idempotency_key():
	srv = ServerOptimizationConfig(max_time_limit_sec=30.0, max_pieces_per_job=50, max_sheets_per_job=10)
	assert clamp_request_time_budget(9999.0, _settings(), srv) == 30.0
	k1 = compute_idempotency_key("CJ-1", "fp-abc", "PackingSolver")
	k2 = compute_idempotency_key("CJ-1", "fp-abc", "PackingSolver")
	k3 = compute_idempotency_key("CJ-1", "fp-xyz", "PackingSolver")
	assert k1 == k2 and k1 != k3

	big_inputs = build_optimization_inputs(
		job_reference="OPT2-BIG",
		company="Eagle Glass",
		provider="PackingSolver",
		sheets=[SheetInput("S1", "GLS-CLEAR-8MM-3200X2600", CLEAR_8, 3200, 2600, 2)],
		pieces=[PieceInput("P1", 500, 400, 60, CLEAR_8)],
		constraints=CuttingConstraints(time_limit_sec=1.0),
	)
	errs = check_input_size_limits(big_inputs, srv)
	assert any("piece count" in e.lower() for e in errs)


@pytest.mark.parametrize("piece_count,time_limit", [(20, 2.0), (100, 3.0), (500, 5.0)])
def test_bounded_exact_scaling_runs(piece_count: int, time_limit: float):
	n_sheets = max(5, piece_count // 10)
	inputs = build_optimization_inputs(
		job_reference=f"OPT2-SCALE-{piece_count}",
		company="Eagle Glass",
		provider="PackingSolver",
		sheets=[SheetInput("S1", "GLS-CLEAR-8MM-3200X2600", CLEAR_8, 3200, 2600, n_sheets)],
		pieces=[
			PieceInput("P1", 1000, 700, piece_count // 4, CLEAR_8),
			PieceInput("P2", 800, 500, piece_count // 4, CLEAR_8),
			PieceInput("P3", 600, 400, piece_count // 4, CLEAR_8),
			PieceInput("P4", 500, 350, piece_count - 3 * (piece_count // 4), CLEAR_8),
		],
		constraints=CuttingConstraints(
			kerf_mm=3.0,
			edge_trim_mm=10.0,
			guillotine_stages=3,
			cut_type="Exact",
			time_limit_sec=time_limit,
		),
	)
	multi = execute_multi_group_inputs(
		request_id=f"REQ-SCALE-{piece_count}",
		cutting_job=f"OPT2-SCALE-{piece_count}",
		company="Eagle Glass",
		provider_name="PackingSolver",
		opt_inputs=inputs,
		input_fingerprint=f"fp-scale-{piece_count}",
		settings=_settings(),
		registry=_registry(),
	)
	assert multi.is_valid, multi.errors
	assert multi.is_complete, multi.warnings
	assert multi.shop_floor_ready is True
	assert multi.summary.total_placed_pieces == piece_count
	assert multi.summary.production_yield_percent > 0

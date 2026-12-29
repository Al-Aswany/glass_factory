"""Concurrency isolation and timeout handling tests for PackingSolverProvider."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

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
from glass_factory.glass_factory.optimization.service import OptimizationService


def _make_job(idx: int):
	mat = MaterialSpec("CLEAR", 8.0)
	return build_optimization_inputs(
		job_reference=f"CONC-{idx:02d}",
		company="Eagle Glass",
		provider=ProviderType.PACKINGSOLVER.value,
		sheets=[SheetInput(f"S-{idx}", "GLS-CLEAR-8MM-3200X2600", mat, 3200, 2600, 4)],
		pieces=[
			PieceInput(f"P{idx}-A", 1000 + idx * 20, 700, 3, mat),
			PieceInput(f"P{idx}-B", 800, 500 + idx * 10, 4, mat),
		],
		constraints=CuttingConstraints(kerf_mm=3, edge_trim_mm=5, guillotine_stages=3, time_limit_sec=1.0),
		request_id=f"REQ-CONC-{idx:02d}",
	)[0]


def test_concurrent_packingsolver_requests_are_isolated():
	reg = ProviderRegistry()
	reg.register(PackingSolverProvider())
	service = OptimizationService(
		registry=reg,
		settings={
			"enable_builtin_optimization": 1,
			"default_optimization_provider": "PackingSolver",
			"optimization_time_limit_sec": 10,
		},
	)
	jobs = [_make_job(i) for i in range(6)]
	with ThreadPoolExecutor(max_workers=6) as pool:
		results = list(pool.map(service.optimize_input, jobs))

	assert len(results) == 6
	for opt_in, res in zip(jobs, results, strict=True):
		assert res.request_id == opt_in.request_id
		assert res.input_fingerprint == opt_in.input_fingerprint
		assert res.validation_report is not None
		assert res.validation_report.is_valid, res.validation_report.errors
		assert res.validation_report.shop_floor_ready is True
		assert res.summary.total_placed_pieces == 7
		assert {p.piece_id for p in res.placements} == {p.piece_id for p in opt_in.pieces}


def test_timeout_without_solution_status_normalization():
	provider = PackingSolverProvider()
	opt_in = _make_job(99)
	fake_sol = SimpleNamespace(feasible=lambda: False, number_of_bins=lambda: 0)
	fake_output = SimpleNamespace(
		solution=fake_sol,
		is_proven_optimal=lambda: False,
		is_proven_infeasible=False,
		time=1.05,
		solution_label="",
		to_json=lambda: {},
	)
	bundle = {
		"output": fake_output,
		"bin_type_to_sheet": {0: opt_in.sheets[0]},
		"item_type_to_piece": {0: opt_in.pieces[0], 1: opt_in.pieces[1]},
		"scale": 1,
		"objective": "BinPackingWithLeftovers",
		"solver_version": "0.1.1492",
		"time_limit_sec": 1.0,
		"output_json": {},
	}
	res = provider.normalize_result(bundle, opt_in, duration_sec=1.05)
	assert res.status == OptimizationStatus.TIMEOUT_NO_SOLUTION
	assert res.summary.total_unplaced_pieces == 7
	assert res.approved is False

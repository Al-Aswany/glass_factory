"""Tests for provider registry, selection, capabilities, and missing optional dependency."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from glass_factory.glass_factory.optimization.exceptions import ProviderNotFoundError
from glass_factory.glass_factory.optimization.input_builder import build_optimization_inputs
from glass_factory.glass_factory.optimization.models import (
	CuttingConstraints,
	ExecutionMode,
	MaterialSpec,
	OptimizationStatus,
	PieceInput,
	ProviderType,
	SheetInput,
)
from glass_factory.glass_factory.optimization.providers.manual import ManualProvider
from glass_factory.glass_factory.optimization.providers.packingsolver_provider import (
	PackingSolverProvider,
)
from glass_factory.glass_factory.optimization.registry import ProviderRegistry, get_default_registry
from glass_factory.glass_factory.optimization.service import OptimizationService


def _simple_input(provider: str = "PackingSolver"):
	mat = MaterialSpec("CLEAR", 8.0)
	return build_optimization_inputs(
		job_reference="CJ-REG-001",
		company="Eagle Glass",
		provider=provider,
		sheets=[SheetInput("S1", "GLS-CLEAR-8MM-3200X2600", mat, 3200, 2600, 2)],
		pieces=[PieceInput("P1", 1200, 800, 2, mat)],
		constraints=CuttingConstraints(kerf_mm=3, edge_trim_mm=0, time_limit_sec=2.0),
		request_id="REQ-REG-001",
	)[0]


def test_default_registry_contains_three_providers():
	reg = get_default_registry(enable_cop=False)
	assert reg.list_providers() == ["COP", "Manual", "PackingSolver"]
	caps = reg.list_capabilities()
	assert caps["Manual"].execution_mode == ExecutionMode.MANUAL
	assert caps["PackingSolver"].execution_mode == ExecutionMode.SYNCHRONOUS
	assert caps["COP"].execution_mode == ExecutionMode.EXTERNAL_ASYNC
	assert caps["PackingSolver"].guillotine_cutting is True
	assert caps["PackingSolver"].cut_tree_and_sequence is True
	assert caps["COP"].external_async_or_file_based is True
	assert caps["COP"].cut_tree_and_sequence is False


def test_registry_register_duplicate_and_missing():
	reg = ProviderRegistry()
	reg.register(ManualProvider())
	with pytest.raises(ValueError, match="already registered"):
		reg.register(ManualProvider())
	reg.register(ManualProvider(), replace=True)
	assert reg.is_registered("Manual")
	with pytest.raises(ProviderNotFoundError):
		reg.get("UnknownSolver")
	reg.unregister("Manual")
	assert not reg.is_registered("Manual")


def test_missing_packingsolver_dependency_degrades_gracefully():
	provider = PackingSolverProvider()
	with patch(
		"glass_factory.glass_factory.optimization.providers.packingsolver_provider._import_packingsolver",
		side_effect=ImportError("No module named 'packingsolver'"),
	):
		avail, reason = provider.is_available()
		assert avail is False
		assert "packingsolver" in reason.lower()

		reg = ProviderRegistry()
		reg.register(provider)
		service = OptimizationService(
			registry=reg,
			settings={
				"enable_builtin_optimization": 1,
				"default_optimization_provider": ProviderType.PACKINGSOLVER.value,
				"optimization_time_limit_sec": 10,
			},
		)
		res = service.optimize_input(_simple_input("PackingSolver"))
		assert res.status == OptimizationStatus.PROVIDER_UNAVAILABLE
		assert res.approved is False
		assert res.validation_report is not None
		assert res.validation_report.shop_floor_ready is False
		assert res.summary.total_unplaced_pieces == 2


def test_manual_provider_workflow_requires_manual_entry():
	service = OptimizationService(
		settings={
			"enable_builtin_optimization": 0,
			"default_optimization_provider": "Manual",
		}
	)
	res = service.optimize_input(_simple_input("Manual"))
	assert res.status == OptimizationStatus.MANUAL_REQUIRED
	assert res.approved is False
	assert res.validation_report is not None
	assert res.validation_report.is_valid is True
	assert res.validation_report.shop_floor_ready is False

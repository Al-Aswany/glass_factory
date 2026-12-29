"""Tests for SVG cutting layout rendering and standalone output validity."""

from __future__ import annotations

import xml.etree.ElementTree as ET

from glass_factory.glass_factory.optimization.input_builder import build_optimization_inputs
from glass_factory.glass_factory.optimization.models import (
	CuttingConstraints,
	MaterialSpec,
	PieceInput,
	ProviderType,
	SheetInput,
)
from glass_factory.glass_factory.optimization.providers.packingsolver_provider import (
	PackingSolverProvider,
)
from glass_factory.glass_factory.optimization.registry import ProviderRegistry
from glass_factory.glass_factory.optimization.service import OptimizationService
from glass_factory.glass_factory.optimization.svg_renderer import render_result_svg


def test_svg_renderer_produces_valid_xml_with_real_coordinates():
	mat = MaterialSpec("CLEAR", 8.0)
	opt_in = build_optimization_inputs(
		job_reference="SVG-01",
		company="Eagle Glass",
		provider=ProviderType.PACKINGSOLVER.value,
		sheets=[SheetInput("S1", "GLS-CLEAR-8MM-3200X2600", mat, 3200, 2600, 2)],
		pieces=[
			PieceInput("P1", 1200, 800, 2, mat),
			PieceInput("P2", 900, 600, 2, mat),
		],
		constraints=CuttingConstraints(kerf_mm=3, edge_trim_mm=10, guillotine_stages=3, time_limit_sec=1.5),
	)[0]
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
	res = service.optimize_input(opt_in)
	svg_text = render_result_svg(res, title="SVG Unit Test")
	root = ET.fromstring(svg_text)
	assert root.tag.endswith("svg")
	assert "P1" in svg_text
	assert "P2" in svg_text
	assert "S1#1" in svg_text
	assert "remnant" in svg_text


def test_svg_renderer_handles_infeasible_empty_result():
	mat = MaterialSpec("CLEAR", 8.0)
	opt_in = build_optimization_inputs(
		job_reference="SVG-INF",
		company="Eagle Glass",
		provider="PackingSolver",
		sheets=[SheetInput("S1", "GLS-CLEAR-8MM-1000X1000", mat, 1000, 1000, 1)],
		pieces=[PieceInput("P1", 2000, 2000, 1, mat)],
		constraints=CuttingConstraints(time_limit_sec=1.0),
	)[0]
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
	res = service.optimize_input(opt_in)
	svg_text = render_result_svg(res, title="Infeasible SVG")
	root = ET.fromstring(svg_text)
	assert root.tag.endswith("svg")
	assert "infeasible" in svg_text.lower()

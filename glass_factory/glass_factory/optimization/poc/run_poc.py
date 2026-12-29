"""Standalone repeatable PoC for Milestone OPT-1 (Scenarios A-G).

Runs strictly outside ERPNext and without touching any database.
Usage:
    /tmp/glass_opt1_venv/bin/python -m glass_factory.glass_factory.optimization.poc.run_poc \
        --output-dir /tmp/glass_opt1_poc
"""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path
from typing import Any

from glass_factory.glass_factory.optimization.input_builder import build_optimization_inputs
from glass_factory.glass_factory.optimization.models import (
	CuttingConstraints,
	MaterialSpec,
	OptimizationInput,
	OptimizationResult,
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

CLEAR_8MM = MaterialSpec(glass_type="CLEAR", thickness_mm=8.0)
BRONZE_10MM = MaterialSpec(glass_type="BRONZE", thickness_mm=10.0)


def _run_case(
	*,
	scenario_id: str,
	title: str,
	opt_input: OptimizationInput,
	output_dir: Path,
	objective_override: str | None = None,
) -> dict[str, Any]:
	registry = ProviderRegistry()
	registry.register(PackingSolverProvider(objective_override=objective_override))
	service = OptimizationService(
		registry=registry,
		settings={
			"enable_builtin_optimization": 1,
			"default_optimization_provider": ProviderType.PACKINGSOLVER.value,
			"allow_provider_override": 1,
			"optimization_time_limit_sec": max(1.0, opt_input.constraints.time_limit_sec),
			"kerf_mm": opt_input.constraints.kerf_mm,
			"default_edge_trim_mm": opt_input.constraints.edge_trim_mm,
		},
	)
	result = service.optimize_input(opt_input)
	case_dir = output_dir / scenario_id
	case_dir.mkdir(parents=True, exist_ok=True)

	(case_dir / "input.json").write_text(json.dumps(opt_input.to_dict(), indent=2), encoding="utf-8")
	(case_dir / "raw_solver_output.json").write_text(
		json.dumps(result.raw_solver_metadata, indent=2, default=str), encoding="utf-8"
	)
	(case_dir / "result.json").write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")
	validation_dict = result.validation_report.to_dict() if result.validation_report else {}
	(case_dir / "validation.json").write_text(json.dumps(validation_dict, indent=2), encoding="utf-8")

	svg_path: str | None = None
	if result.used_sheets or result.status.value == "infeasible":
		svg_text = render_result_svg(result, title=f"{scenario_id}: {title}")
		svg_file = case_dir / "layout.svg"
		svg_file.write_text(svg_text, encoding="utf-8")
		svg_path = str(svg_file)

	s = result.summary
	vr = result.validation_report
	summary_record = {
		"scenario_id": scenario_id,
		"title": title,
		"objective": result.raw_solver_metadata.get("objective"),
		"status": result.status.value,
		"optimality_status": result.optimality_status.value,
		"execution_duration_sec": result.execution_duration_sec,
		"sheets_consumed": s.sheets_consumed,
		"sheet_breakdown": [
			f"{u.source_sheet_id}({u.source_type},{u.original_width_mm:g}x{u.original_height_mm:g})"
			for u in result.used_sheets
		],
		"placed_pieces": s.total_placed_pieces,
		"required_pieces": s.total_required_pieces,
		"unplaced_pieces": s.total_unplaced_pieces,
		"total_source_area_m2": s.total_source_area_m2,
		"total_useful_piece_area_m2": s.total_useful_piece_area_m2,
		"total_reusable_remnant_area_m2": s.total_reusable_remnant_area_m2,
		"reusable_remnant_count": sum(1 for r in result.remaining_rectangles if r.reusable),
		"total_scrap_area_m2": s.total_scrap_area_m2,
		"total_kerf_loss_area_m2": s.total_kerf_loss_area_m2,
		"total_trim_loss_area_m2": s.total_trim_loss_area_m2,
		"total_waste_area_m2": s.total_waste_area_m2,
		"production_yield_percent": s.production_yield_percent,
		"material_utilization_percent": s.material_utilization_percent,
		"waste_percent": s.waste_percent,
		"validation_is_valid": vr.is_valid if vr else False,
		"validation_is_complete": vr.is_complete if vr else False,
		"has_guillotine_evidence": vr.has_guillotine_evidence if vr else False,
		"shop_floor_ready": vr.shop_floor_ready if vr else False,
		"validation_error_count": len(vr.errors) if vr else 0,
		"validation_errors": [e.to_dict() for e in vr.errors] if vr else [],
		"area_reconciliation_diff_m2": vr.area_reconciliation_diff_m2 if vr else 0.0,
		"svg_path": svg_path,
		"warnings": result.warnings,
		"errors": result.errors,
	}
	(case_dir / "summary.json").write_text(json.dumps(summary_record, indent=2), encoding="utf-8")
	return summary_record


def _build_scenario_cases() -> list[tuple[str, str, OptimizationInput, str | None]]:
	cases: list[tuple[str, str, OptimizationInput, str | None]] = []

	# Scenario A — Basic rectangular cutting (Clear 8mm, 3200x2600 x5)
	in_a = build_optimization_inputs(
		job_reference="POC-A",
		company="Eagle Glass",
		provider=ProviderType.PACKINGSOLVER.value,
		sheets=[
			SheetInput("RAW-3200X2600", "GLS-CLEAR-8MM-3200X2600", CLEAR_8MM, 3200, 2600, 5),
		],
		pieces=[
			PieceInput("P1", 1200, 800, 4, CLEAR_8MM, item_code="GLS-CLEAR-8MM-1200X800"),
			PieceInput("P2", 900, 600, 6, CLEAR_8MM, item_code="GLS-CLEAR-8MM-900X600"),
			PieceInput("P3", 1500, 1000, 2, CLEAR_8MM, item_code="GLS-CLEAR-8MM-1500X1000"),
			PieceInput("P4", 500, 400, 8, CLEAR_8MM, item_code="GLS-CLEAR-8MM-500X400"),
		],
		constraints=CuttingConstraints(
			kerf_mm=3, edge_trim_mm=0, guillotine_stages=3, allow_rotation=True,
			min_remnant_width_mm=200, min_remnant_height_mm=200, min_remnant_area_m2=0.1,
			time_limit_sec=5.0,
		),
		request_id="POC-A",
	)[0]
	cases.append(("scenario_a_basic", "Basic rectangular cutting (Clear 8mm, 3200x2600)", in_a, None))

	# Scenario B — Mixed sheet sizes (comparing BPWL vs VSBP vs VSBPWL)
	mixed_sheets = [
		SheetInput("RAW-2440X1830", "GLS-CLEAR-8MM-2440X1830", CLEAR_8MM, 2440, 1830, 3),
		SheetInput("RAW-3000X2000", "GLS-CLEAR-8MM-3000X2000", CLEAR_8MM, 3000, 2000, 3),
		SheetInput("RAW-3200X2600", "GLS-CLEAR-8MM-3200X2600", CLEAR_8MM, 3200, 2600, 3),
	]
	mixed_pieces = [
		PieceInput("B1", 1200, 800, 4, CLEAR_8MM),
		PieceInput("B2", 1400, 900, 3, CLEAR_8MM),
		PieceInput("B3", 950, 650, 5, CLEAR_8MM),
		PieceInput("B4", 600, 450, 6, CLEAR_8MM),
	]
	mixed_constraints = CuttingConstraints(
		kerf_mm=3, edge_trim_mm=0, guillotine_stages=3, allow_rotation=True,
		min_remnant_width_mm=200, min_remnant_height_mm=200, min_remnant_area_m2=0.1,
		time_limit_sec=5.0,
	)
	for suffix, obj_name, label in (
		("scenario_b_mixed_vsbp", "VariableSizedBinPacking", "Mixed sheet sizes (VariableSizedBinPacking)"),
		("scenario_b_mixed_vsbpwl", "VariableSizedBinPackingWithLeftovers", "Mixed sheet sizes (VSBPWithLeftovers)"),
		("scenario_b_mixed_bpwl", "BinPackingWithLeftovers", "Mixed sheet sizes (BinPackingWithLeftovers comparison)"),
	):
		in_b = build_optimization_inputs(
			job_reference="POC-B", company="Eagle Glass", provider=ProviderType.PACKINGSOLVER.value,
			sheets=mixed_sheets, pieces=mixed_pieces, constraints=mixed_constraints, request_id=suffix.upper(),
		)[0]
		cases.append((suffix, label, in_b, obj_name))

	# Scenario C — Existing reusable remnants (prefer=True vs prefer=False)
	rem_sheets = [
		SheetInput("REM-1800X1100", "GLS-CLEAR-8MM-1800X1100-REM", CLEAR_8MM, 1800, 1100, 2, source_type="Remnant"),
		SheetInput("REM-1300X950", "GLS-CLEAR-8MM-1300X950-REM", CLEAR_8MM, 1300, 950, 2, source_type="Remnant"),
		SheetInput("RAW-3200X2600", "GLS-CLEAR-8MM-3200X2600", CLEAR_8MM, 3200, 2600, 4, source_type="Raw Sheet"),
	]
	rem_pieces = [
		PieceInput("C1", 1200, 800, 3, CLEAR_8MM),
		PieceInput("C2", 900, 500, 4, CLEAR_8MM),
		PieceInput("C3", 1500, 1000, 2, CLEAR_8MM),
		PieceInput("C4", 600, 400, 4, CLEAR_8MM),
	]
	for suffix, prefer, label in (
		("scenario_c_remnants_prefer", True, "Existing remnants preferred (prefer_existing_remnants=True)"),
		("scenario_c_remnants_noprefer", False, "Existing remnants unpreferred (prefer_existing_remnants=False)"),
	):
		in_c = build_optimization_inputs(
			job_reference="POC-C", company="Eagle Glass", provider=ProviderType.PACKINGSOLVER.value,
			sheets=rem_sheets, pieces=rem_pieces,
			constraints=CuttingConstraints(
				kerf_mm=3, edge_trim_mm=0, guillotine_stages=3, allow_rotation=True,
				min_remnant_width_mm=200, min_remnant_height_mm=200, min_remnant_area_m2=0.1,
				time_limit_sec=5.0, prefer_existing_remnants=prefer,
			),
			request_id=suffix.upper(),
		)[0]
		cases.append((suffix, label, in_c, None))

	# Scenario D — Rotation restrictions
	rot_sheets = [SheetInput("RAW-2000X1200", "GLS-CLEAR-8MM-2000X1200", CLEAR_8MM, 2000, 1200, 2)]
	rot_pieces_allowed = [
		PieceInput("D_ROT_ONLY", 1100, 1500, 1, CLEAR_8MM, allow_rotation=True),  # only fits rotated (1500x1100)
		PieceInput("D_FIXED", 450, 800, 1, CLEAR_8MM, allow_rotation=False),      # must stay 450x800
		PieceInput("D_FREE", 400, 500, 2, CLEAR_8MM, allow_rotation=None),
	]
	in_d_ok = build_optimization_inputs(
		job_reference="POC-D-OK", company="Eagle Glass", provider=ProviderType.PACKINGSOLVER.value,
		sheets=rot_sheets, pieces=rot_pieces_allowed,
		constraints=CuttingConstraints(kerf_mm=3, edge_trim_mm=0, guillotine_stages=3, allow_rotation=True, time_limit_sec=3.0),
		request_id="POC-D-ALLOWED",
	)[0]
	cases.append(("scenario_d_rotation_allowed", "Rotation mixed (D_ROT_ONLY fits only rotated; D_FIXED locked)", in_d_ok, None))

	rot_pieces_blocked = [
		PieceInput("D_ROT_ONLY", 1100, 1500, 1, CLEAR_8MM, allow_rotation=False),  # cannot fit unrotated
	]
	in_d_no = build_optimization_inputs(
		job_reference="POC-D-BLOCK", company="Eagle Glass", provider=ProviderType.PACKINGSOLVER.value,
		sheets=rot_sheets, pieces=rot_pieces_blocked,
		constraints=CuttingConstraints(kerf_mm=3, edge_trim_mm=0, guillotine_stages=3, allow_rotation=True, time_limit_sec=3.0),
		request_id="POC-D-BLOCKED",
	)[0]
	cases.append(("scenario_d_rotation_blocked", "Rotation forbidden on oversized-height piece (infeasible)", in_d_no, None))

	# Scenario E — Kerf and edge trim matrix
	e_sheets = [SheetInput("RAW-3200X2600", "GLS-CLEAR-8MM-3200X2600", CLEAR_8MM, 3200, 2600, 3)]
	e_pieces = [
		PieceInput("E1", 1200, 800, 4, CLEAR_8MM),
		PieceInput("E2", 900, 600, 4, CLEAR_8MM),
		PieceInput("E3", 700, 500, 4, CLEAR_8MM),
	]
	for suffix, kerf, trim in (
		("scenario_e1_kerf0_trim0", 0, 0),
		("scenario_e2_kerf4_trim0", 4, 0),
		("scenario_e3_kerf0_trim15", 0, 15),
		("scenario_e4_kerf4_trim15", 4, 15),
	):
		in_e = build_optimization_inputs(
			job_reference="POC-E", company="Eagle Glass", provider=ProviderType.PACKINGSOLVER.value,
			sheets=e_sheets, pieces=e_pieces,
			constraints=CuttingConstraints(
				kerf_mm=kerf, edge_trim_mm=trim, guillotine_stages=3, allow_rotation=True,
				min_remnant_width_mm=200, min_remnant_height_mm=200, min_remnant_area_m2=0.1,
				time_limit_sec=3.0,
			),
			request_id=suffix.upper(),
		)[0]
		cases.append((suffix, f"Kerf={kerf} mm, Edge Trim={trim} mm", in_e, None))

	# Scenario F — Infeasible demand
	in_f1 = build_optimization_inputs(
		job_reference="POC-F1", company="Eagle Glass", provider=ProviderType.PACKINGSOLVER.value,
		sheets=[SheetInput("RAW-2440X1830", "GLS-CLEAR-8MM-2440X1830", CLEAR_8MM, 2440, 1830, 2)],
		pieces=[PieceInput("F_OVER", 3000, 2000, 1, CLEAR_8MM)],
		constraints=CuttingConstraints(kerf_mm=3, edge_trim_mm=0, time_limit_sec=2.0),
		request_id="POC-F1-OVERSIZED",
	)[0]
	cases.append(("scenario_f1_oversized", "Infeasible: oversized piece", in_f1, None))

	in_f2 = build_optimization_inputs(
		job_reference="POC-F2", company="Eagle Glass", provider=ProviderType.PACKINGSOLVER.value,
		sheets=[SheetInput("RAW-2440X1830", "GLS-CLEAR-8MM-2440X1830", CLEAR_8MM, 2440, 1830, 1)],
		pieces=[PieceInput("F_STOCK", 1200, 1000, 5, CLEAR_8MM)],
		constraints=CuttingConstraints(kerf_mm=3, edge_trim_mm=0, time_limit_sec=2.0),
		request_id="POC-F2-STOCK",
	)[0]
	cases.append(("scenario_f2_insufficient_stock", "Infeasible: insufficient sheet stock", in_f2, None))

	in_f3 = build_optimization_inputs(
		job_reference="POC-F3", company="Eagle Glass", provider=ProviderType.PACKINGSOLVER.value,
		sheets=[SheetInput("RAW-CLEAR", "GLS-CLEAR-8MM-3200X2600", CLEAR_8MM, 3200, 2600, 3)],
		pieces=[PieceInput("F_MAT", 1000, 800, 2, BRONZE_10MM)],
		constraints=CuttingConstraints(kerf_mm=3, edge_trim_mm=0, time_limit_sec=2.0),
		request_id="POC-F3-MATERIAL",
	)[0]
	cases.append(("scenario_f3_incompatible_material", "Infeasible: incompatible glass material", in_f3, None))

	# Scenario G — Performance benchmarks (20, 100, 500 pieces)
	rng = random.Random(20261228)
	for suffix, target_count, time_lim, max_sheets in (
		("scenario_g1_perf_20", 20, 5.0, 5),
		("scenario_g2_perf_100", 100, 10.0, 25),
		("scenario_g3_perf_500", 500, 15.0, 120),
	):
		perf_pieces: list[PieceInput] = []
		remaining = target_count
		idx = 1
		while remaining > 0:
			qty = min(remaining, rng.randint(1, 5 if target_count <= 100 else 10))
			w = rng.choice([400, 500, 600, 750, 800, 900, 1000, 1200, 1400])
			h = rng.choice([300, 400, 500, 600, 700, 800, 950, 1050])
			perf_pieces.append(PieceInput(f"G{idx:03d}", w, h, qty, CLEAR_8MM))
			remaining -= qty
			idx += 1
		in_g = build_optimization_inputs(
			job_reference=suffix.upper(), company="Eagle Glass", provider=ProviderType.PACKINGSOLVER.value,
			sheets=[SheetInput("RAW-3200X2600", "GLS-CLEAR-8MM-3200X2600", CLEAR_8MM, 3200, 2600, max_sheets)],
			pieces=perf_pieces,
			constraints=CuttingConstraints(
				kerf_mm=3, edge_trim_mm=10, guillotine_stages=3, allow_rotation=True,
				min_remnant_width_mm=200, min_remnant_height_mm=200, min_remnant_area_m2=0.1,
				time_limit_sec=time_lim,
			),
			request_id=suffix.upper(),
		)[0]
		cases.append((suffix, f"Performance benchmark ({target_count} pieces, limit {time_lim}s)", in_g, None))

	return cases


def run_all_scenarios(output_dir: Path) -> list[dict[str, Any]]:
	output_dir.mkdir(parents=True, exist_ok=True)
	summaries: list[dict[str, Any]] = []
	for scenario_id, title, opt_input, obj_override in _build_scenario_cases():
		rec = _run_case(
			scenario_id=scenario_id,
			title=title,
			opt_input=opt_input,
			output_dir=output_dir,
			objective_override=obj_override,
		)
		summaries.append(rec)
		print(
			f"[{rec['scenario_id']}] status={rec['status']} opt={rec['optimality_status']} "
			f"sheets={rec['sheets_consumed']} pieces={rec['placed_pieces']}/{rec['required_pieces']} "
			f"yield={rec['production_yield_percent']:.2f}% util={rec['material_utilization_percent']:.2f}% "
			f"waste={rec['waste_percent']:.2f}% time={rec['execution_duration_sec']:.3f}s "
			f"valid={rec['validation_is_valid']} sf_ready={rec['shop_floor_ready']}"
		)
	(output_dir / "benchmark_summary.json").write_text(json.dumps(summaries, indent=2), encoding="utf-8")
	return summaries


def main() -> None:
	parser = argparse.ArgumentParser(description="Run Glass Factory OPT-1 PoC scenarios A-G.")
	parser.add_argument(
		"--output-dir",
		default="/tmp/glass_opt1_poc",
		help="Directory to write scenario JSON, validation, summary, and SVG files.",
	)
	args = parser.parse_args()
	run_all_scenarios(Path(args.output_dir))


if __name__ == "__main__":
	main()

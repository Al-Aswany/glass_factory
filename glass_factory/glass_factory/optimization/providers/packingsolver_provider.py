"""Built-in rectangular guillotine optimizer backed by PackingSolver (optional dependency)."""

from __future__ import annotations

import math
import time
from collections import Counter
from typing import Any

from glass_factory.glass_factory.optimization.base import OptimizationProvider
from glass_factory.glass_factory.optimization.exceptions import (
	OptimizationInputError,
	ProviderExecutionError,
)
from glass_factory.glass_factory.optimization.input_builder import (
	determine_geometry_scale,
	scale_to_int,
)
from glass_factory.glass_factory.optimization.models import (
	CuttingTreeNode,
	ExecutionMode,
	GuillotineCut,
	OptimalityStatus,
	OptimizationInput,
	OptimizationResult,
	OptimizationStatus,
	OptimizationSummary,
	PieceInput,
	PiecePlacement,
	ProviderCapabilities,
	ProviderType,
	Rect,
	RemainingRectangle,
	SheetInput,
	UnplacedPiece,
	UsedSheet,
)

REMNANT_COST_FACTOR = 0.85


def _import_packingsolver() -> tuple[Any, Any, str]:
	"""Lazily import packingsolver and its rectangleguillotine submodule."""
	import packingsolver  # type: ignore[import-not-found]
	import packingsolver.rectangleguillotine as psg  # type: ignore[import-not-found]

	version = str(getattr(packingsolver, "__version__", "unknown"))
	return packingsolver, psg, version


def _safe_float(val: float) -> float:
	return round(float(val), 6)


def _area_m2(width_mm: float, height_mm: float) -> float:
	return round((float(width_mm) * float(height_mm)) / 1_000_000.0, 6)


def _compute_summary(
	*,
	opt_input: OptimizationInput,
	used_sheets: list[UsedSheet],
	placements: list[PiecePlacement],
	unplaced_pieces: list[UnplacedPiece],
) -> OptimizationSummary:
	total_source = sum(s.original_area_m2 for s in used_sheets)
	total_usable = sum(s.usable_area_m2 for s in used_sheets)
	total_pieces = sum(s.used_piece_area_m2 for s in used_sheets)
	total_remnant = sum(s.reusable_remnant_area_m2 for s in used_sheets)
	total_scrap = sum(s.scrap_area_m2 for s in used_sheets)
	total_kerf = sum(s.kerf_loss_area_m2 for s in used_sheets)
	total_trim = sum(s.trim_loss_area_m2 for s in used_sheets)
	total_other = sum(s.other_unusable_area_m2 for s in used_sheets)
	total_cutting_losses = total_kerf + total_trim + total_other
	total_waste = total_scrap + total_cutting_losses

	if total_source > 0:
		yield_pct = round((total_pieces / total_source) * 100.0, 4)
		util_pct = round(((total_pieces + total_remnant) / total_source) * 100.0, 4)
		waste_pct = round((total_waste / total_source) * 100.0, 4)
	else:
		yield_pct = 0.0
		util_pct = 0.0
		waste_pct = 0.0

	return OptimizationSummary(
		total_required_pieces=opt_input.total_required_pieces,
		total_placed_pieces=len(placements),
		total_unplaced_pieces=sum(u.missing_qty for u in unplaced_pieces),
		sheets_consumed=len(used_sheets),
		total_source_area_m2=_safe_float(total_source),
		total_usable_area_m2=_safe_float(total_usable),
		total_useful_piece_area_m2=_safe_float(total_pieces),
		total_reusable_remnant_area_m2=_safe_float(total_remnant),
		total_scrap_area_m2=_safe_float(total_scrap),
		total_kerf_loss_area_m2=_safe_float(total_kerf),
		total_trim_loss_area_m2=_safe_float(total_trim),
		total_other_unusable_area_m2=_safe_float(total_other),
		total_cutting_losses_area_m2=_safe_float(total_cutting_losses),
		total_waste_area_m2=_safe_float(total_waste),
		production_yield_percent=yield_pct,
		material_utilization_percent=util_pct,
		waste_percent=waste_pct,
	)


def _all_unplaced(pieces: list[PieceInput], reason: str) -> list[UnplacedPiece]:
	return [
		UnplacedPiece(
			piece_id=p.piece_id,
			missing_qty=int(p.qty),
			width_mm=float(p.width_mm),
			height_mm=float(p.height_mm),
			reason=reason,
		)
		for p in pieces
	]


class PackingSolverProvider(OptimizationProvider):
	"""Rectangular guillotine solver provider powered by fontanf/packingsolver."""

	name = ProviderType.PACKINGSOLVER.value

	def __init__(
		self,
		*,
		objective_override: str | None = None,
		cut_type: str | None = None,
		optimization_mode: str = "Anytime",
	) -> None:
		self._objective_override = objective_override
		self._cut_type = cut_type
		self._optimization_mode = optimization_mode

	def get_capabilities(self) -> ProviderCapabilities:
		return ProviderCapabilities(
			provider_name=self.name,
			execution_mode=ExecutionMode.SYNCHRONOUS,
			rectangular_cutting=True,
			guillotine_cutting=True,
			supported_guillotine_stages=(2, 3, 4, None),
			rotation=True,
			per_piece_rotation=True,
			kerf=True,
			edge_trimming=True,
			multiple_sheet_sizes=True,
			existing_remnants=True,
			reusable_leftover_rectangles=True,
			cut_tree_and_sequence=True,
			external_async_or_file_based=False,
			optimality_proof=True,
			notes=(
				"Uses packingsolver.rectangleguillotine Python bindings (MIT). "
				"Uses VariableSizedBinPacking for mixed sheet sizes / remnants and "
				"BinPackingWithLeftovers for single-size stock."
			),
		)

	def is_available(self) -> tuple[bool, str]:
		try:
			_import_packingsolver()
			return True, ""
		except ImportError as exc:
			return (
				False,
				"Optional dependency 'packingsolver' is not installed in this Python environment. "
				f"Install with: pip install 'packingsolver==0.1.1492' ({exc})",
			)

	def validate_input(self, opt_input: OptimizationInput) -> list[str]:
		errors: list[str] = []
		if not opt_input.pieces:
			errors.append("OptimizationInput has no required pieces.")
		constraints = opt_input.constraints
		if constraints.time_limit_sec <= 0 or not math.isfinite(constraints.time_limit_sec):
			errors.append("constraints.time_limit_sec must be a finite number > 0.")
		if constraints.guillotine_stages is not None and constraints.guillotine_stages not in (2, 3, 4):
			errors.append("constraints.guillotine_stages must be 2, 3, 4, or None (Unlimited).")
		try:
			self._compute_scale(opt_input)
		except OptimizationInputError as exc:
			errors.append(str(exc))
		return errors

	def _compute_scale(self, opt_input: OptimizationInput) -> int:
		c = opt_input.constraints
		vals: list[float] = [c.kerf_mm, c.edge_trim_mm]
		for s in opt_input.sheets:
			vals.extend([s.width_mm, s.height_mm, *s.effective_trims(c.edge_trim_mm)])
		for p in opt_input.pieces:
			vals.extend([p.width_mm, p.height_mm])
		return determine_geometry_scale(vals)

	def _select_objective_name(self, opt_input: OptimizationInput) -> str:
		if self._objective_override:
			return self._objective_override
		has_multiple_sizes = len(opt_input.sheets) > 1
		has_remnants = any(s.source_type == "Remnant" for s in opt_input.sheets)
		has_explicit_costs = any(s.material_cost is not None for s in opt_input.sheets)
		if has_multiple_sizes or has_remnants or has_explicit_costs:
			return "VariableSizedBinPacking"
		return "BinPackingWithLeftovers"

	def _precheck_infeasibility(self, opt_input: OptimizationInput) -> str | None:
		if not opt_input.sheets:
			return (
				f"No compatible sheets available for material {opt_input.material.material_key}."
			)

		c = opt_input.constraints
		usable_sheets: list[tuple[SheetInput, float, float]] = []
		total_usable_area = 0.0
		for s in opt_input.sheets:
			tl, tr, tb, tt = s.effective_trims(c.edge_trim_mm)
			uw = s.width_mm - tl - tr
			uh = s.height_mm - tb - tt
			if uw <= 0 or uh <= 0:
				return f"Sheet {s.sheet_id} has non-positive usable dimensions after edge trim ({uw}x{uh} mm)."
			usable_sheets.append((s, uw, uh))
			total_usable_area += uw * uh * s.available_qty

		total_piece_area = 0.0
		for p in opt_input.pieces:
			rot_ok = p.effective_allow_rotation(c.allow_rotation)
			fits_any = False
			for _, uw, uh in usable_sheets:
				if p.width_mm <= uw and p.height_mm <= uh:
					fits_any = True
					break
				if rot_ok and p.height_mm <= uw and p.width_mm <= uh:
					fits_any = True
					break
			if not fits_any:
				rot_note = "even with rotation" if rot_ok else "with rotation forbidden"
				return (
					f"Piece {p.piece_id} ({p.width_mm:g}x{p.height_mm:g} mm) does not fit inside any "
					f"compatible sheet's usable area {rot_note}."
				)
			total_piece_area += p.width_mm * p.height_mm * p.qty

		if total_piece_area > total_usable_area + 1e-6:
			return (
				f"Total required piece area ({total_piece_area / 1e6:.4f} m²) exceeds total available "
				f"usable sheet area ({total_usable_area / 1e6:.4f} m²)."
			)
		return None

	def _effective_bin_cost(
		self,
		sheet: SheetInput,
		uw: int,
		uh: int,
		*,
		cost_basis: str,
		prefer_remnants: bool,
		remnant_preference_weight: float | None = None,
	) -> tuple[float, str]:
		"""Compute solver bin weight without misrepresenting heuristics as accounting cost."""
		if cost_basis == "valuation" and sheet.material_cost is not None and sheet.material_cost > 0:
			cost = float(sheet.material_cost)
			if prefer_remnants and sheet.source_type == "Remnant":
				tie_eps = float(remnant_preference_weight) if remnant_preference_weight is not None else 0.0001
				return max(0.0001, round(cost - tie_eps, 6)), "valuation_tie_break"
			return cost, "valuation"
		usable_area = float(uw * uh)
		if prefer_remnants and sheet.source_type == "Remnant":
			factor = (
				float(remnant_preference_weight)
				if remnant_preference_weight is not None
				else REMNANT_COST_FACTOR
			)
			return round(usable_area * factor, 2), "area_tie_break"
		return usable_area, "area"

	def optimize(self, opt_input: OptimizationInput) -> OptimizationResult:
		t0 = time.perf_counter()
		available, reason = self.is_available()
		if not available:
			return OptimizationResult(
				request_id=opt_input.request_id,
				provider=self.name,
				solver_version="unavailable",
				input_fingerprint=opt_input.input_fingerprint,
				status=OptimizationStatus.PROVIDER_UNAVAILABLE,
				execution_duration_sec=round(time.perf_counter() - t0, 6),
				summary=_compute_summary(
					opt_input=opt_input,
					used_sheets=[],
					placements=[],
					unplaced_pieces=_all_unplaced(opt_input.pieces, reason),
				),
				errors=[reason],
				approved=False,
			)

		_, psg, version = _import_packingsolver()

		input_errors = self.validate_input(opt_input)
		if input_errors:
			return OptimizationResult(
				request_id=opt_input.request_id,
				provider=self.name,
				solver_version=version,
				input_fingerprint=opt_input.input_fingerprint,
				status=OptimizationStatus.INVALID_OUTPUT,
				execution_duration_sec=round(time.perf_counter() - t0, 6),
				errors=input_errors,
				approved=False,
			)

		infeas_reason = self._precheck_infeasibility(opt_input)
		if infeas_reason is not None:
			unplaced = _all_unplaced(opt_input.pieces, infeas_reason)
			return OptimizationResult(
				request_id=opt_input.request_id,
				provider=self.name,
				solver_version=version,
				input_fingerprint=opt_input.input_fingerprint,
				status=OptimizationStatus.INFEASIBLE,
				execution_duration_sec=round(time.perf_counter() - t0, 6),
				optimality_status=OptimalityStatus.PROVEN_INFEASIBLE,
				unplaced_pieces=unplaced,
				summary=_compute_summary(
					opt_input=opt_input,
					used_sheets=[],
					placements=[],
					unplaced_pieces=unplaced,
				),
				warnings=[infeas_reason],
				raw_solver_metadata={"precheck_infeasible": True, "reason": infeas_reason},
				approved=False,
			)

		try:
			scale = self._compute_scale(opt_input)
			c = opt_input.constraints
			objective_name = self._select_objective_name(opt_input)
			objective_enum = getattr(psg.Objective, objective_name)

			builder = psg.InstanceBuilder()
			builder.set_objective(objective_enum)

			if c.guillotine_stages is None:
				builder.set_number_of_stages_unlimited()
			else:
				builder.set_number_of_stages(int(c.guillotine_stages))

			effective_cut_type = self._cut_type or c.cut_type or "Exact"
			if not hasattr(psg.CutType, effective_cut_type):
				raise OptimizationInputError(f"Unsupported PackingSolver CutType {effective_cut_type!r}.")
			cut_type_enum = getattr(psg.CutType, effective_cut_type)
			builder.set_cut_type(cut_type_enum)

			orient_map = {
				"any": psg.CutOrientation.Any,
				"vertical": psg.CutOrientation.Vertical,
				"horizontal": psg.CutOrientation.Horizontal,
			}
			builder.set_first_stage_orientation(orient_map[c.first_cut_orientation])

			scaled_kerf = scale_to_int(c.kerf_mm, scale, "kerf_mm")
			builder.set_cut_thickness(scaled_kerf)

			# Resolve cost basis cleanly for the entire group (never mix currency & area).
			if opt_input.cost_basis == "valuation":
				group_cost_basis = (
					"valuation"
					if opt_input.sheets and all(s.material_cost is not None and s.material_cost > 0 for s in opt_input.sheets)
					else "area"
				)
			elif opt_input.sheets and all(s.material_cost is not None and s.material_cost > 0 for s in opt_input.sheets):
				group_cost_basis = "valuation"
			else:
				group_cost_basis = "area"

			# Sort sheets deterministically so remnants appear before full raw sheets when preferred
			ordered_sheets = list(opt_input.sheets)
			if c.prefer_existing_remnants:
				ordered_sheets.sort(
					key=lambda s: (0 if s.source_type == "Remnant" else 1, s.fifo_rank, s.width_mm * s.height_mm, s.sheet_id)
				)
			else:
				ordered_sheets.sort(key=lambda s: (s.fifo_rank, s.sheet_id))

			bin_type_to_sheet: dict[int, SheetInput] = {}
			bin_weight_modes: set[str] = set()
			for s in ordered_sheets:
				sw = scale_to_int(s.width_mm, scale, f"sheet {s.sheet_id} width_mm")
				sh = scale_to_int(s.height_mm, scale, f"sheet {s.sheet_id} height_mm")
				tl, tr, tb, tt = s.effective_trims(c.edge_trim_mm)
				stl = scale_to_int(tl, scale, f"sheet {s.sheet_id} trim_left_mm")
				str_ = scale_to_int(tr, scale, f"sheet {s.sheet_id} trim_right_mm")
				stb = scale_to_int(tb, scale, f"sheet {s.sheet_id} trim_bottom_mm")
				stt = scale_to_int(tt, scale, f"sheet {s.sheet_id} trim_top_mm")
				uw, uh = sw - stl - str_, sh - stb - stt
				cost, weight_mode = self._effective_bin_cost(
					s,
					uw,
					uh,
					cost_basis=group_cost_basis,
					prefer_remnants=c.prefer_existing_remnants,
					remnant_preference_weight=opt_input.remnant_preference_weight,
				)
				bin_weight_modes.add(weight_mode)
				kwargs: dict[str, Any] = {"cost": cost, "copies": int(s.available_qty)}
				if stl or str_ or stb or stt:
					kwargs["trims"] = {
						"left_trim": stl,
						"left_trim_type": psg.TrimType.Hard,
						"right_trim": str_,
						"right_trim_type": psg.TrimType.Hard,
						"bottom_trim": stb,
						"bottom_trim_type": psg.TrimType.Hard,
						"top_trim": stt,
						"top_trim_type": psg.TrimType.Hard,
					}
				bin_type_id = builder.add_bin_type(sw, sh, **kwargs)
				bin_type_to_sheet[bin_type_id] = s

			item_type_to_piece: dict[int, PieceInput] = {}
			for p in opt_input.pieces:
				pw = scale_to_int(p.width_mm, scale, f"piece {p.piece_id} width_mm")
				ph = scale_to_int(p.height_mm, scale, f"piece {p.piece_id} height_mm")
				oriented = not p.effective_allow_rotation(c.allow_rotation)
				item_type_id = builder.add_item_type(
					pw,
					ph,
					oriented=oriented,
					copies=int(p.qty),
					copies_min=int(p.qty),
				)
				item_type_to_piece[item_type_id] = p

			instance = builder.build()

			params = psg.OptimizeParameters()
			params.verbosity_level = 0
			params.messages_to_stdout = False
			params.log_to_stderr = False
			params.time_limit = float(c.time_limit_sec)
			if hasattr(psg.OptimizationMode, self._optimization_mode):
				params.optimization_mode = getattr(psg.OptimizationMode, self._optimization_mode)

			output = psg.optimize(instance, params)
			duration = round(time.perf_counter() - t0, 6)

			raw_bundle = {
				"output": output,
				"bin_type_to_sheet": bin_type_to_sheet,
				"item_type_to_piece": item_type_to_piece,
				"scale": scale,
				"objective": objective_name,
				"cut_type": effective_cut_type,
				"cost_basis": group_cost_basis,
				"weight_modes": sorted(bin_weight_modes),
				"solver_version": version,
				"time_limit_sec": float(c.time_limit_sec),
				"output_json": output.to_json(),
			}
			return self.normalize_result(raw_bundle, opt_input, duration_sec=duration)
		except OptimizationInputError:
			raise
		except Exception as exc:
			duration = round(time.perf_counter() - t0, 6)
			return OptimizationResult(
				request_id=opt_input.request_id,
				provider=self.name,
				solver_version=version,
				input_fingerprint=opt_input.input_fingerprint,
				status=OptimizationStatus.EXECUTION_ERROR,
				execution_duration_sec=duration,
				errors=[f"PackingSolver execution error: {type(exc).__name__}: {exc}"],
				approved=False,
			)

	def normalize_result(
		self,
		raw_output: Any,
		opt_input: OptimizationInput,
		*,
		duration_sec: float = 0.0,
	) -> OptimizationResult:
		"""Extract normalized sheet instances, placements, cut trees, remnants, and summary."""
		if not isinstance(raw_output, dict) or "output" not in raw_output:
			raise ProviderExecutionError("PackingSolverProvider.normalize_result expects a solver output bundle.")

		output = raw_output["output"]
		bin_type_to_sheet: dict[int, SheetInput] = raw_output["bin_type_to_sheet"]
		item_type_to_piece: dict[int, PieceInput] = raw_output["item_type_to_piece"]
		scale: int = int(raw_output["scale"])
		objective_name: str = str(raw_output["objective"])
		version: str = str(raw_output.get("solver_version", "unknown"))
		time_limit_sec: float = float(raw_output.get("time_limit_sec", opt_input.constraints.time_limit_sec))
		output_json: dict[str, Any] = raw_output.get("output_json") or output.to_json()

		sol = output.solution
		c = opt_input.constraints
		hit_time_limit = float(output.time) >= time_limit_sec * 0.98

		metadata: dict[str, Any] = {
			"objective": objective_name,
			"cut_type": str(raw_output.get("cut_type") or c.cut_type or "Exact"),
			"cost_basis": str(raw_output.get("cost_basis") or opt_input.cost_basis or "area"),
			"remnant_preference_mode": opt_input.remnant_preference_mode,
			"weight_modes": raw_output.get("weight_modes") or [],
			"geometry_scale": scale,
			"solution_label": str(output.solution_label or ""),
			"is_proven_optimal": bool(output.is_proven_optimal()),
			"is_proven_infeasible": bool(output.is_proven_infeasible),
			"solver_time_sec": round(float(output.time), 6),
			"packingsolver_output": output_json,
		}

		if output.is_proven_infeasible:
			unplaced = _all_unplaced(opt_input.pieces, "PackingSolver proved the instance infeasible.")
			return OptimizationResult(
				request_id=opt_input.request_id,
				provider=self.name,
				solver_version=version,
				input_fingerprint=opt_input.input_fingerprint,
				status=OptimizationStatus.INFEASIBLE,
				execution_duration_sec=duration_sec,
				optimality_status=OptimalityStatus.PROVEN_INFEASIBLE,
				unplaced_pieces=unplaced,
				summary=_compute_summary(
					opt_input=opt_input,
					used_sheets=[],
					placements=[],
					unplaced_pieces=unplaced,
				),
				raw_solver_metadata=metadata,
				approved=False,
			)

		if not sol.feasible() or sol.number_of_bins() == 0:
			status = (
				OptimizationStatus.TIMEOUT_NO_SOLUTION
				if hit_time_limit
				else OptimizationStatus.INFEASIBLE
			)
			reason = (
				f"No feasible solution found within time limit ({time_limit_sec}s)."
				if hit_time_limit
				else "No feasible solution found."
			)
			unplaced = _all_unplaced(opt_input.pieces, reason)
			return OptimizationResult(
				request_id=opt_input.request_id,
				provider=self.name,
				solver_version=version,
				input_fingerprint=opt_input.input_fingerprint,
				status=status,
				execution_duration_sec=duration_sec,
				optimality_status=OptimalityStatus.NOT_APPLICABLE,
				unplaced_pieces=unplaced,
				summary=_compute_summary(
					opt_input=opt_input,
					used_sheets=[],
					placements=[],
					unplaced_pieces=unplaced,
				),
				warnings=[reason],
				raw_solver_metadata=metadata,
				approved=False,
			)

		# Extract solution across ALL used bins, expanding SolutionBin.copies into distinct instances.
		used_sheets: list[UsedSheet] = []
		placements: list[PiecePlacement] = []
		cutting_trees: dict[str, list[CuttingTreeNode]] = {}
		cutting_instructions: list[GuillotineCut] = []
		remaining_rectangles: list[RemainingRectangle] = []
		warnings: list[str] = []

		sheet_copy_counters: Counter[str] = Counter()
		piece_unit_counters: Counter[str] = Counter()
		rect_counter = 0

		for bin_pos in range(sol.number_of_different_bins()):
			sol_bin = sol.bin(bin_pos)
			src_sheet = bin_type_to_sheet[sol_bin.bin_type_id]
			raw_nodes = list(sol_bin.nodes)

			first_orient_str = str(sol_bin.first_cut_orientation).rsplit(".", 1)[-1].lower()
			if first_orient_str not in ("vertical", "horizontal"):
				first_orient_str = "vertical"

			tl, tr, tb, tt = src_sheet.effective_trims(c.edge_trim_mm)
			orig_w = float(src_sheet.width_mm)
			orig_h = float(src_sheet.height_mm)
			usable_x = tl
			usable_y = tb
			usable_w = orig_w - tl - tr
			usable_h = orig_h - tb - tt
			orig_area = _area_m2(orig_w, orig_h)
			usable_area = _area_m2(usable_w, usable_h)
			trim_area = round(max(0.0, orig_area - usable_area), 6)

			# In PackingSolver 0.1.1492:
			# - Without trims, raw_nodes[0] is the root AND holds the stage-1 children.
			# - With trims, raw_nodes[0] has empty children; trim nodes have d == -1 and f == 0;
			#   the usable plate node has d == 0 and f == 0 and holds the stage-1 children.
			trim_node_ids = {i for i, n in enumerate(raw_nodes) if n.f == 0 and n.d == -1}
			usable_node_indices = [i for i, n in enumerate(raw_nodes) if n.f == 0 and n.d == 0]
			usable_node_idx = usable_node_indices[0] if usable_node_indices else 0

			for _copy in range(int(sol_bin.copies)):
				sheet_copy_counters[src_sheet.sheet_id] += 1
				sheet_inst_id = f"{src_sheet.sheet_id}#{sheet_copy_counters[src_sheet.sheet_id]}"

				sheet_placements: list[PiecePlacement] = []
				sheet_remnants_area = 0.0
				sheet_scrap_area = 0.0
				sheet_tree_nodes: list[CuttingTreeNode] = []

				# Build normalized cutting tree nodes for this sheet instance
				for nid, n in enumerate(raw_nodes):
					nx = n.l / scale
					ny = n.b / scale
					nw = (n.r - n.l) / scale
					nh = (n.t - n.b) / scale

					if nid == 0:
						node_kind = "sheet"
						parent_id: int | None = None
						ref_id: str | None = src_sheet.sheet_id
						child_ids = list(n.children)
					elif nid in trim_node_ids:
						node_kind = "trim"
						parent_id = 0
						ref_id = None
						child_ids = []
					elif nid == usable_node_idx and usable_node_idx != 0:
						node_kind = "usable"
						parent_id = 0
						ref_id = sheet_inst_id
						child_ids = list(n.children)
					elif n.item_type_id >= 0:
						node_kind = "piece"
						parent_id = int(n.f)
						pdef = item_type_to_piece[n.item_type_id]
						piece_unit_counters[pdef.piece_id] += 1
						unit_idx = piece_unit_counters[pdef.piece_id]
						placement_id = f"{pdef.piece_id}#{unit_idx}"
						ref_id = placement_id
						child_ids = []

						is_square = abs(pdef.width_mm - pdef.height_mm) <= 1e-6
						rotated = (
							False
							if is_square
							else (abs(nw - pdef.height_mm) <= 1e-6 and abs(nh - pdef.width_mm) <= 1e-6)
						)
						det_uid = (
							pdef.deterministic_unit_ids[unit_idx - 1]
							if 0 < unit_idx <= len(pdef.deterministic_unit_ids)
							else ""
						)
						pl = PiecePlacement(
							placement_id=placement_id,
							piece_id=pdef.piece_id,
							unit_index=unit_idx,
							sheet_instance_id=sheet_inst_id,
							source_sheet_id=src_sheet.sheet_id,
							x_mm=nx,
							y_mm=ny,
							width_mm=nw,
							height_mm=nh,
							original_width_mm=float(pdef.width_mm),
							original_height_mm=float(pdef.height_mm),
							rotated=rotated,
							placement_sequence=len(sheet_placements) + 1,
							cutting_job_row_ref=pdef.cutting_job_row_ref,
							sales_order=pdef.sales_order,
							sales_order_item=pdef.sales_order_item,
							glass_specification=pdef.glass_specification,
							item_code=pdef.item_code,
							cut_wip_item=pdef.cut_wip_item,
							label=pdef.label,
							customer=pdef.customer,
							customer_name=pdef.customer_name,
							operations_summary=pdef.operations_summary or pdef.processing_flags,
							deterministic_piece_uid=det_uid,
						)
						sheet_placements.append(pl)
						placements.append(pl)
					elif n.item_type_id == -2:
						node_kind = "cut"
						parent_id = int(n.f)
						ref_id = None
						child_ids = list(n.children)
					elif n.item_type_id in (-1, -3) and n.d >= 1:
						rect_area = _area_m2(nw, nh)
						is_reusable = (
							nw + 1e-6 >= c.min_remnant_width_mm
							and nh + 1e-6 >= c.min_remnant_height_mm
							and rect_area + 1e-6 >= c.min_remnant_area_m2
						)
						rect_counter += 1
						rect_id = f"REM-{rect_counter:04d}" if is_reusable else f"SCR-{rect_counter:04d}"
						classification = "reusable_remnant" if is_reusable else "scrap"
						node_kind = "remnant" if is_reusable else "scrap"
						parent_id = int(n.f)
						ref_id = rect_id
						child_ids = []
						reason = (
							"Meets minimum remnant width, height, and area thresholds"
							if is_reusable
							else "Below minimum remnant width, height, or area threshold"
						)
						if n.item_type_id == -3:
							reason += " (plate residual)"
						remaining_rectangles.append(
							RemainingRectangle(
								rect_id=rect_id,
								sheet_instance_id=sheet_inst_id,
								source_sheet_id=src_sheet.sheet_id,
								x_mm=nx,
								y_mm=ny,
								width_mm=nw,
								height_mm=nh,
								area_m2=rect_area,
								classification=classification,
								reusable=is_reusable,
								reason=reason,
							)
						)
						if is_reusable:
							sheet_remnants_area += rect_area
						else:
							sheet_scrap_area += rect_area
					else:
						node_kind = "waste"
						parent_id = int(n.f) if n.f >= 0 else None
						ref_id = None
						child_ids = list(n.children)

					sheet_tree_nodes.append(
						CuttingTreeNode(
							node_id=nid,
							parent_node_id=parent_id,
							stage=int(n.d),
							node_kind=node_kind,
							x_mm=nx,
							y_mm=ny,
							width_mm=nw,
							height_mm=nh,
							child_node_ids=child_ids,
							ref_id=ref_id,
						)
					)

				# Extract true guillotine cut sequence from the cut tree via DFS pre-order.
				node_by_id = {tn.node_id: tn for tn in sheet_tree_nodes}
				seq_counter = 0
				dfs_stack = [node_by_id[usable_node_idx]]
				while dfs_stack:
					curr = dfs_stack.pop()
					if not curr.child_node_ids:
						continue
					children = [node_by_id[cid] for cid in curr.child_node_ids]
					child_stage = children[0].stage
					is_vertical = (first_orient_str == "vertical") == (child_stage % 2 == 1)
					orient = "vertical" if is_vertical else "horizontal"
					if is_vertical:
						ordered_children = sorted(children, key=lambda ch: ch.x_mm)
					else:
						ordered_children = sorted(children, key=lambda ch: ch.y_mm)

					# Emit cut instructions for each actual split separating consecutive children,
					# plus any explicit trailing trim cut when the final/only child stops short of
					# the parent's far edge (e.g., saw-kerf residual strip).
					parent_rect = Rect(curr.x_mm, curr.y_mm, curr.width_mm, curr.height_mm)
					child_rects = [Rect(ch.x_mm, ch.y_mm, ch.width_mm, ch.height_mm) for ch in ordered_children]
					for split_idx in range(len(ordered_children) - 1):
						left_ch = ordered_children[split_idx]
						seq_counter += 1
						cut_pos = (
							left_ch.x_mm + left_ch.width_mm
							if is_vertical
							else left_ch.y_mm + left_ch.height_mm
						)
						cutting_instructions.append(
							GuillotineCut(
								sheet_instance_id=sheet_inst_id,
								sequence=seq_counter,
								stage=child_stage,
								orientation=orient,
								position_mm=cut_pos,
								kerf_mm=float(c.kerf_mm),
								parent_node_id=curr.node_id,
								parent_rect=parent_rect,
								child_rects=child_rects,
								child_node_ids=[ch.node_id for ch in ordered_children],
								is_trailing_trim=False,
							)
						)
					last_ch = ordered_children[-1]
					far_end = last_ch.x_mm + last_ch.width_mm if is_vertical else last_ch.y_mm + last_ch.height_mm
					parent_end = curr.x_mm + curr.width_mm if is_vertical else curr.y_mm + curr.height_mm
					if parent_end - far_end > 1e-6:
						seq_counter += 1
						cutting_instructions.append(
							GuillotineCut(
								sheet_instance_id=sheet_inst_id,
								sequence=seq_counter,
								stage=child_stage,
								orientation=orient,
								position_mm=far_end,
								kerf_mm=float(c.kerf_mm),
								parent_node_id=curr.node_id,
								parent_rect=parent_rect,
								child_rects=child_rects,
								child_node_ids=[ch.node_id for ch in ordered_children],
								is_trailing_trim=True,
							)
						)

					# Push children in reverse so DFS visits left-to-right / bottom-to-top in order.
					for ch in reversed(ordered_children):
						if ch.child_node_ids:
							dfs_stack.append(ch)

				cutting_trees[sheet_inst_id] = sheet_tree_nodes

				sheet_piece_area = _safe_float(
					sum(_area_m2(p.original_width_mm, p.original_height_mm) for p in sheet_placements)
				)
				sheet_remnants_area = _safe_float(sheet_remnants_area)
				sheet_scrap_area = _safe_float(sheet_scrap_area)
				raw_kerf_loss = usable_area - sheet_piece_area - sheet_remnants_area - sheet_scrap_area
				sheet_kerf_loss = _safe_float(max(0.0, raw_kerf_loss))
				other_unusable = 0.0
				remaining_area = _safe_float(orig_area - sheet_piece_area)

				used_sheets.append(
					UsedSheet(
						sheet_instance_id=sheet_inst_id,
						source_sheet_id=src_sheet.sheet_id,
						item_code=src_sheet.item_code,
						batch_no=src_sheet.batch_no,
						warehouse=src_sheet.warehouse,
						source_type=src_sheet.source_type,
						original_width_mm=orig_w,
						original_height_mm=orig_h,
						usable_x_mm=usable_x,
						usable_y_mm=usable_y,
						usable_width_mm=usable_w,
						usable_height_mm=usable_h,
						original_area_m2=orig_area,
						usable_area_m2=usable_area,
						used_piece_area_m2=sheet_piece_area,
						reusable_remnant_area_m2=sheet_remnants_area,
						scrap_area_m2=sheet_scrap_area,
						kerf_loss_area_m2=sheet_kerf_loss,
						trim_loss_area_m2=trim_area,
						other_unusable_area_m2=other_unusable,
						remaining_area_m2=remaining_area,
						first_cut_orientation=first_orient_str,
						guillotine_stages_used=int(sol_bin.number_of_stages_real),
						material_cost=src_sheet.material_cost,
						sheet_instance_uid=src_sheet.sheet_instance_uid,
						valuation_source=src_sheet.valuation_source,
						valuation_currency=src_sheet.valuation_currency,
						valuation_is_estimate=bool(src_sheet.valuation_is_estimate),
						cost_basis=str(raw_output.get("cost_basis") or src_sheet.cost_basis or "area"),
					)
				)

		# Reconcile unplaced pieces
		placed_by_id = Counter(p.piece_id for p in placements)
		unplaced_pieces: list[UnplacedPiece] = []
		for p in opt_input.pieces:
			shortfall = max(0, int(p.qty) - placed_by_id.get(p.piece_id, 0))
			if shortfall > 0:
				unplaced_pieces.append(
					UnplacedPiece(
						piece_id=p.piece_id,
						missing_qty=shortfall,
						width_mm=float(p.width_mm),
						height_mm=float(p.height_mm),
						reason="Not placed in solver solution.",
					)
				)

		is_optimal = bool(output.is_proven_optimal())
		optimality_status = (
			OptimalityStatus.PROVEN_OPTIMAL if is_optimal else OptimalityStatus.FEASIBLE_INCUMBENT
		)

		if unplaced_pieces:
			status = OptimizationStatus.VALID_PARTIAL
		elif hit_time_limit and not is_optimal:
			status = OptimizationStatus.TIMEOUT_WITH_INCUMBENT
			warnings.append(
				f"Time limit ({time_limit_sec}s) reached; returning best feasible incumbent (not proven optimal)."
			)
		else:
			status = OptimizationStatus.VALID_COMPLETE

		summary = _compute_summary(
			opt_input=opt_input,
			used_sheets=used_sheets,
			placements=placements,
			unplaced_pieces=unplaced_pieces,
		)

		return OptimizationResult(
			request_id=opt_input.request_id,
			provider=self.name,
			solver_version=version,
			input_fingerprint=opt_input.input_fingerprint,
			status=status,
			execution_duration_sec=duration_sec,
			optimality_status=optimality_status,
			used_sheets=used_sheets,
			placements=placements,
			cutting_trees=cutting_trees,
			cutting_instructions=cutting_instructions,
			remaining_rectangles=remaining_rectangles,
			unplaced_pieces=unplaced_pieces,
			summary=summary,
			warnings=warnings,
			raw_solver_metadata=metadata,
			approved=False,
		)

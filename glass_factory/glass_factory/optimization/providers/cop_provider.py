"""Compatible adapter wrapping existing GlassOptimizer Phase A and COP parser modules.

Does NOT modify existing COP / GlassOptimizer code or JSON contracts.
Explicitly models COP as an external asynchronous / file-based provider.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Mapping
from typing import Any

from glass_factory.glass_factory.optimization.base import OptimizationProvider
from glass_factory.glass_factory.optimization.models import (
	ExecutionMode,
	ExternalRequestPayload,
	OptimalityStatus,
	OptimizationInput,
	OptimizationResult,
	OptimizationStatus,
	OptimizationSummary,
	PiecePlacement,
	ProviderCapabilities,
	ProviderType,
	RemainingRectangle,
	UnplacedPiece,
	UsedSheet,
)


def _area_m2(width_mm: float, height_mm: float) -> float:
	return round((float(width_mm) * float(height_mm)) / 1_000_000.0, 6)


def _format_cop_number(val: float) -> int | float:
	return int(val) if float(val).is_integer() else float(val)


def _build_phase_a_job_json(opt_input: OptimizationInput) -> dict[str, Any]:
	"""Build an exact GlassOptimizer Phase A job.json payload preserving snake_case keys."""
	return {
		"cutting_job": opt_input.job_reference,
		"material": f"{opt_input.material.normalized_glass_type}-"
		f"{_format_cop_number(opt_input.material.thickness_mm)}MM",
		"kerf_mm": _format_cop_number(opt_input.constraints.kerf_mm),
		"stock_sheets": [
			{
				"sheet_id": s.sheet_id,
				"length_mm": _format_cop_number(s.width_mm),
				"width_mm": _format_cop_number(s.height_mm),
				"qty": int(s.available_qty),
			}
			for s in opt_input.sheets
		],
		"pieces": [
			{
				"piece_id": p.piece_id,
				"item_code": p.item_code,
				"length_mm": _format_cop_number(p.width_mm),
				"width_mm": _format_cop_number(p.height_mm),
				"qty": int(p.qty),
				"process": p.processing_flags,
			}
			for p in opt_input.pieces
		],
	}


class COPProvider(OptimizationProvider):
	"""External async/file-based adapter for COP and GlassOptimizer Phase A.

	Important:
	- Legacy Cutting Job COP methods (generate_cop_files / process_result) remain
	  dormant in Phase 0 and are NOT falsely advertised as operational.
	- Phase A file-based job.json export and result.json import remain preserved.
	"""

	name = ProviderType.COP.value

	def __init__(self, *, enable_cop: bool | None = None) -> None:
		self._enable_cop = enable_cop

	def _is_enabled(self) -> bool:
		if self._enable_cop is not None:
			return bool(self._enable_cop)
		try:
			import frappe  # type: ignore[import-not-found]
		except ImportError:
			return False
		if not getattr(frappe, "db", None) or not frappe.db.exists("DocType", "Glass Factory Settings"):
			return False
		return bool(frappe.db.get_single_value("Glass Factory Settings", "enable_cop"))

	def get_capabilities(self) -> ProviderCapabilities:
		return ProviderCapabilities(
			provider_name=self.name,
			execution_mode=ExecutionMode.EXTERNAL_ASYNC,
			rectangular_cutting=True,
			guillotine_cutting=True,
			supported_guillotine_stages=(),
			rotation=True,
			per_piece_rotation=False,
			kerf=True,
			edge_trimming=False,
			multiple_sheet_sizes=True,
			existing_remnants=True,
			reusable_leftover_rectangles=True,
			cut_tree_and_sequence=False,
			external_async_or_file_based=True,
			optimality_proof=False,
			notes=(
				"External file-based provider wrapping GlassOptimizer Phase A (job.json / result.json) "
				"and cop_parser tabular outputs. Does not produce a guillotine cut tree; "
				"direct COP execution methods remain dormant."
			),
		)

	def is_available(self) -> tuple[bool, str]:
		if not self._is_enabled():
			return (
				False,
				"COP / Optimizer integration is disabled (enable_cop = 0 in Glass Factory Settings).",
			)
		return True, ""

	def validate_input(self, opt_input: OptimizationInput) -> list[str]:
		errors: list[str] = []
		if not opt_input.sheets:
			errors.append("COP export requires at least one compatible source sheet.")
		if not opt_input.pieces:
			errors.append("COP export requires at least one required piece.")
		if opt_input.constraints.kerf_mm < 0:
			errors.append("kerf_mm must be greater than or equal to zero.")
		for idx, p in enumerate(opt_input.pieces, start=1):
			if not p.item_code:
				errors.append(f"Piece row {idx} ({p.piece_id}): item_code is required for GlassOptimizer job.json.")
		return errors

	def optimize(self, opt_input: OptimizationInput) -> OptimizationResult:
		"""Build an external async export request without pretending to execute COP synchronously."""
		t0 = time.perf_counter()
		available, reason = self.is_available()
		if not available:
			return OptimizationResult(
				request_id=opt_input.request_id,
				provider=self.name,
				solver_version="cop-phase-a-adapter",
				input_fingerprint=opt_input.input_fingerprint,
				status=OptimizationStatus.PROVIDER_UNAVAILABLE,
				execution_duration_sec=round(time.perf_counter() - t0, 6),
				errors=[reason],
				approved=False,
			)

		errors = self.validate_input(opt_input)
		if errors:
			return OptimizationResult(
				request_id=opt_input.request_id,
				provider=self.name,
				solver_version="cop-phase-a-adapter",
				input_fingerprint=opt_input.input_fingerprint,
				status=OptimizationStatus.INVALID_OUTPUT,
				execution_duration_sec=round(time.perf_counter() - t0, 6),
				errors=errors,
				approved=False,
			)

		job_json = _build_phase_a_job_json(opt_input)
		return OptimizationResult(
			request_id=opt_input.request_id,
			provider=self.name,
			solver_version="cop-phase-a-adapter",
			input_fingerprint=opt_input.input_fingerprint,
			status=OptimizationStatus.AWAITING_EXTERNAL_RESULT,
			execution_duration_sec=round(time.perf_counter() - t0, 6),
			optimality_status=OptimalityStatus.NOT_APPLICABLE,
			summary=OptimizationSummary(
				total_required_pieces=opt_input.total_required_pieces,
				total_placed_pieces=0,
				total_unplaced_pieces=opt_input.total_required_pieces,
			),
			external_request=ExternalRequestPayload(
				action="export_and_import_result",
				contract_type="glass_optimizer_phase_a_job_json",
				payload=job_json,
				instructions=(
					"Export job.json, execute the external GlassOptimizer / COP tool offline, "
					"then import result.json via OptimizationService.import_external_result() "
					"or the existing Glass Optimizer import button."
				),
			),
			warnings=[
				"COP is an external file-based provider. Awaiting imported result.json; "
				"legacy direct COP generation/processing remains dormant."
			],
			approved=False,
		)

	def normalize_result(
		self,
		raw_output: Any,
		opt_input: OptimizationInput,
		*,
		duration_sec: float = 0.0,
	) -> OptimizationResult:
		"""Normalize either Phase A result.json OR cop_parser tabular output dicts."""
		if not isinstance(raw_output, Mapping):
			return OptimizationResult(
				request_id=opt_input.request_id,
				provider=self.name,
				solver_version="cop-phase-a-adapter",
				input_fingerprint=opt_input.input_fingerprint,
				status=OptimizationStatus.INVALID_OUTPUT,
				execution_duration_sec=duration_sec,
				errors=["COP raw_output must be a mapping."],
				approved=False,
			)

		if "sheets" in raw_output and "used_sheets" not in raw_output:
			return self._normalize_tabular(raw_output, opt_input, duration_sec=duration_sec)
		return self._normalize_phase_a(raw_output, opt_input, duration_sec=duration_sec)

	def _normalize_phase_a(
		self,
		raw: Mapping[str, Any],
		opt_input: OptimizationInput,
		*,
		duration_sec: float,
	) -> OptimizationResult:
		warnings: list[str] = []
		errors: list[str] = []

		if raw.get("cutting_job") and raw.get("cutting_job") != opt_input.job_reference:
			errors.append(
				f"COP result cutting_job {raw.get('cutting_job')!r} does not match "
				f"{opt_input.job_reference!r}."
			)
		if (str(raw.get("status") or "")).lower() != "completed":
			errors.append(f"COP result status must be 'completed', got {raw.get('status')!r}.")

		if errors:
			return OptimizationResult(
				request_id=opt_input.request_id,
				provider=self.name,
				solver_version="cop-phase-a-adapter",
				input_fingerprint=opt_input.input_fingerprint,
				status=OptimizationStatus.INVALID_OUTPUT,
				execution_duration_sec=duration_sec,
				errors=errors,
				raw_solver_metadata={"contract": "phase_a_result_json", "raw": dict(raw)},
				approved=False,
			)

		sheet_map = {s.sheet_id: s for s in opt_input.sheets}
		piece_map = {p.piece_id: p for p in opt_input.pieces}

		used_sheets: list[UsedSheet] = []
		sheet_instances_by_source: dict[str, list[UsedSheet]] = {}
		for row in raw.get("used_sheets") or []:
			sid = str(row.get("sheet_id") or "")
			qty = int(row.get("used_qty") or 0)
			src = sheet_map.get(sid)
			if not src or qty <= 0:
				continue
			tl, tr, tb, tt = src.effective_trims(opt_input.constraints.edge_trim_mm)
			orig_area = _area_m2(src.width_mm, src.height_mm)
			uw = src.width_mm - tl - tr
			uh = src.height_mm - tb - tt
			usable_area = _area_m2(uw, uh)
			trim_area = round(max(0.0, orig_area - usable_area), 6)
			for copy_idx in range(1, qty + 1):
				us = UsedSheet(
					sheet_instance_id=f"{sid}#{copy_idx}",
					source_sheet_id=sid,
					item_code=src.item_code,
					batch_no=src.batch_no,
					warehouse=src.warehouse,
					source_type=src.source_type,
					original_width_mm=float(src.width_mm),
					original_height_mm=float(src.height_mm),
					usable_x_mm=tl,
					usable_y_mm=tb,
					usable_width_mm=uw,
					usable_height_mm=uh,
					original_area_m2=orig_area,
					usable_area_m2=usable_area,
					trim_loss_area_m2=trim_area,
				)
				used_sheets.append(us)
				sheet_instances_by_source.setdefault(sid, []).append(us)

		placements: list[PiecePlacement] = []
		piece_unit_counters: Counter[str] = Counter()
		for row in raw.get("placed_pieces") or []:
			pid = str(row.get("piece_id") or "")
			pdef = piece_map.get(pid)
			qty = int(row.get("qty") or 0)
			src_sid = str(row.get("source_sheet_id") or "")
			inst_list = sheet_instances_by_source.get(src_sid) or []
			inst = inst_list[0] if inst_list else None
			if not pdef or qty <= 0 or not inst:
				continue
			placed_w = float(row.get("length_mm") or pdef.width_mm)
			placed_h = float(row.get("width_mm") or pdef.height_mm)
			is_rot = (
				abs(pdef.width_mm - pdef.height_mm) > 1e-6
				and abs(placed_w - pdef.height_mm) <= 1e-6
				and abs(placed_h - pdef.width_mm) <= 1e-6
			)
			for _ in range(qty):
				piece_unit_counters[pid] += 1
				u = piece_unit_counters[pid]
				placements.append(
					PiecePlacement(
						placement_id=f"{pid}#{u}",
						piece_id=pid,
						unit_index=u,
						sheet_instance_id=inst.sheet_instance_id,
						source_sheet_id=src_sid,
						x_mm=None,
						y_mm=None,
						width_mm=placed_w,
						height_mm=placed_h,
						original_width_mm=float(pdef.width_mm),
						original_height_mm=float(pdef.height_mm),
						rotated=is_rot,
						cutting_job_row_ref=pdef.cutting_job_row_ref,
						sales_order=pdef.sales_order,
						sales_order_item=pdef.sales_order_item,
						glass_specification=pdef.glass_specification,
						item_code=str(row.get("item_code") or pdef.item_code),
						cut_wip_item=pdef.cut_wip_item,
						label=pdef.label,
					)
				)
				inst.used_piece_area_m2 = round(
					inst.used_piece_area_m2 + _area_m2(pdef.width_mm, pdef.height_mm), 6
				)

		remaining_rects: list[RemainingRectangle] = []
		rect_idx = 0
		c = opt_input.constraints
		for row in raw.get("remnants") or []:
			src_sid = str(row.get("source_sheet_id") or "")
			inst_list = sheet_instances_by_source.get(src_sid) or []
			inst = inst_list[0] if inst_list else None
			rw = float(row.get("length_mm") or 0)
			rh = float(row.get("width_mm") or 0)
			qty = int(row.get("qty") or 0)
			if not inst or rw <= 0 or rh <= 0 or qty <= 0:
				continue
			r_area = _area_m2(rw, rh)
			is_reusable = (
				rw + 1e-6 >= c.min_remnant_width_mm
				and rh + 1e-6 >= c.min_remnant_height_mm
				and r_area + 1e-6 >= c.min_remnant_area_m2
			)
			for _ in range(qty):
				rect_idx += 1
				remaining_rects.append(
					RemainingRectangle(
						rect_id=f"COP-REM-{rect_idx:04d}" if is_reusable else f"COP-SCR-{rect_idx:04d}",
						sheet_instance_id=inst.sheet_instance_id,
						source_sheet_id=src_sid,
						x_mm=None,
						y_mm=None,
						width_mm=rw,
						height_mm=rh,
						area_m2=r_area,
						classification="reusable_remnant" if is_reusable else "scrap",
						reusable=is_reusable,
						reason="Imported from Phase A result.json (no coordinates provided).",
					)
				)
				if is_reusable:
					inst.reusable_remnant_area_m2 = round(inst.reusable_remnant_area_m2 + r_area, 6)
				else:
					inst.scrap_area_m2 = round(inst.scrap_area_m2 + r_area, 6)

		# Reconcile reported waste_area_m2 across sheets cleanly as other_unusable_area_m2
		reported_waste = float(raw.get("waste_area_m2") or 0.0)
		for us in used_sheets:
			unexplained = max(
				0.0,
				round(
					us.usable_area_m2
					- us.used_piece_area_m2
					- us.reusable_remnant_area_m2
					- us.scrap_area_m2,
					6,
				),
			)
			us.other_unusable_area_m2 = unexplained
			us.remaining_area_m2 = round(max(0.0, us.original_area_m2 - us.used_piece_area_m2), 6)

		total_source = round(sum(s.original_area_m2 for s in used_sheets), 6)
		total_usable = round(sum(s.usable_area_m2 for s in used_sheets), 6)
		total_pieces = round(sum(s.used_piece_area_m2 for s in used_sheets), 6)
		total_remnant = round(sum(s.reusable_remnant_area_m2 for s in used_sheets), 6)
		total_scrap = round(sum(s.scrap_area_m2 for s in used_sheets), 6)
		total_trim = round(sum(s.trim_loss_area_m2 for s in used_sheets), 6)
		total_other = round(sum(s.other_unusable_area_m2 for s in used_sheets), 6)
		total_losses = round(total_trim + total_other, 6)
		total_waste = round(total_scrap + total_losses, 6)

		if reported_waste > 0 and abs(reported_waste - total_waste) > 1e-3:
			warnings.append(
				f"COP reported waste_area_m2 ({reported_waste:.4f}) differs from derived "
				f"unusable area ({total_waste:.4f})."
			)
		warnings.append(
			"Phase A result.json contains no placement coordinates or guillotine cutting tree; "
			"not marked shop_floor_ready."
		)

		placed_counts = Counter(p.piece_id for p in placements)
		unplaced = [
			UnplacedPiece(
				piece_id=p.piece_id,
				missing_qty=max(0, p.qty - placed_counts.get(p.piece_id, 0)),
				width_mm=float(p.width_mm),
				height_mm=float(p.height_mm),
				reason="Not present in COP result.json.",
			)
			for p in opt_input.pieces
			if placed_counts.get(p.piece_id, 0) < p.qty
		]

		summary = OptimizationSummary(
			total_required_pieces=opt_input.total_required_pieces,
			total_placed_pieces=len(placements),
			total_unplaced_pieces=sum(u.missing_qty for u in unplaced),
			sheets_consumed=len(used_sheets),
			total_source_area_m2=total_source,
			total_usable_area_m2=total_usable,
			total_useful_piece_area_m2=total_pieces,
			total_reusable_remnant_area_m2=total_remnant,
			total_scrap_area_m2=total_scrap,
			total_kerf_loss_area_m2=0.0,
			total_trim_loss_area_m2=total_trim,
			total_other_unusable_area_m2=total_other,
			total_cutting_losses_area_m2=total_losses,
			total_waste_area_m2=total_waste,
			production_yield_percent=round((total_pieces / total_source) * 100.0, 4) if total_source else 0.0,
			material_utilization_percent=round(((total_pieces + total_remnant) / total_source) * 100.0, 4)
			if total_source
			else 0.0,
			waste_percent=round((total_waste / total_source) * 100.0, 4) if total_source else 0.0,
		)

		return OptimizationResult(
			request_id=opt_input.request_id,
			provider=self.name,
			solver_version="cop-phase-a-adapter",
			input_fingerprint=opt_input.input_fingerprint,
			status=OptimizationStatus.VALID_PARTIAL if unplaced else OptimizationStatus.VALID_COMPLETE,
			execution_duration_sec=duration_sec,
			optimality_status=OptimalityStatus.NOT_APPLICABLE,
			used_sheets=used_sheets,
			placements=placements,
			remaining_rectangles=remaining_rects,
			unplaced_pieces=unplaced,
			summary=summary,
			warnings=warnings,
			raw_solver_metadata={"contract": "phase_a_result_json", "raw": dict(raw)},
			approved=False,
		)

	def _normalize_tabular(
		self,
		raw: Mapping[str, Any],
		opt_input: OptimizationInput,
		*,
		duration_sec: float,
	) -> OptimizationResult:
		"""Normalize cop_parser.parse_tabular_files() coordinate outputs (no cut tree)."""
		sheets_raw = list(raw.get("sheets") or [])
		default_src = opt_input.sheets[0] if opt_input.sheets else None
		if not default_src:
			return OptimizationResult(
				request_id=opt_input.request_id,
				provider=self.name,
				solver_version="cop-tabular-adapter",
				input_fingerprint=opt_input.input_fingerprint,
				status=OptimizationStatus.INVALID_OUTPUT,
				execution_duration_sec=duration_sec,
				errors=["No compatible source sheets available to map COP tabular output."],
				approved=False,
			)

		used_sheets: list[UsedSheet] = []
		placements: list[PiecePlacement] = []
		piece_unit_counters: Counter[str] = Counter()
		pieces_by_so_item = {p.sales_order_item: p for p in opt_input.pieces if p.sales_order_item}
		pieces_by_dim: dict[tuple[int, int], list] = {}
		for p in opt_input.pieces:
			pieces_by_dim.setdefault((round(p.width_mm), round(p.height_mm)), []).append(p)
			if round(p.width_mm) != round(p.height_mm):
				pieces_by_dim.setdefault((round(p.height_mm), round(p.width_mm)), []).append(p)

		tl, tr, tb, tt = default_src.effective_trims(opt_input.constraints.edge_trim_mm)
		orig_area = _area_m2(default_src.width_mm, default_src.height_mm)
		uw = default_src.width_mm - tl - tr
		uh = default_src.height_mm - tb - tt
		usable_area = _area_m2(uw, uh)
		trim_area = round(max(0.0, orig_area - usable_area), 6)

		for s_entry in sheets_raw:
			idx = int(s_entry.get("index") or len(used_sheets) + 1)
			inst_id = f"{default_src.sheet_id}#{idx}"
			us = UsedSheet(
				sheet_instance_id=inst_id,
				source_sheet_id=default_src.sheet_id,
				item_code=default_src.item_code,
				batch_no=default_src.batch_no,
				warehouse=default_src.warehouse,
				source_type=default_src.source_type,
				original_width_mm=float(default_src.width_mm),
				original_height_mm=float(default_src.height_mm),
				usable_x_mm=tl,
				usable_y_mm=tb,
				usable_width_mm=uw,
				usable_height_mm=uh,
				original_area_m2=orig_area,
				usable_area_m2=usable_area,
				trim_loss_area_m2=trim_area,
			)
			for p_row in s_entry.get("pieces") or []:
				pw = float(p_row.get("length") or 0)
				ph = float(p_row.get("width") or 0)
				px = float(p_row.get("x") or 0)
				py = float(p_row.get("y") or 0)
				rot = bool(p_row.get("rotated", False))
				so_item = str(p_row.get("sales_order_item_idx") or "")
				matched = pieces_by_so_item.get(so_item)
				if matched is None:
					candidates = pieces_by_dim.get((round(pw), round(ph)), [])
					matched = next(
						(c for c in candidates if piece_unit_counters.get(c.piece_id, 0) < c.qty),
						candidates[0] if candidates else None,
					)
				if matched is None:
					continue
				piece_unit_counters[matched.piece_id] += 1
				u = piece_unit_counters[matched.piece_id]
				placements.append(
					PiecePlacement(
						placement_id=f"{matched.piece_id}#{u}",
						piece_id=matched.piece_id,
						unit_index=u,
						sheet_instance_id=inst_id,
						source_sheet_id=default_src.sheet_id,
						x_mm=px,
						y_mm=py,
						width_mm=pw,
						height_mm=ph,
						original_width_mm=float(matched.width_mm),
						original_height_mm=float(matched.height_mm),
						rotated=rot,
						cutting_job_row_ref=matched.cutting_job_row_ref,
						sales_order=matched.sales_order,
						sales_order_item=matched.sales_order_item,
						glass_specification=matched.glass_specification,
						item_code=matched.item_code,
						cut_wip_item=matched.cut_wip_item,
						label=str(p_row.get("label") or matched.label),
					)
				)
				us.used_piece_area_m2 = round(
					us.used_piece_area_m2 + _area_m2(matched.width_mm, matched.height_mm), 6
				)
			us.other_unusable_area_m2 = round(max(0.0, us.usable_area_m2 - us.used_piece_area_m2), 6)
			us.remaining_area_m2 = round(max(0.0, us.original_area_m2 - us.used_piece_area_m2), 6)
			used_sheets.append(us)

		unplaced = [
			UnplacedPiece(
				piece_id=p.piece_id,
				missing_qty=max(0, p.qty - piece_unit_counters.get(p.piece_id, 0)),
				width_mm=float(p.width_mm),
				height_mm=float(p.height_mm),
				reason="Not present in COP tabular output.",
			)
			for p in opt_input.pieces
			if piece_unit_counters.get(p.piece_id, 0) < p.qty
		]

		total_source = round(sum(s.original_area_m2 for s in used_sheets), 6)
		total_usable = round(sum(s.usable_area_m2 for s in used_sheets), 6)
		total_pieces = round(sum(s.used_piece_area_m2 for s in used_sheets), 6)
		total_trim = round(sum(s.trim_loss_area_m2 for s in used_sheets), 6)
		total_other = round(sum(s.other_unusable_area_m2 for s in used_sheets), 6)
		total_losses = round(total_trim + total_other, 6)

		summary = OptimizationSummary(
			total_required_pieces=opt_input.total_required_pieces,
			total_placed_pieces=len(placements),
			total_unplaced_pieces=sum(u.missing_qty for u in unplaced),
			sheets_consumed=len(used_sheets),
			total_source_area_m2=total_source,
			total_usable_area_m2=total_usable,
			total_useful_piece_area_m2=total_pieces,
			total_reusable_remnant_area_m2=0.0,
			total_scrap_area_m2=0.0,
			total_kerf_loss_area_m2=0.0,
			total_trim_loss_area_m2=total_trim,
			total_other_unusable_area_m2=total_other,
			total_cutting_losses_area_m2=total_losses,
			total_waste_area_m2=total_losses,
			production_yield_percent=round((total_pieces / total_source) * 100.0, 4) if total_source else 0.0,
			material_utilization_percent=round((total_pieces / total_source) * 100.0, 4) if total_source else 0.0,
			waste_percent=round((total_losses / total_source) * 100.0, 4) if total_source else 0.0,
		)

		return OptimizationResult(
			request_id=opt_input.request_id,
			provider=self.name,
			solver_version="cop-tabular-adapter",
			input_fingerprint=opt_input.input_fingerprint,
			status=OptimizationStatus.VALID_PARTIAL if unplaced else OptimizationStatus.VALID_COMPLETE,
			execution_duration_sec=duration_sec,
			optimality_status=OptimalityStatus.NOT_APPLICABLE,
			used_sheets=used_sheets,
			placements=placements,
			unplaced_pieces=unplaced,
			summary=summary,
			warnings=[
				"COP tabular output contains coordinates without a guillotine cutting tree; "
				"not marked shop_floor_ready."
			],
			raw_solver_metadata={"contract": "cop_tabular", "sheet_count": len(sheets_raw)},
			approved=False,
		)

"""Manual optimization provider (preserves existing Phase 0 manual workflow)."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from glass_factory.glass_factory.optimization.base import OptimizationProvider
from glass_factory.glass_factory.optimization.models import (
	ExecutionMode,
	OptimalityStatus,
	OptimizationInput,
	OptimizationResult,
	OptimizationStatus,
	OptimizationSummary,
	PiecePlacement,
	ProviderCapabilities,
	ProviderType,
	UsedSheet,
)


class ManualProvider(OptimizationProvider):
	"""No-op provider for manual shop-floor cutting plans."""

	name = ProviderType.MANUAL.value

	def get_capabilities(self) -> ProviderCapabilities:
		return ProviderCapabilities(
			provider_name=self.name,
			execution_mode=ExecutionMode.MANUAL,
			rectangular_cutting=True,
			guillotine_cutting=False,
			supported_guillotine_stages=(),
			rotation=True,
			per_piece_rotation=False,
			kerf=False,
			edge_trimming=False,
			multiple_sheet_sizes=True,
			existing_remnants=True,
			reusable_leftover_rectangles=False,
			cut_tree_and_sequence=False,
			external_async_or_file_based=False,
			optimality_proof=False,
			notes="Preserves Phase 0 manual cutting workflow. Planner enters source sheets, remnants, and scrap manually.",
		)

	def is_available(self) -> tuple[bool, str]:
		return True, ""

	def validate_input(self, opt_input: OptimizationInput) -> list[str]:
		errors: list[str] = []
		if not opt_input.pieces:
			errors.append("Manual cutting plan requires at least one piece.")
		return errors

	def optimize(self, opt_input: OptimizationInput) -> OptimizationResult:
		t0 = time.perf_counter()
		summary = OptimizationSummary(
			total_required_pieces=opt_input.total_required_pieces,
			total_placed_pieces=0,
			total_unplaced_pieces=opt_input.total_required_pieces,
		)
		return OptimizationResult(
			request_id=opt_input.request_id,
			provider=self.name,
			solver_version="manual-phase0",
			input_fingerprint=opt_input.input_fingerprint,
			status=OptimizationStatus.MANUAL_REQUIRED,
			execution_duration_sec=round(time.perf_counter() - t0, 6),
			optimality_status=OptimalityStatus.NOT_APPLICABLE,
			summary=summary,
			warnings=[
				"Manual provider selected. Assign source sheets, remnants, and scrap manually on the Cutting Job."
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
		"""Normalize an optional manual cutting entry mapping without inventing coordinates."""
		if not isinstance(raw_output, Mapping):
			return OptimizationResult(
				request_id=opt_input.request_id,
				provider=self.name,
				solver_version="manual-phase0",
				input_fingerprint=opt_input.input_fingerprint,
				status=OptimizationStatus.INVALID_OUTPUT,
				execution_duration_sec=duration_sec,
				errors=["Manual result normalization expects a dict payload."],
				approved=False,
			)

		sheet_map = {s.sheet_id: s for s in opt_input.sheets}
		piece_map = {p.piece_id: p for p in opt_input.pieces}

		used_sheets: list[UsedSheet] = []
		for row in raw_output.get("used_sheets") or []:
			sid = str(row.get("sheet_id") or "")
			src = sheet_map.get(sid)
			qty = int(row.get("used_qty") or 0)
			if not src or qty <= 0:
				continue
			tl, tr, tb, tt = src.effective_trims(opt_input.constraints.edge_trim_mm)
			orig_area = (src.width_mm * src.height_mm) / 1_000_000.0
			usable_w = src.width_mm - tl - tr
			usable_h = src.height_mm - tb - tt
			usable_area = (usable_w * usable_h) / 1_000_000.0
			for copy_idx in range(1, qty + 1):
				used_sheets.append(
					UsedSheet(
						sheet_instance_id=f"{sid}#{copy_idx}",
						source_sheet_id=sid,
						item_code=src.item_code,
						batch_no=src.batch_no,
						warehouse=src.warehouse,
						source_type=src.source_type,
						original_width_mm=src.width_mm,
						original_height_mm=src.height_mm,
						usable_x_mm=tl,
						usable_y_mm=tb,
						usable_width_mm=usable_w,
						usable_height_mm=usable_h,
						original_area_m2=round(orig_area, 6),
						usable_area_m2=round(usable_area, 6),
						trim_loss_area_m2=round(orig_area - usable_area, 6),
						other_unusable_area_m2=round(usable_area, 6),
						remaining_area_m2=round(usable_area, 6),
					)
				)

		placements: list[PiecePlacement] = []
		unit_counters: dict[str, int] = {}
		for row in raw_output.get("placed_pieces") or []:
			pid = str(row.get("piece_id") or "")
			pdef = piece_map.get(pid)
			if not pdef:
				continue
			qty = int(row.get("qty") or 0)
			src_sid = str(row.get("source_sheet_id") or "")
			inst_id = f"{src_sid}#1" if src_sid else ""
			for _ in range(qty):
				unit_counters[pid] = unit_counters.get(pid, 0) + 1
				u = unit_counters[pid]
				placements.append(
					PiecePlacement(
						placement_id=f"{pid}#{u}",
						piece_id=pid,
						unit_index=u,
						sheet_instance_id=inst_id,
						source_sheet_id=src_sid,
						x_mm=None,
						y_mm=None,
						width_mm=pdef.width_mm,
						height_mm=pdef.height_mm,
						original_width_mm=pdef.width_mm,
						original_height_mm=pdef.height_mm,
						rotated=False,
						cutting_job_row_ref=pdef.cutting_job_row_ref,
						sales_order=pdef.sales_order,
						sales_order_item=pdef.sales_order_item,
						glass_specification=pdef.glass_specification,
						item_code=pdef.item_code,
						cut_wip_item=pdef.cut_wip_item,
						label=pdef.label,
					)
				)

		return OptimizationResult(
			request_id=opt_input.request_id,
			provider=self.name,
			solver_version="manual-phase0",
			input_fingerprint=opt_input.input_fingerprint,
			status=OptimizationStatus.VALID_PARTIAL if placements else OptimizationStatus.MANUAL_REQUIRED,
			execution_duration_sec=duration_sec,
			optimality_status=OptimalityStatus.NOT_APPLICABLE,
			used_sheets=used_sheets,
			placements=placements,
			warnings=["Manual entry contains no coordinates or guillotine cutting tree."],
			approved=False,
		)

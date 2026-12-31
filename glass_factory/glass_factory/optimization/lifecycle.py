"""OPT-2 Cutting Plan lifecycle: fingerprinting, comparison, approval, atomic apply, clear, and guards.

Strictly preserves existing Manual, COP, and Repack #1 contracts without modifying
protected posting/valuation modules or creating any stock or financial entries.

Concurrency & soft-allocation note:
- Soft allocations are application-level records on ``Glass Cutting Plan Allocation``
  and are NOT ERPNext ``Stock Reservation Entry`` documents.
- Competing approve/apply/clear calls acquire row locks in deterministic order:
  first the target ``Cutting Job``, then competing active ``Glass Cutting Plan`` rows
  ordered by name / ``(item_code, warehouse, batch_no)`` resource key.
- Because soft allocations do not block external Stock Entries created outside Glass Factory,
  live stock availability is always rechecked inside the transaction on Approve and Apply
  (and again at Repack #1 submission by ERPNext itself).
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from glass_factory.glass_factory.optimization.exceptions import (
	OptimizationConflictError,
	OptimizationInputError,
	OptimizationPermissionError,
	OptimizationStaleError,
	StockLookupError,
)
from glass_factory.glass_factory.optimization.models import (
	ApplyPreview,
	ApplyRowChange,
	ClearPreview,
	CuttingConstraints,
	CuttingTreeNode,
	GuillotineCut,
	MaterialSpec,
	OptimizationInput,
	OptimizationResult,
	OptimizationStatus,
	OptimizationSummary,
	PieceInput,
	PiecePlacement,
	PlanComparison,
	PlanStatus,
	Rect,
	RemainingRectangle,
	SheetInput,
	UnplacedPiece,
	UsedSheet,
)
from glass_factory.glass_factory.optimization.stock_selector import (
	StockBackend,
	require_saved_draft_job,
	validate_selected_sources,
)
from glass_factory.glass_factory.optimization.validator import validate_multi_group_results

SERVER_MANAGED_CJ_FIELDS = (
	"optimization_provider",
	"current_optimization_run",
	"active_cutting_plan",
	"applied_cutting_plan",
	"applied_plan_revision",
	"cutting_plan_status",
	"cutting_plan_fingerprint",
	"applied_rows_digest",
	"gf_reconciled_sources_snapshot_json",
	"cutting_plan_yield_pct",
	"cutting_plan_utilization_pct",
)

SERVER_MANAGED_SOURCE_ROW_FIELDS = (
	"gf_generated_by_plan",
	"gf_plan_row_digest",
	"gf_source_ownership",
	"gf_original_row_snapshot",
)

MANUAL_ROW_SNAPSHOT_FIELDS = (
	"name",
	"idx",
	"item_code",
	"source_role",
	"warehouse",
	"batch_no",
	"length_mm",
	"width_mm",
	"qty_consumed",
	"remnant_item",
	"remnant_length_mm",
	"remnant_width_mm",
	"remnant_qty",
	"calculated_waste_area_m2",
	"scrap_qty",
)

ACTION_LABELS = {
	"reuse_existing": "Reuse existing source",
	"adopt_manual": "Adopt matching manual source",
	"add_new": "Add new source",
	"replace_generated": "Replace previous optimizer-generated source",
	"replace_manual": "Explicitly replace eligible manual source",
	"preserve_manual": "Preserve manual information",
	"block_conflict": "Block due to unresolved conflict",
}


def _get(obj: Any, key: str, default: Any = None) -> Any:
	if isinstance(obj, Mapping):
		return obj.get(key, default)
	if hasattr(obj, "get") and callable(obj.get):
		val = obj.get(key)
		return default if val is None else val
	return getattr(obj, key, default)


def _set(obj: Any, key: str, value: Any) -> None:
	if isinstance(obj, dict):
		obj[key] = value
	elif hasattr(obj, "set") and callable(obj.set):
		obj.set(key, value)
	else:
		setattr(obj, key, value)


def _canonical_json(data: Any) -> str:
	return json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)


def _sha256(data: Any) -> str:
	return hashlib.sha256(_canonical_json(data).encode("utf-8")).hexdigest()


def _to_float(val: Any, default: float = 0.0) -> float:
	if val in (None, "") or isinstance(val, bool):
		return default
	try:
		return float(val)
	except (TypeError, ValueError):
		return default


def _is_whole_mm(value: float) -> bool:
	try:
		dec = Decimal(str(value))
	except (InvalidOperation, ValueError, TypeError):
		return False
	return dec.is_finite() and dec == dec.to_integral_value()


def compute_source_row_digest(row: Any) -> str:
	"""Digest the meaningful fields of a ``Cutting Job Source Sheet`` row."""
	payload = {
		"item_code": str(_get(row, "item_code") or "").strip(),
		"source_role": str(_get(row, "source_role") or "").strip(),
		"warehouse": str(_get(row, "warehouse") or "").strip(),
		"batch_no": str(_get(row, "batch_no") or "").strip(),
		"length_mm": round(_to_float(_get(row, "length_mm")), 3),
		"width_mm": round(_to_float(_get(row, "width_mm")), 3),
		"qty_consumed": round(_to_float(_get(row, "qty_consumed")), 6),
	}
	return _sha256(payload)


def compute_job_demand_fingerprint(
	cutting_job: Any,
	*,
	selected_sources: Sequence[Mapping[str, Any]] | None = None,
	provider: str = "",
	constraints: CuttingConstraints | Mapping[str, Any] | None = None,
) -> str:
	"""Canonical fingerprint of job demand, selected candidates, provider, and constraints.

	Deliberately excludes comments, timestamps, remarks, and generated output rows so
	applying a plan does NOT make its own demand fingerprint stale.
	"""
	pieces_payload = []
	for idx, p in enumerate(_get(cutting_job, "pieces") or [], start=1):
		pieces_payload.append(
			{
				"row_ref": str(_get(p, "name") or f"ROW-{idx}"),
				"sales_order": str(_get(p, "sales_order") or ""),
				"sales_order_item": str(_get(p, "sales_order_item") or ""),
				"glass_specification": str(_get(p, "glass_specification") or ""),
				"raw_sheet_item": str(_get(p, "raw_sheet_item") or ""),
				"cut_wip_item": str(_get(p, "cut_wip_item") or ""),
				"final_item": str(_get(p, "final_item") or ""),
				"glass_type": str(_get(p, "glass_type") or "").strip().upper(),
				"thickness_mm": round(_to_float(_get(p, "thickness_mm")), 3),
				"length_mm": round(_to_float(_get(p, "length_mm")), 3),
				"width_mm": round(_to_float(_get(p, "width_mm")), 3),
				"qty_required": round(_to_float(_get(p, "qty_required")), 6),
				"qty_assigned": round(
					_to_float(_get(p, "qty_required"))
					if _get(p, "qty_assigned") in (None, "")
					else _to_float(_get(p, "qty_assigned")),
					6,
				),
				"processing_flags": str(_get(p, "processing_flags") or ""),
				"grain_or_coating_direction": str(_get(p, "grain_or_coating_direction") or ""),
				"allow_rotation": _get(p, "allow_rotation"),
			}
		)

	sources_payload = []
	for s in selected_sources or []:
		sources_payload.append(
			{
				"item_code": str(_get(s, "item_code") or "").strip(),
				"warehouse": str(_get(s, "warehouse") or "").strip(),
				"batch_no": str(_get(s, "batch_no") or "").strip(),
				"source_role": str(_get(s, "source_role") or _get(s, "source_type") or "").strip(),
				"qty": round(_to_float(_get(s, "qty_consumed") if _get(s, "qty_consumed") not in (None, "") else _get(s, "qty", 1)), 6),
			}
		)
	sources_payload.sort(key=lambda r: (r["item_code"], r["warehouse"], r["batch_no"]))

	if constraints is None:
		c_dict: dict[str, Any] = {}
	elif hasattr(constraints, "to_dict"):
		c_dict = constraints.to_dict()
	else:
		c_dict = dict(constraints)
	# Exclude live-clock metadata; keep solver/geometry settings.
	c_dict.pop("time_limit_sec", None)

	canonical = {
		"job": str(_get(cutting_job, "name") or ""),
		"company": str(_get(cutting_job, "company") or ""),
		"provider": str(provider or ""),
		"pieces": pieces_payload,
		"sources": sources_payload,
		"constraints": c_dict,
	}
	return _sha256(canonical)


def compute_plan_digest(plan_payload: Mapping[str, Any]) -> str:
	"""Immutable SHA-256 digest of a cost-stripped plan payload."""
	return _sha256(plan_payload)


def compute_applied_rows_digest(cutting_job: Any) -> str:
	"""Digest of all optimizer-applied child rows currently stored on a Cutting Job."""
	src_rows = [
		{
			"item_code": str(_get(r, "item_code") or ""),
			"source_role": str(_get(r, "source_role") or ""),
			"warehouse": str(_get(r, "warehouse") or ""),
			"batch_no": str(_get(r, "batch_no") or ""),
			"length_mm": round(_to_float(_get(r, "length_mm")), 3),
			"width_mm": round(_to_float(_get(r, "width_mm")), 3),
			"qty_consumed": round(_to_float(_get(r, "qty_consumed")), 6),
			"gf_generated_by_plan": str(_get(r, "gf_generated_by_plan") or ""),
			"gf_plan_row_digest": str(_get(r, "gf_plan_row_digest") or ""),
			"gf_source_ownership": str(_get(r, "gf_source_ownership") or ""),
		}
		for r in (_get(cutting_job, "source_sheets") or [])
	]
	used_rows = [
		{
			"sheet_id": str(_get(r, "sheet_id") or ""),
			"used_qty": round(_to_float(_get(r, "used_qty")), 6),
		}
		for r in (_get(cutting_job, "optimization_used_sheets") or [])
	]
	placed_rows = [
		{
			"piece_id": str(_get(r, "piece_id") or ""),
			"item_code": str(_get(r, "item_code") or ""),
			"length_mm": round(_to_float(_get(r, "length_mm")), 3),
			"width_mm": round(_to_float(_get(r, "width_mm")), 3),
			"qty": round(_to_float(_get(r, "qty")), 6),
			"source_sheet_id": str(_get(r, "source_sheet_id") or ""),
		}
		for r in (_get(cutting_job, "optimization_placed_pieces") or [])
	]
	rem_rows = [
		{
			"source_sheet_id": str(_get(r, "source_sheet_id") or ""),
			"length_mm": round(_to_float(_get(r, "length_mm")), 3),
			"width_mm": round(_to_float(_get(r, "width_mm")), 3),
			"qty": round(_to_float(_get(r, "qty")), 6),
		}
		for r in (_get(cutting_job, "optimization_remnants") or [])
	]
	return _sha256(
		{
			"optimization_status": str(_get(cutting_job, "optimization_status") or ""),
			"optimization_waste_area_m2": round(_to_float(_get(cutting_job, "optimization_waste_area_m2")), 6),
			"source_sheets": src_rows,
			"optimization_used_sheets": used_rows,
			"optimization_placed_pieces": placed_rows,
			"optimization_remnants": rem_rows,
		}
	)


def _deserialize_material(data: Mapping[str, Any]) -> MaterialSpec:
	raw_attrs = data.get("attributes") or ()
	attrs = tuple((str(pair[0]), str(pair[1])) for pair in raw_attrs if len(pair) == 2)
	return MaterialSpec(
		glass_type=str(data.get("glass_type") or ""),
		thickness_mm=_to_float(data.get("thickness_mm")),
		color_or_tint=str(data.get("color_or_tint") or ""),
		coating=str(data.get("coating") or ""),
		attributes=attrs,
	)


def _deserialize_constraints(data: Mapping[str, Any]) -> CuttingConstraints:
	return CuttingConstraints(
		kerf_mm=_to_float(data.get("kerf_mm"), 3.0),
		edge_trim_mm=_to_float(data.get("edge_trim_mm"), 0.0),
		guillotine_stages=None if data.get("guillotine_stages") is None else int(data["guillotine_stages"]),
		allow_rotation=bool(data.get("allow_rotation", True)),
		min_remnant_width_mm=_to_float(data.get("min_remnant_width_mm"), 100.0),
		min_remnant_height_mm=_to_float(data.get("min_remnant_height_mm"), 100.0),
		min_remnant_area_m2=_to_float(data.get("min_remnant_area_m2"), 0.1),
		time_limit_sec=_to_float(data.get("time_limit_sec"), 10.0),
		prefer_existing_remnants=bool(data.get("prefer_existing_remnants", True)),
		first_cut_orientation=str(data.get("first_cut_orientation") or "any"),
		cut_type=str(data.get("cut_type") or "Exact"),
		include_remnants=bool(data.get("include_remnants", True)),
	)


def deserialize_plan_groups(plan_payload: Mapping[str, Any]) -> tuple[list[OptimizationInput], list[OptimizationResult]]:
	"""Reconstruct typed OptimizationInput & OptimizationResult pairs for independent revalidation."""
	inputs: list[OptimizationInput] = []
	results: list[OptimizationResult] = []
	for grp in plan_payload.get("groups") or []:
		in_d = grp.get("input") or {}
		res_d = grp.get("result") or {}
		sheets = [
			SheetInput(
				sheet_id=str(s["sheet_id"]),
				item_code=str(s.get("item_code") or ""),
				material=_deserialize_material(s.get("material") or {}),
				width_mm=_to_float(s["width_mm"]),
				height_mm=_to_float(s["height_mm"]),
				available_qty=int(s["available_qty"]),
				source_type=str(s.get("source_type") or "Raw Sheet"),
				warehouse=str(s.get("warehouse") or ""),
				batch_no=str(s.get("batch_no") or ""),
				source_row_ref=str(s.get("source_row_ref") or ""),
				material_cost=None if s.get("material_cost") is None else _to_float(s["material_cost"]),
				trim_left_mm=None if s.get("trim_left_mm") is None else _to_float(s["trim_left_mm"]),
				trim_right_mm=None if s.get("trim_right_mm") is None else _to_float(s["trim_right_mm"]),
				trim_bottom_mm=None if s.get("trim_bottom_mm") is None else _to_float(s["trim_bottom_mm"]),
				trim_top_mm=None if s.get("trim_top_mm") is None else _to_float(s["trim_top_mm"]),
				sheet_instance_uid=str(s.get("sheet_instance_uid") or ""),
				expiry_date=str(s.get("expiry_date") or ""),
				fifo_rank=int(s.get("fifo_rank") or 0),
				uom=str(s.get("uom") or "Nos"),
				stock_uom=str(s.get("stock_uom") or "Nos"),
				conversion_factor=_to_float(s.get("conversion_factor"), 1.0),
				cost_basis=str(s.get("cost_basis") or "area"),
			)
			for s in (in_d.get("sheets") or [])
		]
		pieces = [
			PieceInput(
				piece_id=str(p["piece_id"]),
				width_mm=_to_float(p["width_mm"]),
				height_mm=_to_float(p["height_mm"]),
				qty=int(p["qty"]),
				material=_deserialize_material(p.get("material") or {}),
				allow_rotation=p.get("allow_rotation"),
				cutting_job_row_ref=str(p.get("cutting_job_row_ref") or ""),
				sales_order=str(p.get("sales_order") or ""),
				sales_order_item=str(p.get("sales_order_item") or ""),
				glass_specification=str(p.get("glass_specification") or ""),
				item_code=str(p.get("item_code") or ""),
				cut_wip_item=str(p.get("cut_wip_item") or ""),
				label=str(p.get("label") or ""),
				processing_flags=str(p.get("processing_flags") or ""),
				customer=str(p.get("customer") or ""),
				customer_name=str(p.get("customer_name") or ""),
				grain_or_coating_direction=str(p.get("grain_or_coating_direction") or ""),
				technical_summary=str(p.get("technical_summary") or ""),
				operations_summary=str(p.get("operations_summary") or ""),
				deterministic_unit_ids=tuple(str(u) for u in (p.get("deterministic_unit_ids") or ())),
			)
			for p in (in_d.get("pieces") or [])
		]
		opt_in = OptimizationInput(
			request_id=str(in_d.get("request_id") or ""),
			job_reference=str(in_d.get("job_reference") or ""),
			company=str(in_d.get("company") or ""),
			provider=str(in_d.get("provider") or ""),
			material=_deserialize_material(in_d.get("material") or {}),
			sheets=sheets,
			pieces=pieces,
			constraints=_deserialize_constraints(in_d.get("constraints") or {}),
			input_fingerprint=str(in_d.get("input_fingerprint") or ""),
			group_index=int(in_d.get("group_index") or 0),
			metadata=dict(in_d.get("metadata") or {}),
			cost_basis=str(in_d.get("cost_basis") or "area"),
			cost_basis_notes=str(in_d.get("cost_basis_notes") or ""),
			remnant_preference_mode=str(in_d.get("remnant_preference_mode") or "none"),
		)
		used_sheets = [
			UsedSheet(
				sheet_instance_id=str(us["sheet_instance_id"]),
				source_sheet_id=str(us["source_sheet_id"]),
				item_code=str(us.get("item_code") or ""),
				batch_no=str(us.get("batch_no") or ""),
				warehouse=str(us.get("warehouse") or ""),
				source_type=str(us.get("source_type") or "Raw Sheet"),
				original_width_mm=_to_float(us.get("original_width_mm")),
				original_height_mm=_to_float(us.get("original_height_mm")),
				usable_x_mm=_to_float(us.get("usable_x_mm")),
				usable_y_mm=_to_float(us.get("usable_y_mm")),
				usable_width_mm=_to_float(us.get("usable_width_mm")),
				usable_height_mm=_to_float(us.get("usable_height_mm")),
				original_area_m2=_to_float(us.get("original_area_m2")),
				usable_area_m2=_to_float(us.get("usable_area_m2")),
				used_piece_area_m2=_to_float(us.get("used_piece_area_m2")),
				reusable_remnant_area_m2=_to_float(us.get("reusable_remnant_area_m2")),
				scrap_area_m2=_to_float(us.get("scrap_area_m2")),
				kerf_loss_area_m2=_to_float(us.get("kerf_loss_area_m2")),
				trim_loss_area_m2=_to_float(us.get("trim_loss_area_m2")),
				other_unusable_area_m2=_to_float(us.get("other_unusable_area_m2")),
				remaining_area_m2=_to_float(us.get("remaining_area_m2")),
				first_cut_orientation=str(us.get("first_cut_orientation") or ""),
				guillotine_stages_used=int(us.get("guillotine_stages_used") or 0),
				material_cost=None if us.get("material_cost") is None else _to_float(us["material_cost"]),
				sheet_instance_uid=str(us.get("sheet_instance_uid") or ""),
				cost_basis=str(us.get("cost_basis") or "area"),
			)
			for us in (res_d.get("used_sheets") or [])
		]
		placements = [
			PiecePlacement(
				placement_id=str(pl["placement_id"]),
				piece_id=str(pl["piece_id"]),
				unit_index=int(pl["unit_index"]),
				sheet_instance_id=str(pl["sheet_instance_id"]),
				source_sheet_id=str(pl["source_sheet_id"]),
				x_mm=None if pl.get("x_mm") is None else _to_float(pl["x_mm"]),
				y_mm=None if pl.get("y_mm") is None else _to_float(pl["y_mm"]),
				width_mm=_to_float(pl.get("width_mm")),
				height_mm=_to_float(pl.get("height_mm")),
				original_width_mm=_to_float(pl.get("original_width_mm")),
				original_height_mm=_to_float(pl.get("original_height_mm")),
				rotated=bool(pl.get("rotated")),
				placement_sequence=pl.get("placement_sequence"),
				cutting_job_row_ref=str(pl.get("cutting_job_row_ref") or ""),
				sales_order=str(pl.get("sales_order") or ""),
				sales_order_item=str(pl.get("sales_order_item") or ""),
				glass_specification=str(pl.get("glass_specification") or ""),
				item_code=str(pl.get("item_code") or ""),
				cut_wip_item=str(pl.get("cut_wip_item") or ""),
				label=str(pl.get("label") or ""),
				customer=str(pl.get("customer") or ""),
				customer_name=str(pl.get("customer_name") or ""),
				operations_summary=str(pl.get("operations_summary") or ""),
				deterministic_piece_uid=str(pl.get("deterministic_piece_uid") or ""),
			)
			for pl in (res_d.get("placements") or [])
		]
		cutting_trees: dict[str, list[CuttingTreeNode]] = {}
		for sid, nodes_raw in (res_d.get("cutting_trees") or {}).items():
			cutting_trees[sid] = [
				CuttingTreeNode(
					node_id=int(n["node_id"]),
					parent_node_id=n.get("parent_node_id"),
					stage=int(n["stage"]),
					node_kind=str(n["node_kind"]),
					x_mm=_to_float(n["x_mm"]),
					y_mm=_to_float(n["y_mm"]),
					width_mm=_to_float(n["width_mm"]),
					height_mm=_to_float(n["height_mm"]),
					child_node_ids=[int(cid) for cid in (n.get("child_node_ids") or [])],
					ref_id=n.get("ref_id"),
				)
				for n in (nodes_raw or [])
			]
		cuts = [
			GuillotineCut(
				sheet_instance_id=str(c["sheet_instance_id"]),
				sequence=int(c["sequence"]),
				stage=int(c["stage"]),
				orientation=str(c["orientation"]),
				position_mm=_to_float(c["position_mm"]),
				kerf_mm=_to_float(c.get("kerf_mm")),
				parent_node_id=int(c["parent_node_id"]),
				parent_rect=Rect(**{k: _to_float(v) for k, v in (c["parent_rect"]).items()}),
				child_rects=[Rect(**{k: _to_float(v) for k, v in r.items()}) for r in (c.get("child_rects") or [])],
				child_node_ids=[int(cid) for cid in (c.get("child_node_ids") or [])],
				is_trailing_trim=bool(c.get("is_trailing_trim")),
			)
			for c in (res_d.get("cutting_instructions") or [])
		]
		remnants = [
			RemainingRectangle(
				rect_id=str(r["rect_id"]),
				sheet_instance_id=str(r["sheet_instance_id"]),
				source_sheet_id=str(r["source_sheet_id"]),
				x_mm=None if r.get("x_mm") is None else _to_float(r["x_mm"]),
				y_mm=None if r.get("y_mm") is None else _to_float(r["y_mm"]),
				width_mm=_to_float(r["width_mm"]),
				height_mm=_to_float(r["height_mm"]),
				area_m2=_to_float(r["area_m2"]),
				classification=str(r["classification"]),
				reusable=bool(r["reusable"]),
				reason=str(r.get("reason") or ""),
			)
			for r in (res_d.get("remaining_rectangles") or [])
		]
		unplaced = [
			UnplacedPiece(
				piece_id=str(u["piece_id"]),
				missing_qty=int(u["missing_qty"]),
				width_mm=_to_float(u["width_mm"]),
				height_mm=_to_float(u["height_mm"]),
				reason=str(u.get("reason") or ""),
			)
			for u in (res_d.get("unplaced_pieces") or [])
		]
		sum_d = res_d.get("summary") or {}
		summary = OptimizationSummary(
			total_required_pieces=int(sum_d.get("total_required_pieces") or 0),
			total_placed_pieces=int(sum_d.get("total_placed_pieces") or 0),
			total_unplaced_pieces=int(sum_d.get("total_unplaced_pieces") or 0),
			sheets_consumed=int(sum_d.get("sheets_consumed") or 0),
			total_source_area_m2=_to_float(sum_d.get("total_source_area_m2")),
			total_usable_area_m2=_to_float(sum_d.get("total_usable_area_m2")),
			total_useful_piece_area_m2=_to_float(sum_d.get("total_useful_piece_area_m2")),
			total_reusable_remnant_area_m2=_to_float(sum_d.get("total_reusable_remnant_area_m2")),
			total_scrap_area_m2=_to_float(sum_d.get("total_scrap_area_m2")),
			total_kerf_loss_area_m2=_to_float(sum_d.get("total_kerf_loss_area_m2")),
			total_trim_loss_area_m2=_to_float(sum_d.get("total_trim_loss_area_m2")),
			total_other_unusable_area_m2=_to_float(sum_d.get("total_other_unusable_area_m2")),
			total_cutting_losses_area_m2=_to_float(sum_d.get("total_cutting_losses_area_m2")),
			total_waste_area_m2=_to_float(sum_d.get("total_waste_area_m2")),
			production_yield_percent=_to_float(sum_d.get("production_yield_percent")),
			material_utilization_percent=_to_float(sum_d.get("material_utilization_percent")),
			waste_percent=_to_float(sum_d.get("waste_percent")),
		)
		res = OptimizationResult(
			request_id=str(res_d.get("request_id") or ""),
			provider=str(res_d.get("provider") or ""),
			solver_version=str(res_d.get("solver_version") or ""),
			input_fingerprint=str(res_d.get("input_fingerprint") or ""),
			status=OptimizationStatus(str(res_d.get("status") or "invalid_output")),
			execution_duration_sec=_to_float(res_d.get("duration_sec", res_d.get("execution_duration_sec"))),
			used_sheets=used_sheets,
			placements=placements,
			cutting_trees=cutting_trees,
			cutting_instructions=cuts,
			remaining_rectangles=remnants,
			unplaced_pieces=unplaced,
			summary=summary,
			warnings=list(res_d.get("warnings") or []),
			errors=list(res_d.get("errors") or []),
			raw_solver_metadata=dict(res_d.get("raw_solver_metadata") or {}),
			approved=False,
		)
		inputs.append(opt_in)
		results.append(res)
	return inputs, results


def compare_plans(plan_a: Mapping[str, Any], plan_b: Mapping[str, Any]) -> PlanComparison:
	"""Compare two plan revisions side by side, flagging demand or cost-basis changes."""
	def _extract(p: Mapping[str, Any]) -> dict[str, Any]:
		return {
			"name": p.get("name") or "",
			"revision_number": int(p.get("revision_number") or 0),
			"plan_status": p.get("plan_status") or "",
			"provider": p.get("provider") or "",
			"cost_basis": p.get("cost_basis") or "area",
			"input_fingerprint": p.get("input_fingerprint") or "",
			"sheets_consumed": int(p.get("sheets_consumed") or 0),
			"total_placed_pieces": int(p.get("total_placed_pieces") or 0),
			"total_required_pieces": int(p.get("total_required_pieces") or 0),
			"total_source_area_m2": _to_float(p.get("total_source_area_m2")),
			"total_piece_area_m2": _to_float(p.get("total_piece_area_m2")),
			"total_reusable_remnant_area_m2": _to_float(p.get("total_reusable_remnant_area_m2")),
			"total_scrap_area_m2": _to_float(p.get("total_scrap_area_m2")),
			"total_kerf_loss_area_m2": _to_float(p.get("total_kerf_loss_area_m2")),
			"total_trim_loss_area_m2": _to_float(p.get("total_trim_loss_area_m2")),
			"yield_percent": _to_float(p.get("yield_percent")),
			"utilization_percent": _to_float(p.get("utilization_percent")),
			"waste_percent": _to_float(p.get("waste_percent")),
			"duration_sec": _to_float(p.get("duration_sec")),
		}

	a = _extract(plan_a)
	b = _extract(plan_b)
	demand_changed = bool(a["input_fingerprint"] and b["input_fingerprint"] and a["input_fingerprint"] != b["input_fingerprint"])
	cost_basis_changed = a["cost_basis"] != b["cost_basis"]
	warnings: list[str] = []
	if demand_changed:
		warnings.append("Input fingerprint differs between revisions (demand, selected sources, or settings changed).")
	if cost_basis_changed:
		warnings.append(f"Objective basis differs ({a['cost_basis']} vs {b['cost_basis']}); compare costs carefully.")
	deltas = {
		"sheets_consumed": b["sheets_consumed"] - a["sheets_consumed"],
		"total_source_area_m2": round(b["total_source_area_m2"] - a["total_source_area_m2"], 6),
		"total_reusable_remnant_area_m2": round(b["total_reusable_remnant_area_m2"] - a["total_reusable_remnant_area_m2"], 6),
		"total_scrap_area_m2": round(b["total_scrap_area_m2"] - a["total_scrap_area_m2"], 6),
		"yield_percent": round(b["yield_percent"] - a["yield_percent"], 4),
		"utilization_percent": round(b["utilization_percent"] - a["utilization_percent"], 4),
		"waste_percent": round(b["waste_percent"] - a["waste_percent"], 4),
	}
	return PlanComparison(
		plan_a=a,
		plan_b=b,
		demand_changed=demand_changed,
		cost_basis_changed=cost_basis_changed,
		deltas=deltas,
		warnings=warnings,
	)


def _aggregate_plan_allocations(plan_payload: Mapping[str, Any]) -> list[dict[str, Any]]:
	"""Aggregate consumed physical sheet instances into sorted soft-allocation rows."""
	counts: Counter[tuple[str, str, str, str, float, float]] = Counter()
	for grp in plan_payload.get("groups") or []:
		for us in (grp.get("result") or {}).get("used_sheets") or []:
			key = (
				str(us.get("item_code") or ""),
				str(us.get("warehouse") or ""),
				str(us.get("batch_no") or ""),
				str(us.get("source_type") or "Raw Sheet"),
				round(_to_float(us.get("original_width_mm")), 3),
				round(_to_float(us.get("original_height_mm")), 3),
			)
			counts[key] += 1
	rows = []
	for key in sorted(counts.keys()):
		rows.append(
			{
				"item_code": key[0],
				"warehouse": key[1],
				"batch_no": key[2],
				"source_type": key[3],
				"length_mm": key[4],
				"width_mm": key[5],
				"qty_allocated": counts[key],
				"is_active": 1,
			}
		)
	return rows


def check_repack_contract_compatibility(
	cutting_job: Any,
	plan_payload: Mapping[str, Any],
) -> tuple[bool, list[str]]:
	"""Verify projected rows against the protected ``stock_posting.py`` Repack #1 contract.

	Does NOT create any Stock Entry or mutate stock.
	Documents exact gaps (e.g. fractional-mm remnants vs ``ensure_remnant_batch()`` int casts).
	"""
	gaps: list[str] = []
	placed_by_row: Counter[str] = Counter()
	placed_by_item: Counter[str] = Counter()

	for grp in plan_payload.get("groups") or []:
		res = grp.get("result") or {}
		for r in res.get("remaining_rectangles") or []:
			if r.get("reusable"):
				if not _is_whole_mm(_to_float(r.get("width_mm"))) or not _is_whole_mm(_to_float(r.get("height_mm"))):
					gaps.append(
						f"Reusable remnant {r.get('rect_id')} has fractional dimensions "
						f"({r.get('width_mm')}x{r.get('height_mm')} mm); protected "
						"batch_utils.ensure_remnant_batch() casts remnant Batch dimensions to int."
					)
		for pl in res.get("placements") or []:
			if pl.get("cutting_job_row_ref"):
				placed_by_row[str(pl["cutting_job_row_ref"])] += 1
			if pl.get("item_code"):
				placed_by_item[str(pl["item_code"])] += 1

	# Verify planned placements match assigned piece quantities without forcing qty_cut pre-execution.
	for idx, p in enumerate(_get(cutting_job, "pieces") or [], start=1):
		ref = str(_get(p, "name") or f"PIECE-ROW-{idx:03d}")
		raw_assigned = _get(p, "qty_assigned")
		expected_qty = round(_to_float(_get(p, "qty_required")) if raw_assigned in (None, "") else _to_float(raw_assigned))
		actual_placed = placed_by_row.get(ref, 0)
		if actual_placed == 0 and ref.startswith("PIECE-ROW-"):
			actual_placed = placed_by_item.get(str(_get(p, "final_item") or ""), 0)
		if actual_placed != expected_qty:
			gaps.append(
				f"Piece row {idx} ({ref}): plan places {actual_placed} unit(s), "
				f"job expects {expected_qty}."
			)

	return len(gaps) == 0, gaps


def _snapshot_source_row(row: Any, fallback_idx: int) -> dict[str, Any]:
	"""Capture a cost-free snapshot of a manual source row for safe restoration on Clear."""
	snap: dict[str, Any] = {}
	for f in MANUAL_ROW_SNAPSHOT_FIELDS:
		if f == "idx":
			val = _get(row, "idx")
			snap[f] = int(val) if val not in (None, "") else fallback_idx
		elif f in ("length_mm", "width_mm", "qty_consumed", "remnant_length_mm", "remnant_width_mm", "remnant_qty", "calculated_waste_area_m2", "scrap_qty"):
			snap[f] = _to_float(_get(row, f))
		else:
			val = _get(row, f)
			snap[f] = "" if val is None else str(val)
	return snap


def compute_source_sheets_fingerprint(cutting_job: Any) -> str:
	"""Deterministic fingerprint of all current source_sheets rows and ownership markers."""
	rows = []
	for idx, r in enumerate(_get(cutting_job, "source_sheets") or [], start=1):
		snap = _snapshot_source_row(r, idx)
		snap["gf_generated_by_plan"] = str(_get(r, "gf_generated_by_plan") or "")
		snap["gf_plan_row_digest"] = str(_get(r, "gf_plan_row_digest") or "")
		snap["gf_source_ownership"] = str(_get(r, "gf_source_ownership") or "")
		rows.append(snap)
	return _sha256(rows)


def is_cop_controlled_job(cutting_job: Any) -> bool:
	"""Return True when a Cutting Job is controlled by a legacy COP/external optimizer flow."""
	if _get(cutting_job, "cop_files"):
		return True
	applied_plan = str(_get(cutting_job, "applied_cutting_plan") or "")
	opt_status = str(_get(cutting_job, "optimization_status") or "Not Exported")
	opt_provider = str(_get(cutting_job, "optimization_provider") or "")
	if not applied_plan and opt_status in ("Exported", "Imported") and opt_provider in ("", "COP"):
		return True
	if not applied_plan and (_get(cutting_job, "optimization_job_file") or _get(cutting_job, "optimization_result_file")):
		return True
	return False


def _has_incompatible_manual_production_data(row: Any) -> tuple[bool, str]:
	"""Detect physical remnant/manual scrap declarations that block automatic source replacement."""
	if _to_float(_get(row, "remnant_qty")) > 0 or str(_get(row, "remnant_item") or "").strip():
		return True, "Row declares physical remnant output; remove or settle remnant data first."
	scrap = _to_float(_get(row, "scrap_qty"))
	calc_waste = _to_float(_get(row, "calculated_waste_area_m2"))
	if scrap > 0 and (calc_waste <= 0 or abs(scrap - calc_waste) > 1e-4):
		return True, "Row contains a manual scrap quantity override that differs from calculated waste."
	return False, ""


def _source_row_matches_projected(
	existing_row: Any,
	projected_row: Mapping[str, Any],
	*,
	job_company: str,
	plan_company: str,
	backend: StockBackend | None = None,
) -> tuple[bool, str]:
	"""Check deterministic, unambiguous identity match (never dimensions alone)."""
	if job_company and plan_company and job_company != plan_company:
		return False, f"Company mismatch ({job_company} vs {plan_company})."

	e_item = str(_get(existing_row, "item_code") or "").strip()
	p_item = str(projected_row.get("item_code") or "").strip()
	if e_item != p_item:
		return False, f"Item mismatch ({e_item or 'blank'} vs {p_item})."

	e_wh = str(_get(existing_row, "warehouse") or "").strip()
	p_wh = str(projected_row.get("warehouse") or "").strip()
	if e_wh != p_wh:
		return False, f"Warehouse mismatch ({e_wh or 'blank'} vs {p_wh})."

	e_batch = str(_get(existing_row, "batch_no") or "").strip()
	p_batch = str(projected_row.get("batch_no") or "").strip()
	if e_batch != p_batch:
		return False, f"Batch mismatch ({e_batch or 'blank'} vs {p_batch})."

	e_role = str(_get(existing_row, "source_role") or "").strip()
	p_role = str(projected_row.get("source_role") or "").strip()
	if e_role != p_role:
		return False, f"Source role mismatch ({e_role or 'blank'} vs {p_role})."

	e_len = _to_float(_get(existing_row, "length_mm"))
	p_len = _to_float(projected_row.get("length_mm"))
	e_wid = _to_float(_get(existing_row, "width_mm"))
	p_wid = _to_float(projected_row.get("width_mm"))
	if abs(e_len - p_len) > 1e-3 or abs(e_wid - p_wid) > 1e-3:
		return False, f"Dimensions mismatch ({e_len:g}x{e_wid:g} vs {p_len:g}x{p_wid:g} mm)."

	e_qty = _to_float(_get(existing_row, "qty_consumed"))
	p_qty = _to_float(projected_row.get("qty_consumed"))
	if abs(e_qty - p_qty) > 1e-6:
		return False, f"Quantity mismatch ({e_qty:g} vs {p_qty:g})."

	# Optional UOM / conversion consistency when metadata is available on row or backend
	p_uom = str(projected_row.get("_stock_uom") or "").strip()
	e_uom = str(_get(existing_row, "stock_uom") or _get(existing_row, "uom") or "").strip()
	if not e_uom and backend is not None and e_item:
		info = backend.get_item_info(e_item)
		if info:
			e_uom = str(info.get("stock_uom") or "").strip()
	if p_uom and e_uom and e_uom != p_uom:
		return False, f"Stock UOM mismatch ({e_uom} vs {p_uom})."

	p_cf = _to_float(projected_row.get("_conversion_factor"), 1.0)
	e_cf_raw = _get(existing_row, "conversion_factor")
	if e_cf_raw not in (None, "") and abs(_to_float(e_cf_raw, 1.0) - p_cf) > 1e-6:
		return False, f"UOM conversion mismatch ({e_cf_raw} vs {p_cf})."

	if backend is not None and e_wh:
		wh_comp = backend.get_warehouse_company(e_wh)
		if wh_comp and plan_company and wh_comp != plan_company:
			return False, f"Warehouse {e_wh} belongs to company {wh_comp}, not {plan_company}."

	return True, "Exact match on company, item, warehouse, batch, role, dimensions, UOM, and quantity."


def _compute_preview_fingerprint(
	*,
	job_name: str,
	plan_name: str,
	revision_number: int,
	plan_digest: str,
	doc_modified: str,
	source_sheets_fingerprint: str,
	reconciliation_rows: Sequence[Mapping[str, Any]],
) -> str:
	canonical = {
		"job": job_name,
		"plan": plan_name,
		"rev": int(revision_number),
		"plan_digest": plan_digest,
		"doc_modified": doc_modified,
		"source_sheets_fingerprint": source_sheets_fingerprint,
		"actions": [
			{
				"existing_row": str(r.get("existing_row") or ""),
				"planned_sheet": str(r.get("planned_sheet") or ""),
				"proposed_action": str(r.get("proposed_action") or ""),
				"classification": str(r.get("classification") or ""),
			}
			for r in reconciliation_rows
		],
	}
	return _sha256(canonical)


def _strip_projected_meta(row: Mapping[str, Any]) -> dict[str, Any]:
	return {k: v for k, v in row.items() if not str(k).startswith("_")}


def _build_projected_rows(plan_name: str, plan_payload: Mapping[str, Any]) -> dict[str, Any]:
	"""Build deterministic positional SHEET-001..NNN rows matching stock_posting.py."""
	allocs = _aggregate_plan_allocations(plan_payload)
	sheet_meta_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
	for grp in plan_payload.get("groups") or []:
		for s in (grp.get("input") or {}).get("sheets") or []:
			k = (str(s.get("item_code") or ""), str(s.get("warehouse") or ""), str(s.get("batch_no") or ""))
			sheet_meta_by_key[k] = {
				"_stock_uom": str(s.get("stock_uom") or s.get("uom") or "Nos"),
				"_conversion_factor": _to_float(s.get("conversion_factor"), 1.0),
				"_material_key": str((s.get("material") or {}).get("material_key") or grp.get("material_key") or ""),
			}

	sheet_id_map: dict[tuple[str, str, str], str] = {}
	source_rows: list[dict[str, Any]] = []
	used_sheet_rows: list[dict[str, Any]] = []

	for idx, alloc in enumerate(allocs, start=1):
		sid = f"SHEET-{idx:03d}"
		key = (alloc["item_code"], alloc["warehouse"], alloc["batch_no"])
		sheet_id_map[key] = sid
		meta = sheet_meta_by_key.get(key) or {}
		row = {
			"item_code": alloc["item_code"],
			"source_role": alloc["source_type"],
			"warehouse": alloc["warehouse"],
			"batch_no": alloc["batch_no"],
			"length_mm": alloc["length_mm"],
			"width_mm": alloc["width_mm"],
			"qty_consumed": float(alloc["qty_allocated"]),
			"gf_generated_by_plan": plan_name,
			"gf_source_ownership": "generated",
			**meta,
		}
		row["gf_plan_row_digest"] = compute_source_row_digest(row)
		source_rows.append(row)
		used_sheet_rows.append({"sheet_id": sid, "used_qty": float(alloc["qty_allocated"])})

	placed_groups: Counter[tuple[str, str, float, float, str]] = Counter()
	remnant_groups: Counter[tuple[str, float, float]] = Counter()
	total_waste_m2 = 0.0

	for grp in plan_payload.get("groups") or []:
		res = grp.get("result") or {}
		inst_to_sid: dict[str, str] = {}
		for us in res.get("used_sheets") or []:
			k = (str(us.get("item_code") or ""), str(us.get("warehouse") or ""), str(us.get("batch_no") or ""))
			inst_to_sid[str(us["sheet_instance_id"])] = sheet_id_map[k]
		for pl in res.get("placements") or []:
			sid = inst_to_sid[str(pl["sheet_instance_id"])]
			pkey = (
				str(pl.get("piece_id") or ""),
				str(pl.get("item_code") or ""),
				round(_to_float(pl.get("original_width_mm")), 3),
				round(_to_float(pl.get("original_height_mm")), 3),
				sid,
			)
			placed_groups[pkey] += 1
		for rem in res.get("remaining_rectangles") or []:
			if rem.get("reusable"):
				sid = inst_to_sid[str(rem["sheet_instance_id"])]
				rkey = (sid, round(_to_float(rem.get("width_mm")), 3), round(_to_float(rem.get("height_mm")), 3))
				remnant_groups[rkey] += 1
		s = res.get("summary") or {}
		total_waste_m2 += _to_float(s.get("total_scrap_area_m2")) + _to_float(s.get("total_kerf_loss_area_m2")) + _to_float(s.get("total_trim_loss_area_m2")) + _to_float(s.get("total_other_unusable_area_m2"))

	placed_rows = [
		{
			"piece_id": k[0],
			"item_code": k[1],
			"length_mm": k[2],
			"width_mm": k[3],
			"qty": float(qty),
			"source_sheet_id": k[4],
		}
		for k, qty in sorted(placed_groups.items())
	]
	remnant_rows = [
		{
			"source_sheet_id": k[0],
			"length_mm": k[1],
			"width_mm": k[2],
			"qty": float(qty),
		}
		for k, qty in sorted(remnant_groups.items())
	]
	return {
		"source_sheets": source_rows,
		"optimization_used_sheets": used_sheet_rows,
		"optimization_placed_pieces": placed_rows,
		"optimization_remnants": remnant_rows,
		"optimization_waste_area_m2": round(total_waste_m2, 6),
	}


def classify_and_reconcile_sources(
	cutting_job: Any,
	*,
	plan_name: str,
	plan_company: str,
	projected_sources: Sequence[Mapping[str, Any]],
	prior_applied_plan_name: str | None = None,
	backend: StockBackend | None = None,
) -> dict[str, Any]:
	"""Classify every existing source row against projected SHEET-001..NNN rows.

	Categories:
	1. manual_exact_match
	2. manual_replace_eligible
	3. generated_same_plan
	4. generated_earlier_plan
	5. adopted_manual_previous
	6. cop_controlled
	7. conflict_or_ambiguous
	"""
	existing_sources = list(_get(cutting_job, "source_sheets") or [])
	job_company = str(_get(cutting_job, "company") or "")
	allowed_owners = {p for p in (plan_name, prior_applied_plan_name) if p}
	cop_job = is_cop_controlled_job(cutting_job)

	reconciliation_rows: list[dict[str, Any]] = []
	changes: list[ApplyRowChange] = []
	hard_blockers: list[str] = []
	confirmation_blockers: list[str] = []
	warnings: list[str] = []

	matched_existing_for_sheet: dict[int, list[int]] = {i: [] for i in range(len(projected_sources))}
	row_matches: dict[int, list[int]] = {}
	row_match_reasons: dict[int, list[str]] = {}
	row_meta: dict[int, dict[str, Any]] = {}

	# Pass 1: inspect ownership, COP/production locks, and candidate exact matches
	for idx, row in enumerate(existing_sources, start=1):
		src_key = f"SRC-{idx:03d}"
		row_name = str(_get(row, "name") or src_key)
		owner = str(_get(row, "gf_generated_by_plan") or "").strip()
		digest = str(_get(row, "gf_plan_row_digest") or "").strip()
		ownership = str(_get(row, "gf_source_ownership") or "").strip()
		if owner and not ownership:
			ownership = "generated"
		elif not owner and not ownership:
			ownership = "manual"

		# Detect candidate exact matches across all projected sheets
		candidates: list[int] = []
		reasons: list[str] = []
		for p_idx, p_row in enumerate(projected_sources):
			ok, rsn = _source_row_matches_projected(
				row, p_row, job_company=job_company, plan_company=plan_company, backend=backend
			)
			if ok:
				candidates.append(p_idx)
				matched_existing_for_sheet[p_idx].append(idx)
			else:
				reasons.append(f"SHEET-{p_idx + 1:03d}: {rsn}")
		row_matches[idx] = candidates
		row_match_reasons[idx] = reasons

		is_tampered = bool(owner and digest and compute_source_row_digest(row) != digest)
		incomp, incomp_reason = _has_incompatible_manual_production_data(row) if not owner else (False, "")
		row_meta[idx] = {
			"src_key": src_key,
			"row_name": row_name,
			"owner": owner,
			"digest": digest,
			"ownership": ownership,
			"is_tampered": is_tampered,
			"incompatible": incomp,
			"incompatible_reason": incomp_reason,
		}

	# Check ambiguous duplicate matches (multiple existing rows claiming the exact same planned sheet)
	ambiguous_existing: set[int] = set()
	for p_idx, e_list in matched_existing_for_sheet.items():
		if len(e_list) > 1:
			sid = f"SHEET-{p_idx + 1:03d}"
			hard_blockers.append(
				f"Ambiguous source match for {sid}: multiple existing rows "
				f"({', '.join(f'SRC-{i:03d}' for i in e_list)}) match identically."
			)
			for i in e_list:
				ambiguous_existing.add(i)

	claimed_projected: set[int] = set()
	adoption_map: dict[str, int] = {}  # sheet_id -> 1-based existing row idx
	replaced_manual_indices: list[int] = []
	summary = {
		"required_sources": len(projected_sources),
		"existing_sources": len(existing_sources),
		"exact_matches": 0,
		"new_sources": 0,
		"sources_requiring_replacement": 0,
		"reused_generated_sources": 0,
		"replaced_generated_sources": 0,
		"unresolved_conflicts": 0,
	}

	# Pass 2: finalize classification & proposed action for every existing row
	for idx, row in enumerate(existing_sources, start=1):
		meta = row_meta[idx]
		src_key = meta["src_key"]
		owner = meta["owner"]
		ownership = meta["ownership"]
		candidates = row_matches[idx]
		dims_str = f"{_to_float(_get(row, 'length_mm')):g} × {_to_float(_get(row, 'width_mm')):g} mm"  # noqa: RUF001
		base_rec = {
			"existing_row": src_key,
			"existing_row_name": meta["row_name"],
			"item_code": str(_get(row, "item_code") or ""),
			"warehouse": str(_get(row, "warehouse") or ""),
			"batch_no": str(_get(row, "batch_no") or ""),
			"source_role": str(_get(row, "source_role") or ""),
			"dimensions_mm": dims_str,
			"qty": _to_float(_get(row, "qty_consumed")),
			"planned_sheet": "",
			"planned_item_code": "",
			"planned_batch_no": "",
			"planned_warehouse": "",
			"planned_dimensions_mm": "",
			"planned_qty": None,
			"requires_confirmation": False,
			"is_replacement": False,
		}

		if cop_job and not owner:
			summary["unresolved_conflicts"] += 1
			msg = (
				f"Existing source sheet row {idx} ({base_rec['item_code']}) belongs to a protected COP workflow "
				"and cannot be replaced or adopted by OPT-2."
			)
			hard_blockers.append(msg)
			reconciliation_rows.append({**base_rec, "classification": "cop_controlled", "proposed_action": "block_conflict", "proposed_action_label": ACTION_LABELS["block_conflict"], "reason": msg})
			changes.append(ApplyRowChange(action="conflict", table_name="source_sheets", row_key=src_key, before=_snapshot_source_row(row, idx), reason=msg))
			continue

		if idx in ambiguous_existing:
			summary["unresolved_conflicts"] += 1
			msg = f"Existing source sheet row {idx} ({base_rec['item_code']}) matches more than one candidate ambiguously."
			reconciliation_rows.append({**base_rec, "classification": "conflict_or_ambiguous", "proposed_action": "block_conflict", "proposed_action_label": ACTION_LABELS["block_conflict"], "reason": msg})
			changes.append(ApplyRowChange(action="conflict", table_name="source_sheets", row_key=src_key, before=_snapshot_source_row(row, idx), reason=msg))
			continue

		if owner and owner not in allowed_owners:
			summary["unresolved_conflicts"] += 1
			msg = f"Existing source sheet row {idx} belongs to unexpected plan {owner}."
			hard_blockers.append(msg)
			reconciliation_rows.append({**base_rec, "classification": "conflict_or_ambiguous", "proposed_action": "block_conflict", "proposed_action_label": ACTION_LABELS["block_conflict"], "reason": msg})
			changes.append(ApplyRowChange(action="conflict", table_name="source_sheets", row_key=src_key, before=_snapshot_source_row(row, idx), reason=msg))
			continue

		if meta["is_tampered"]:
			summary["unresolved_conflicts"] += 1
			msg = f"Existing generated source sheet row {idx} was modified after Apply; reconcile before re-applying."
			hard_blockers.append(msg)
			reconciliation_rows.append({**base_rec, "classification": "conflict_or_ambiguous", "proposed_action": "block_conflict", "proposed_action_label": ACTION_LABELS["block_conflict"], "reason": msg})
			changes.append(ApplyRowChange(action="conflict", table_name="source_sheets", row_key=src_key, before=_snapshot_source_row(row, idx), reason=msg))
			continue

		if meta["incompatible"]:
			summary["unresolved_conflicts"] += 1
			msg = f"Existing source sheet row {idx} ({base_rec['item_code']}): {meta['incompatible_reason']}"
			hard_blockers.append(msg)
			reconciliation_rows.append({**base_rec, "classification": "conflict_or_ambiguous", "proposed_action": "block_conflict", "proposed_action_label": ACTION_LABELS["block_conflict"], "reason": msg})
			changes.append(ApplyRowChange(action="conflict", table_name="source_sheets", row_key=src_key, before=_snapshot_source_row(row, idx), reason=msg))
			continue

		if owner == plan_name and ownership == "generated":
			if len(candidates) == 1:
				p_idx = candidates[0]
				sid = f"SHEET-{p_idx + 1:03d}"
				p_row = projected_sources[p_idx]
				claimed_projected.add(p_idx)
				summary["reused_generated_sources"] += 1
				reconciliation_rows.append({
					**base_rec,
					"classification": "generated_same_plan",
					"planned_sheet": sid,
					"planned_item_code": p_row["item_code"],
					"planned_batch_no": p_row["batch_no"],
					"planned_warehouse": p_row["warehouse"],
					"planned_dimensions_mm": f"{_to_float(p_row['length_mm']):g} × {_to_float(p_row['width_mm']):g} mm",  # noqa: RUF001
					"planned_qty": _to_float(p_row["qty_consumed"]),
					"proposed_action": "reuse_existing",
					"proposed_action_label": ACTION_LABELS["reuse_existing"],
					"reason": f"Already generated by {plan_name}.",
				})
				changes.append(ApplyRowChange(action="keep", table_name="source_sheets", row_key=sid, before=_snapshot_source_row(row, idx), after=_strip_projected_meta(p_row), reason=f"Reused unchanged row from {plan_name}."))
			else:
				summary["replaced_generated_sources"] += 1
				reconciliation_rows.append({
					**base_rec,
					"classification": "generated_earlier_plan",
					"proposed_action": "replace_generated",
					"proposed_action_label": ACTION_LABELS["replace_generated"],
					"reason": f"Generated row from {owner} no longer needed in projected layout.",
				})
				changes.append(ApplyRowChange(action="remove", table_name="source_sheets", row_key=src_key, before=_snapshot_source_row(row, idx), reason=f"Removed unused generated row from {owner}."))
			continue

		if owner and ownership == "generated" and owner != plan_name:
			summary["replaced_generated_sources"] += 1
			reconciliation_rows.append({
				**base_rec,
				"classification": "generated_earlier_plan",
				"proposed_action": "replace_generated",
				"proposed_action_label": ACTION_LABELS["replace_generated"],
				"reason": f"Superseded optimizer-generated row from {owner}.",
			})
			changes.append(ApplyRowChange(action="replace", table_name="source_sheets", row_key=src_key, before=_snapshot_source_row(row, idx), reason=f"Replaced generated row from earlier plan {owner}."))
			continue

		# Manual row OR previously adopted manual row
		is_prev_adopted = bool(owner and ownership == "adopted_manual")
		if len(candidates) == 1:
			p_idx = candidates[0]
			sid = f"SHEET-{p_idx + 1:03d}"
			p_row = projected_sources[p_idx]
			claimed_projected.add(p_idx)
			adoption_map[sid] = idx
			summary["exact_matches"] += 1
			cls_name = "adopted_manual_previous" if is_prev_adopted else "manual_exact_match"
			req_confirm = not (is_prev_adopted and owner == plan_name)
			if req_confirm:
				confirmation_blockers.append(
					f"Existing source sheet row {idx} ({base_rec['item_code']}) is manual/unmapped "
					f"but matches {sid} exactly. Confirm explicit reconciliation to adopt it."
				)
			reason = (
				f"Previously adopted manual row reused for {sid} (original snapshot preserved)."
				if is_prev_adopted
				else f"Exact match with {sid}; manual row identity preserved and restorable on Clear Plan."
			)
			reconciliation_rows.append({
				**base_rec,
				"classification": cls_name,
				"planned_sheet": sid,
				"planned_item_code": p_row["item_code"],
				"planned_batch_no": p_row["batch_no"],
				"planned_warehouse": p_row["warehouse"],
				"planned_dimensions_mm": f"{_to_float(p_row['length_mm']):g} × {_to_float(p_row['width_mm']):g} mm",  # noqa: RUF001
				"planned_qty": _to_float(p_row["qty_consumed"]),
				"proposed_action": "adopt_manual",
				"proposed_action_label": ACTION_LABELS["adopt_manual"],
				"requires_confirmation": req_confirm,
				"is_replacement": False,
				"reason": reason,
			})
			changes.append(ApplyRowChange(action="keep" if (is_prev_adopted and owner == plan_name) else "replace", table_name="source_sheets", row_key=sid, before=_snapshot_source_row(row, idx), after=_strip_projected_meta(p_row), reason=reason))
		else:
			replaced_manual_indices.append(idx)
			summary["sources_requiring_replacement"] += 1
			cls_name = "adopted_manual_previous" if is_prev_adopted else "manual_replace_eligible"
			mismatch_detail = "; ".join(row_match_reasons[idx][:2]) if row_match_reasons[idx] else "Not required by the approved plan."
			msg = (
				f"Existing source sheet row {idx} ({base_rec['item_code']}) is manual/unmapped "
				f"and differs from the approved plan ({mismatch_detail}). "
				"Explicit confirmation is required to replace it (snapshot preserved for Clear Plan)."
			)
			confirmation_blockers.append(msg)
			warnings.append(
				f"Manual source row {src_key} ({base_rec['item_code']} / {base_rec['batch_no'] or 'no batch'}) "
				"will be replaced and backed up for Clear Plan restoration."
			)
			reconciliation_rows.append({
				**base_rec,
				"classification": cls_name,
				"proposed_action": "replace_manual",
				"proposed_action_label": ACTION_LABELS["replace_manual"],
				"requires_confirmation": True,
				"is_replacement": True,
				"reason": mismatch_detail,
			})
			changes.append(ApplyRowChange(action="replace", table_name="source_sheets", row_key=src_key, before=_snapshot_source_row(row, idx), reason=msg))

	# Pass 3: unmatched projected sheets will be added
	for p_idx, p_row in enumerate(projected_sources):
		if p_idx in claimed_projected:
			continue
		sid = f"SHEET-{p_idx + 1:03d}"
		summary["new_sources"] += 1
		reconciliation_rows.append({
			"existing_row": "—",
			"existing_row_name": "",
			"classification": "new_source",
			"item_code": "",
			"warehouse": "",
			"batch_no": "",
			"source_role": "",
			"dimensions_mm": "",
			"qty": None,
			"planned_sheet": sid,
			"planned_item_code": p_row["item_code"],
			"planned_batch_no": p_row["batch_no"],
			"planned_warehouse": p_row["warehouse"],
			"planned_dimensions_mm": f"{_to_float(p_row['length_mm']):g} × {_to_float(p_row['width_mm']):g} mm",  # noqa: RUF001
			"planned_qty": _to_float(p_row["qty_consumed"]),
			"proposed_action": "add_new",
			"proposed_action_label": ACTION_LABELS["add_new"],
			"requires_confirmation": False,
			"is_replacement": False,
			"reason": "Mapped positionally for Repack #1 compatibility.",
		})
		changes.append(ApplyRowChange(action="add", table_name="source_sheets", row_key=sid, before=None, after=_strip_projected_meta(p_row), reason="Mapped positionally for Repack #1 compatibility."))

	return {
		"reconciliation_rows": reconciliation_rows,
		"changes": changes,
		"summary": summary,
		"adoption_map": adoption_map,
		"replaced_manual_indices": replaced_manual_indices,
		"hard_blockers": hard_blockers,
		"confirmation_blockers": confirmation_blockers,
		"warnings": warnings,
		"requires_confirmation": any(bool(r.get("requires_confirmation")) for r in reconciliation_rows),
	}


def validate_reconciliation_confirmation(
	preview: ApplyPreview,
	cutting_job: Any,
	plan: Any,
	reconciliation: Mapping[str, Any] | None,
) -> None:
	"""Independently validate a structured reconciliation confirmation on the server."""
	if not preview.requires_confirmation:
		return
	if not isinstance(reconciliation, Mapping):
		raise OptimizationConflictError(
			"Explicit reconciliation confirmation payload is required before modifying manual source sheets."
		)
	if str(reconciliation.get("cutting_job") or "") != str(_get(cutting_job, "name") or ""):
		raise OptimizationStaleError("Reconciliation payload Cutting Job does not match the target document.")
	if str(reconciliation.get("plan_name") or "") != str(_get(plan, "name") or ""):
		raise OptimizationStaleError("Reconciliation payload plan does not match the target plan.")
	if int(reconciliation.get("revision_number") or 0) != int(_get(plan, "revision_number") or 0):
		raise OptimizationStaleError("Reconciliation payload revision does not match the target plan revision.")
	if str(reconciliation.get("plan_digest") or "") != preview.plan_digest:
		raise OptimizationStaleError("Plan digest changed since preview; reopen Apply Plan Preview and confirm again.")

	current_mod = str(_get(cutting_job, "modified") or "")
	expected_mod = str(reconciliation.get("doc_modified") or "")
	if current_mod and expected_mod != current_mod:
		raise OptimizationStaleError("Cutting Job was modified after Apply Plan Preview; reopen Preview and confirm again.")
	if current_mod and not expected_mod:
		raise OptimizationStaleError("Missing document version in reconciliation payload; reopen Apply Plan Preview.")

	if str(reconciliation.get("source_sheets_fingerprint") or "") != preview.source_sheets_fingerprint:
		raise OptimizationStaleError("Source sheet rows changed after Apply Plan Preview; reopen Preview and confirm again.")
	if str(reconciliation.get("preview_fingerprint") or "") != preview.preview_fingerprint:
		raise OptimizationStaleError("Apply Plan Preview is stale; reopen Preview and confirm again.")

	expected_actions = {
		(
			str(r.get("existing_row") or ""),
			str(r.get("planned_sheet") or ""),
			str(r.get("proposed_action") or ""),
		)
		for r in preview.reconciliation_rows
		if r.get("requires_confirmation")
	}
	supplied_raw = reconciliation.get("confirmed_actions")
	if not isinstance(supplied_raw, Sequence) or isinstance(supplied_raw, (str, bytes)):
		raise OptimizationConflictError("Reconciliation payload must list the exact confirmed row actions.")
	supplied_actions = {
		(
			str(item.get("existing_row") or ""),
			str(item.get("planned_sheet") or ""),
			str(item.get("proposed_action") or ""),
		)
		for item in supplied_raw
		if isinstance(item, Mapping)
	}
	if supplied_actions != expected_actions:
		raise OptimizationConflictError(
			"Confirmed source-sheet reconciliation actions do not match the server-computed preview. "
			"Reopen Apply Plan Preview and confirm the updated actions."
		)


def preview_apply_plan(
	cutting_job: Any,
	plan: Any,
	*,
	backend: StockBackend,
	prior_applied_plan_name: str | None = None,
	posting_date: Any = None,
	posting_time: Any = None,
	reconcile_manual_sources: bool = False,
) -> ApplyPreview:
	"""Build a row-level diff preview and check every Apply precondition without mutating state."""
	job_name, _company = require_saved_draft_job(cutting_job)
	plan_name = str(_get(plan, "name") or "")
	rev = int(_get(plan, "revision_number") or 0)
	plan_company = str(_get(plan, "company") or _company or "")
	doc_modified = str(_get(cutting_job, "modified") or "")
	src_fp = compute_source_sheets_fingerprint(cutting_job)
	hard_blockers: list[str] = []
	warnings: list[str] = []

	if str(_get(plan, "cutting_job") or "") != job_name:
		hard_blockers.append(f"Plan {plan_name} belongs to a different Cutting Job.")
	status = str(_get(plan, "plan_status") or "")
	if status not in (PlanStatus.APPROVED.value, PlanStatus.APPLIED.value):
		hard_blockers.append(f"Plan {plan_name} must be Approved before Apply (current status: {status}).")
	if not int(_get(plan, "shop_floor_ready") or 0) or not int(_get(plan, "is_valid") or 0) or not int(_get(plan, "is_complete") or 0):
		hard_blockers.append(f"Plan {plan_name} is not complete, valid, and shop-floor ready.")

	raw_payload = _get(plan, "plan_payload_json")
	payload = json.loads(raw_payload) if isinstance(raw_payload, str) else dict(raw_payload or {})
	if not payload:
		hard_blockers.append("Plan payload is missing.")
		return ApplyPreview(
			cutting_job=job_name,
			plan_name=plan_name,
			revision_number=rev,
			can_apply=False,
			blockers=hard_blockers,
			doc_modified=doc_modified,
			source_sheets_fingerprint=src_fp,
		)

	# Verify immutable digest.
	expected_digest = str(_get(plan, "plan_digest") or "")
	actual_digest = compute_plan_digest(payload)
	if not expected_digest or expected_digest != actual_digest:
		hard_blockers.append("Plan digest mismatch: immutable plan payload appears altered.")

	# Verify independent geometry & stage validation.
	inputs, results = deserialize_plan_groups(payload)
	val = validate_multi_group_results(inputs, results)
	if not val["shop_floor_ready"]:
		hard_blockers.append(f"Independent revalidation failed: {'; '.join(val['blocking_groups']) or val['status']}.")

	# Verify demand fingerprint freshness (excluding generated output rows).
	first_constraints = inputs[0].constraints if inputs else CuttingConstraints()
	selected_from_plan = [
		{
			"item_code": s.item_code,
			"warehouse": s.warehouse,
			"batch_no": s.batch_no,
			"source_role": s.source_type,
			"qty_consumed": s.available_qty,
		}
		for inp in inputs
		for s in inp.sheets
	]
	current_fp = compute_job_demand_fingerprint(
		cutting_job,
		selected_sources=selected_from_plan,
		provider=str(_get(plan, "provider") or ""),
		constraints=first_constraints,
	)
	stored_fp = str(_get(plan, "input_fingerprint") or "")
	if stored_fp and current_fp != stored_fp:
		hard_blockers.append("Cutting Job demand or configuration changed after this plan was generated (stale fingerprint).")

	# Verify live stock & competing allocations.
	allocs = _aggregate_plan_allocations(payload)
	_, stock_errs, stock_warns = validate_selected_sources(
		cutting_job,
		[
			{
				"item_code": a["item_code"],
				"warehouse": a["warehouse"],
				"batch_no": a["batch_no"],
				"source_role": a["source_type"],
				"qty_consumed": a["qty_allocated"],
			}
			for a in allocs
		],
		backend=backend,
		include_remnants=first_constraints.include_remnants,
		posting_date=posting_date,
		posting_time=posting_time,
	)
	hard_blockers.extend(stock_errs)
	warnings.extend(stock_warns)

	projected = _build_projected_rows(plan_name, payload)
	rec = classify_and_reconcile_sources(
		cutting_job,
		plan_name=plan_name,
		plan_company=plan_company,
		projected_sources=projected["source_sheets"],
		prior_applied_plan_name=prior_applied_plan_name,
		backend=backend,
	)
	hard_blockers.extend(rec["hard_blockers"])
	warnings.extend(rec["warnings"])

	repack_ok, repack_gaps = check_repack_contract_compatibility(cutting_job, payload)
	if not repack_ok:
		hard_blockers.extend(repack_gaps)

	requires_confirmation = bool(rec["requires_confirmation"])
	can_apply_directly = len(hard_blockers) == 0 and not requires_confirmation
	can_apply_with_reconciliation = len(hard_blockers) == 0
	can_apply = can_apply_directly or (bool(reconcile_manual_sources) and can_apply_with_reconciliation)
	all_blockers = list(hard_blockers)
	if not reconcile_manual_sources:
		all_blockers.extend(rec["confirmation_blockers"])

	exec_status = str(_get(cutting_job, "execution_status") or "Not Started")
	if exec_status in ("In Progress", "Confirmed"):
		hard_blockers.append(
			f"Cannot apply plan while Actual Cutting Execution is {exec_status}. "
			"Reopen/reset execution before applying a different plan."
		)

	preview_fp = _compute_preview_fingerprint(
		job_name=job_name,
		plan_name=plan_name,
		revision_number=rev,
		plan_digest=actual_digest,
		doc_modified=doc_modified,
		source_sheets_fingerprint=src_fp,
		reconciliation_rows=rec["reconciliation_rows"],
	)

	return ApplyPreview(
		cutting_job=job_name,
		plan_name=plan_name,
		revision_number=rev,
		can_apply=can_apply,
		changes=rec["changes"],
		blockers=all_blockers,
		warnings=warnings,
		repack_compatible=repack_ok,
		repack_gaps=repack_gaps,
		can_apply_directly=can_apply_directly,
		can_apply_with_reconciliation=can_apply_with_reconciliation,
		requires_confirmation=requires_confirmation,
		plan_digest=actual_digest,
		doc_modified=doc_modified,
		source_sheets_fingerprint=src_fp,
		preview_fingerprint=preview_fp,
		summary=rec["summary"],
		reconciliation_rows=rec["reconciliation_rows"],
	)


def _load_reconciled_snapshot(cutting_job: Any) -> dict[str, Any]:
	raw = _get(cutting_job, "gf_reconciled_sources_snapshot_json")
	if not raw:
		return {"replaced_manual_rows": [], "piece_qty_assigned_before_apply": {}}
	if isinstance(raw, Mapping):
		return {
			"replaced_manual_rows": list(raw.get("replaced_manual_rows") or []),
			"piece_qty_assigned_before_apply": dict(raw.get("piece_qty_assigned_before_apply") or {}),
		}
	try:
		parsed = json.loads(str(raw))
		if isinstance(parsed, dict):
			return {
				"replaced_manual_rows": list(parsed.get("replaced_manual_rows") or []),
				"piece_qty_assigned_before_apply": dict(parsed.get("piece_qty_assigned_before_apply") or {}),
			}
	except (TypeError, ValueError):
		pass
	return {"replaced_manual_rows": [], "piece_qty_assigned_before_apply": {}}


def apply_plan_to_job_object(
	cutting_job: Any,
	plan: Any,
	*,
	projected: dict[str, Any],
	preview: ApplyPreview | None = None,
) -> str:
	"""Apply verified projected rows onto a Cutting Job doc/dict in place (keeps docstatus=0).

	Preserves adopted manual row identity/snapshots and backs up explicitly replaced manual
	rows into ``gf_reconciled_sources_snapshot_json`` so Clear Plan restores them safely.
	Returns the new ``applied_rows_digest``.
	"""
	plan_name = str(_get(plan, "name") or "")
	rev = int(_get(plan, "revision_number") or 0)
	existing_sources = list(_get(cutting_job, "source_sheets") or [])
	prior_snap = _load_reconciled_snapshot(cutting_job)

	adoption_map: dict[str, int] = {}
	replaced_indices: list[int] = []
	if preview is not None:
		for r in preview.reconciliation_rows:
			action = r.get("proposed_action")
			ex_key = str(r.get("existing_row") or "")
			if not ex_key.startswith("SRC-"):
				continue
			try:
				ex_idx = int(ex_key.split("-", 1)[1])
			except (IndexError, ValueError):
				continue
			if action == "adopt_manual" and r.get("planned_sheet"):
				adoption_map[str(r["planned_sheet"])] = ex_idx
			elif action == "replace_manual":
				replaced_indices.append(ex_idx)

	# Preserve snapshots of any explicitly replaced manual (or previously adopted) rows.
	replaced_snaps = list(prior_snap["replaced_manual_rows"])
	seen_snap_sigs = {_sha256(s) for s in replaced_snaps}
	for ex_idx in replaced_indices:
		if 1 <= ex_idx <= len(existing_sources):
			row = existing_sources[ex_idx - 1]
			orig_raw = _get(row, "gf_original_row_snapshot")
			if orig_raw and str(_get(row, "gf_source_ownership") or "") == "adopted_manual":
				try:
					snap = json.loads(str(orig_raw))
				except (TypeError, ValueError):
					snap = _snapshot_source_row(row, ex_idx)
			else:
				snap = _snapshot_source_row(row, ex_idx)
			sig = _sha256(snap)
			if sig not in seen_snap_sigs:
				replaced_snaps.append(snap)
				seen_snap_sigs.add(sig)

	# Build final positional SHEET-001..NNN rows with zero leftover unmapped rows.
	final_source_rows: list[dict[str, Any]] = []
	for p_idx, p_row in enumerate(projected["source_sheets"], start=1):
		sid = f"SHEET-{p_idx:03d}"
		row_data = _strip_projected_meta(p_row)
		row_data["gf_generated_by_plan"] = plan_name
		row_data["remnant_item"] = None
		row_data["remnant_length_mm"] = 0.0
		row_data["remnant_width_mm"] = 0.0
		row_data["remnant_qty"] = 0.0
		row_data["scrap_qty"] = 0.0
		row_data["calculated_waste_area_m2"] = 0.0

		if sid in adoption_map and 1 <= adoption_map[sid] <= len(existing_sources):
			ex_idx = adoption_map[sid]
			ex_row = existing_sources[ex_idx - 1]
			prev_orig_raw = _get(ex_row, "gf_original_row_snapshot")
			if prev_orig_raw and str(_get(ex_row, "gf_source_ownership") or "") == "adopted_manual":
				orig_snap_json = str(prev_orig_raw)
			else:
				orig_snap_json = json.dumps(_snapshot_source_row(ex_row, ex_idx), sort_keys=True)
			# Preserve original child row identity when safe on Frappe doc
			ex_name = _get(ex_row, "name")
			if ex_name:
				row_data["name"] = ex_name
			row_data["gf_source_ownership"] = "adopted_manual"
			row_data["gf_original_row_snapshot"] = orig_snap_json
		else:
			row_data["gf_source_ownership"] = "generated"
			row_data["gf_original_row_snapshot"] = ""

		row_data["gf_plan_row_digest"] = compute_source_row_digest(row_data)
		final_source_rows.append(row_data)

	# Demand-only draft pieces with explicit qty_assigned == 0 get assigned to planned qty
	# while preserving original qty_assigned so Clear Plan restores demand-only draft cleanly.
	piece_qty_snap = dict(prior_snap["piece_qty_assigned_before_apply"])
	placed_qty_by_row: Counter[str] = Counter()
	for pl in projected.get("optimization_placed_pieces") or []:
		if pl.get("piece_id"):
			placed_qty_by_row[str(pl["piece_id"])] += int(_to_float(pl.get("qty")))
	for idx, piece in enumerate(_get(cutting_job, "pieces") or [], start=1):
		pkey = str(_get(piece, "name") or f"PIECE-{idx}")
		raw_assigned = _get(piece, "qty_assigned")
		raw_req = _to_float(_get(piece, "qty_required"))
		if raw_assigned not in (None, "") and _to_float(raw_assigned) == 0.0 and raw_req > 0:
			piece_qty_snap.setdefault(pkey, 0.0)
			_set(piece, "qty_assigned", raw_req)
		effective_assigned = raw_req if raw_assigned in (None, "") else _to_float(raw_assigned)
		if effective_assigned == 0.0 and raw_req > 0:
			effective_assigned = raw_req
		# Snapshot planned qty without touching qty_cut (actual accepted must be explicitly recorded!)
		_set(piece, "qty_planned", effective_assigned)

	def _replace_table(field: str, rows: list[dict[str, Any]]) -> None:
		if hasattr(cutting_job, "set") and callable(cutting_job.set) and not isinstance(cutting_job, dict):
			cutting_job.set(field, [])
			for r in rows:
				cutting_job.append(field, dict(r))
		else:
			cutting_job[field] = [dict(r) for r in rows]

	_replace_table("source_sheets", final_source_rows)
	_replace_table("optimization_used_sheets", projected["optimization_used_sheets"])
	_replace_table("optimization_placed_pieces", projected["optimization_placed_pieces"])
	_replace_table("optimization_remnants", projected["optimization_remnants"])

	if replaced_snaps or piece_qty_snap:
		_set(
			cutting_job,
			"gf_reconciled_sources_snapshot_json",
			json.dumps(
				{
					"replaced_manual_rows": replaced_snaps,
					"piece_qty_assigned_before_apply": piece_qty_snap,
				},
				sort_keys=True,
			),
		)
	else:
		_set(cutting_job, "gf_reconciled_sources_snapshot_json", "")

	_set(cutting_job, "optimization_waste_area_m2", projected["optimization_waste_area_m2"])
	_set(cutting_job, "optimization_status", "Imported")
	_set(cutting_job, "optimization_message", f"Applied {plan_name} (rev {rev}) via OPT-2.")
	_set(cutting_job, "optimization_provider", _get(plan, "provider") or "PackingSolver")
	_set(cutting_job, "active_cutting_plan", plan_name)
	_set(cutting_job, "applied_cutting_plan", plan_name)
	_set(cutting_job, "applied_plan_revision", rev)
	_set(cutting_job, "cutting_plan_status", PlanStatus.APPLIED.value)
	_set(cutting_job, "cutting_plan_fingerprint", _get(plan, "input_fingerprint") or "")
	_set(cutting_job, "cutting_plan_yield_pct", _to_float(_get(plan, "yield_percent")))
	_set(cutting_job, "cutting_plan_utilization_pct", _to_float(_get(plan, "utilization_percent")))

	digest = compute_applied_rows_digest(cutting_job)
	_set(cutting_job, "applied_rows_digest", digest)
	return digest


def build_apply_audit_comment(
	cutting_job: Any,
	plan: Any,
	preview: ApplyPreview,
	*,
	user: str,
	timestamp: str,
) -> str:
	"""Build a cost-free audit comment recording an Apply Plan reconciliation."""
	adopted = [r for r in preview.reconciliation_rows if r.get("proposed_action") == "adopt_manual"]
	replaced = [r for r in preview.reconciliation_rows if r.get("proposed_action") == "replace_manual"]
	added = [r for r in preview.reconciliation_rows if r.get("proposed_action") == "add_new"]
	lines = [
		f"Applied Cutting Plan {preview.plan_name} (Rev {preview.revision_number}) by {user} at {timestamp}.",
		f"Cutting Job: {preview.cutting_job} | Required Sources: {preview.summary.get('required_sources', 0)} | "
		f"Adopted: {len(adopted)} | Replaced: {len(replaced)} | Added: {len(added)}.",
	]
	if adopted:
		lines.append(
			"Adopted manual rows: "
			+ "; ".join(
				f"{r.get('existing_row_name') or r.get('existing_row')} -> {r.get('planned_sheet')} "
				f"({r.get('item_code')}, WH={r.get('warehouse')}, Batch={r.get('batch_no')}, Qty={r.get('qty')})"
				for r in adopted
			)
		)
	if replaced:
		lines.append(
			"Replaced manual rows (snapshots preserved): "
			+ "; ".join(
				f"{r.get('existing_row_name') or r.get('existing_row')} "
				f"({r.get('item_code')}, WH={r.get('warehouse')}, Batch={r.get('batch_no')}, Qty={r.get('qty')})"
				for r in replaced
			)
		)
	if added:
		lines.append(
			"Added generated rows: "
			+ "; ".join(
				f"{r.get('planned_sheet')} ({r.get('planned_item_code')}, "
				f"WH={r.get('planned_warehouse')}, Batch={r.get('planned_batch_no')}, Qty={r.get('planned_qty')})"
				for r in added
			)
		)
	return "\n".join(lines)


def preview_clear_plan(
	cutting_job: Any,
	*,
	pending_runs: Sequence[str] = (),
	allocations_count: int = 0,
) -> ClearPreview:
	"""Preview what Clear will remove, restore, or preserve without altering human edits."""
	job_name, _company = require_saved_draft_job(cutting_job)
	plan_name = _get(cutting_job, "applied_cutting_plan") or _get(cutting_job, "active_cutting_plan")
	to_remove: list[ApplyRowChange] = []
	to_restore: list[ApplyRowChange] = []
	preserved: list[ApplyRowChange] = []
	conflicts: list[str] = []

	for idx, row in enumerate(_get(cutting_job, "source_sheets") or [], start=1):
		owner = str(_get(row, "gf_generated_by_plan") or "")
		digest = str(_get(row, "gf_plan_row_digest") or "")
		ownership = str(_get(row, "gf_source_ownership") or ("generated" if owner else "manual"))
		row_key = f"SRC-{idx:03d}"
		if not owner:
			preserved.append(
				ApplyRowChange(
					action="keep",
					table_name="source_sheets",
					row_key=row_key,
					before={"item_code": _get(row, "item_code"), "batch_no": _get(row, "batch_no")},
					reason="Manual row preserved.",
				)
			)
		elif digest and compute_source_row_digest(row) != digest:
			preserved.append(
				ApplyRowChange(
					action="conflict",
					table_name="source_sheets",
					row_key=row_key,
					before={"item_code": _get(row, "item_code"), "batch_no": _get(row, "batch_no")},
					reason="Generated/adopted row was manually edited; preserved for explicit reconciliation.",
				)
			)
			conflicts.append(
				f"Source sheet row {idx} ({_get(row, 'item_code')}) was edited after Apply and will be preserved."
			)
		elif ownership == "adopted_manual":
			orig_raw = _get(row, "gf_original_row_snapshot")
			orig_snap = None
			if orig_raw:
				try:
					orig_snap = json.loads(str(orig_raw))
				except (TypeError, ValueError):
					orig_snap = None
			to_restore.append(
				ApplyRowChange(
					action="restore",
					table_name="source_sheets",
					row_key=row_key,
					before={"item_code": _get(row, "item_code"), "batch_no": _get(row, "batch_no")},
					after=orig_snap,
					reason=f"Restore original manual row adopted by {owner}.",
				)
			)
		else:
			to_remove.append(
				ApplyRowChange(
					action="remove",
					table_name="source_sheets",
					row_key=row_key,
					before={"item_code": _get(row, "item_code"), "batch_no": _get(row, "batch_no")},
					reason=f"Unchanged row generated by {owner}.",
				)
			)

	snap = _load_reconciled_snapshot(cutting_job)
	for r_snap in snap["replaced_manual_rows"]:
		to_restore.append(
			ApplyRowChange(
				action="restore",
				table_name="source_sheets",
				row_key=str(r_snap.get("name") or f"SRC-{int(r_snap.get('idx') or 1):03d}"),
				after=dict(r_snap),
				reason="Restore manual row previously replaced during reconciliation.",
			)
		)

	exec_status = str(_get(cutting_job, "execution_status") or "Not Started")
	has_recorded_actuals = (
		bool(_get(cutting_job, "actual_remnants"))
		or bool(_get(cutting_job, "piece_sheet_allocations"))
		or any(
			_to_float(_get(p, "qty_cut")) > 0 or _to_float(_get(p, "qty_broken")) > 0
			for p in (_get(cutting_job, "pieces") or [])
		)
	)
	can_clear = True
	if exec_status == "Confirmed":
		can_clear = False
		conflicts.append(
			"Cutting Execution is Confirmed. Reopen Execution before clearing the applied plan."
		)
	elif exec_status == "In Progress" and has_recorded_actuals:
		conflicts.append(
			"Actual execution data is recorded (In Progress). Explicit execution reset confirmation "
			"is required before clearing the plan."
		)

	return ClearPreview(
		cutting_job=job_name,
		plan_name=plan_name,
		can_clear=can_clear,
		pending_runs_to_cancel=list(pending_runs),
		allocations_to_release=int(allocations_count),
		rows_to_remove=to_remove,
		rows_to_restore=to_restore,
		rows_preserved=preserved,
		conflicts=conflicts,
	)


def _restore_manual_row_from_snapshot(snap: Mapping[str, Any], *, preserve_name: bool = True) -> dict[str, Any]:
	restored = {
		k: v
		for k, v in snap.items()
		if k in MANUAL_ROW_SNAPSHOT_FIELDS and k != "idx" and (k != "name" or (preserve_name and v))
	}
	restored["gf_generated_by_plan"] = ""
	restored["gf_plan_row_digest"] = ""
	restored["gf_source_ownership"] = ""
	restored["gf_original_row_snapshot"] = ""
	return restored


def _sync_cleared_job_area_totals(cutting_job: Any) -> None:
	"""Immediately refresh draft Cutting Job area reconciliation fields after clearing a plan."""
	if int(_to_float(_get(cutting_job, "docstatus"))) != 0:
		return

	def _set_if_present(field: str, value: float) -> None:
		if isinstance(cutting_job, dict):
			cutting_job[field] = value
		elif hasattr(cutting_job, "meta") and cutting_job.meta.has_field(field):
			_set(cutting_job, field, value)

	sources = list(_get(cutting_job, "source_sheets") or [])
	pieces = list(_get(cutting_job, "pieces") or [])

	try:
		from glass_factory.glass_factory.cutting_area import compute_cutting_job_area_balance

		bal = compute_cutting_job_area_balance(cutting_job)
		_set_if_present("total_raw_area_m2", _to_float(bal.get("total_raw_area_m2")))
		_set_if_present("total_required_area_m2", _to_float(bal.get("total_required_area_m2")))
		_set_if_present("total_produced_area_m2", _to_float(bal.get("total_produced_area_m2")))
		_set_if_present("total_remnant_area_m2", _to_float(bal.get("total_remnant_area_m2")))
		_set_if_present("calculated_waste_area_m2", _to_float(bal.get("calculated_waste_area_m2")))
		_set_if_present("area_reconciliation_diff_m2", _to_float(bal.get("area_reconciliation_diff_m2")))
		return
	except Exception:
		pass

	# Pure-Python fallback for isolated unit tests without Frappe installed.
	raw_area = 0.0
	for src in sources:
		qty_raw = _get(src, "qty_consumed")
		qty = 1.0 if qty_raw in (None, "") else _to_float(qty_raw)
		length = _to_float(_get(src, "length_mm"))
		width = _to_float(_get(src, "width_mm"))
		if length > 0 and width > 0 and qty > 0:
			raw_area += (length * width / 1_000_000.0) * qty
	req_area = 0.0
	for p in pieces:
		p_qty = _to_float(_get(p, "qty_required"))
		pl = _to_float(_get(p, "length_mm"))
		pw = _to_float(_get(p, "width_mm"))
		if pl > 0 and pw > 0 and p_qty > 0:
			req_area += (pl * pw / 1_000_000.0) * p_qty

	_set_if_present("total_raw_area_m2", round(raw_area, 6))
	_set_if_present("total_required_area_m2", round(req_area, 6))
	if not sources:
		_set_if_present("total_produced_area_m2", 0.0)
		_set_if_present("total_remnant_area_m2", 0.0)
		_set_if_present("calculated_waste_area_m2", 0.0)
		_set_if_present("area_reconciliation_diff_m2", 0.0)


def clear_plan_from_job_object(cutting_job: Any) -> ClearPreview:
	"""Detach OPT-2 plan, remove unchanged generated rows, and restore adopted/replaced manual rows."""
	preview = preview_clear_plan(cutting_job)
	snap = _load_reconciled_snapshot(cutting_job)
	is_frappe_doc = hasattr(cutting_job, "set") and callable(cutting_job.set) and not isinstance(cutting_job, dict)
	live_source_names = {
		str(_get(r, "name") or "")
		for r in (_get(cutting_job, "source_sheets") or [])
		if _get(r, "name")
	}
	kept_sources: list[Any] = []
	restored_sigs: set[str] = set()

	for idx, row in enumerate(_get(cutting_job, "source_sheets") or [], start=1):
		owner = str(_get(row, "gf_generated_by_plan") or "")
		digest = str(_get(row, "gf_plan_row_digest") or "")
		ownership = str(_get(row, "gf_source_ownership") or ("generated" if owner else "manual"))
		if not owner:
			kept_sources.append(row)
			restored_sigs.add(_sha256(_snapshot_source_row(row, idx)))
		elif digest and compute_source_row_digest(row) != digest:
			# Preserve edited row and clear ownership markers so user can reconcile manually.
			_set(row, "gf_generated_by_plan", "")
			_set(row, "gf_plan_row_digest", "")
			_set(row, "gf_source_ownership", "")
			_set(row, "gf_original_row_snapshot", "")
			kept_sources.append(row)
			restored_sigs.add(_sha256(_snapshot_source_row(row, idx)))
		elif ownership == "adopted_manual":
			orig_raw = _get(row, "gf_original_row_snapshot")
			if orig_raw:
				try:
					orig_snap = json.loads(str(orig_raw))
					orig_name = str(orig_snap.get("name") or "")
					restored = _restore_manual_row_from_snapshot(
						orig_snap,
						preserve_name=(not is_frappe_doc) or (orig_name in live_source_names),
					)
					kept_sources.append(restored)
					restored_sigs.add(_sha256(orig_snap))
					continue
				except (TypeError, ValueError):
					pass
			# Safe fallback: keep row without OPT-2 ownership markers
			_set(row, "gf_generated_by_plan", "")
			_set(row, "gf_plan_row_digest", "")
			_set(row, "gf_source_ownership", "")
			_set(row, "gf_original_row_snapshot", "")
			kept_sources.append(row)

	for r_snap in sorted(snap["replaced_manual_rows"], key=lambda s: int(s.get("idx") or 9999)):
		sig = _sha256(r_snap)
		if sig in restored_sigs:
			continue
		r_name = str(r_snap.get("name") or "")
		# On a real Frappe Document, deleted replaced rows are absent from live_source_names;
		# omitting `name` forces db_insert() instead of a silent 0-row UPDATE in update_child_table().
		kept_sources.append(
			_restore_manual_row_from_snapshot(
				r_snap,
				preserve_name=(not is_frappe_doc) or (r_name in live_source_names),
			)
		)
		restored_sigs.add(sig)

	if is_frappe_doc:
		cutting_job.set("source_sheets", [])
		for r in kept_sources:
			cutting_job.append("source_sheets", r if isinstance(r, dict) else _snapshot_source_row(r, 1))
		cutting_job.set("optimization_used_sheets", [])
		cutting_job.set("optimization_placed_pieces", [])
		cutting_job.set("optimization_remnants", [])
	else:
		cutting_job["source_sheets"] = kept_sources
		cutting_job["optimization_used_sheets"] = []
		cutting_job["optimization_placed_pieces"] = []
		cutting_job["optimization_remnants"] = []

	# Restore demand-only draft qty_assigned if no source sheets remain and no physical cut occurred.
	qty_snap = snap["piece_qty_assigned_before_apply"]
	if qty_snap and not kept_sources:
		for idx, piece in enumerate(_get(cutting_job, "pieces") or [], start=1):
			pkey = str(_get(piece, "name") or f"PIECE-{idx}")
			if pkey in qty_snap and _to_float(_get(piece, "qty_cut")) <= 0:
				_set(piece, "qty_assigned", _to_float(qty_snap[pkey]))

	# Clear only plan-derived read-only quantities on unstarted rows while retaining qty_assigned
	# so re-optimization stays possible AND draft zero-assignment release saves cleanly.
	for piece in _get(cutting_job, "pieces") or []:
		if _to_float(_get(piece, "qty_cut")) <= 0 and _to_float(_get(piece, "qty_broken")) <= 0:
			raw_assigned = _get(piece, "qty_assigned")
			assigned = (
				_to_float(_get(piece, "qty_required"))
				if raw_assigned is None or (isinstance(raw_assigned, str) and not raw_assigned.strip())
				else _to_float(raw_assigned)
			)
			_set(piece, "qty_planned", 0.0)
			_set(piece, "qty_remaining", assigned)
			_set(piece, "qty_unaccounted", 0.0)

	_set(cutting_job, "gf_reconciled_sources_snapshot_json", "")
	_set(cutting_job, "optimization_waste_area_m2", 0.0)
	_set(cutting_job, "optimization_status", "Not Exported")
	_set(cutting_job, "optimization_message", "")
	_set(cutting_job, "current_optimization_run", None)
	_set(cutting_job, "active_cutting_plan", None)
	_set(cutting_job, "applied_cutting_plan", None)
	_set(cutting_job, "applied_plan_revision", 0)
	_set(cutting_job, "cutting_plan_status", "None")
	_set(cutting_job, "cutting_plan_fingerprint", "")
	_set(cutting_job, "applied_rows_digest", "")
	_set(cutting_job, "cutting_plan_yield_pct", 0.0)
	_set(cutting_job, "cutting_plan_utilization_pct", 0.0)
	_sync_cleared_job_area_totals(cutting_job)
	return preview


def check_applied_job_integrity(
	cutting_job: Any,
	*,
	stored_plan_fingerprint: str | None = None,
	stored_plan_status: str | None = None,
	stored_constraints: CuttingConstraints | None = None,
	stored_sources: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[bool, list[str]]:
	"""Validate OPT-2 integrity on a Cutting Job. Leaves purely Manual and COP jobs untouched."""
	applied_plan = _get(cutting_job, "applied_cutting_plan")
	active_plan = _get(cutting_job, "active_cutting_plan")
	if not applied_plan and not active_plan:
		return True, []

	issues: list[str] = []
	if applied_plan:
		if stored_plan_status and stored_plan_status not in (PlanStatus.APPLIED.value, PlanStatus.APPROVED.value):
			issues.append(f"Applied Cutting Plan {applied_plan} is no longer valid (status: {stored_plan_status}).")
		expected_rows_digest = str(_get(cutting_job, "applied_rows_digest") or "")
		if expected_rows_digest:
			actual_rows_digest = compute_applied_rows_digest(cutting_job)
			if actual_rows_digest != expected_rows_digest:
				issues.append(
					"Optimizer-generated rows on this Cutting Job were modified after the plan was applied. "
					"Re-optimize, approve, and re-apply (or clear the plan) before submitting or posting stock."
				)
		if stored_plan_fingerprint and stored_sources is not None:
			current_fp = compute_job_demand_fingerprint(
				cutting_job,
				selected_sources=stored_sources,
				provider=str(_get(cutting_job, "optimization_provider") or ""),
				constraints=stored_constraints,
			)
			if current_fp != stored_plan_fingerprint:
				issues.append(
					"Cutting Job demand or configuration changed after the applied plan was generated (stale plan)."
				)
	return len(issues) == 0, issues


def _opt2_field_matches(curr: Any, prev: Any, fieldname: str) -> bool:
	"""Field-aware comparison for server-managed OPT-2 fields across JSON/DB round-trips."""
	if fieldname == "applied_plan_revision":
		return int(_to_float(curr)) == int(_to_float(prev))
	if fieldname in ("cutting_plan_yield_pct", "cutting_plan_utilization_pct"):
		return abs(_to_float(curr) - _to_float(prev)) <= 1e-6
	curr_empty = curr is None or (isinstance(curr, str) and not curr.strip())
	prev_empty = prev is None or (isinstance(prev, str) and not prev.strip())
	if curr_empty and prev_empty:
		return True
	if curr_empty or prev_empty:
		return False
	return str(curr) == str(prev)


def validate_cutting_job_opt2_integrity(job: Any, *, for_handoff: bool = False) -> None:
	"""Frappe controller hook guarding server-managed fields and OPT-2 handoff integrity.

	Safe no-op for purely Manual and COP Cutting Jobs.
	"""
	import frappe

	# 1. Block generic client edits to server-managed OPT-2 fields.
	if not job.flags.get("gf_opt2_server_write") and not job.is_new():
		before = job.get_doc_before_save() if hasattr(job, "get_doc_before_save") else None
		if before:
			for fieldname in SERVER_MANAGED_CJ_FIELDS:
				if job.meta.has_field(fieldname):
					prev_val = _get(before, fieldname)
					if not _opt2_field_matches(_get(job, fieldname), prev_val, fieldname):
						frappe.throw(
							f"Field '{fieldname}' is managed by the cutting optimization workflow and cannot be edited directly.",
							frappe.PermissionError,
						)
					_set(job, fieldname, prev_val)
			before_src = list(before.get("source_sheets") or [])
			curr_src = list(job.get("source_sheets") or [])
			before_by_name = {r.name: r for r in before_src if getattr(r, "name", None)}
			for r in curr_src:
				prev = before_by_name.get(getattr(r, "name", None))
				if prev is None:
					if any(_get(r, f) for f in SERVER_MANAGED_SOURCE_ROW_FIELDS):
						frappe.throw(
							"Cannot manually set optimizer ownership metadata on new source sheet rows.",
							frappe.PermissionError,
						)
				else:
					for f in SERVER_MANAGED_SOURCE_ROW_FIELDS:
						prev_val = _get(prev, f)
						if not _opt2_field_matches(_get(r, f), prev_val, f):
							frappe.throw(
								f"Source sheet field '{f}' is server-managed and cannot be edited directly.",
								frappe.PermissionError,
							)
						_set(r, f, prev_val)

	# 2. Purely Manual and COP jobs pass straight through untouched.
	applied_plan = job.get("applied_cutting_plan")
	active_plan = job.get("active_cutting_plan")
	if not applied_plan and not active_plan:
		return

	plan_name = applied_plan or active_plan
	if not plan_name or not frappe.db.exists("Glass Cutting Plan", plan_name):
		if for_handoff:
			frappe.throw(f"Linked Glass Cutting Plan {plan_name!r} does not exist.")
		return

	plan_row = frappe.db.get_value(
		"Glass Cutting Plan",
		plan_name,
		["plan_status", "input_fingerprint", "plan_payload_json", "shop_floor_ready"],
		as_dict=True,
	)
	if not plan_row:
		return

	payload = json.loads(plan_row.plan_payload_json) if plan_row.plan_payload_json else {}
	inputs, _results = deserialize_plan_groups(payload) if payload else ([], [])
	constraints = inputs[0].constraints if inputs else None
	sources = [
		{
			"item_code": s.item_code,
			"warehouse": s.warehouse,
			"batch_no": s.batch_no,
			"source_role": s.source_type,
			"qty_consumed": s.available_qty,
		}
		for inp in inputs
		for s in inp.sheets
	] if inputs else None

	ok, issues = check_applied_job_integrity(
		job,
		stored_plan_fingerprint=plan_row.input_fingerprint,
		stored_plan_status=plan_row.plan_status,
		stored_constraints=constraints,
		stored_sources=sources,
	)

	if not ok:
		# Mark draft plan status Stale automatically on demand/row edits (preserving historical audit).
		if not for_handoff and int(job.docstatus or 0) == 0 and applied_plan:
			if plan_row.plan_status != PlanStatus.STALE.value:
				frappe.db.set_value(
					"Glass Cutting Plan",
					applied_plan,
					{"plan_status": PlanStatus.STALE.value, "status_note": "; ".join(issues)[:500]},
					update_modified=True,
				)
				frappe.db.set_value(
					"Glass Cutting Plan Allocation",
					{"parent": applied_plan},
					"is_active",
					0,
					update_modified=False,
				)
			job.cutting_plan_status = PlanStatus.STALE.value
			return
		frappe.throw("OPT-2 Plan Integrity Error: " + " ".join(issues))

	if for_handoff and applied_plan and not int(plan_row.shop_floor_ready or 0):
		frappe.throw(f"Applied Glass Cutting Plan {applied_plan} is not shop-floor ready.")


def assert_cutting_job_handoff_valid(job: Any) -> None:
	"""Enforce OPT-2 validity right before Cutting Job submit or Repack #1 creation/posting."""
	validate_cutting_job_opt2_integrity(job, for_handoff=True)


def assert_stock_entry_opt2_handoff_valid(se_doc: Any) -> None:
	"""Guard alternate Stock Entry creation paths referencing a Cutting Job."""
	import frappe

	if se_doc.get("gf_glass_stock_flow") != "Raw to Cut WIP":
		return
	cj_name = se_doc.get("gf_cutting_job")
	if not cj_name or not frappe.db.exists("Cutting Job", cj_name):
		return
	cj = frappe.get_doc("Cutting Job", cj_name)
	if cj.get("applied_cutting_plan") or cj.get("active_cutting_plan"):
		assert_cutting_job_handoff_valid(cj)
		# Verify Stock Entry source batches match applied plan if applied_cutting_plan exists.
		if cj.get("applied_cutting_plan"):
			expected_batches = {
				(r.item_code, r.warehouse, r.batch_no)
				for r in (cj.get("source_sheets") or [])
				if r.batch_no
			}
			for item in se_doc.get("items") or []:
				if item.get("s_warehouse") and item.get("batch_no"):
					if (item.item_code, item.s_warehouse, item.batch_no) not in expected_batches:
						frappe.throw(
							f"Stock Entry row {item.idx} ({item.item_code}/{item.batch_no}) does not match "
							f"the applied Glass Cutting Plan {cj.applied_cutting_plan}."
						)


def check_expected_modified(actual_modified: Any, expected_modified: Any) -> None:
	"""Reject stale browser actions when the saved document changed since the UI loaded it."""
	if expected_modified and actual_modified and str(actual_modified) != str(expected_modified):
		raise OptimizationStaleError(
			"This document was modified in another session. Reload before retrying."
		)


def check_print_eligibility(
	cutting_job: Any,
	plan: Any,
	*,
	preview_draft: bool = False,
	can_preview_draft: bool = False,
	check_demand_freshness: bool = False,
) -> tuple[bool, bool, str]:
	"""Return ``(allowed, is_draft_watermark, reason)`` for workshop printing."""
	plan_name = str(_get(plan, "name") or "")
	status = str(_get(plan, "plan_status") or "")
	applied_name = str(_get(cutting_job, "applied_cutting_plan") or "")

	if status == PlanStatus.APPLIED.value and applied_name == plan_name:
		if not int(_get(plan, "shop_floor_ready") or 0):
			return False, False, f"Plan {plan_name} is not shop-floor ready."
		expected_rows_digest = str(_get(cutting_job, "applied_rows_digest") or "")
		if expected_rows_digest and compute_applied_rows_digest(cutting_job) != expected_rows_digest:
			return False, False, "Applied rows were modified after Apply; operational printing is blocked."
		if check_demand_freshness:
			raw_payload = _get(plan, "plan_payload_json")
			stored_fp = str(_get(plan, "input_fingerprint") or "")
			if raw_payload and stored_fp:
				try:
					payload = json.loads(raw_payload) if isinstance(raw_payload, str) else dict(raw_payload)
				except (TypeError, ValueError):
					return False, False, f"Plan {plan_name} payload is corrupted; operational printing is blocked."
				inputs, _results = deserialize_plan_groups(payload)
				if inputs:
					sources = [
						{
							"item_code": s.item_code,
							"warehouse": s.warehouse,
							"batch_no": s.batch_no,
							"source_role": s.source_type,
							"qty_consumed": s.available_qty,
						}
						for inp in inputs
						for s in inp.sheets
					]
					current_fp = compute_job_demand_fingerprint(
						cutting_job,
						selected_sources=sources,
						provider=str(_get(plan, "provider") or ""),
						constraints=inputs[0].constraints,
					)
					if current_fp != stored_fp:
						return False, False, f"Plan {plan_name} is stale because Cutting Job demand or configuration changed."
		return True, False, ""

	if status in (PlanStatus.STALE.value, PlanStatus.SUPERSEDED.value, PlanStatus.CLEARED.value, PlanStatus.INVALID.value, PlanStatus.INFEASIBLE.value, PlanStatus.REJECTED.value):
		return False, False, f"Operational printing is blocked for {status} plan {plan_name}."

	if preview_draft and can_preview_draft and int(_get(plan, "is_valid") or 0) and int(_get(plan, "shop_floor_ready") or 0):
		return True, True, "DRAFT — DO NOT CUT"

	return (
		False,
		False,
		f"Plan {plan_name} (status: {status}) is not the current approved and applied revision.",
	)


# ---------------------------------------------------------------------------
# Submitted Consumption Netting & Allocation Lifecycle Sync (OPT-2.5.3)
# ---------------------------------------------------------------------------


def compute_outstanding_allocation_qty(allocated_qty: float, consumed_qty: float) -> float:
	"""Pure helper: return remaining unconsumed soft allocation qty (never negative)."""
	alloc = max(0.0, _to_float(allocated_qty))
	cons = max(0.0, _to_float(consumed_qty))
	return max(0.0, round(alloc - cons, 6))


def get_submitted_cutting_consumption_by_job_source(
	cutting_job_names: Sequence[str],
	*,
	exclude_stock_entry: str | None = None,
) -> dict[tuple[str, str, str, str], float]:
	"""Return submitted Repack #1 physical consumption per ``(cutting_job, item_code, warehouse, batch_no)``.

	Handles BOTH ERPNext v16 ``Serial and Batch Bundle`` outward entries AND legacy direct
	``Stock Entry Detail.batch_no`` rows (mutually exclusive to prevent double counting).
	Draft (``docstatus=0``) and Cancelled (``docstatus=2``) Stock Entries contribute 0.
	"""
	import frappe

	clean = sorted({str(n) for n in cutting_job_names if n})
	if not clean:
		return {}

	params: dict[str, Any] = {"jobs": tuple(clean)}
	excl_sql = ""
	if exclude_stock_entry:
		excl_sql = "AND se.name != %(exclude_se)s"
		params["exclude_se"] = exclude_stock_entry

	sabb_rows = frappe.db.sql(
		f"""
		SELECT se.gf_cutting_job AS cutting_job,
		       sed.item_code,
		       COALESCE(NULLIF(sbe.warehouse, ''), sed.s_warehouse) AS warehouse,
		       sbe.batch_no,
		       SUM(ABS(sbe.qty)) AS qty
		FROM `tabStock Entry` se
		INNER JOIN `tabStock Entry Detail` sed
		        ON sed.parent = se.name AND sed.parenttype = 'Stock Entry'
		INNER JOIN `tabSerial and Batch Bundle` sabb
		        ON sabb.name = sed.serial_and_batch_bundle
		INNER JOIN `tabSerial and Batch Entry` sbe
		        ON sbe.parent = sabb.name AND sbe.parenttype = 'Serial and Batch Bundle'
		WHERE se.docstatus = 1
		  AND se.gf_created_by_glass_factory = 1
		  AND se.gf_glass_stock_flow = 'Raw to Cut WIP'
		  AND se.gf_cutting_job IN %(jobs)s
		  {excl_sql}
		  AND IFNULL(sed.s_warehouse, '') != ''
		  AND IFNULL(sed.t_warehouse, '') = ''
		  AND sabb.docstatus = 1
		  AND sabb.is_cancelled = 0
		  AND sbe.qty < 0
		  AND IFNULL(sbe.batch_no, '') != ''
		GROUP BY se.gf_cutting_job, sed.item_code, COALESCE(NULLIF(sbe.warehouse, ''), sed.s_warehouse), sbe.batch_no
		""",
		params,
		as_dict=True,
	)

	legacy_rows = frappe.db.sql(
		f"""
		SELECT se.gf_cutting_job AS cutting_job,
		       sed.item_code,
		       sed.s_warehouse AS warehouse,
		       sed.batch_no,
		       SUM(ABS(COALESCE(NULLIF(sed.transfer_qty, 0), sed.qty))) AS qty
		FROM `tabStock Entry` se
		INNER JOIN `tabStock Entry Detail` sed
		        ON sed.parent = se.name AND sed.parenttype = 'Stock Entry'
		WHERE se.docstatus = 1
		  AND se.gf_created_by_glass_factory = 1
		  AND se.gf_glass_stock_flow = 'Raw to Cut WIP'
		  AND se.gf_cutting_job IN %(jobs)s
		  {excl_sql}
		  AND IFNULL(sed.s_warehouse, '') != ''
		  AND IFNULL(sed.t_warehouse, '') = ''
		  AND IFNULL(sed.serial_and_batch_bundle, '') = ''
		  AND IFNULL(sed.batch_no, '') != ''
		GROUP BY se.gf_cutting_job, sed.item_code, sed.s_warehouse, sed.batch_no
		""",
		params,
		as_dict=True,
	)

	totals: dict[tuple[str, str, str, str], float] = {}
	for r in list(sabb_rows) + list(legacy_rows):
		key = (
			str(r.get("cutting_job") or ""),
			str(r.get("item_code") or ""),
			str(r.get("warehouse") or ""),
			str(r.get("batch_no") or ""),
		)
		if all(key):
			totals[key] = round(totals.get(key, 0.0) + _to_float(r.get("qty")), 6)
	return totals


def sync_cutting_job_plan_allocations(
	cutting_job_name: str,
	*,
	exclude_stock_entry: str | None = None,
) -> dict[str, Any]:
	"""Atomically and idempotently synchronize ``Glass Cutting Plan Allocation.is_active``.

	Called inside the existing DB transaction of Repack #1 ``on_submit`` and ``on_cancel``
	(never commits). Preserves allocation row history and ``qty_allocated`` verbatim.

	- Cancelled Cutting Job: all allocations ``is_active = 0``.
	- Active/Submitted Cutting Job with Applied plan: each allocation row becomes
	  ``is_active = 0`` once fully covered by submitted Repack #1 consumption, and
	  returns to ``is_active = 1`` if that Repack #1 is subsequently cancelled while
	  the Cutting Job remains active.
	- Never touches Superseded, Cleared, Stale, or other jobs' plans.
	"""
	import frappe

	if not cutting_job_name:
		return {"updated": 0, "deactivated": 0, "reactivated": 0}
	if not frappe.db.exists("DocType", "Glass Cutting Plan") or not frappe.db.exists(
		"DocType", "Glass Cutting Plan Allocation"
	):
		return {"updated": 0, "deactivated": 0, "reactivated": 0}
	cj_row = frappe.db.get_value("Cutting Job", cutting_job_name, ["docstatus", "status"], as_dict=True)
	if not cj_row:
		return {"updated": 0, "deactivated": 0, "reactivated": 0}

	cj_cancelled = int(cj_row.get("docstatus") or 0) == 2 or str(cj_row.get("status") or "") == "Cancelled"
	if cj_cancelled:
		plans = frappe.get_all(
			"Glass Cutting Plan",
			filters={"cutting_job": cutting_job_name},
			pluck="name",
		)
		if not plans:
			return {"updated": 0, "deactivated": 0, "reactivated": 0}
		active_names = frappe.get_all(
			"Glass Cutting Plan Allocation",
			filters={"parent": ["in", plans], "parenttype": "Glass Cutting Plan", "is_active": 1},
			pluck="name",
		)
		if active_names:
			frappe.db.set_value(
				"Glass Cutting Plan Allocation",
				{"name": ["in", active_names]},
				"is_active",
				0,
				update_modified=False,
			)
		return {"updated": len(active_names), "deactivated": len(active_names), "reactivated": 0}

	applied_plans = frappe.get_all(
		"Glass Cutting Plan",
		filters={"cutting_job": cutting_job_name, "plan_status": ["in", [PlanStatus.APPROVED.value, PlanStatus.APPLIED.value]]},
		pluck="name",
	)
	if not applied_plans:
		return {"updated": 0, "deactivated": 0, "reactivated": 0}

	consumed_pool = get_submitted_cutting_consumption_by_job_source(
		[cutting_job_name],
		exclude_stock_entry=exclude_stock_entry,
	)
	alloc_rows = frappe.get_all(
		"Glass Cutting Plan Allocation",
		filters={"parent": ["in", applied_plans], "parenttype": "Glass Cutting Plan"},
		fields=["name", "parent", "item_code", "warehouse", "batch_no", "qty_allocated", "is_active"],
		order_by="parent asc, idx asc, name asc",
	)
	deactivated = 0
	reactivated = 0
	for row in alloc_rows:
		key = (
			cutting_job_name,
			str(row.get("item_code") or ""),
			str(row.get("warehouse") or ""),
			str(row.get("batch_no") or ""),
		)
		qty_alloc = max(0.0, _to_float(row.get("qty_allocated")))
		avail_consumed = max(0.0, consumed_pool.get(key, 0.0))
		used_here = min(qty_alloc, avail_consumed)
		consumed_pool[key] = max(0.0, round(avail_consumed - used_here, 6))
		outstanding = compute_outstanding_allocation_qty(qty_alloc, used_here)
		desired_active = 1 if outstanding > 1e-6 else 0
		curr_active = 1 if int(row.get("is_active") or 0) else 0
		if desired_active != curr_active:
			frappe.db.set_value(
				"Glass Cutting Plan Allocation",
				row["name"],
				"is_active",
				desired_active,
				update_modified=False,
			)
			if desired_active == 0:
				deactivated += 1
			else:
				reactivated += 1
	return {"updated": deactivated + reactivated, "deactivated": deactivated, "reactivated": reactivated}


# ---------------------------------------------------------------------------
# Transactional Lock & Persistence Helpers (Frappe DB path)
# ---------------------------------------------------------------------------


def lock_cutting_job_and_competing_plans(cutting_job_name: str, resource_keys: Sequence[tuple[str, str, str]] = ()):
	"""Acquire row locks in global deterministic order to serialize concurrent planning.

	Locks physical stock rows (``Batch``, then ``Bin``) strictly BEFORE any plain
	``SELECT`` so under MariaDB ``REPEATABLE READ`` a competing transaction blocks
	before creating its MVCC consistent-read snapshot and sees 100% of committed
	``Glass Cutting Plan Allocation`` rows once unlocked.
	"""
	import frappe

	if not cutting_job_name:
		frappe.throw("Cutting Job must be saved before locking cutting plans.")

	can_rollback = not getattr(frappe.db, "_disable_transaction_control", 0)
	sorted_keys = sorted({(str(ic or ""), str(wh or ""), str(bn or "")) for ic, wh, bn in (resource_keys or ())})
	batch_nos = sorted({bn for _ic, _wh, bn in sorted_keys if bn})
	bin_pairs = sorted({(ic, wh) for ic, wh, _bn in sorted_keys if ic and wh})

	def _acquire():
		if can_rollback and not getattr(frappe.db, "transaction_writes", 0):
			frappe.db.rollback()
		# 1. Lock physical stock resources before any plain SELECT (creates lock barrier prior to MVCC snapshot)
		if batch_nos:
			frappe.db.sql(
				"SELECT name FROM `tabBatch` WHERE name IN %s ORDER BY name FOR UPDATE",
				(tuple(batch_nos),),
			)
		for ic, wh in bin_pairs:
			frappe.db.sql(
				"SELECT name FROM `tabBin` WHERE item_code = %s AND warehouse = %s FOR UPDATE",
				(ic, wh),
			)
		# 2. Lock target Cutting Job
		locked_job = frappe.get_doc("Cutting Job", cutting_job_name, for_update=True)
		# 3. Lock active competing Glass Cutting Plan rows in sorted order
		competing_names: list[str] = []
		for item_code, warehouse, batch_no in sorted_keys:
			rows = frappe.get_all(
				"Glass Cutting Plan Allocation",
				filters={
					"item_code": item_code,
					"warehouse": warehouse,
					"batch_no": batch_no,
					"is_active": 1,
					"parenttype": "Glass Cutting Plan",
				},
				pluck="parent",
			)
			competing_names.extend(rows)
		for pname in sorted(set(competing_names)):
			if frappe.db.exists("Glass Cutting Plan", pname):
				frappe.get_doc("Glass Cutting Plan", pname, for_update=True)
		return locked_job

	try:
		return _acquire()
	except frappe.QueryDeadlockError:
		if not can_rollback:
			raise
		frappe.flags.gf_lock_retries = int(getattr(frappe.flags, "gf_lock_retries", 0) or 0) + 1
		frappe.db.rollback()
		return _acquire()


def raise_for_opt_error(exc: Exception) -> None:
	"""Convert OPT-2 domain exceptions to Frappe errors cleanly."""
	import frappe

	if isinstance(exc, OptimizationPermissionError):
		frappe.throw(str(exc), frappe.PermissionError)
	if isinstance(exc, StockLookupError):
		frappe.throw(str(exc), title="Stock Lookup Failed")
	if isinstance(exc, (OptimizationConflictError, OptimizationStaleError, OptimizationInputError)):
		frappe.throw(str(exc))
	raise exc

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
	"cutting_plan_yield_pct",
	"cutting_plan_utilization_pct",
)

SERVER_MANAGED_SOURCE_ROW_FIELDS = (
	"gf_generated_by_plan",
	"gf_plan_row_digest",
)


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
				"qty_assigned": round(_to_float(_get(p, "qty_assigned") or _get(p, "qty_required")), 6),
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

	# Check qty_cut / qty_required alignment with stock_posting.py line 106 (qty_cut or qty_required)
	for idx, p in enumerate(_get(cutting_job, "pieces") or [], start=1):
		ref = str(_get(p, "name") or f"PIECE-ROW-{idx:03d}")
		expected_qty = round(_to_float(_get(p, "qty_assigned") or _get(p, "qty_required")))
		actual_placed = placed_by_row.get(ref, 0)
		if actual_placed == 0 and ref.startswith("PIECE-ROW-"):
			actual_placed = placed_by_item.get(str(_get(p, "final_item") or ""), 0)
		if actual_placed != expected_qty:
			gaps.append(
				f"Piece row {idx} ({ref}): plan places {actual_placed} unit(s), "
				f"job expects {expected_qty}."
			)
		raw_cut = _get(p, "qty_cut")
		raw_req = _to_float(_get(p, "qty_required"))
		effective_repack_qty = _to_float(raw_cut) if _to_float(raw_cut) > 0 else raw_req
		if abs(effective_repack_qty - expected_qty) > 1e-6:
			gaps.append(
				f"Piece row {idx} ({ref}): Repack #1 reads qty_cut or qty_required "
				f"({effective_repack_qty:g}), which differs from assigned qty ({expected_qty}). "
				"Align qty_cut or qty_required before Apply."
			)

	return len(gaps) == 0, gaps


def _build_projected_rows(plan_name: str, plan_payload: Mapping[str, Any]) -> dict[str, Any]:
	"""Build deterministic positional SHEET-001..NNN rows matching stock_posting.py."""
	allocs = _aggregate_plan_allocations(plan_payload)
	sheet_id_map: dict[tuple[str, str, str], str] = {}
	source_rows: list[dict[str, Any]] = []
	used_sheet_rows: list[dict[str, Any]] = []

	for idx, alloc in enumerate(allocs, start=1):
		sid = f"SHEET-{idx:03d}"
		key = (alloc["item_code"], alloc["warehouse"], alloc["batch_no"])
		sheet_id_map[key] = sid
		row = {
			"item_code": alloc["item_code"],
			"source_role": alloc["source_type"],
			"warehouse": alloc["warehouse"],
			"batch_no": alloc["batch_no"],
			"length_mm": alloc["length_mm"],
			"width_mm": alloc["width_mm"],
			"qty_consumed": float(alloc["qty_allocated"]),
			"gf_generated_by_plan": plan_name,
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


def preview_apply_plan(
	cutting_job: Any,
	plan: Any,
	*,
	backend: StockBackend,
	prior_applied_plan_name: str | None = None,
	posting_date: Any = None,
	posting_time: Any = None,
) -> ApplyPreview:
	"""Build a row-level diff preview and check every Apply precondition without mutating state."""
	job_name, _company = require_saved_draft_job(cutting_job)
	plan_name = str(_get(plan, "name") or "")
	rev = int(_get(plan, "revision_number") or 0)
	blockers: list[str] = []
	warnings: list[str] = []
	changes: list[ApplyRowChange] = []

	if str(_get(plan, "cutting_job") or "") != job_name:
		blockers.append(f"Plan {plan_name} belongs to a different Cutting Job.")
	status = str(_get(plan, "plan_status") or "")
	if status not in (PlanStatus.APPROVED.value, PlanStatus.APPLIED.value):
		blockers.append(f"Plan {plan_name} must be Approved before Apply (current status: {status}).")
	if not int(_get(plan, "shop_floor_ready") or 0) or not int(_get(plan, "is_valid") or 0) or not int(_get(plan, "is_complete") or 0):
		blockers.append(f"Plan {plan_name} is not complete, valid, and shop-floor ready.")

	raw_payload = _get(plan, "plan_payload_json")
	payload = json.loads(raw_payload) if isinstance(raw_payload, str) else dict(raw_payload or {})
	if not payload:
		blockers.append("Plan payload is missing.")
		return ApplyPreview(
			cutting_job=job_name,
			plan_name=plan_name,
			revision_number=rev,
			can_apply=False,
			blockers=blockers,
		)

	# Verify immutable digest.
	expected_digest = str(_get(plan, "plan_digest") or "")
	actual_digest = compute_plan_digest(payload)
	if not expected_digest or expected_digest != actual_digest:
		blockers.append("Plan digest mismatch: immutable plan payload appears altered.")

	# Verify independent geometry & stage validation.
	inputs, results = deserialize_plan_groups(payload)
	val = validate_multi_group_results(inputs, results)
	if not val["shop_floor_ready"]:
		blockers.append(f"Independent revalidation failed: {'; '.join(val['blocking_groups']) or val['status']}.")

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
		blockers.append("Cutting Job demand or configuration changed after this plan was generated (stale fingerprint).")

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
	blockers.extend(stock_errs)
	warnings.extend(stock_warns)

	# Check existing source_sheets ownership (never clear human/unmapped rows blindly).
	existing_sources = list(_get(cutting_job, "source_sheets") or [])
	allowed_owners = {p for p in (plan_name, prior_applied_plan_name) if p}
	for idx, row in enumerate(existing_sources, start=1):
		owner = str(_get(row, "gf_generated_by_plan") or "")
		digest = str(_get(row, "gf_plan_row_digest") or "")
		if not owner:
			blockers.append(
				f"Existing source sheet row {idx} ({_get(row, 'item_code')}) is manual/unmapped. "
				"Remove or reconcile it explicitly before applying an optimization plan "
				"(protected stock_posting.py maps SHEET-001..NNN positionally and would consume unmapped rows)."
			)
			changes.append(
				ApplyRowChange(
					action="conflict",
					table_name="source_sheets",
					row_key=f"SRC-{idx:03d}",
					before={"item_code": _get(row, "item_code"), "batch_no": _get(row, "batch_no")},
					reason="Unmapped/manual row blocks positional Repack #1 SHEET-001..NNN mapping.",
				)
			)
		elif owner not in allowed_owners:
			blockers.append(
				f"Existing source sheet row {idx} belongs to unexpected plan {owner}."
			)
		elif digest and compute_source_row_digest(row) != digest:
			blockers.append(
				f"Existing generated source sheet row {idx} was modified after Apply; reconcile before re-applying."
			)
			changes.append(
				ApplyRowChange(
					action="conflict",
					table_name="source_sheets",
					row_key=f"SRC-{idx:03d}",
					before={"item_code": _get(row, "item_code"), "batch_no": _get(row, "batch_no")},
					reason="Generated row was manually edited.",
				)
			)

	repack_ok, repack_gaps = check_repack_contract_compatibility(cutting_job, payload)
	if not repack_ok:
		blockers.extend(repack_gaps)

	projected = _build_projected_rows(plan_name, payload)
	for idx, row in enumerate(projected["source_sheets"], start=1):
		action = "replace" if idx <= len(existing_sources) and str(_get(existing_sources[idx - 1], "gf_generated_by_plan") or "") in allowed_owners else "add"
		changes.append(
			ApplyRowChange(
				action=action,
				table_name="source_sheets",
				row_key=f"SHEET-{idx:03d}",
				before=(
					{
						"item_code": _get(existing_sources[idx - 1], "item_code"),
						"batch_no": _get(existing_sources[idx - 1], "batch_no"),
						"qty_consumed": _get(existing_sources[idx - 1], "qty_consumed"),
					}
					if action == "replace"
					else None
				),
				after=row,
				reason="Mapped positionally for Repack #1 compatibility.",
			)
		)

	return ApplyPreview(
		cutting_job=job_name,
		plan_name=plan_name,
		revision_number=rev,
		can_apply=len(blockers) == 0,
		changes=changes,
		blockers=blockers,
		warnings=warnings,
		repack_compatible=repack_ok,
		repack_gaps=repack_gaps,
	)


def apply_plan_to_job_object(cutting_job: Any, plan: Any, *, projected: dict[str, Any]) -> str:
	"""Apply verified projected rows onto a Cutting Job doc/dict in place (keeps docstatus=0).

	Returns the new ``applied_rows_digest``.
	"""
	plan_name = str(_get(plan, "name") or "")
	rev = int(_get(plan, "revision_number") or 0)

	def _replace_table(field: str, rows: list[dict[str, Any]]) -> None:
		if hasattr(cutting_job, "set") and callable(cutting_job.set) and not isinstance(cutting_job, dict):
			cutting_job.set(field, [])
			for r in rows:
				cutting_job.append(field, dict(r))
		else:
			cutting_job[field] = [dict(r) for r in rows]

	_replace_table("source_sheets", projected["source_sheets"])
	_replace_table("optimization_used_sheets", projected["optimization_used_sheets"])
	_replace_table("optimization_placed_pieces", projected["optimization_placed_pieces"])
	_replace_table("optimization_remnants", projected["optimization_remnants"])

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


def preview_clear_plan(
	cutting_job: Any,
	*,
	pending_runs: Sequence[str] = (),
	allocations_count: int = 0,
) -> ClearPreview:
	"""Preview what Clear will remove vs preserve without altering human edits."""
	job_name, _company = require_saved_draft_job(cutting_job)
	plan_name = _get(cutting_job, "applied_cutting_plan") or _get(cutting_job, "active_cutting_plan")
	to_remove: list[ApplyRowChange] = []
	preserved: list[ApplyRowChange] = []
	conflicts: list[str] = []

	for idx, row in enumerate(_get(cutting_job, "source_sheets") or [], start=1):
		owner = str(_get(row, "gf_generated_by_plan") or "")
		digest = str(_get(row, "gf_plan_row_digest") or "")
		if not owner:
			preserved.append(
				ApplyRowChange(
					action="keep",
					table_name="source_sheets",
					row_key=f"SRC-{idx:03d}",
					before={"item_code": _get(row, "item_code"), "batch_no": _get(row, "batch_no")},
					reason="Manual row preserved.",
				)
			)
		elif digest and compute_source_row_digest(row) != digest:
			preserved.append(
				ApplyRowChange(
					action="conflict",
					table_name="source_sheets",
					row_key=f"SRC-{idx:03d}",
					before={"item_code": _get(row, "item_code"), "batch_no": _get(row, "batch_no")},
					reason="Generated row was manually edited; preserved for explicit reconciliation.",
				)
			)
			conflicts.append(
				f"Source sheet row {idx} ({_get(row, 'item_code')}) was edited after Apply and will be preserved."
			)
		else:
			to_remove.append(
				ApplyRowChange(
					action="remove",
					table_name="source_sheets",
					row_key=f"SRC-{idx:03d}",
					before={"item_code": _get(row, "item_code"), "batch_no": _get(row, "batch_no")},
					reason=f"Unchanged row generated by {owner}.",
				)
			)

	return ClearPreview(
		cutting_job=job_name,
		plan_name=plan_name,
		can_clear=True,
		pending_runs_to_cancel=list(pending_runs),
		allocations_to_release=int(allocations_count),
		rows_to_remove=to_remove,
		rows_preserved=preserved,
		conflicts=conflicts,
	)


def clear_plan_from_job_object(cutting_job: Any) -> ClearPreview:
	"""Detach OPT-2 plan and remove ONLY unchanged generated rows, preserving human edits."""
	preview = preview_clear_plan(cutting_job)
	kept_sources = []
	for row in _get(cutting_job, "source_sheets") or []:
		owner = str(_get(row, "gf_generated_by_plan") or "")
		digest = str(_get(row, "gf_plan_row_digest") or "")
		if not owner:
			kept_sources.append(row)
		elif digest and compute_source_row_digest(row) != digest:
			# Preserve edited row and clear ownership markers so user can reconcile manually.
			_set(row, "gf_generated_by_plan", "")
			_set(row, "gf_plan_row_digest", "")
			kept_sources.append(row)

	if hasattr(cutting_job, "set") and callable(cutting_job.set) and not isinstance(cutting_job, dict):
		cutting_job.set("source_sheets", kept_sources)
		cutting_job.set("optimization_used_sheets", [])
		cutting_job.set("optimization_placed_pieces", [])
		cutting_job.set("optimization_remnants", [])
	else:
		cutting_job["source_sheets"] = kept_sources
		cutting_job["optimization_used_sheets"] = []
		cutting_job["optimization_placed_pieces"] = []
		cutting_job["optimization_remnants"] = []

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
				if job.meta.has_field(fieldname) and _get(job, fieldname) != _get(before, fieldname):
					frappe.throw(
						f"Field '{fieldname}' is managed by the cutting optimization workflow and cannot be edited directly.",
						frappe.PermissionError,
					)
			before_src = list(before.get("source_sheets") or [])
			curr_src = list(job.get("source_sheets") or [])
			before_by_name = {r.name: r for r in before_src if getattr(r, "name", None)}
			for r in curr_src:
				prev = before_by_name.get(getattr(r, "name", None))
				if prev is None:
					if _get(r, "gf_generated_by_plan") or _get(r, "gf_plan_row_digest"):
						frappe.throw(
							"Cannot manually set optimizer ownership metadata on new source sheet rows.",
							frappe.PermissionError,
						)
				else:
					for f in SERVER_MANAGED_SOURCE_ROW_FIELDS:
						if _get(r, f) != _get(prev, f):
							frappe.throw(
								f"Source sheet field '{f}' is server-managed and cannot be edited directly.",
								frappe.PermissionError,
							)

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
# Transactional Lock & Persistence Helpers (Frappe DB path)
# ---------------------------------------------------------------------------


def lock_cutting_job_and_competing_plans(cutting_job_name: str, resource_keys: Sequence[tuple[str, str, str]] = ()):
	"""Acquire row locks in deterministic order: Cutting Job first, then sorted competing plans."""
	import frappe

	from glass_factory.glass_factory.stock_movements import lock_job

	locked_job = lock_job("Cutting Job", cutting_job_name)
	competing_names: list[str] = []
	if resource_keys:
		sorted_keys = sorted(set(resource_keys))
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

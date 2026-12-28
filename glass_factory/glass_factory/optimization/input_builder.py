"""Provider-independent optimization input builder with strict validation and material grouping."""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from glass_factory.glass_factory.optimization.config import (
	OptimizationSettings,
	load_optimization_settings,
	resolve_provider_name,
)
from glass_factory.glass_factory.optimization.exceptions import OptimizationInputError
from glass_factory.glass_factory.optimization.models import (
	CuttingConstraints,
	MaterialSpec,
	OptimizationInput,
	OptimizationResult,
	OptimizationSummary,
	PieceInput,
	SheetInput,
)

_GLS_CODE_RE = re.compile(
	r"^GLS-([A-Z0-9]+)-([0-9.]+)MM-([0-9.]+)X([0-9.]+)(?:-(.*))?$",
	re.IGNORECASE,
)


def _get(obj: Any, key: str, default: Any = None) -> Any:
	if isinstance(obj, Mapping):
		return obj.get(key, default)
	if hasattr(obj, "get") and callable(obj.get):
		val = obj.get(key)
		return default if val is None else val
	return getattr(obj, key, default)


def parse_glass_item_code(item_code: str | None) -> dict[str, Any]:
	"""Pure-Python parser for GLS-{TYPE}-{THICKNESS}MM-{LENGTH}X{WIDTH} item codes."""
	if not item_code:
		return {}
	match = _GLS_CODE_RE.match(str(item_code).strip())
	if not match:
		return {}
	suffix = (match.group(5) or "").upper()
	role = "Raw Sheet"
	if suffix == "REM" or suffix.endswith("-REM"):
		role = "Remnant"
	elif suffix == "CUT" or suffix.endswith("-CUT"):
		role = "Cut WIP"
	elif suffix:
		role = "Final"
	return {
		"base_glass_type": match.group(1).upper(),
		"thickness_mm": float(match.group(2)),
		"length_mm": float(match.group(3)),
		"width_mm": float(match.group(4)),
		"role": role,
		"suffix": suffix,
	}


def determine_geometry_scale(values: Iterable[float]) -> int:
	"""Determine exact integer scaling factor for geometry values without silent truncation.

	Returns:
	    1  when every value is an exact integer millimetre (e.g., 1200, 3.0)
	    10 when every value is an exact 0.1 mm increment (e.g., 3.5, 1200.2)

	Raises:
	    OptimizationInputError for booleans, non-finite numbers, or values finer than 0.1 mm.
	"""
	scale = 1
	for raw in values:
		if isinstance(raw, bool):
			raise OptimizationInputError(f"Dimension/kerf/trim value cannot be a boolean: {raw!r}.")
		try:
			dec = Decimal(str(raw))
		except (InvalidOperation, ValueError, TypeError) as exc:
			raise OptimizationInputError(f"Invalid numeric geometry value: {raw!r}.") from exc
		if not dec.is_finite():
			raise OptimizationInputError(f"Geometry value must be finite: {raw!r}.")
		if dec == dec.to_integral_value():
			continue
		scaled_10 = dec * Decimal(10)
		if scaled_10 == scaled_10.to_integral_value():
			scale = 10
			continue
		raise OptimizationInputError(
			f"Fractional millimetre value {raw!r} is finer than 0.1 mm precision and cannot be "
			"represented exactly without silent rounding."
		)
	return scale


def scale_to_int(value: float, scale: int, label: str = "value") -> int:
	"""Scale a validated millimetre value into an exact integer unit using Decimal arithmetic."""
	if isinstance(value, bool):
		raise OptimizationInputError(f"{label} cannot be a boolean.")
	try:
		dec = Decimal(str(value))
	except (InvalidOperation, ValueError, TypeError) as exc:
		raise OptimizationInputError(f"Invalid {label}: {value!r}.") from exc
	if not dec.is_finite():
		raise OptimizationInputError(f"{label} must be finite, got {value!r}.")
	scaled = dec * Decimal(scale)
	integral = scaled.to_integral_value()
	if scaled != integral:
		raise OptimizationInputError(
			f"{label} ({value!r}) cannot be scaled exactly by factor {scale} without rounding."
		)
	return int(integral)


def _validate_positive_dim(value: Any, label: str) -> float:
	if value is None or isinstance(value, bool) or (isinstance(value, str) and not value.strip()):
		raise OptimizationInputError(f"{label} is required and must be a finite number > 0.")
	try:
		num = float(value)
	except (TypeError, ValueError) as exc:
		raise OptimizationInputError(f"{label} ({value!r}) must be a valid number > 0.") from exc
	if not math.isfinite(num) or num <= 0:
		raise OptimizationInputError(f"{label} must be a finite number > 0, got {value!r}.")
	return num


def _validate_non_negative_dim(value: Any, label: str) -> float:
	if value is None or isinstance(value, bool) or (isinstance(value, str) and not value.strip()):
		raise OptimizationInputError(f"{label} must be a finite number >= 0.")
	try:
		num = float(value)
	except (TypeError, ValueError) as exc:
		raise OptimizationInputError(f"{label} ({value!r}) must be a valid number >= 0.") from exc
	if not math.isfinite(num) or num < 0:
		raise OptimizationInputError(f"{label} must be a finite number >= 0, got {value!r}.")
	return num


def _validate_positive_int_qty(value: Any, label: str) -> int:
	if value is None or isinstance(value, bool):
		raise OptimizationInputError(f"{label} must be a positive integer.")
	try:
		dec = Decimal(str(value))
	except (InvalidOperation, ValueError, TypeError) as exc:
		raise OptimizationInputError(f"{label} ({value!r}) must be a positive integer.") from exc
	if not dec.is_finite() or dec <= 0 or dec != dec.to_integral_value():
		raise OptimizationInputError(f"{label} must be a positive whole-number integer, got {value!r}.")
	return int(dec)


def validate_constraints(constraints: CuttingConstraints) -> None:
	_validate_non_negative_dim(constraints.kerf_mm, "kerf_mm")
	_validate_non_negative_dim(constraints.edge_trim_mm, "edge_trim_mm")
	_validate_non_negative_dim(constraints.min_remnant_width_mm, "min_remnant_width_mm")
	_validate_non_negative_dim(constraints.min_remnant_height_mm, "min_remnant_height_mm")
	_validate_non_negative_dim(constraints.min_remnant_area_m2, "min_remnant_area_m2")
	_validate_positive_dim(constraints.time_limit_sec, "time_limit_sec")
	if constraints.guillotine_stages is not None and constraints.guillotine_stages not in (2, 3, 4):
		raise OptimizationInputError(
			f"guillotine_stages must be 2, 3, 4, or None (Unlimited), got {constraints.guillotine_stages!r}."
		)
	if constraints.first_cut_orientation not in ("any", "vertical", "horizontal"):
		raise OptimizationInputError(
			"first_cut_orientation must be 'any', 'vertical', or 'horizontal'."
		)
	if constraints.cut_type not in ("Exact", "NonExact", "Homogenous", "Roadef2018"):
		raise OptimizationInputError(
			f"Unsupported cut_type {constraints.cut_type!r}. Expected Exact, NonExact, Homogenous, or Roadef2018."
		)
	determine_geometry_scale([constraints.kerf_mm, constraints.edge_trim_mm])


def expand_piece_unit_ids(
	*,
	piece_id: str,
	piece_row_ref: str = "",
	sales_order: str = "",
	sales_order_item: str = "",
	glass_specification: str = "",
	qty: int,
) -> tuple[str, ...]:
	"""Generate deterministic unique per-unit IDs tied to the job row, order line, and spec."""
	count = _validate_positive_int_qty(qty, f"Piece {piece_id} qty")
	parts = [
		re.sub(r"[^A-Za-z0-9_.-]+", "-", str(tok).strip()).strip("-")
		for tok in (sales_order, sales_order_item, piece_row_ref or piece_id, glass_specification)
		if str(tok or "").strip()
	]
	base = ":".join(parts[:3]) if parts else re.sub(r"[^A-Za-z0-9_.-]+", "-", str(piece_id).strip())
	digest = hashlib.sha256("|".join(parts or [piece_id]).encode("utf-8")).hexdigest()[:6].upper()
	return tuple(f"{base}-{digest}-U{idx:03d}" for idx in range(1, count + 1))


def allocate_group_time_budgets(
	groups: list[OptimizationInput],
	total_time_budget_sec: float,
	*,
	min_per_group_sec: float = 0.5,
) -> list[float]:
	"""Split one total request time budget across material groups proportionally to piece count."""
	total = _validate_positive_dim(total_time_budget_sec, "total_time_budget_sec")
	if not groups:
		return []
	if len(groups) == 1:
		return [round(total, 3)]
	weights = [max(1, g.total_required_pieces) for g in groups]
	total_weight = sum(weights)
	raw_budgets = [total * (w / total_weight) for w in weights]
	floor = min(min_per_group_sec, total / len(groups))
	budgets = [max(floor, b) for b in raw_budgets]
	# Rescale so total sum never exceeds total_time_budget_sec
	s = sum(budgets)
	if s > total:
		factor = total / s
		budgets = [round(b * factor, 3) for b in budgets]
	else:
		budgets = [round(b, 3) for b in budgets]
	return budgets


def aggregate_group_summaries(results: list[OptimizationResult]) -> OptimizationSummary:
	"""Aggregate area totals across material groups BEFORE computing percentages."""
	total_req = sum(r.summary.total_required_pieces for r in results)
	total_placed = sum(r.summary.total_placed_pieces for r in results)
	total_unplaced = sum(r.summary.total_unplaced_pieces for r in results)
	sheets = sum(r.summary.sheets_consumed for r in results)
	src_area = round(sum(r.summary.total_source_area_m2 for r in results), 6)
	usable_area = round(sum(r.summary.total_usable_area_m2 for r in results), 6)
	piece_area = round(sum(r.summary.total_useful_piece_area_m2 for r in results), 6)
	rem_area = round(sum(r.summary.total_reusable_remnant_area_m2 for r in results), 6)
	scrap_area = round(sum(r.summary.total_scrap_area_m2 for r in results), 6)
	kerf_area = round(sum(r.summary.total_kerf_loss_area_m2 for r in results), 6)
	trim_area = round(sum(r.summary.total_trim_loss_area_m2 for r in results), 6)
	other_area = round(sum(r.summary.total_other_unusable_area_m2 for r in results), 6)
	cut_losses = round(kerf_area + trim_area + other_area, 6)
	waste_area = round(scrap_area + cut_losses, 6)
	if src_area > 0:
		yield_pct = round((piece_area / src_area) * 100.0, 4)
		util_pct = round(((piece_area + rem_area) / src_area) * 100.0, 4)
		waste_pct = round((waste_area / src_area) * 100.0, 4)
	else:
		yield_pct = util_pct = waste_pct = 0.0
	return OptimizationSummary(
		total_required_pieces=total_req,
		total_placed_pieces=total_placed,
		total_unplaced_pieces=total_unplaced,
		sheets_consumed=sheets,
		total_source_area_m2=src_area,
		total_usable_area_m2=usable_area,
		total_useful_piece_area_m2=piece_area,
		total_reusable_remnant_area_m2=rem_area,
		total_scrap_area_m2=scrap_area,
		total_kerf_loss_area_m2=kerf_area,
		total_trim_loss_area_m2=trim_area,
		total_other_unusable_area_m2=other_area,
		total_cutting_losses_area_m2=cut_losses,
		total_waste_area_m2=waste_area,
		production_yield_percent=yield_pct,
		material_utilization_percent=util_pct,
		waste_percent=waste_pct,
	)


def compute_input_fingerprint(
	*,
	job_reference: str,
	company: str,
	material: MaterialSpec,
	sheets: list[SheetInput],
	pieces: list[PieceInput],
	constraints: CuttingConstraints,
) -> str:
	"""Compute deterministic SHA-256 fingerprint for a normalized OptimizationInput."""
	canonical = {
		"job_reference": job_reference,
		"company": company,
		"material": material.to_dict(),
		"sheets": [s.to_dict() for s in sheets],
		"pieces": [p.to_dict() for p in pieces],
		"constraints": constraints.to_dict(),
	}
	encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
	return hashlib.sha256(encoded).hexdigest()


def _validate_sheet(sheet: SheetInput, default_trim: float) -> None:
	if not sheet.sheet_id or not str(sheet.sheet_id).strip():
		raise OptimizationInputError("Sheet requires a non-empty sheet_id.")
	_validate_positive_dim(sheet.width_mm, f"Sheet {sheet.sheet_id} width_mm")
	_validate_positive_dim(sheet.height_mm, f"Sheet {sheet.sheet_id} height_mm")
	_validate_positive_int_qty(sheet.available_qty, f"Sheet {sheet.sheet_id} available_qty")
	trims = sheet.effective_trims(default_trim)
	for side, val in zip(("left", "right", "bottom", "top"), trims, strict=True):
		_validate_non_negative_dim(val, f"Sheet {sheet.sheet_id} trim_{side}_mm")
	if sheet.material_cost is not None:
		_validate_non_negative_dim(sheet.material_cost, f"Sheet {sheet.sheet_id} material_cost")
	determine_geometry_scale([sheet.width_mm, sheet.height_mm, *trims])


def _validate_piece(piece: PieceInput) -> None:
	if not piece.piece_id or not str(piece.piece_id).strip():
		raise OptimizationInputError("Piece requires a non-empty piece_id.")
	_validate_positive_dim(piece.width_mm, f"Piece {piece.piece_id} width_mm")
	_validate_positive_dim(piece.height_mm, f"Piece {piece.piece_id} height_mm")
	_validate_positive_int_qty(piece.qty, f"Piece {piece.piece_id} qty")
	determine_geometry_scale([piece.width_mm, piece.height_mm])


def build_optimization_inputs(
	*,
	job_reference: str,
	company: str,
	provider: str,
	sheets: list[SheetInput],
	pieces: list[PieceInput],
	constraints: CuttingConstraints,
	request_id: str | None = None,
	metadata: dict[str, Any] | None = None,
) -> list[OptimizationInput]:
	"""Validate and group sheets & pieces strictly by compatible MaterialSpec.

	Incompatible materials are never mixed in the same OptimizationInput.
	Piece groups without any compatible sheet still emit an OptimizationInput with
	sheets=[] so downstream providers cleanly report an infeasible material mismatch.
	"""
	if not job_reference or not str(job_reference).strip():
		raise OptimizationInputError("job_reference is required.")
	if not pieces:
		raise OptimizationInputError("At least one required piece must be provided.")

	validate_constraints(constraints)

	seen_sheet_ids: set[str] = set()
	sheets_by_material: dict[str, tuple[MaterialSpec, list[SheetInput]]] = {}
	for sheet in sheets:
		_validate_sheet(sheet, constraints.edge_trim_mm)
		if sheet.sheet_id in seen_sheet_ids:
			raise OptimizationInputError(f"Duplicate sheet_id {sheet.sheet_id!r}.")
		seen_sheet_ids.add(sheet.sheet_id)
		mkey = sheet.material.material_key
		if mkey not in sheets_by_material:
			sheets_by_material[mkey] = (sheet.material, [])
		sheets_by_material[mkey][1].append(sheet)

	seen_piece_ids: set[str] = set()
	pieces_by_material: dict[str, tuple[MaterialSpec, list[PieceInput]]] = {}
	for piece in pieces:
		_validate_piece(piece)
		if piece.piece_id in seen_piece_ids:
			raise OptimizationInputError(f"Duplicate piece_id {piece.piece_id!r}.")
		seen_piece_ids.add(piece.piece_id)
		mkey = piece.material.material_key
		if mkey not in pieces_by_material:
			pieces_by_material[mkey] = (piece.material, [])
		pieces_by_material[mkey][1].append(piece)

	base_req_id = request_id or f"OPT-{uuid.uuid4().hex[:12].upper()}"
	result_inputs: list[OptimizationInput] = []
	for group_idx, mkey in enumerate(sorted(pieces_by_material.keys())):
		mat_spec, group_pieces = pieces_by_material[mkey]
		group_sheets = sheets_by_material.get(mkey, (mat_spec, []))[1]
		group_req_id = base_req_id if len(pieces_by_material) == 1 else f"{base_req_id}-G{group_idx + 1}"
		fingerprint = compute_input_fingerprint(
			job_reference=job_reference,
			company=company,
			material=mat_spec,
			sheets=group_sheets,
			pieces=group_pieces,
			constraints=constraints,
		)
		group_meta = dict(metadata or {})
		group_meta.setdefault("geometry_scale", determine_geometry_scale(
			[
				constraints.kerf_mm,
				constraints.edge_trim_mm,
				*[v for s in group_sheets for v in (s.width_mm, s.height_mm, *s.effective_trims(constraints.edge_trim_mm))],
				*[v for p in group_pieces for v in (p.width_mm, p.height_mm)],
			]
		))
		if not group_sheets and sheets:
			group_meta["available_sheet_materials"] = sorted(sheets_by_material.keys())
		result_inputs.append(
			OptimizationInput(
				request_id=group_req_id,
				job_reference=job_reference,
				company=company,
				provider=provider,
				material=mat_spec,
				sheets=list(group_sheets),
				pieces=list(group_pieces),
				constraints=constraints,
				input_fingerprint=fingerprint,
				group_index=group_idx,
				metadata=group_meta,
			)
		)
	return result_inputs


def _material_from_row(row: Any, *, fallback_item_code: str = "") -> MaterialSpec:
	glass_type = (_get(row, "glass_type") or _get(row, "gf_base_glass_type") or "").strip().upper()
	thickness = _get(row, "thickness_mm")
	if thickness in (None, "", 0, 0.0):
		thickness = _get(row, "gf_thickness_mm")
	color = (_get(row, "color_or_tint") or _get(row, "color") or _get(row, "tint") or "").strip().upper()
	coating = (_get(row, "coating") or _get(row, "gf_coating") or "").strip().upper()
	raw_attrs = _get(row, "material_attributes") or _get(row, "attributes") or ()
	attrs: tuple[tuple[str, str], ...] = ()
	if isinstance(raw_attrs, Mapping):
		attrs = tuple((str(k), str(v)) for k, v in raw_attrs.items())
	elif isinstance(raw_attrs, (list, tuple)):
		pairs: list[tuple[str, str]] = []
		for item in raw_attrs:
			if isinstance(item, (list, tuple)) and len(item) == 2:
				pairs.append((str(item[0]), str(item[1])))
		attrs = tuple(pairs)

	parsed = parse_glass_item_code(fallback_item_code or _get(row, "item_code") or _get(row, "raw_sheet_item"))
	if not glass_type and parsed:
		glass_type = parsed["base_glass_type"]
	if thickness in (None, "", 0, 0.0) and parsed:
		thickness = parsed["thickness_mm"]

	if not glass_type:
		raise OptimizationInputError(
			f"Cannot determine glass_type for item {fallback_item_code!r}. "
			"Provide explicit glass_type or a standard GLS-{TYPE}-{THICKNESS}MM-... item code."
		)
	thickness_val = _validate_positive_dim(thickness, f"thickness_mm for {fallback_item_code or glass_type}")
	return MaterialSpec(
		glass_type=glass_type,
		thickness_mm=thickness_val,
		color_or_tint=color,
		coating=coating,
		attributes=attrs,
	)


def build_inputs_from_cutting_job(
	cutting_job: Any,
	*,
	settings: OptimizationSettings | Mapping[str, Any] | None = None,
	provider_override: str | None = None,
	constraints_override: CuttingConstraints | None = None,
	request_id: str | None = None,
) -> list[OptimizationInput]:
	"""Build material-grouped OptimizationInput objects from a Cutting Job doc or dict.

	Axis convention matching existing Cutting Job / GlassOptimizer Phase A:
	- Cutting Job ``length_mm`` maps to ``width_mm`` (X axis)
	- Cutting Job ``width_mm`` maps to ``height_mm`` (Y axis)

	Cutting Job dimensions are used verbatim without reinterpreting processing allowances.
	"""
	if isinstance(settings, OptimizationSettings):
		opt_settings = settings
	else:
		opt_settings = load_optimization_settings(settings, company=_get(cutting_job, "company") or None)

	provider = resolve_provider_name(opt_settings, provider_override)
	constraints = constraints_override or opt_settings.to_constraints()

	job_ref = str(_get(cutting_job, "name") or "").strip()
	if not job_ref:
		raise OptimizationInputError("Cutting Job requires a name/reference.")
	company = str(_get(cutting_job, "company") or opt_settings.company or "").strip()

	sheets: list[SheetInput] = []
	for idx, row in enumerate(_get(cutting_job, "source_sheets") or [], start=1):
		item_code = str(_get(row, "item_code") or "").strip()
		parsed = parse_glass_item_code(item_code)
		length_mm = _get(row, "length_mm") or parsed.get("length_mm")
		width_mm = _get(row, "width_mm") or parsed.get("width_mm")
		qty = _get(row, "qty_consumed")
		if qty in (None, ""):
			qty = 1
		source_role = str(_get(row, "source_role") or parsed.get("role") or "Raw Sheet").strip()
		if source_role not in ("Raw Sheet", "Remnant"):
			raise OptimizationInputError(
				f"Source sheet row {idx}: unsupported source_role {source_role!r}. Expected 'Raw Sheet' or 'Remnant'."
			)
		material = _material_from_row(row, fallback_item_code=item_code)
		raw_cost = _get(row, "material_cost")
		sheets.append(
			SheetInput(
				sheet_id=str(_get(row, "sheet_id") or f"SHEET-{idx:03d}"),
				item_code=item_code,
				material=material,
				width_mm=_validate_positive_dim(length_mm, f"Source sheet row {idx} length_mm"),
				height_mm=_validate_positive_dim(width_mm, f"Source sheet row {idx} width_mm"),
				available_qty=_validate_positive_int_qty(qty, f"Source sheet row {idx} qty_consumed"),
				source_type=source_role,
				warehouse=str(_get(row, "warehouse") or ""),
				batch_no=str(_get(row, "batch_no") or ""),
				source_row_ref=str(_get(row, "name") or f"SRC-{idx:03d}"),
				material_cost=None if raw_cost in (None, "") else float(raw_cost),
			)
		)

	pieces: list[PieceInput] = []
	for idx, row in enumerate(_get(cutting_job, "pieces") or [], start=1):
		raw_item = str(_get(row, "raw_sheet_item") or "").strip()
		final_item = str(_get(row, "final_item") or "").strip()
		cut_wip_item = str(_get(row, "cut_wip_item") or "").strip()
		length_mm = _get(row, "length_mm")
		width_mm = _get(row, "width_mm")
		qty = _get(row, "qty_assigned")
		if qty in (None, "", 0, 0.0):
			qty = _get(row, "qty_required")
		allow_rot = _get(row, "allow_rotation")
		if allow_rot in (None, ""):
			piece_rot = None
		else:
			piece_rot = bool(allow_rot) if not isinstance(allow_rot, str) else allow_rot.lower() in ("1", "true", "yes")
		material = _material_from_row(row, fallback_item_code=raw_item or final_item)
		piece_id = str(_get(row, "piece_id") or f"P{idx}")
		piece_row_ref = str(_get(row, "name") or f"PIECE-ROW-{idx:03d}")
		sales_order = str(_get(row, "sales_order") or "")
		sales_order_item = str(_get(row, "sales_order_item") or "")
		glass_spec = str(_get(row, "glass_specification") or "")
		qty_int = _validate_positive_int_qty(qty, f"Piece row {idx} qty")
		unit_ids = expand_piece_unit_ids(
			piece_id=piece_id,
			piece_row_ref=piece_row_ref,
			sales_order=sales_order,
			sales_order_item=sales_order_item,
			glass_specification=glass_spec,
			qty=qty_int,
		)
		grain = str(_get(row, "grain_or_coating_direction") or "").strip()
		if grain and piece_rot is None:
			piece_rot = False
		pieces.append(
			PieceInput(
				piece_id=piece_id,
				width_mm=_validate_positive_dim(length_mm, f"Piece row {idx} length_mm"),
				height_mm=_validate_positive_dim(width_mm, f"Piece row {idx} width_mm"),
				qty=qty_int,
				material=material,
				allow_rotation=piece_rot,
				cutting_job_row_ref=piece_row_ref,
				sales_order=sales_order,
				sales_order_item=sales_order_item,
				glass_specification=glass_spec,
				item_code=final_item or cut_wip_item,
				cut_wip_item=cut_wip_item,
				label=str(_get(row, "label") or final_item or piece_id),
				processing_flags=str(_get(row, "processing_flags") or ""),
				customer=str(_get(row, "customer") or ""),
				customer_name=str(_get(row, "customer_name") or ""),
				grain_or_coating_direction=grain,
				technical_summary=str(_get(row, "technical_summary") or ""),
				operations_summary=str(_get(row, "operations_summary") or _get(row, "processing_flags") or ""),
				deterministic_unit_ids=unit_ids,
			)
		)

	return build_optimization_inputs(
		job_reference=job_ref,
		company=company,
		provider=provider,
		sheets=sheets,
		pieces=pieces,
		constraints=constraints,
		request_id=request_id,
		metadata={"source": "Cutting Job", "axis_mapping": "length_mm->width_mm(X), width_mm->height_mm(Y)"},
	)

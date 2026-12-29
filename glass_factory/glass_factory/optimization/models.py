"""Provider-independent typed data models for glass cutting optimization."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from enum import Enum, StrEnum
from typing import Any


class ProviderType(StrEnum):
	MANUAL = "Manual"
	PACKINGSOLVER = "PackingSolver"
	COP = "COP"


class ExecutionMode(StrEnum):
	MANUAL = "manual"
	SYNCHRONOUS = "synchronous"
	EXTERNAL_ASYNC = "external_async"


class OptimizationStatus(StrEnum):
	VALID_COMPLETE = "valid_complete"
	VALID_PARTIAL = "valid_partial"
	INFEASIBLE = "infeasible"
	INVALID_OUTPUT = "invalid_output"
	TIMEOUT_WITH_INCUMBENT = "timeout_with_incumbent"
	TIMEOUT_NO_SOLUTION = "timeout_no_solution"
	PROVIDER_UNAVAILABLE = "provider_unavailable"
	EXECUTION_ERROR = "execution_error"
	AWAITING_EXTERNAL_RESULT = "awaiting_external_result"
	MANUAL_REQUIRED = "manual_required"
	CANCELLED = "cancelled"


class RunStatus(StrEnum):
	QUEUED = "Queued"
	RUNNING = "Running"
	COMPLETED = "Completed"
	TIMEOUT_WITH_INCUMBENT = "Timeout With Incumbent"
	TIMEOUT_NO_SOLUTION = "Timeout No Solution"
	INFEASIBLE = "Infeasible"
	PARTIAL = "Partial"
	FAILED = "Failed"
	CANCELLED = "Cancelled"
	PROVIDER_UNAVAILABLE = "Provider Unavailable"
	STALE = "Stale"


class PlanStatus(StrEnum):
	CANDIDATE = "Candidate"
	APPROVED = "Approved"
	APPLIED = "Applied"
	SUPERSEDED = "Superseded"
	STALE = "Stale"
	REJECTED = "Rejected"
	CLEARED = "Cleared"
	INVALID = "Invalid"
	INFEASIBLE = "Infeasible"


class OptimalityStatus(StrEnum):
	PROVEN_OPTIMAL = "proven_optimal"
	FEASIBLE_INCUMBENT = "feasible_incumbent"
	PROVEN_INFEASIBLE = "proven_infeasible"
	NOT_APPLICABLE = "not_applicable"


METRIC_DEFINITIONS: dict[str, str] = {
	"total_source_area_m2": "Sum of gross sheet areas (original width_mm * height_mm / 1e6) for all consumed sheets.",
	"total_usable_area_m2": "Sum of usable sheet areas after edge trimming.",
	"total_useful_piece_area_m2": "Sum of original areas of all placed required glass pieces.",
	"total_reusable_remnant_area_m2": "Sum of areas of remaining rectangular offcuts meeting remnant width, height, and area thresholds.",
	"total_scrap_area_m2": "Sum of areas of remaining rectangular offcuts below remnant reuse thresholds.",
	"total_kerf_loss_area_m2": "Area lost to saw/score blade kerf thickness along cutting lines inside usable sheet bounds.",
	"total_trim_loss_area_m2": "Area removed from outer sheet borders by edge trimming (source_area - usable_area).",
	"total_other_unusable_area_m2": "Any unexplained/unassigned unusable area not accounted for by pieces, remnants, scrap, kerf, or trim.",
	"total_cutting_losses_area_m2": "total_kerf_loss_area_m2 + total_trim_loss_area_m2 + total_other_unusable_area_m2.",
	"total_waste_area_m2": "total_scrap_area_m2 + total_cutting_losses_area_m2 (all non-piece, non-reusable area).",
	"production_yield_percent": "total_useful_piece_area_m2 / total_source_area_m2 * 100.",
	"material_utilization_percent": "(total_useful_piece_area_m2 + total_reusable_remnant_area_m2) / total_source_area_m2 * 100.",
	"waste_percent": "total_waste_area_m2 / total_source_area_m2 * 100 (equals 100 - material_utilization_percent).",
}


def _serialize_value(value: Any) -> Any:
	if isinstance(value, Enum):
		return value.value
	if hasattr(value, "to_dict") and callable(value.to_dict):
		return value.to_dict()
	if isinstance(value, dict):
		return {k: _serialize_value(v) for k, v in value.items()}
	if isinstance(value, (list, tuple)):
		return [_serialize_value(v) for v in value]
	return value


SAFE_RAW_SOLVER_METADATA_KEYS: frozenset[str] = frozenset({
	"objective",
	"cut_type",
	"geometry_scale",
	"solution_label",
	"is_proven_optimal",
	"is_proven_infeasible",
	"solver_time_sec",
	"precheck_infeasible",
	"reason",
	"contract",
	"sheet_count",
})

FORBIDDEN_COST_KEY_SUBSTRINGS: tuple[str, ...] = (
	"cost",
	"rate",
	"valuation",
	"price",
	"profit",
	"currency",
	"cost_basis",
	"bincost",
	"netcost",
	"bound",
	"leftovervalue",
)


def _is_forbidden_cost_key(key: Any) -> bool:
	key_lower = str(key).lower()
	return any(sub in key_lower for sub in FORBIDDEN_COST_KEY_SUBSTRINGS)


def _strip_forbidden_cost_keys(obj: Any) -> Any:
	if isinstance(obj, Mapping):
		return {
			k: _strip_forbidden_cost_keys(v)
			for k, v in obj.items()
			if not _is_forbidden_cost_key(k)
		}
	if isinstance(obj, list):
		return [_strip_forbidden_cost_keys(v) for v in obj]
	if isinstance(obj, tuple):
		return [_strip_forbidden_cost_keys(v) for v in obj]
	return obj


def _sanitize_raw_solver_metadata(meta: Any) -> dict[str, Any]:
	if not isinstance(meta, Mapping):
		return {}
	return {
		k: _strip_forbidden_cost_keys(v)
		for k, v in meta.items()
		if k in SAFE_RAW_SOLVER_METADATA_KEYS and not _is_forbidden_cost_key(k)
	}


def sanitize_plan_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
	"""Return a cost-stripped copy of a plan payload suitable for permlevel=0 storage."""
	cleaned = _strip_forbidden_cost_keys(dict(payload))
	groups = cleaned.get("groups")
	if isinstance(groups, list):
		sanitized_groups = []
		for grp in groups:
			if not isinstance(grp, Mapping):
				sanitized_groups.append(grp)
				continue
			grp_copy = dict(grp)
			inp = grp_copy.get("input")
			if isinstance(inp, Mapping):
				inp_copy = dict(inp)
				inp_copy.pop("remnant_preference_weight", None)
				grp_copy["input"] = inp_copy
			res = grp_copy.get("result")
			if isinstance(res, Mapping):
				res_copy = dict(res)
				if "raw_solver_metadata" in res_copy:
					res_copy["raw_solver_metadata"] = _sanitize_raw_solver_metadata(
						res_copy.get("raw_solver_metadata")
					)
				grp_copy["result"] = res_copy
			sanitized_groups.append(grp_copy)
		cleaned["groups"] = sanitized_groups
	return cleaned


def _fmt_thick(value: float) -> str:
	if float(value).is_integer():
		return str(int(value))
	return f"{float(value):g}"


@dataclass(frozen=True)
class MaterialSpec:
	glass_type: str
	thickness_mm: float
	color_or_tint: str = ""
	coating: str = ""
	attributes: tuple[tuple[str, str], ...] = ()

	@property
	def normalized_glass_type(self) -> str:
		return (self.glass_type or "").strip().upper()

	@property
	def normalized_color(self) -> str:
		return (self.color_or_tint or "").strip().upper()

	@property
	def normalized_coating(self) -> str:
		return (self.coating or "").strip().upper()

	@property
	def normalized_attributes(self) -> tuple[tuple[str, str], ...]:
		items = [
			(str(k).strip().upper(), str(v).strip().upper())
			for k, v in (self.attributes or ())
			if str(k).strip() and str(v).strip()
		]
		return tuple(sorted(items))

	@property
	def material_key(self) -> str:
		base = f"{self.normalized_glass_type}-{_fmt_thick(self.thickness_mm)}MM"
		if self.normalized_color:
			base = f"{base}-{self.normalized_color}"
		if self.normalized_coating:
			base = f"{base}-COAT_{self.normalized_coating}"
		for k, v in self.normalized_attributes:
			base = f"{base}-{k}_{v}"
		return base

	def to_dict(self) -> dict[str, Any]:
		data: dict[str, Any] = {
			"glass_type": self.normalized_glass_type,
			"thickness_mm": float(self.thickness_mm),
			"color_or_tint": self.normalized_color,
			"material_key": self.material_key,
		}
		if self.normalized_coating:
			data["coating"] = self.normalized_coating
		if self.normalized_attributes:
			data["attributes"] = [list(pair) for pair in self.normalized_attributes]
		return data


@dataclass(frozen=True)
class CuttingConstraints:
	kerf_mm: float = 3.0
	edge_trim_mm: float = 0.0
	guillotine_stages: int | None = 3
	allow_rotation: bool = True
	min_remnant_width_mm: float = 100.0
	min_remnant_height_mm: float = 100.0
	min_remnant_area_m2: float = 0.1
	time_limit_sec: float = 10.0
	prefer_existing_remnants: bool = True
	first_cut_orientation: str = "any"
	cut_type: str = "Exact"
	include_remnants: bool = True

	def to_dict(self) -> dict[str, Any]:
		return _serialize_value(asdict(self))


@dataclass(frozen=True)
class SheetInput:
	sheet_id: str
	item_code: str
	material: MaterialSpec
	width_mm: float
	height_mm: float
	available_qty: int
	source_type: str = "Raw Sheet"
	warehouse: str = ""
	batch_no: str = ""
	source_row_ref: str = ""
	material_cost: float | None = None
	trim_left_mm: float | None = None
	trim_right_mm: float | None = None
	trim_bottom_mm: float | None = None
	trim_top_mm: float | None = None
	sheet_instance_uid: str = ""
	expiry_date: str = ""
	fifo_rank: int = 0
	uom: str = "Nos"
	stock_uom: str = "Nos"
	conversion_factor: float = 1.0
	valuation_rate: float | None = None
	valuation_currency: str = ""
	valuation_source: str = ""
	valuation_is_estimate: bool = False
	cost_basis: str = "area"

	def effective_trims(self, default_edge_trim_mm: float) -> tuple[float, float, float, float]:
		"""Return (left, right, bottom, top) trim in mm."""
		left = default_edge_trim_mm if self.trim_left_mm is None else float(self.trim_left_mm)
		right = default_edge_trim_mm if self.trim_right_mm is None else float(self.trim_right_mm)
		bottom = default_edge_trim_mm if self.trim_bottom_mm is None else float(self.trim_bottom_mm)
		top = default_edge_trim_mm if self.trim_top_mm is None else float(self.trim_top_mm)
		return (left, right, bottom, top)

	@property
	def area_m2(self) -> float:
		return round((float(self.width_mm) * float(self.height_mm)) / 1_000_000.0, 6)

	def to_dict(self, *, include_costs: bool = True) -> dict[str, Any]:
		data: dict[str, Any] = {
			"sheet_id": self.sheet_id,
			"item_code": self.item_code,
			"material": self.material.to_dict(),
			"width_mm": float(self.width_mm),
			"height_mm": float(self.height_mm),
			"available_qty": int(self.available_qty),
			"source_type": self.source_type,
			"warehouse": self.warehouse,
			"batch_no": self.batch_no,
			"source_row_ref": self.source_row_ref,
			"trim_left_mm": self.trim_left_mm,
			"trim_right_mm": self.trim_right_mm,
			"trim_bottom_mm": self.trim_bottom_mm,
			"trim_top_mm": self.trim_top_mm,
			"sheet_instance_uid": self.sheet_instance_uid,
			"expiry_date": self.expiry_date,
			"fifo_rank": int(self.fifo_rank),
			"uom": self.uom,
			"stock_uom": self.stock_uom,
			"conversion_factor": float(self.conversion_factor),
		}
		if include_costs:
			data["cost_basis"] = self.cost_basis
			data["material_cost"] = self.material_cost
			data["valuation_rate"] = self.valuation_rate
			data["valuation_currency"] = self.valuation_currency
			data["valuation_source"] = self.valuation_source
			data["valuation_is_estimate"] = bool(self.valuation_is_estimate)
		return data


@dataclass(frozen=True)
class PieceInput:
	piece_id: str
	width_mm: float
	height_mm: float
	qty: int
	material: MaterialSpec
	allow_rotation: bool | None = None
	cutting_job_row_ref: str = ""
	sales_order: str = ""
	sales_order_item: str = ""
	glass_specification: str = ""
	item_code: str = ""
	cut_wip_item: str = ""
	label: str = ""
	processing_flags: str = ""
	customer: str = ""
	customer_name: str = ""
	grain_or_coating_direction: str = ""
	technical_summary: str = ""
	operations_summary: str = ""
	deterministic_unit_ids: tuple[str, ...] = ()

	def effective_allow_rotation(self, global_allow_rotation: bool) -> bool:
		if self.allow_rotation is None:
			return bool(global_allow_rotation)
		return bool(self.allow_rotation)

	@property
	def unit_area_m2(self) -> float:
		return round((float(self.width_mm) * float(self.height_mm)) / 1_000_000.0, 6)

	def to_dict(self) -> dict[str, Any]:
		return {
			"piece_id": self.piece_id,
			"width_mm": float(self.width_mm),
			"height_mm": float(self.height_mm),
			"qty": int(self.qty),
			"material": self.material.to_dict(),
			"allow_rotation": self.allow_rotation,
			"cutting_job_row_ref": self.cutting_job_row_ref,
			"sales_order": self.sales_order,
			"sales_order_item": self.sales_order_item,
			"glass_specification": self.glass_specification,
			"item_code": self.item_code,
			"cut_wip_item": self.cut_wip_item,
			"label": self.label,
			"processing_flags": self.processing_flags,
			"customer": self.customer,
			"customer_name": self.customer_name,
			"grain_or_coating_direction": self.grain_or_coating_direction,
			"technical_summary": self.technical_summary,
			"operations_summary": self.operations_summary,
			"deterministic_unit_ids": list(self.deterministic_unit_ids),
		}


@dataclass(frozen=True)
class OptimizationInput:
	request_id: str
	job_reference: str
	company: str
	provider: str
	material: MaterialSpec
	sheets: list[SheetInput]
	pieces: list[PieceInput]
	constraints: CuttingConstraints
	input_fingerprint: str
	group_index: int = 0
	metadata: dict[str, Any] = field(default_factory=dict)
	cost_basis: str = "area"
	cost_basis_notes: str = ""
	remnant_preference_mode: str = "none"
	remnant_preference_weight: float | None = None

	@property
	def total_required_pieces(self) -> int:
		return sum(int(p.qty) for p in self.pieces)

	def to_dict(self, *, include_costs: bool = True) -> dict[str, Any]:
		data: dict[str, Any] = {
			"request_id": self.request_id,
			"job_reference": self.job_reference,
			"company": self.company,
			"provider": self.provider,
			"material": self.material.to_dict(),
			"sheets": [s.to_dict(include_costs=include_costs) for s in self.sheets],
			"pieces": [p.to_dict() for p in self.pieces],
			"constraints": self.constraints.to_dict(),
			"input_fingerprint": self.input_fingerprint,
			"group_index": self.group_index,
			"metadata": _serialize_value(self.metadata) if include_costs else _strip_forbidden_cost_keys(_serialize_value(self.metadata)),
			"remnant_preference_mode": self.remnant_preference_mode,
		}
		if include_costs:
			data["cost_basis"] = self.cost_basis
			data["cost_basis_notes"] = self.cost_basis_notes
			data["remnant_preference_weight"] = self.remnant_preference_weight
		return data


@dataclass(frozen=True)
class ProviderCapabilities:
	provider_name: str
	execution_mode: ExecutionMode
	rectangular_cutting: bool = False
	guillotine_cutting: bool = False
	supported_guillotine_stages: tuple[int | None, ...] = ()
	rotation: bool = False
	per_piece_rotation: bool = False
	kerf: bool = False
	edge_trimming: bool = False
	multiple_sheet_sizes: bool = False
	existing_remnants: bool = False
	reusable_leftover_rectangles: bool = False
	cut_tree_and_sequence: bool = False
	external_async_or_file_based: bool = False
	optimality_proof: bool = False
	notes: str = ""

	def to_dict(self) -> dict[str, Any]:
		return _serialize_value(asdict(self))


@dataclass(frozen=True)
class Rect:
	x_mm: float
	y_mm: float
	width_mm: float
	height_mm: float

	@property
	def right_mm(self) -> float:
		return self.x_mm + self.width_mm

	@property
	def top_mm(self) -> float:
		return self.y_mm + self.height_mm

	@property
	def area_mm2(self) -> float:
		return self.width_mm * self.height_mm

	@property
	def area_m2(self) -> float:
		return (self.width_mm * self.height_mm) / 1_000_000.0

	def to_dict(self) -> dict[str, Any]:
		return {
			"x_mm": float(self.x_mm),
			"y_mm": float(self.y_mm),
			"width_mm": float(self.width_mm),
			"height_mm": float(self.height_mm),
		}


@dataclass
class UsedSheet:
	sheet_instance_id: str
	source_sheet_id: str
	item_code: str = ""
	batch_no: str = ""
	warehouse: str = ""
	source_type: str = "Raw Sheet"
	original_width_mm: float = 0.0
	original_height_mm: float = 0.0
	usable_x_mm: float = 0.0
	usable_y_mm: float = 0.0
	usable_width_mm: float = 0.0
	usable_height_mm: float = 0.0
	original_area_m2: float = 0.0
	usable_area_m2: float = 0.0
	used_piece_area_m2: float = 0.0
	reusable_remnant_area_m2: float = 0.0
	scrap_area_m2: float = 0.0
	kerf_loss_area_m2: float = 0.0
	trim_loss_area_m2: float = 0.0
	other_unusable_area_m2: float = 0.0
	remaining_area_m2: float = 0.0
	first_cut_orientation: str = ""
	guillotine_stages_used: int = 0
	material_cost: float | None = None
	sheet_instance_uid: str = ""
	valuation_source: str = ""
	valuation_currency: str = ""
	valuation_is_estimate: bool = False
	cost_basis: str = "area"

	def to_dict(self, *, include_costs: bool = True) -> dict[str, Any]:
		data = _serialize_value(asdict(self))
		if not include_costs:
			for key in ("material_cost", "valuation_source", "valuation_currency", "valuation_is_estimate", "cost_basis"):
				data.pop(key, None)
			return _strip_forbidden_cost_keys(data)
		return data


@dataclass
class PiecePlacement:
	placement_id: str
	piece_id: str
	unit_index: int
	sheet_instance_id: str
	source_sheet_id: str
	x_mm: float | None
	y_mm: float | None
	width_mm: float
	height_mm: float
	original_width_mm: float
	original_height_mm: float
	rotated: bool = False
	placement_sequence: int | None = None
	cutting_job_row_ref: str = ""
	sales_order: str = ""
	sales_order_item: str = ""
	glass_specification: str = ""
	item_code: str = ""
	cut_wip_item: str = ""
	label: str = ""
	customer: str = ""
	customer_name: str = ""
	operations_summary: str = ""
	deterministic_piece_uid: str = ""

	def to_dict(self) -> dict[str, Any]:
		return _serialize_value(asdict(self))


@dataclass
class CuttingTreeNode:
	node_id: int
	parent_node_id: int | None
	stage: int
	node_kind: str  # "sheet", "trim", "usable", "cut", "piece", "remnant", "scrap", "residual", "waste"
	x_mm: float
	y_mm: float
	width_mm: float
	height_mm: float
	child_node_ids: list[int] = field(default_factory=list)
	ref_id: str | None = None

	def to_dict(self) -> dict[str, Any]:
		return _serialize_value(asdict(self))


@dataclass
class GuillotineCut:
	sheet_instance_id: str
	sequence: int
	stage: int
	orientation: str  # "vertical" | "horizontal"
	position_mm: float
	kerf_mm: float
	parent_node_id: int
	parent_rect: Rect
	child_rects: list[Rect] = field(default_factory=list)
	child_node_ids: list[int] = field(default_factory=list)
	is_trailing_trim: bool = False

	def to_dict(self) -> dict[str, Any]:
		return _serialize_value(asdict(self))


@dataclass
class RemainingRectangle:
	rect_id: str
	sheet_instance_id: str
	source_sheet_id: str
	x_mm: float | None
	y_mm: float | None
	width_mm: float
	height_mm: float
	area_m2: float
	classification: str  # "reusable_remnant" | "scrap" | "kerf_loss" | "trim_loss" | "other_unusable"
	reusable: bool
	reason: str = ""

	def to_dict(self) -> dict[str, Any]:
		return _serialize_value(asdict(self))


@dataclass
class UnplacedPiece:
	piece_id: str
	missing_qty: int
	width_mm: float
	height_mm: float
	reason: str = ""

	def to_dict(self) -> dict[str, Any]:
		return _serialize_value(asdict(self))


@dataclass
class OptimizationSummary:
	total_required_pieces: int = 0
	total_placed_pieces: int = 0
	total_unplaced_pieces: int = 0
	sheets_consumed: int = 0
	total_source_area_m2: float = 0.0
	total_usable_area_m2: float = 0.0
	total_useful_piece_area_m2: float = 0.0
	total_reusable_remnant_area_m2: float = 0.0
	total_scrap_area_m2: float = 0.0
	total_kerf_loss_area_m2: float = 0.0
	total_trim_loss_area_m2: float = 0.0
	total_other_unusable_area_m2: float = 0.0
	total_cutting_losses_area_m2: float = 0.0
	total_waste_area_m2: float = 0.0
	production_yield_percent: float = 0.0
	material_utilization_percent: float = 0.0
	waste_percent: float = 0.0
	metric_definitions: dict[str, str] = field(default_factory=lambda: dict(METRIC_DEFINITIONS))

	def to_dict(self) -> dict[str, Any]:
		return _serialize_value(asdict(self))


@dataclass
class ValidationIssue:
	code: str
	severity: str  # "error" | "warning"
	message: str
	context: dict[str, Any] = field(default_factory=dict)

	def to_dict(self) -> dict[str, Any]:
		return _serialize_value(asdict(self))


@dataclass
class ValidationReport:
	is_valid: bool
	is_complete: bool
	has_guillotine_evidence: bool
	shop_floor_ready: bool
	recommended_status: OptimizationStatus
	checks_run: list[str] = field(default_factory=list)
	errors: list[ValidationIssue] = field(default_factory=list)
	warnings: list[ValidationIssue] = field(default_factory=list)
	area_reconciliation_diff_m2: float = 0.0

	def to_dict(self) -> dict[str, Any]:
		return _serialize_value(asdict(self))


@dataclass
class ExternalRequestPayload:
	action: str
	contract_type: str
	payload: dict[str, Any]
	instructions: str = ""

	def to_dict(self) -> dict[str, Any]:
		return _serialize_value(asdict(self))


@dataclass
class OptimizationResult:
	request_id: str
	provider: str
	solver_version: str
	input_fingerprint: str
	status: OptimizationStatus
	execution_duration_sec: float = 0.0
	optimality_status: OptimalityStatus = OptimalityStatus.NOT_APPLICABLE
	used_sheets: list[UsedSheet] = field(default_factory=list)
	placements: list[PiecePlacement] = field(default_factory=list)
	cutting_trees: dict[str, list[CuttingTreeNode]] = field(default_factory=dict)
	cutting_instructions: list[GuillotineCut] = field(default_factory=list)
	remaining_rectangles: list[RemainingRectangle] = field(default_factory=list)
	unplaced_pieces: list[UnplacedPiece] = field(default_factory=list)
	summary: OptimizationSummary = field(default_factory=OptimizationSummary)
	warnings: list[str] = field(default_factory=list)
	errors: list[str] = field(default_factory=list)
	validation_report: ValidationReport | None = None
	external_request: ExternalRequestPayload | None = None
	raw_solver_metadata: dict[str, Any] = field(default_factory=dict)
	approved: bool = False

	def to_dict(self, *, include_costs: bool = True) -> dict[str, Any]:
		data = _serialize_value(asdict(self))
		if not include_costs:
			for sheet in data.get("used_sheets") or []:
				for key in ("material_cost", "valuation_source", "valuation_currency", "valuation_is_estimate", "cost_basis"):
					sheet.pop(key, None)
			data["raw_solver_metadata"] = _sanitize_raw_solver_metadata(data.get("raw_solver_metadata"))
			return _strip_forbidden_cost_keys(data)
		return data


# ---------------------------------------------------------------------------
# OPT-2 Typed Models: Stock Selection, Multi-Group Results, Lifecycle Previews
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ValuationEvidence:
	rate_per_sheet: float | None
	currency: str
	source: str  # "batch_incoming_rate" | "warehouse_bin_estimate" | "missing"
	uom: str
	conversion_factor: float = 1.0
	is_estimate: bool = False
	notes: str = ""

	def to_dict(self, *, include_costs: bool = True) -> dict[str, Any]:
		if not include_costs:
			return {"source": "redacted", "is_estimate": bool(self.is_estimate), "available": self.rate_per_sheet is not None}
		return _serialize_value(asdict(self))


@dataclass(frozen=True)
class AllocationConflict:
	item_code: str
	warehouse: str
	batch_no: str
	conflict_level: str  # "firm" | "advisory"
	conflict_source: str  # "approved_plan" | "applied_plan" | "submitted_cutting_job" | "draft_cutting_job"
	qty_committed: float
	reference_label: str  # Redacted ("Restricted job") when caller lacks read permission
	is_restricted: bool = False

	def to_dict(self) -> dict[str, Any]:
		return _serialize_value(asdict(self))


@dataclass
class StockCandidate:
	candidate_id: str
	item_code: str
	warehouse: str
	batch_no: str
	source_type: str  # "Raw Sheet" | "Remnant"
	material: MaterialSpec
	length_mm: float
	width_mm: float
	physical_qty: float
	available_qty: float
	committed_firm_qty: float = 0.0
	committed_advisory_qty: float = 0.0
	expiry_date: str = ""
	fifo_rank: int = 0
	uom: str = "Nos"
	stock_uom: str = "Nos"
	conversion_factor: float = 1.0
	dimension_source: str = ""  # "batch" | "item" | "item_code"
	conflicts: list[AllocationConflict] = field(default_factory=list)
	valuation: ValuationEvidence | None = None
	selected: bool = False
	eligible: bool = True
	ineligible_reason: str = ""
	warnings: list[str] = field(default_factory=list)
	material_compatible: bool = True
	physically_suitable: bool = True
	suitability_status: str = "fits_all"  # "fits_all" | "fits_partial" | "cannot_fit_any" | "no_matching_material"
	suitability_note: str = ""
	usable_length_mm: float = 0.0
	usable_width_mm: float = 0.0

	def to_dict(self, *, include_costs: bool = False) -> dict[str, Any]:
		return {
			"candidate_id": self.candidate_id,
			"item_code": self.item_code,
			"warehouse": self.warehouse,
			"batch_no": self.batch_no,
			"source_type": self.source_type,
			"material": self.material.to_dict(),
			"length_mm": float(self.length_mm),
			"width_mm": float(self.width_mm),
			"physical_qty": float(self.physical_qty),
			"available_qty": float(self.available_qty),
			"committed_firm_qty": float(self.committed_firm_qty),
			"committed_advisory_qty": float(self.committed_advisory_qty),
			"expiry_date": self.expiry_date,
			"fifo_rank": int(self.fifo_rank),
			"uom": self.uom,
			"stock_uom": self.stock_uom,
			"conversion_factor": float(self.conversion_factor),
			"dimension_source": self.dimension_source,
			"conflicts": [c.to_dict() for c in self.conflicts],
			"valuation": self.valuation.to_dict(include_costs=include_costs) if self.valuation else None,
			"selected": bool(self.selected),
			"eligible": bool(self.eligible),
			"ineligible_reason": self.ineligible_reason,
			"warnings": list(self.warnings),
			"material_compatible": bool(self.material_compatible),
			"physically_suitable": bool(self.physically_suitable),
			"suitability_status": self.suitability_status,
			"suitability_note": self.suitability_note,
			"usable_length_mm": float(self.usable_length_mm),
			"usable_width_mm": float(self.usable_width_mm),
		}

	def to_public_dict(self, *, include_costs: bool = False) -> dict[str, Any]:
		return self.to_dict(include_costs=include_costs)


@dataclass
class StockSelectionResult:
	cutting_job: str
	company: str
	candidates: list[StockCandidate] = field(default_factory=list)
	warnings: list[str] = field(default_factory=list)
	errors: list[str] = field(default_factory=list)
	cost_basis_by_material: dict[str, str] = field(default_factory=dict)
	include_remnants: bool = True

	def to_dict(self, *, include_costs: bool = False) -> dict[str, Any]:
		return {
			"cutting_job": self.cutting_job,
			"company": self.company,
			"candidates": [c.to_dict(include_costs=include_costs) for c in self.candidates],
			"warnings": list(self.warnings),
			"errors": list(self.errors),
			"cost_basis_by_material": dict(self.cost_basis_by_material),
			"include_remnants": bool(self.include_remnants),
		}

	def to_public_dict(self, *, include_costs: bool = False) -> dict[str, Any]:
		return self.to_dict(include_costs=include_costs)


@dataclass
class GroupExecutionResult:
	group_index: int
	material_key: str
	opt_input: OptimizationInput
	result: OptimizationResult

	def to_dict(self, *, include_costs: bool = True) -> dict[str, Any]:
		return {
			"group_index": self.group_index,
			"material_key": self.material_key,
			"input": self.opt_input.to_dict(include_costs=include_costs),
			"result": self.result.to_dict(include_costs=include_costs),
		}


@dataclass
class MultiGroupOptimizationResult:
	request_id: str
	cutting_job: str
	company: str
	provider: str
	provider_version: str
	cut_type: str
	input_fingerprint: str
	groups: list[GroupExecutionResult] = field(default_factory=list)
	summary: OptimizationSummary = field(default_factory=OptimizationSummary)
	status: OptimizationStatus = OptimizationStatus.MANUAL_REQUIRED
	optimality_status: OptimalityStatus = OptimalityStatus.NOT_APPLICABLE
	is_valid: bool = False
	is_complete: bool = False
	shop_floor_ready: bool = False
	duration_sec: float = 0.0
	warnings: list[str] = field(default_factory=list)
	errors: list[str] = field(default_factory=list)

	def to_dict(self, *, include_costs: bool = True) -> dict[str, Any]:
		data = {
			"request_id": self.request_id,
			"cutting_job": self.cutting_job,
			"company": self.company,
			"provider": self.provider,
			"provider_version": self.provider_version,
			"cut_type": self.cut_type,
			"input_fingerprint": self.input_fingerprint,
			"groups": [g.to_dict(include_costs=include_costs) for g in self.groups],
			"summary": self.summary.to_dict(),
			"status": self.status.value,
			"optimality_status": self.optimality_status.value,
			"is_valid": bool(self.is_valid),
			"is_complete": bool(self.is_complete),
			"shop_floor_ready": bool(self.shop_floor_ready),
			"duration_sec": float(self.duration_sec),
			"warnings": list(self.warnings),
			"errors": list(self.errors),
		}
		if not include_costs:
			return sanitize_plan_payload(data)
		return data

	def to_public_dict(self, *, include_costs: bool = False) -> dict[str, Any]:
		return self.to_dict(include_costs=include_costs)


@dataclass
class PlanComparison:
	plan_a: dict[str, Any]
	plan_b: dict[str, Any]
	demand_changed: bool
	cost_basis_changed: bool
	deltas: dict[str, float | int] = field(default_factory=dict)
	warnings: list[str] = field(default_factory=list)

	def to_dict(self) -> dict[str, Any]:
		return _serialize_value(asdict(self))


@dataclass
class ApplyRowChange:
	action: str  # "add" | "replace" | "remove" | "keep" | "conflict"
	table_name: str
	row_key: str
	before: dict[str, Any] | None = None
	after: dict[str, Any] | None = None
	reason: str = ""

	def to_dict(self) -> dict[str, Any]:
		return _serialize_value(asdict(self))


@dataclass
class ApplyPreview:
	cutting_job: str
	plan_name: str
	revision_number: int
	can_apply: bool
	changes: list[ApplyRowChange] = field(default_factory=list)
	blockers: list[str] = field(default_factory=list)
	warnings: list[str] = field(default_factory=list)
	repack_compatible: bool = False
	repack_gaps: list[str] = field(default_factory=list)
	can_apply_directly: bool = False
	can_apply_with_reconciliation: bool = False
	requires_confirmation: bool = False
	plan_digest: str = ""
	doc_modified: str = ""
	source_sheets_fingerprint: str = ""
	preview_fingerprint: str = ""
	summary: dict[str, int] = field(default_factory=dict)
	reconciliation_rows: list[dict[str, Any]] = field(default_factory=list)

	def to_dict(self) -> dict[str, Any]:
		return _serialize_value(asdict(self))

	def to_public_dict(self, *, include_costs: bool = False) -> dict[str, Any]:
		return self.to_dict()


@dataclass
class ClearPreview:
	cutting_job: str
	plan_name: str | None
	can_clear: bool
	pending_runs_to_cancel: list[str] = field(default_factory=list)
	allocations_to_release: int = 0
	rows_to_remove: list[ApplyRowChange] = field(default_factory=list)
	rows_to_restore: list[ApplyRowChange] = field(default_factory=list)
	rows_preserved: list[ApplyRowChange] = field(default_factory=list)
	conflicts: list[str] = field(default_factory=list)

	def to_dict(self) -> dict[str, Any]:
		return _serialize_value(asdict(self))

	def to_public_dict(self, *, include_costs: bool = False) -> dict[str, Any]:
		return self.to_dict()

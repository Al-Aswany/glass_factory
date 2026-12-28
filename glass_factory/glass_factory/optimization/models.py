"""Provider-independent typed data models for glass cutting optimization."""

from __future__ import annotations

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


def _fmt_thick(value: float) -> str:
	if float(value).is_integer():
		return str(int(value))
	return f"{float(value):g}"


@dataclass(frozen=True)
class MaterialSpec:
	glass_type: str
	thickness_mm: float
	color_or_tint: str = ""

	@property
	def normalized_glass_type(self) -> str:
		return (self.glass_type or "").strip().upper()

	@property
	def normalized_color(self) -> str:
		return (self.color_or_tint or "").strip().upper()

	@property
	def material_key(self) -> str:
		base = f"{self.normalized_glass_type}-{_fmt_thick(self.thickness_mm)}MM"
		if self.normalized_color:
			return f"{base}-{self.normalized_color}"
		return base

	def to_dict(self) -> dict[str, Any]:
		return {
			"glass_type": self.normalized_glass_type,
			"thickness_mm": float(self.thickness_mm),
			"color_or_tint": self.normalized_color,
			"material_key": self.material_key,
		}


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

	def to_dict(self) -> dict[str, Any]:
		return {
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
			"material_cost": self.material_cost,
			"trim_left_mm": self.trim_left_mm,
			"trim_right_mm": self.trim_right_mm,
			"trim_bottom_mm": self.trim_bottom_mm,
			"trim_top_mm": self.trim_top_mm,
		}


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

	@property
	def total_required_pieces(self) -> int:
		return sum(int(p.qty) for p in self.pieces)

	def to_dict(self) -> dict[str, Any]:
		return {
			"request_id": self.request_id,
			"job_reference": self.job_reference,
			"company": self.company,
			"provider": self.provider,
			"material": self.material.to_dict(),
			"sheets": [s.to_dict() for s in self.sheets],
			"pieces": [p.to_dict() for p in self.pieces],
			"constraints": self.constraints.to_dict(),
			"input_fingerprint": self.input_fingerprint,
			"group_index": self.group_index,
			"metadata": _serialize_value(self.metadata),
		}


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

	def to_dict(self) -> dict[str, Any]:
		return _serialize_value(asdict(self))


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

	def to_dict(self) -> dict[str, Any]:
		return _serialize_value(asdict(self))

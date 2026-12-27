"""Deterministic glass Item resolution for the Phase 0 manual MVP."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass

import frappe
from frappe.utils import cint, flt

from glass_factory.glass_factory.settings_validation import get_area_uom

PROCESS_ORDER = ("POL", "BEV", "HOL", "SLT", "TMP", "SBL", "LAM")
SPEC_OPERATION_ORDER = ("POL", "BEV", "HOL", "SHOL", "SLT", "SSLT", "TMP", "SBL", "LAM")
VALID_ROLES = ("Raw Sheet", "Cut WIP", "Final", "Remnant", "Scrap")
BATCH_TRACKED_ROLES = ("Raw Sheet", "Remnant", "Cut WIP", "Final")
DEFAULT_GLASS_TYPES = ("CLEAR",)
ROLE_WAREHOUSE_FIELDS = {
	"Raw Sheet": "raw_warehouse",
	"Cut WIP": "cut_wip_warehouse",
	"Final": "final_goods_warehouse",
	"Remnant": "remnants_warehouse",
	"Scrap": "scrap_warehouse",
}


def calculate_sheet_area_m2(length_mm: float, width_mm: float) -> float:
	"""Canonical sheet area calculation in square meters from millimeter dimensions."""
	length = flt(length_mm)
	width = flt(width_mm)
	if length <= 0 or width <= 0:
		return 0.0
	return flt((length * width) / 1_000_000, 6)


@dataclass(frozen=True)
class GlassSpec:
	base_glass_type: str
	thickness_mm: float
	length_mm: float
	width_mm: float
	processing_flags: tuple[str, ...]

	@property
	def area_m2(self) -> float:
		return calculate_sheet_area_m2(self.length_mm, self.width_mm)

	@property
	def spec_key(self) -> str:
		flags = "-".join(self.processing_flags) if self.processing_flags else "CUT"
		return f"{self.base_glass_type}|{_fmt_num(self.thickness_mm)}|{_fmt_num(self.length_mm)}|{_fmt_num(self.width_mm)}|{flags}"


def resolve_row_items(row) -> dict[str, str | float]:
	"""Resolve/create raw, cut WIP, and final Items for a selling document row."""
	if not cint(row.get("gf_is_glass_item")):
		return {}

	from glass_factory.glass_factory.settings_validation import require_runtime_setup

	require_runtime_setup(scope="items")

	raw_item = row.get("gf_raw_sheet_item") or row.get("item_code")
	if not raw_item:
		frappe.throw(f"Row {row.idx}: Raw Sheet Item is required for glass items.")

	raw_doc = frappe.get_doc("Item", raw_item)
	_validate_role(raw_doc, ("Raw Sheet", "Remnant", ""))
	spec = spec_from_row(row, raw_doc)
	cut_item = ensure_cut_wip_item(raw_doc, spec)
	final_item = ensure_final_item(raw_doc, spec)

	row.gf_raw_sheet_item = raw_doc.name
	row.gf_cut_wip_item = cut_item
	row.gf_final_item = final_item
	row.gf_glass_specification = spec.spec_key
	row.gf_area_m2 = spec.area_m2
	row.gf_processing_flags = "-".join(spec.processing_flags)
	row.item_code = final_item

	return {
		"raw_item": raw_doc.name,
		"cut_wip_item": cut_item,
		"final_item": final_item,
		"area_m2": spec.area_m2,
	}


def spec_from_row(row, raw_doc=None) -> GlassSpec:
	raw_doc = raw_doc or frappe.get_doc("Item", row.get("gf_raw_sheet_item") or row.get("item_code"))
	raw_parsed = _parse_raw_item_code(raw_doc.name)
	base_type = row.get("gf_base_glass_type") or raw_parsed.get("base_glass_type")
	thickness = (
		flt(row.get("gf_thickness_mm"))
		or flt(raw_parsed.get("thickness_mm"))
	)
	length = flt(row.get("gf_length_mm"))
	width = flt(row.get("gf_width_mm"))

	if not base_type:
		frappe.throw(
			f"Row {row.idx}: Base glass type must be encoded in the raw sheet Item code "
			f"(for example GLS-CLEAR-8MM-3210X2250)."
		)
	validate_glass_type(base_type, context=f"Row {row.idx}")
	if thickness <= 0:
		frappe.throw(f"Row {row.idx}: Thickness must be greater than zero.")
	if length <= 0 or width <= 0:
		frappe.throw(f"Row {row.idx}: Length and width must be greater than zero.")

	return GlassSpec(
		base_glass_type=_code_part(base_type),
		thickness_mm=thickness,
		length_mm=length,
		width_mm=width,
		processing_flags=parse_processing_flags(row.get("gf_processing_flags")),
	)


def parse_processing_flags(value) -> tuple[str, ...]:
	"""Normalize process flags into the required fixed abbreviation order."""
	if not value:
		return ()

	tokens: set[str] = set()
	if isinstance(value, str):
		text = value.strip()
		if text.startswith("{") or text.startswith("["):
			try:
				decoded = json.loads(text)
			except Exception:
				decoded = text
			else:
				return parse_processing_flags(decoded)
		for token in re.split(r"[^A-Za-z0-9]+", text):
			if token:
				tokens.add(_process_alias(token))
	elif isinstance(value, dict):
		for key, enabled in value.items():
			if enabled:
				tokens.add(_process_alias(key))
	elif isinstance(value, (list, tuple, set)):
		for item in value:
			if item:
				tokens.add(_process_alias(str(item)))

	return tuple(flag for flag in PROCESS_ORDER if flag in tokens)


def _is_missing_dimension(value) -> bool:
	"""Return True only when a dimension was genuinely omitted (None or blank string).

	Explicit numeric zeros (0, 0.0, '0') and booleans are NOT considered missing so
	invalid zero inputs never silently fall back to configured defaults.
	"""
	if value is None:
		return True
	if isinstance(value, str) and not value.strip():
		return True
	return False


def _validate_positive_dimension(value, label: str, *, context: str = "Raw sheet Item") -> float:
	"""Validate a numeric glass dimension before item code generation."""
	if value is None or isinstance(value, bool) or (isinstance(value, str) and not value.strip()):
		frappe.throw(f"{context}: {label} is required and must be a finite number greater than zero.")
	try:
		numeric = float(value)
	except (TypeError, ValueError):
		frappe.throw(f"{context}: {label} ({value!r}) must be a valid number greater than zero.")
	if not math.isfinite(numeric):
		frappe.throw(f"{context}: {label} ({value!r}) must be a finite number greater than zero.")
	if numeric <= 0:
		frappe.throw(f"{context}: {label} must be greater than zero.")
	formatted = _fmt_num(numeric)
	if not formatted or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", formatted):
		frappe.throw(f"{context}: {label} ({value!r}) cannot be encoded cleanly in a glass item code.")
	parsed_back = float(formatted)
	if parsed_back <= 0:
		frappe.throw(f"{context}: {label} ({value!r}) rounds to zero and cannot be encoded in a glass item code.")
	return parsed_back


def get_configured_raw_sheet_defaults(settings=None) -> dict[str, float | None]:
	"""Return configured standard raw sheet dimensions from Glass Factory Settings, if any.

	Only tolerates an actually missing pre-migration schema when reading from Glass Factory
	Settings; never suppresses database, permission, or invalid configuration errors.
	"""
	if settings is None:
		if not frappe.db.exists("DocType", "Glass Factory Settings"):
			return {
				"default_sheet_length_mm": None,
				"default_sheet_width_mm": None,
				"default_sheet_area_m2": 0.0,
			}
		meta = frappe.get_meta("Glass Factory Settings")
		if not (meta.has_field("default_sheet_length_mm") and meta.has_field("default_sheet_width_mm")):
			return {
				"default_sheet_length_mm": None,
				"default_sheet_width_mm": None,
				"default_sheet_area_m2": 0.0,
			}
		settings = frappe.get_single("Glass Factory Settings")

	raw_length = settings.get("default_sheet_length_mm") if hasattr(settings, "get") else getattr(settings, "default_sheet_length_mm", None)
	raw_width = settings.get("default_sheet_width_mm") if hasattr(settings, "get") else getattr(settings, "default_sheet_width_mm", None)

	# Treat both-empty (or untouched Frappe Single 0.0/None when neither dimension was configured)
	# as unconfigured defaults, while still letting resolve_raw_sheet_dimensions validate explicit configs.
	length_missing = _is_missing_dimension(raw_length)
	width_missing = _is_missing_dimension(raw_width)
	if length_missing and width_missing:
		return {
			"default_sheet_length_mm": None,
			"default_sheet_width_mm": None,
			"default_sheet_area_m2": 0.0,
		}
	if not length_missing and not width_missing:
		try:
			lf = float(raw_length)
			wf = float(raw_width)
			if lf == 0.0 and wf == 0.0 and not isinstance(raw_length, bool) and not isinstance(raw_width, bool):
				return {
					"default_sheet_length_mm": None,
					"default_sheet_width_mm": None,
					"default_sheet_area_m2": 0.0,
				}
		except (TypeError, ValueError):
			pass

	length = _validate_positive_dimension(raw_length, "default_sheet_length_mm", context="Glass Factory Settings")
	width = _validate_positive_dimension(raw_width, "default_sheet_width_mm", context="Glass Factory Settings")
	return {
		"default_sheet_length_mm": length,
		"default_sheet_width_mm": width,
		"default_sheet_area_m2": calculate_sheet_area_m2(length, width),
	}


def resolve_raw_sheet_dimensions(
	length_mm=None,
	width_mm=None,
	settings=None,
) -> tuple[float, float]:
	"""Resolve raw sheet length and width in mm.

	Priority:
	1. Explicit valid length_mm and width_mm supplied together by the caller.
	2. Configured Default Sheet Length / Width in Glass Factory Settings.
	3. Clear validation error if neither is available or if only one dimension was supplied.
	"""
	length_missing = _is_missing_dimension(length_mm)
	width_missing = _is_missing_dimension(width_mm)

	if not length_missing and not width_missing:
		return (
			_validate_positive_dimension(length_mm, "length_mm"),
			_validate_positive_dimension(width_mm, "width_mm"),
		)

	if length_missing != width_missing:
		frappe.throw(
			"Raw sheet Item: both length_mm and width_mm must be provided together. "
			"Do not supply only one explicit sheet dimension."
		)

	defaults = get_configured_raw_sheet_defaults(settings=settings)
	def_length = defaults.get("default_sheet_length_mm")
	def_width = defaults.get("default_sheet_width_mm")
	if def_length and def_width:
		return (float(def_length), float(def_width))

	frappe.throw(
		"Raw sheet Item: length_mm and width_mm are required because no standard "
		"Raw Glass Sheet Defaults are configured in Glass Factory Settings."
	)


def ensure_raw_sheet_item(
	base_glass_type: str,
	thickness_mm: float,
	length_mm: float | None = None,
	width_mm: float | None = None,
) -> str:
	if not isinstance(base_glass_type, str) or not base_glass_type.strip():
		frappe.throw("Raw sheet Item: glass type is required.")
	validate_glass_type(base_glass_type, context="Raw sheet Item")
	thickness = _validate_positive_dimension(thickness_mm, "thickness_mm")
	length, width = resolve_raw_sheet_dimensions(length_mm=length_mm, width_mm=width_mm)
	spec = GlassSpec(_code_part(base_glass_type), thickness, length, width, ())
	item_code = _raw_item_code(spec)
	parsed = _parse_raw_item_code(item_code)
	if (
		not parsed
		or parsed.get("base_glass_type") != spec.base_glass_type
		or abs(flt(parsed.get("thickness_mm")) - spec.thickness_mm) > 1e-6
		or abs(flt(parsed.get("length_mm")) - spec.length_mm) > 1e-6
		or abs(flt(parsed.get("width_mm")) - spec.width_mm) > 1e-6
	):
		frappe.throw(f"Raw sheet Item: generated item code {item_code} failed round-trip validation.")
	return _ensure_item(
		item_code=item_code,
		role="Raw Sheet",
		spec=spec,
		item_group=_settings_value("raw_item_group") or _settings_value("default_item_group") or "All Item Groups",
		stock_uom=_settings_value("default_uom") or "Nos",
	)


def ensure_cut_wip_item(raw_doc, spec: GlassSpec) -> str:
	item_code = _cut_wip_item_code(spec)
	return _ensure_item(
		item_code=item_code,
		role="Cut WIP",
		spec=spec,
		item_group=_settings_value("cut_wip_item_group") or _settings_value("default_item_group") or raw_doc.item_group,
		stock_uom=raw_doc.stock_uom or _settings_value("default_uom") or "Nos",
	)


def ensure_final_item(raw_doc, spec: GlassSpec) -> str:
	item_code = _final_item_code(spec)
	return _ensure_item(
		item_code=item_code,
		role="Final",
		spec=spec,
		item_group=_settings_value("final_item_group") or _settings_value("default_item_group") or raw_doc.item_group,
		stock_uom=raw_doc.stock_uom or _settings_value("default_uom") or "Nos",
	)


def ensure_remnant_item(base_item, length_mm: float, width_mm: float) -> str:
	base_doc = frappe.get_doc("Item", base_item)
	base_parsed = _parse_raw_item_code(base_item)
	spec = GlassSpec(
		_code_part(base_parsed.get("base_glass_type") or "GLASS"),
		flt(base_parsed.get("thickness_mm")),
		flt(length_mm),
		flt(width_mm),
		(),
	)
	if spec.thickness_mm <= 0:
		frappe.throw(f"Cannot create remnant Item from {base_item}: missing thickness.")
	item_code = f"GLS-{spec.base_glass_type}-{_fmt_num(spec.thickness_mm)}MM-{_fmt_num(spec.length_mm)}X{_fmt_num(spec.width_mm)}-REM"
	return _ensure_item(
		item_code=item_code,
		role="Remnant",
		spec=spec,
		item_group=_settings_value("remnant_item_group") or _settings_value("default_item_group") or base_doc.item_group,
		stock_uom=base_doc.stock_uom or _settings_value("default_uom") or "Nos",
	)


def get_scrap_item() -> str:
	code = _settings_value("scrap_item") or _settings_value("scrap_item_code") or "Glass Scrap"
	if frappe.db.exists("Item", code):
		return code

	item = frappe.new_doc("Item")
	item.item_code = code
	item.item_name = code
	item.item_group = _settings_value("scrap_item_group") or _settings_value("default_item_group") or "All Item Groups"
	item.stock_uom = get_area_uom()
	item.is_stock_item = 1
	item.gf_glass_item_role = "Scrap"
	_ensure_item_default_warehouse(item, "Scrap")
	item.insert(ignore_permissions=True)
	return item.name


def item_role(item_code: str) -> str:
	role = frappe.db.get_value("Item", item_code, "gf_glass_item_role") or ""
	return role or infer_glass_role_from_item_code(item_code)


@frappe.whitelist()
def get_item_glass_meta(item_code: str) -> dict:
	"""Return role and dimensions parsed from a glass Item code."""
	from glass_factory.glass_factory.authorization import require_logged_in_glass_user

	require_logged_in_glass_user()
	parsed = _parse_raw_item_code(item_code) or {}
	return {
		"parsed": bool(parsed),
		"gf_glass_item_role": item_role(item_code),
		"gf_base_glass_type": parsed.get("base_glass_type", ""),
		"gf_thickness_mm": flt(parsed.get("thickness_mm")),
		"gf_length_mm": flt(parsed.get("length_mm")),
		"gf_width_mm": flt(parsed.get("width_mm")),
	}


def validate_final_item_matches_row(row) -> None:
	if not cint(row.get("gf_is_glass_item")):
		return
	final_item = row.get("gf_final_item")
	if not final_item or not frappe.db.exists("Item", final_item):
		frappe.throw(f"Row {row.idx}: Final glass Item must exist before submission.")
	if row.get("item_code") != final_item:
		frappe.throw(f"Row {row.idx}: Item Code must be the exact final glass Item {final_item}.")
	if item_role(final_item) != "Final":
		frappe.throw(f"Row {row.idx}: Final Item {final_item} must have glass role Final.")

	item_spec = spec_from_item_code(final_item)
	row_spec = spec_from_row(row)
	if item_spec.spec_key != row_spec.spec_key:
		frappe.throw(f"Row {row.idx}: Final Item specification does not match the row.")


def _ensure_item(item_code: str, role: str, spec: GlassSpec, item_group: str, stock_uom: str) -> str:
	if frappe.db.exists("Item", item_code):
		item = frappe.get_doc("Item", item_code)
		_validate_role(item, (role,))
		_update_glass_item_fields(item, role, spec)
		return item.name

	item = frappe.new_doc("Item")
	item.item_code = item_code
	item.item_name = item_code
	item.item_group = item_group or "All Item Groups"
	item.stock_uom = stock_uom or "Nos"
	item.is_stock_item = 1
	item.include_item_in_manufacturing = 0
	item.is_sales_item = 1 if role == "Final" else 0
	item.is_purchase_item = 1 if role in ("Raw Sheet", "Remnant") else 0
	if role in BATCH_TRACKED_ROLES:
		item.has_batch_no = 1
		item.has_serial_no = 0
	_update_glass_item_fields(item, role, spec)
	_ensure_item_default_warehouse(item, role)
	try:
		item.insert(ignore_permissions=True)
	except frappe.DuplicateEntryError:
		if not frappe.db.exists("Item", item_code):
			raise
	return item.name


def _update_glass_item_fields(item, role: str, spec: GlassSpec) -> None:
	changed = False
	if item.get("gf_glass_item_role") != role:
		item.gf_glass_item_role = role
		changed = True
	if role in BATCH_TRACKED_ROLES:
		if not cint(item.get("has_batch_no")):
			item.has_batch_no = 1
			changed = True
		if cint(item.get("has_serial_no")):
			item.has_serial_no = 0
			changed = True
	if _ensure_item_default_warehouse(item, role):
		changed = True
	if role in ("Raw Sheet", "Remnant"):
		if cint(item.get("is_sales_item")):
			item.is_sales_item = 0
			changed = True
		if not cint(item.get("is_purchase_item")):
			item.is_purchase_item = 1
			changed = True
	if changed and not item.is_new():
		item.save(ignore_permissions=True)


def _default_warehouse_for_role(role: str) -> str | None:
	fieldname = ROLE_WAREHOUSE_FIELDS.get(role)
	if not fieldname:
		return None
	return _settings_value(fieldname)


def _ensure_item_default_warehouse(item, role: str) -> bool:
	"""Set Item Default.default_warehouse from Glass Factory Settings for the item role."""
	warehouse = _default_warehouse_for_role(role)
	if not warehouse:
		return False

	company = frappe.db.get_value("Warehouse", warehouse, "company")
	if not company:
		company = frappe.defaults.get_defaults().company
	if not company:
		return False

	for row in item.get("item_defaults") or []:
		if row.company == company:
			if row.default_warehouse:
				return False
			row.default_warehouse = warehouse
			return True

	item.append("item_defaults", {"company": company, "default_warehouse": warehouse})
	return True


def backfill_glass_item_default_warehouse(item_code: str) -> bool:
	"""Populate missing default warehouse on an existing glass Item."""
	if not item_code or not frappe.db.exists("Item", item_code):
		return False

	item = frappe.get_doc("Item", item_code)
	role = item.get("gf_glass_item_role") or infer_glass_role_from_item_code(item_code)
	if not role:
		return False

	if not _ensure_item_default_warehouse(item, role):
		return False

	item.save(ignore_permissions=True)
	return True


def _raw_item_code(spec: GlassSpec) -> str:
	return f"GLS-{spec.base_glass_type}-{_fmt_num(spec.thickness_mm)}MM-{_fmt_num(spec.length_mm)}X{_fmt_num(spec.width_mm)}"


def _cut_wip_item_code(spec: GlassSpec) -> str:
	return f"GLS-{spec.base_glass_type}-{_fmt_num(spec.thickness_mm)}MM-{_fmt_num(spec.length_mm)}X{_fmt_num(spec.width_mm)}-CUT"


def _final_item_code(spec: GlassSpec) -> str:
	base = f"GLS-{spec.base_glass_type}-{_fmt_num(spec.thickness_mm)}MM-{_fmt_num(spec.length_mm)}X{_fmt_num(spec.width_mm)}"
	return f"{base}-{'-'.join(spec.processing_flags)}" if spec.processing_flags else base


def build_glass_item_code(
	glass_type: str,
	thickness_mm: float,
	length_mm: float,
	width_mm: float,
	*,
	polish: bool = False,
	bevel: bool = False,
	hole_count: int = 0,
	special_hole_count: int = 0,
	slot_count: int = 0,
	special_slot_count: int = 0,
	temper: bool = False,
	sandblast: bool = False,
	laminate: bool = False,
) -> str:
	"""Build a deterministic glass item code preview from explicit specification fields."""
	base = (
		f"GLS-{_code_part(glass_type)}-{_fmt_num(thickness_mm)}MM-"
		f"{_fmt_num(length_mm)}X{_fmt_num(width_mm)}"
	)
	operations = build_glass_operation_code(
		polish=polish,
		bevel=bevel,
		hole_count=hole_count,
		special_hole_count=special_hole_count,
		slot_count=slot_count,
		special_slot_count=special_slot_count,
		temper=temper,
		sandblast=sandblast,
		laminate=laminate,
	)
	return f"{base}-{operations}" if operations else base


def build_glass_operation_code(
	*,
	polish: bool = False,
	bevel: bool = False,
	hole_count: int = 0,
	special_hole_count: int = 0,
	slot_count: int = 0,
	special_slot_count: int = 0,
	temper: bool = False,
	sandblast: bool = False,
	laminate: bool = False,
) -> str:
	"""Return the stable operation suffix for a glass specification preview."""
	parts: list[str] = []
	count_ops = {
		"HOL": cint(hole_count),
		"SHOL": cint(special_hole_count),
		"SLT": cint(slot_count),
		"SSLT": cint(special_slot_count),
	}
	bool_ops = {
		"POL": polish,
		"BEV": bevel,
		"TMP": temper,
		"SBL": sandblast,
		"LAM": laminate,
	}

	for op in SPEC_OPERATION_ORDER:
		if op in count_ops:
			count = count_ops[op]
			if count > 0:
				parts.append(f"{op}{count:02d}")
		elif bool_ops.get(op):
			parts.append(op)

	return "-".join(parts)


def build_final_item_code_from_spec(spec) -> str:
	"""Build item code preview from a Glass Product Specification document or mapping."""
	return build_glass_item_code(
		spec.get("glass_type") if hasattr(spec, "get") else spec.glass_type,
		flt(spec.get("thickness_mm") if hasattr(spec, "get") else spec.thickness_mm),
		flt(spec.get("length_mm") if hasattr(spec, "get") else spec.length_mm),
		flt(spec.get("width_mm") if hasattr(spec, "get") else spec.width_mm),
		polish=cint(spec.get("polish") if hasattr(spec, "get") else spec.polish),
		bevel=cint(spec.get("bevel") if hasattr(spec, "get") else spec.bevel),
		hole_count=cint(spec.get("hole_count") if hasattr(spec, "get") else spec.hole_count),
		special_hole_count=cint(
			spec.get("special_hole_count") if hasattr(spec, "get") else spec.special_hole_count
		),
		slot_count=cint(spec.get("slot_count") if hasattr(spec, "get") else spec.slot_count),
		special_slot_count=cint(
			spec.get("special_slot_count") if hasattr(spec, "get") else spec.special_slot_count
		),
		temper=cint(spec.get("temper") if hasattr(spec, "get") else spec.temper),
		sandblast=cint(spec.get("sandblast") if hasattr(spec, "get") else spec.sandblast),
		laminate=cint(spec.get("laminate") if hasattr(spec, "get") else spec.laminate),
	)


def spec_from_glass_product_specification(spec) -> GlassSpec:
	"""Build a cut/final GlassSpec from a Glass Product Specification document."""
	validate_glass_type(spec.get("glass_type"), context="Glass type")
	thickness = flt(spec.get("thickness_mm"))
	length = flt(spec.get("length_mm"))
	width = flt(spec.get("width_mm"))
	if thickness <= 0:
		frappe.throw("Thickness must be greater than zero.")
	if length <= 0 or width <= 0:
		frappe.throw("Length and width must be greater than zero.")
	return GlassSpec(
		_code_part(spec.get("glass_type")),
		thickness,
		length,
		width,
		(),
	)


def ensure_raw_item_from_spec(spec) -> str:
	"""Reuse or create the Raw Sheet (or reusable Remnant) Item for a Glass Product Specification."""
	raw_item = spec.get("raw_sheet_item")
	if raw_item:
		raw_doc = frappe.get_doc("Item", raw_item)
		if cint(raw_doc.get("disabled")):
			frappe.throw(f"Raw Sheet Item {raw_item} is disabled.")
		role = raw_doc.get("gf_glass_item_role") or infer_glass_role_from_item_code(raw_doc.name)
		if role not in ("Raw Sheet", "Remnant"):
			frappe.throw("Raw Sheet Item must be a Glass Raw Sheet or reusable Remnant item.")
		return raw_doc.name

	length = flt(spec.get("raw_sheet_length_mm"))
	width = flt(spec.get("raw_sheet_width_mm"))
	if length <= 0 or width <= 0:
		frappe.throw("Raw Sheet Item is required before generating items.")

	return ensure_raw_sheet_item(
		spec.get("glass_type"),
		flt(spec.get("thickness_mm")),
		length,
		width,
	)


def ensure_cut_wip_item_from_spec(spec, raw_doc) -> str:
	"""Reuse or create the Cut WIP Item for a Glass Product Specification."""
	glass_spec = spec_from_glass_product_specification(spec)
	return ensure_cut_wip_item(raw_doc, glass_spec)




def ensure_final_item_from_spec(spec, raw_doc) -> str:
	"""Reuse or create the Final Item using the specification item code preview."""
	item_code = build_final_item_code_from_spec(spec)
	if not item_code:
		frappe.throw("Cannot generate items because the item code preview is empty.")

	glass_spec = spec_from_glass_product_specification(spec)
	return _ensure_item(
		item_code=item_code,
		role="Final",
		spec=glass_spec,
		item_group=_settings_value("final_item_group") or _settings_value("default_item_group") or raw_doc.item_group,
		stock_uom=piece_stock_uom(raw_doc),
	)


def piece_stock_uom(raw_doc=None) -> str:
	"""Stock UOM for cut and finished glass: pieces, never the area UOM it is sold in."""
	from glass_factory.glass_factory.settings_validation import find_area_uom_name

	area_uom = find_area_uom_name()
	for candidate in (
		getattr(raw_doc, "stock_uom", None) if raw_doc else None,
		_settings_value("default_uom"),
		"Nos",
	):
		if candidate and candidate != area_uom:
			return candidate
	return "Nos"


def generate_items_from_spec(spec) -> dict[str, str]:
	"""Generate or reuse Raw Sheet, Cut WIP, and Final Items for a specification."""
	from glass_factory.glass_factory.settings_validation import require_runtime_setup

	require_runtime_setup(scope="items")

	spec.update_item_code_preview()
	if not spec.item_code_preview:
		frappe.throw("Cannot generate items because the item code preview is empty.")

	raw_item = ensure_raw_item_from_spec(spec)
	raw_doc = frappe.get_doc("Item", raw_item)
	cut_item = ensure_cut_wip_item_from_spec(spec, raw_doc)
	final_item = ensure_final_item_from_spec(spec, raw_doc)

	return {
		"raw_item_code": raw_item,
		"cut_wip_item_code": cut_item,
		"final_item_code": final_item,
	}


def spec_is_used_in_transaction(spec_name: str) -> bool:
	"""Return True when the specification is referenced by a selling transaction."""
	for child_doctype in ("Quotation Item", "Sales Order Item"):
		if frappe.db.exists(
			child_doctype,
			{"gf_glass_specification": spec_name, "gf_from_glass_specification": 1},
		):
			return True
	return False


def _parse_raw_item_code(item_code: str) -> dict[str, str | float]:
	match = re.match(r"^GLS-([A-Z0-9]+)-([0-9.]+)MM-([0-9.]+)X([0-9.]+)", item_code or "", re.IGNORECASE)
	if not match:
		return {}
	return {
		"base_glass_type": match.group(1).upper(),
		"thickness_mm": flt(match.group(2)),
		"length_mm": flt(match.group(3)),
		"width_mm": flt(match.group(4)),
	}


def processing_flags_from_item_code(item_code: str) -> tuple[str, ...]:
	parsed = _parse_raw_item_code(item_code)
	if not parsed or infer_glass_role_from_item_code(item_code) != "Final":
		return ()

	suffix = re.sub(
		rf"^GLS-{parsed['base_glass_type']}-{_fmt_num(parsed['thickness_mm'])}MM-"
		rf"{_fmt_num(parsed['length_mm'])}X{_fmt_num(parsed['width_mm'])}-?",
		"",
		item_code.upper(),
	)
	return parse_processing_flags(suffix) if suffix else ()


def spec_from_item_code(item_code: str) -> GlassSpec:
	parsed = _parse_raw_item_code(item_code)
	if not parsed:
		frappe.throw(f"Item {item_code}: cannot parse glass specification from item code.")
	validate_glass_type(parsed["base_glass_type"], context=f"Item {item_code}")
	return GlassSpec(
		_code_part(parsed["base_glass_type"]),
		flt(parsed["thickness_mm"]),
		flt(parsed["length_mm"]),
		flt(parsed["width_mm"]),
		processing_flags_from_item_code(item_code),
	)


def infer_glass_role_from_item_code(item_code: str) -> str:
	"""Infer glass Item role from deterministic GLS-* naming."""
	code = (item_code or "").upper()
	if not code.startswith("GLS-"):
		return ""

	scrap_item = _settings_value("scrap_item") or _settings_value("scrap_item_code") or "Glass Scrap"
	if code == scrap_item.upper():
		return "Scrap"
	if code.endswith("-REM"):
		return "Remnant"
	if code.endswith("-CUT"):
		return "Cut WIP"

	base_match = re.match(r"^GLS-([A-Z0-9]+)-([0-9.]+)MM-([0-9.]+)X([0-9.]+)(?:-(.*))?$", code)
	if not base_match:
		return ""
	suffix = base_match.group(5) or ""
	if not suffix:
		return "Raw Sheet"
	if suffix in PROCESS_ORDER or any(flag in suffix.split("-") for flag in PROCESS_ORDER):
		return "Final"
	return ""


def backfill_glass_item_fields(item_code: str) -> bool:
	"""Populate missing glass role on an existing glass Item from its code."""
	if not item_code or not frappe.db.exists("Item", item_code):
		return False

	item = frappe.get_doc("Item", item_code)
	if item.get("gf_glass_item_role"):
		return False

	role = infer_glass_role_from_item_code(item_code)
	if not role:
		return False

	item.gf_glass_item_role = role
	item.save(ignore_permissions=True)
	return True


def _validate_role(item, allowed: tuple[str, ...]) -> None:
	role = item.get("gf_glass_item_role") or infer_glass_role_from_item_code(item.name)
	if role not in allowed:
		frappe.throw(f"Item {item.name} has glass role {role or 'blank'}, expected one of {', '.join(allowed)}.")


@frappe.whitelist()
def preview_raw_item_code(
	glass_type: str,
	thickness_mm=None,
	length_mm=None,
	width_mm=None,
) -> dict:
	"""Build a deterministic raw sheet Item code preview for the Item form helper."""
	from glass_factory.glass_factory.authorization import require_logged_in_glass_user

	require_logged_in_glass_user()
	thickness = flt(thickness_mm)
	length = flt(length_mm)
	width = flt(width_mm)
	if thickness <= 0 or length <= 0 or width <= 0:
		return {"item_code": "", "valid": False}

	validate_glass_type(glass_type, context="Raw sheet Item")
	spec = GlassSpec(_code_part(glass_type), thickness, length, width, ())
	return {
		"item_code": _raw_item_code(spec),
		"valid": True,
		"glass_item_role": "Raw Sheet",
		"item_group": _settings_value("raw_item_group") or _settings_value("default_item_group") or "",
		"gf_base_glass_type": spec.base_glass_type,
		"gf_thickness_mm": spec.thickness_mm,
		"gf_length_mm": spec.length_mm,
		"gf_width_mm": spec.width_mm,
		"sheet_area_m2": spec.area_m2,
		"area_uom": get_area_uom(),
		"stock_uom": _settings_value("default_uom") or "Nos",
	}


def ensure_item_uom_conversion(item_code: str, uom: str, conversion_factor: float) -> bool:
	"""Idempotently ensure an Item has a UOM Conversion Detail row for `uom`.

	Mirrors the Item form's "Build Raw Sheet Item Code" dialog logic so that a raw sheet
	Item can carry a selling Item Price priced per Square Meter (ERPNext requires the UOM
	used on an Item Price to already exist in the Item's UOM table). Never appends a
	duplicate row for the same UOM; updates the existing row's factor if it changed.

	Returns True if the Item was updated.
	"""
	if not item_code or not uom or not conversion_factor:
		return False

	item = frappe.get_doc("Item", item_code)
	if (item.stock_uom or "").strip() == uom:
		return False

	for row in item.get("uoms") or []:
		if row.uom == uom:
			if flt(row.conversion_factor) == flt(conversion_factor):
				return False
			row.conversion_factor = conversion_factor
			item.save(ignore_permissions=True)
			return True

	item.append("uoms", {"uom": uom, "conversion_factor": conversion_factor})
	item.save(ignore_permissions=True)
	return True


@frappe.whitelist()
def get_raw_sheet_dialog_defaults() -> dict:
	"""Return only the minimal non-confidential defaults needed by the Raw Sheet code dialog.

	Never returns cost rates, operation rates, accounting fields, or price lists.
	"""
	from glass_factory.glass_factory.authorization import require_logged_in_glass_user

	require_logged_in_glass_user()
	defaults = get_configured_raw_sheet_defaults()
	return {
		"allowed_glass_types": get_allowed_glass_types(),
		"default_sheet_length_mm": defaults.get("default_sheet_length_mm"),
		"default_sheet_width_mm": defaults.get("default_sheet_width_mm"),
		"default_sheet_area_m2": defaults.get("default_sheet_area_m2") or 0.0,
	}


@frappe.whitelist()
def get_allowed_glass_types() -> list[str]:
	"""Return setup-controlled glass type codes in display order."""
	from glass_factory.glass_factory.authorization import require_logged_in_glass_user

	require_logged_in_glass_user()
	raw_value = _settings_value("allowed_glass_types")
	values = []
	for token in re.split(r"[\n,;]+", raw_value or ""):
		code = _code_part(token)
		if code and code not in values:
			values.append(code)
	return values or list(DEFAULT_GLASS_TYPES)


def validate_glass_type(value: str, context: str = "Glass type") -> None:
	code = _code_part(value)
	allowed = get_allowed_glass_types()
	if code in allowed:
		return
	frappe.throw(
		f"{context}: glass type {code or 'blank'} is not allowed. "
		f"Allowed glass types: {', '.join(allowed)}."
	)


def _process_alias(value: str) -> str:
	text = _code_part(value)
	aliases = {
		"POLISH": "POL",
		"POLISHED": "POL",
		"BEVEL": "BEV",
		"BEVELED": "BEV",
		"HOLE": "HOL",
		"HOLES": "HOL",
		"DRILL": "HOL",
		"DRILLED": "HOL",
		"SLOT": "SLT",
		"SLOTS": "SLT",
		"TEMP": "TMP",
		"TEMPER": "TMP",
		"TEMPERED": "TMP",
		"SANDBLAST": "SBL",
		"SANDBLASTED": "SBL",
		"LAMINATE": "LAM",
		"LAMINATED": "LAM",
	}
	return aliases.get(text, text)


def _code_part(value) -> str:
	return re.sub(r"[^A-Z0-9]+", "", str(value or "").upper())


def _fmt_num(value: float) -> str:
	value = flt(value)
	if not math.isfinite(value):
		return ""
	if value == int(value):
		return str(int(value))
	return f"{value:.6f}".rstrip("0").rstrip(".")


def _settings_value(fieldname: str):
	if frappe.db.exists("DocType", "Glass Factory Settings"):
		meta = frappe.get_meta("Glass Factory Settings")
		if meta.has_field(fieldname):
			return frappe.db.get_single_value("Glass Factory Settings", fieldname)
	return None

"""OPT-2.5 Actual Cutting Execution, Remnant Recovery, Material Reconciliation & Demand Release.

Authoritative domain layer separating immutable planning snapshots from confirmed
physical shop-floor execution results. Strictly free of internal cost/valuation data.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import frappe
from frappe.utils import cint, flt, now_datetime

from glass_factory.glass_factory.cutting_area import (
	AREA_BALANCE_TOLERANCE_M2,
	is_missing_qty,
	item_area_from_code_or_doc,
	round_stock_area_m2,
)
from glass_factory.glass_factory.item_resolver import calculate_sheet_area_m2

EXECUTION_STATUS_NOT_STARTED = "Not Started"
EXECUTION_STATUS_IN_PROGRESS = "In Progress"
EXECUTION_STATUS_CONFIRMED = "Confirmed"
EXECUTION_STATUS_LEGACY = "Legacy"
VALID_EXECUTION_STATUSES = (
	EXECUTION_STATUS_NOT_STARTED,
	EXECUTION_STATUS_IN_PROGRESS,
	EXECUTION_STATUS_CONFIRMED,
	EXECUTION_STATUS_LEGACY,
)

REMNANT_STATUS_PENDING = "Pending"
REMNANT_STATUS_RECOVERED = "Recovered"
REMNANT_STATUS_MODIFIED = "Modified"
REMNANT_STATUS_DAMAGED_LOST = "Damaged / Lost"
REMNANT_STATUS_ADDITIONAL = "Additional Recovery"
VALID_REMNANT_STATUSES = (
	REMNANT_STATUS_PENDING,
	REMNANT_STATUS_RECOVERED,
	REMNANT_STATUS_MODIFIED,
	REMNANT_STATUS_DAMAGED_LOST,
	REMNANT_STATUS_ADDITIONAL,
)
INVENTORY_PRODUCING_REMNANT_STATUSES = (
	REMNANT_STATUS_RECOVERED,
	REMNANT_STATUS_MODIFIED,
	REMNANT_STATUS_ADDITIONAL,
)

SERVER_MANAGED_EXECUTION_FIELDS: tuple[str, ...] = (
	"execution_status",
	"execution_confirmed_by",
	"execution_confirmed_on",
	"execution_fingerprint",
	"total_planned_qty",
	"total_actual_cut_qty",
	"total_broken_qty",
	"total_remaining_qty",
	"total_unaccounted_qty",
	"total_actual_cut_area_m2",
	"total_broken_area_m2",
	"total_actual_remnant_area_m2",
	"total_kerf_trim_waste_m2",
	"total_lost_remnant_area_m2",
	"total_other_scrap_area_m2",
	"total_irrecoverable_waste_m2",
)

PIECE_EXECUTION_EDITABLE_FIELDS: tuple[str, ...] = (
	"qty_cut",
	"qty_broken",
	"broken_reason",
	"execution_notes",
)

PIECE_DEMAND_FIELDS: tuple[str, ...] = (
	"sales_order",
	"sales_order_item",
	"raw_sheet_item",
	"cut_wip_item",
	"final_item",
	"length_mm",
	"width_mm",
	"qty_required",
	"qty_assigned",
	"qty_planned",
)

SOURCE_IDENTITY_FIELDS: tuple[str, ...] = (
	"item_code",
	"source_role",
	"warehouse",
	"batch_no",
	"length_mm",
	"width_mm",
	"qty_consumed",
)

TOTAL_LOSS_SCENARIO_NONE = "none"
TOTAL_LOSS_SCENARIO_WITH_REMNANTS = "total_breakage_with_remnants"
TOTAL_LOSS_SCENARIO_FULL_LOSS = "total_material_loss"


# ---------------------------------------------------------------------------
# Low-level helpers (dict & Frappe Document compatible)
# ---------------------------------------------------------------------------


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


def _has_field(obj: Any, fieldname: str) -> bool:
	if isinstance(obj, dict):
		return True
	meta = getattr(obj, "meta", None)
	if meta is not None and hasattr(meta, "has_field"):
		return bool(meta.has_field(fieldname))
	return True


def _canonical_sha256(payload: Any) -> str:
	raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
	return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def is_whole_mm(value: Any) -> bool:
	"""True when ``value`` is a finite integer millimetre measurement."""
	if is_missing_qty(value) or isinstance(value, bool):
		return False
	try:
		dec = Decimal(str(value))
	except (InvalidOperation, ValueError, TypeError):
		return False
	return dec.is_finite() and dec == dec.to_integral_value()


def is_whole_nonnegative_int(value: Any) -> bool:
	"""True when ``value`` is a finite whole integer >= 0."""
	if is_missing_qty(value) or isinstance(value, bool):
		return False
	try:
		dec = Decimal(str(value))
	except (InvalidOperation, ValueError, TypeError):
		return False
	return dec.is_finite() and dec >= 0 and dec == dec.to_integral_value()


def is_whole_positive_int(value: Any) -> bool:
	"""True when ``value`` is a finite whole integer > 0."""
	return is_whole_nonnegative_int(value) and flt(value) > 0


def _qty_or_zero(value: Any) -> float:
	return 0.0 if is_missing_qty(value) else flt(value)


def _piece_row_ref(piece: Any, idx: int) -> str:
	name = str(_get(piece, "name") or "").strip()
	return name or f"PIECE-ROW-{idx:03d}"


def _sheet_ref(idx: int) -> str:
	return f"SHEET-{idx:03d}"


def _fits_on_sheet(rem_len: float, rem_wid: float, sheet_len: float, sheet_wid: float) -> bool:
	if rem_len <= 0 or rem_wid <= 0 or sheet_len <= 0 or sheet_wid <= 0:
		return False
	normal = rem_len <= sheet_len + 1e-6 and rem_wid <= sheet_wid + 1e-6
	rotated = rem_wid <= sheet_len + 1e-6 and rem_len <= sheet_wid + 1e-6
	return normal or rotated


def _get_scrap_precision() -> int:
	if hasattr(frappe, "get_precision"):
		try:
			return cint(frappe.get_precision("Stock Entry Detail", "qty")) or 3
		except Exception:
			return 3
	return 3


def _load_plan_payload_for_job(cutting_job: Any, plan_payload: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
	if plan_payload is not None:
		return dict(plan_payload)
	plan_name = str(_get(cutting_job, "applied_cutting_plan") or "").strip()
	if not plan_name:
		return None
	if not (hasattr(frappe, "db") and frappe.db.exists("Glass Cutting Plan", plan_name)):
		return None
	raw = frappe.db.get_value("Glass Cutting Plan", plan_name, "plan_payload_json")
	if not raw:
		return None
	if isinstance(raw, Mapping):
		return dict(raw)
	try:
		parsed = json.loads(str(raw))
		return parsed if isinstance(parsed, dict) else None
	except (TypeError, ValueError):
		return None


def _load_remnant_thresholds(
	cutting_job: Any,
	plan_payload: Mapping[str, Any] | None = None,
	override: Mapping[str, float] | None = None,
) -> dict[str, float]:
	if override is not None:
		return {
			"min_remnant_side_mm": max(0.0, flt(override.get("min_remnant_side_mm"))),
			"min_remnant_area_m2": max(0.0, flt(override.get("min_remnant_area_m2"))),
		}
	if plan_payload:
		groups = plan_payload.get("groups") or []
		if groups:
			constraints = (groups[0].get("input") or {}).get("constraints") or {}
			min_w = flt(constraints.get("min_remnant_width_mm"))
			min_h = flt(constraints.get("min_remnant_height_mm"))
			min_a = flt(constraints.get("min_remnant_area_m2"))
			if min_w > 0 or min_h > 0 or min_a > 0:
				return {
					"min_remnant_side_mm": max(min_w, min_h),
					"min_remnant_area_m2": min_a,
				}
	if hasattr(frappe, "db") and frappe.db.exists("DocType", "Glass Factory Settings"):
		min_side = flt(frappe.db.get_single_value("Glass Factory Settings", "min_remnant_side_mm"))
		min_area = flt(frappe.db.get_single_value("Glass Factory Settings", "min_remnant_area_m2"))
		if min_side > 0 or min_area > 0:
			return {
				"min_remnant_side_mm": max(0.0, min_side),
				"min_remnant_area_m2": max(0.0, min_area),
			}
	return {"min_remnant_side_mm": 100.0, "min_remnant_area_m2": 0.1}


# ---------------------------------------------------------------------------
# Execution mode & server-managed field protection
# ---------------------------------------------------------------------------


def _has_opt25_execution_evidence(cutting_job: Any) -> bool:
	if _get(cutting_job, "actual_remnants"):
		return True
	if _get(cutting_job, "piece_sheet_allocations"):
		return True
	if str(_get(cutting_job, "execution_fingerprint") or "").strip():
		return True
	for piece in _get(cutting_job, "pieces") or []:
		if not is_missing_qty(_get(piece, "qty_broken")) and flt(_get(piece, "qty_broken")) > 0:
			return True
		if not is_missing_qty(_get(piece, "qty_planned")) and flt(_get(piece, "qty_planned")) > 0:
			return True
	return False


def resolve_cutting_execution_mode(cutting_job: Any) -> str:
	"""Return ``'confirmed'``, ``'legacy'``, or ``'blocked'`` for posting/downstream gates.

	Drafts can never claim ``Legacy`` mode. Unconfirmed OPT-2.5 jobs return ``'blocked'``.
	"""
	docstatus_raw = _get(cutting_job, "docstatus")
	docstatus = None if docstatus_raw is None or docstatus_raw == "" else cint(docstatus_raw)
	status = str(_get(cutting_job, "execution_status") or "").strip()

	if status == EXECUTION_STATUS_LEGACY:
		if docstatus == 0:
			frappe.throw("Legacy execution status is reserved for historical submitted Cutting Jobs and cannot be used on drafts.")
		return "legacy"

	if status == EXECUTION_STATUS_CONFIRMED:
		return "confirmed"

	if status in (EXECUTION_STATUS_NOT_STARTED, EXECUTION_STATUS_IN_PROGRESS):
		return "blocked"

	# Blank/None execution_status
	if _has_opt25_execution_evidence(cutting_job):
		return "blocked"
	if docstatus == 0:
		return "blocked"
	if docstatus == 1:
		# Pre-migration historical submitted job without execution confirmation
		return "legacy"
	# Bare synthetic test dicts omitting docstatus and all OPT-2.5 fields
	return "legacy"


def _is_empty_server_value(val: Any) -> bool:
	return val is None or (isinstance(val, str) and not val.strip())


def _parse_server_datetime(val: Any) -> tuple[datetime.datetime | None, bool, bool]:
	"""Parse a datetime-like value for strict server-controlled comparison.

	Returns ``(dt, has_explicit_subsecond, has_tzinfo)``. Never passes ``None`` or
	blank strings to ``frappe.utils.get_datetime()`` because that returns ``now_datetime()``.
	"""
	if _is_empty_server_value(val) or isinstance(val, bool | int | float):
		return None, False, False

	if isinstance(val, datetime.datetime):
		return val, True, val.tzinfo is not None

	# Reject bare date objects (not datetime)
	if isinstance(val, datetime.date):
		return None, False, False

	if not isinstance(val, str):
		return None, False, False

	s = val.strip()
	if not re.search(r"[ T]\d{2}:\d{2}", s):
		return None, False, False

	has_subsec = bool(re.search(r"\.\d+", s))
	parsed: Any = None
	get_dt = getattr(getattr(frappe, "utils", None), "get_datetime", None)
	if callable(get_dt):
		try:
			parsed = get_dt(s)
		except Exception:
			parsed = None
	if parsed is None:
		try:
			iso_s = s[:-1] + "+00:00" if s.endswith("Z") else s
			parsed = datetime.datetime.fromisoformat(iso_s)
		except ValueError:
			return None, False, False

	if not isinstance(parsed, datetime.datetime):
		return None, False, False

	has_tz = parsed.tzinfo is not None
	if has_tz:
		get_sys_tz = getattr(getattr(frappe, "utils", None), "get_system_timezone", None)
		if callable(get_sys_tz):
			try:
				sys_tz_name = get_sys_tz()
				if sys_tz_name:
					parsed = parsed.astimezone(ZoneInfo(sys_tz_name)).replace(tzinfo=None)
			except (ZoneInfoNotFoundError, ValueError, TypeError, Exception):
				# Fail closed if timezone cannot be safely converted
				pass

	return parsed, has_subsec, has_tz


def _server_datetime_matches_persisted(incoming: Any, persisted: Any) -> tuple[bool, Any]:
	"""Compare an incoming server-controlled datetime against the persisted DB value.

	Accepts exact equivalent representations and ONLY the exact whole-second string
	produced by Frappe Desk's ``moment(d).format("YYYY-MM-DD HH:mm:ss")`` serialization
	when the persisted timestamp carries microseconds. Always returns the authoritative
	persisted value so original microsecond precision is preserved.
	"""
	if _is_empty_server_value(incoming) and _is_empty_server_value(persisted):
		return True, persisted
	if _is_empty_server_value(incoming) or _is_empty_server_value(persisted):
		return False, persisted

	inc_dt, inc_has_subsec, inc_has_tz = _parse_server_datetime(incoming)
	per_dt, _per_has_subsec, _per_has_tz = _parse_server_datetime(persisted)
	if inc_dt is None or per_dt is None:
		return False, persisted

	# Exact full-precision match (both naive or both aware with matching tz semantics)
	if (inc_dt.tzinfo is None) == (per_dt.tzinfo is None) and inc_dt == per_dt:
		return True, persisted

	# Exact proven Desk whole-second serialization loss ONLY (never blanket tolerance!)
	if (
		isinstance(incoming, str)
		and not inc_has_subsec
		and per_dt.microsecond > 0
		and inc_dt.tzinfo is None
		and per_dt.tzinfo is None
	):
		trimmed = incoming.strip()
		if inc_has_tz:
			if inc_dt == per_dt.replace(microsecond=0):
				return True, persisted
		elif trimmed in (
			per_dt.strftime("%Y-%m-%d %H:%M:%S"),
			per_dt.strftime("%Y-%m-%dT%H:%M:%S"),
		):
			return True, persisted

	return False, persisted


def _server_text_matches_persisted(incoming: Any, persisted: Any) -> bool:
	if _is_empty_server_value(incoming) and _is_empty_server_value(persisted):
		return True
	if _is_empty_server_value(incoming) or _is_empty_server_value(persisted):
		return False
	return str(incoming) == str(persisted)


def guard_server_managed_execution_fields(job: Any) -> None:
	"""Prevent direct browser tampering with execution status, totals, or confirmed records."""
	flags = getattr(job, "flags", None)
	if flags and getattr(flags, "gf_exec_server_write", False):
		return

	curr_status = str(_get(job, "execution_status") or "").strip()
	is_new = job.is_new() if hasattr(job, "is_new") and callable(job.is_new) else False
	before = job.get_doc_before_save() if hasattr(job, "get_doc_before_save") and callable(job.get_doc_before_save) else None

	if is_new:
		if curr_status == EXECUTION_STATUS_LEGACY:
			frappe.throw("Legacy execution status cannot be selected manually on a new Cutting Job.", frappe.PermissionError)
		if curr_status == EXECUTION_STATUS_CONFIRMED:
			frappe.throw("Execution status Confirmed can only be set through Confirm Cutting Execution.", frappe.PermissionError)
		if _get(job, "execution_confirmed_by") or _get(job, "execution_confirmed_on") or _get(job, "execution_fingerprint"):
			frappe.throw("Execution confirmation metadata is server-controlled.", frappe.PermissionError)
		return

	if not before:
		return

	prev_status = str(_get(before, "execution_status") or "").strip()
	if curr_status != prev_status:
		if curr_status == EXECUTION_STATUS_LEGACY:
			frappe.throw("Legacy execution status cannot be selected manually.", frappe.PermissionError)
		frappe.throw(
			f"Field 'execution_status' is managed by the execution workflow and cannot be edited directly ({prev_status!r} -> {curr_status!r}).",
			frappe.PermissionError,
		)

	for fieldname in ("execution_confirmed_by", "execution_fingerprint"):
		if _has_field(job, fieldname):
			persisted_val = _get(before, fieldname)
			if not _server_text_matches_persisted(_get(job, fieldname), persisted_val):
				frappe.throw(
					f"Field '{fieldname}' is server-controlled and cannot be edited directly.",
					frappe.PermissionError,
				)
			_set(job, fieldname, persisted_val)

	if _has_field(job, "execution_confirmed_on"):
		persisted_ts = _get(before, "execution_confirmed_on")
		matched, authoritative_ts = _server_datetime_matches_persisted(_get(job, "execution_confirmed_on"), persisted_ts)
		if not matched:
			frappe.throw(
				"Field 'execution_confirmed_on' is server-controlled and cannot be edited directly.",
				frappe.PermissionError,
			)
		# Always retain the authoritative persisted value (preserving original microseconds)
		_set(job, "execution_confirmed_on", authoritative_ts)

	# When execution is Confirmed on a draft (including during Draft -> Submit transition),
	# lock execution/source/demand edits.
	if prev_status == EXECUTION_STATUS_CONFIRMED and cint(_get(before, "docstatus")) == 0:
		if _rows_signature(_get(job, "pieces") or [], PIECE_DEMAND_FIELDS + PIECE_EXECUTION_EDITABLE_FIELDS) != _rows_signature(
			_get(before, "pieces") or [], PIECE_DEMAND_FIELDS + PIECE_EXECUTION_EDITABLE_FIELDS
		):
			frappe.throw(
				"Cannot modify piece quantities or execution results while Cutting Execution is Confirmed. Reopen Execution first."
			)
		if _rows_signature(_get(job, "source_sheets") or [], SOURCE_IDENTITY_FIELDS) != _rows_signature(
			_get(before, "source_sheets") or [], SOURCE_IDENTITY_FIELDS
		):
			frappe.throw(
				"Cannot modify source sheets while Cutting Execution is Confirmed. Reopen Execution first."
			)
		rem_fields = ("source_sheet_ref", "source_sheet_instance_uid", "planned_remnant_ref", "recovery_status", "length_mm", "width_mm", "qty")
		if _rows_signature(_get(job, "actual_remnants") or [], rem_fields) != _rows_signature(
			_get(before, "actual_remnants") or [], rem_fields
		):
			frappe.throw(
				"Cannot modify actual remnants while Cutting Execution is Confirmed. Reopen Execution first."
			)
		alloc_fields = ("piece_row_ref", "source_sheet_ref", "source_sheet_instance_uid", "qty_cut", "qty_broken", "broken_reason")
		if _rows_signature(_get(job, "piece_sheet_allocations") or [], alloc_fields) != _rows_signature(
			_get(before, "piece_sheet_allocations") or [], alloc_fields
		):
			frappe.throw(
				"Cannot modify per-sheet execution allocations while Cutting Execution is Confirmed. Reopen Execution first."
			)


def _rows_signature(rows: Sequence[Any], fields: Sequence[str]) -> list[tuple[Any, ...]]:
	sig = []
	for r in rows:
		item = []
		for f in fields:
			v = _get(r, f)
			if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
				item.append(round(float(v), 6))
			else:
				item.append("" if v is None else str(v).strip())
		sig.append(tuple(item))
	return sig


# ---------------------------------------------------------------------------
# Planning blueprint extraction (OPT-2 / COP / Manual — read-only)
# ---------------------------------------------------------------------------


def _source_sheet_area_m2(src: Any) -> float:
	area = calculate_sheet_area_m2(_get(src, "length_mm"), _get(src, "width_mm"))
	if area > 0:
		return area
	item_code = _get(src, "item_code")
	return item_area_from_code_or_doc(item_code) if item_code else 0.0


def _piece_unit_area_m2(piece: Any) -> float:
	area = calculate_sheet_area_m2(_get(piece, "length_mm"), _get(piece, "width_mm"))
	if area > 0:
		return area
	return flt(_get(piece, "area_m2"), 6)


def _match_placement_to_piece_idx(
	placement: Mapping[str, Any],
	pieces: Sequence[Any],
) -> int | None:
	row_ref = str(placement.get("cutting_job_row_ref") or "").strip()
	if row_ref:
		for idx, p in enumerate(pieces, start=1):
			if _piece_row_ref(p, idx) == row_ref:
				return idx
	so_item = str(placement.get("sales_order_item") or "").strip()
	if so_item:
		matches = [idx for idx, p in enumerate(pieces, start=1) if str(_get(p, "sales_order_item") or "").strip() == so_item]
		if len(matches) == 1:
			return matches[0]
	item_code = str(placement.get("item_code") or "").strip()
	cut_wip = str(placement.get("cut_wip_item") or "").strip()
	if item_code or cut_wip:
		matches = [
			idx
			for idx, p in enumerate(pieces, start=1)
			if (cut_wip and str(_get(p, "cut_wip_item") or "") == cut_wip)
			or (item_code and str(_get(p, "final_item") or "") == item_code)
		]
		if len(matches) == 1:
			return matches[0]
	if len(pieces) == 1:
		return 1
	return None


def _match_opt_placed_to_piece_idx(
	placed_row: Any,
	pieces: Sequence[Any],
) -> int | None:
	p_item = str(_get(placed_row, "item_code") or "").strip()
	p_len = flt(_get(placed_row, "length_mm"))
	p_wid = flt(_get(placed_row, "width_mm"))
	if p_item:
		matches = [
			idx
			for idx, p in enumerate(pieces, start=1)
			if str(_get(p, "final_item") or "") == p_item or str(_get(p, "cut_wip_item") or "") == p_item
		]
		if len(matches) == 1:
			return matches[0]
	dim_matches = []
	for idx, p in enumerate(pieces, start=1):
		pl = flt(_get(p, "length_mm"))
		pw = flt(_get(p, "width_mm"))
		if (abs(pl - p_len) <= 1e-3 and abs(pw - p_wid) <= 1e-3) or (abs(pl - p_wid) <= 1e-3 and abs(pw - p_len) <= 1e-3):
			dim_matches.append(idx)
	if len(dim_matches) == 1:
		return dim_matches[0]
	if len(pieces) == 1:
		return 1
	return None


def extract_plan_execution_blueprint(
	cutting_job: Any,
	*,
	plan_payload: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
	"""Extract immutable physical sheets, piece-to-sheet mapping, and planned remnants.

	Never modifies planning records or snapshots.
	"""
	payload = _load_plan_payload_for_job(cutting_job, plan_payload)
	sources = list(_get(cutting_job, "source_sheets") or [])
	pieces = list(_get(cutting_job, "pieces") or [])
	opt_used = list(_get(cutting_job, "optimization_used_sheets") or [])
	opt_placed = list(_get(cutting_job, "optimization_placed_pieces") or [])
	opt_remnants = list(_get(cutting_job, "optimization_remnants") or [])
	opt_active = bool(payload) or (
		str(_get(cutting_job, "optimization_status") or "") == "Imported" and bool(opt_used)
	)

	used_qty_by_ref = {
		str(_get(r, "sheet_id") or "").strip(): flt(_get(r, "used_qty"))
		for r in opt_used
	}

	# Build source sheet metadata lookup by positional SHEET-NNN and by (item, wh, batch)
	src_by_ref: dict[str, tuple[int, Any]] = {}
	src_by_key: dict[tuple[str, str, str], list[tuple[int, str, Any]]] = defaultdict(list)
	for idx, src in enumerate(sources, start=1):
		ref = _sheet_ref(idx)
		src_by_ref[ref] = (idx, src)
		key = (
			str(_get(src, "item_code") or "").strip(),
			str(_get(src, "warehouse") or "").strip(),
			str(_get(src, "batch_no") or "").strip(),
		)
		src_by_key[key].append((idx, ref, src))

	sheets: list[dict[str, Any]] = []
	piece_sheet_plan: dict[tuple[int, str], dict[str, Any]] = {}
	planned_remnants: list[dict[str, Any]] = []
	has_opt2_payload = bool(payload and (payload.get("groups") or []))

	if has_opt2_payload:
		inst_to_sheet_key: dict[str, str] = {}
		sheet_map: dict[str, dict[str, Any]] = {}

		# Track instance counts per source row for deterministic UIDs when qty_consumed > 1
		for grp in payload.get("groups") or []:
			res = grp.get("result") or {}
			for us in res.get("used_sheets") or []:
				inst_id = str(us.get("sheet_instance_id") or "")
				inst_uid = str(us.get("sheet_instance_uid") or inst_id)
				src_item = str(us.get("item_code") or "").strip()
				src_wh = str(us.get("warehouse") or "").strip()
				src_batch = str(us.get("batch_no") or "").strip()
				lookup = src_by_key.get((src_item, src_wh, src_batch)) or []
				if lookup:
					src_idx, src_ref, src_doc = lookup[0]
				else:
					src_ref = str(us.get("source_sheet_id") or "").strip()
					src_idx, src_doc = src_by_ref.get(src_ref, (0, {}))
				length_mm = flt(us.get("original_width_mm")) or flt(_get(src_doc, "length_mm"))
				width_mm = flt(us.get("original_height_mm")) or flt(_get(src_doc, "width_mm"))
				gross_area = flt(us.get("original_area_m2"), 6) or calculate_sheet_area_m2(length_mm, width_mm)
				kerf_loss = flt(us.get("kerf_loss_area_m2"), 6)
				trim_loss = flt(us.get("trim_loss_area_m2"), 6)
				other_unusable = flt(us.get("other_unusable_area_m2"), 6)
				planned_scrap = flt(us.get("scrap_area_m2"), 6)

				s_entry = {
					"sheet_ref": src_ref,
					"sheet_idx": src_idx,
					"row_name": str(_get(src_doc, "name") or ""),
					"sheet_instance_uid": inst_uid,
					"sheet_instance_id": inst_id,
					"item_code": src_item or str(_get(src_doc, "item_code") or ""),
					"warehouse": src_wh or str(_get(src_doc, "warehouse") or ""),
					"batch_no": src_batch or str(_get(src_doc, "batch_no") or ""),
					"length_mm": length_mm,
					"width_mm": width_mm,
					"gross_area_m2": gross_area,
					"kerf_loss_area_m2": kerf_loss,
					"trim_loss_area_m2": trim_loss,
					"kerf_trim_area_m2": flt(kerf_loss + trim_loss, 6),
					"planned_small_scrap_area_m2": flt(planned_scrap + other_unusable, 6),
					"planned_piece_area_m2": flt(us.get("used_piece_area_m2"), 6),
					"planned_remnant_area_m2": flt(us.get("reusable_remnant_area_m2"), 6),
				}
				sheets.append(s_entry)
				inst_to_sheet_key[inst_id] = inst_uid
				sheet_map[inst_uid] = s_entry

			# Piece placements mapped to physical sheet instances
			for pl in res.get("placements") or []:
				p_idx = _match_placement_to_piece_idx(pl, pieces)
				if p_idx is None:
					continue
				inst_id = str(pl.get("sheet_instance_id") or "")
				inst_uid = inst_to_sheet_key.get(inst_id, inst_id)
				s_entry = sheet_map.get(inst_uid) or {}
				key = (p_idx, inst_uid)
				bucket = piece_sheet_plan.setdefault(
					key,
					{
						"piece_idx": p_idx,
						"piece_row_ref": _piece_row_ref(pieces[p_idx - 1], p_idx),
						"piece_id": str(pl.get("piece_id") or ""),
						"sales_order_item": str(_get(pieces[p_idx - 1], "sales_order_item") or ""),
						"source_sheet_ref": s_entry.get("sheet_ref") or str(pl.get("source_sheet_id") or ""),
						"source_sheet_instance_uid": inst_uid,
						"placement_ids": [],
						"qty_planned": 0,
					},
				)
				bucket["qty_planned"] += 1
				pl_id = str(pl.get("placement_id") or "")
				if pl_id:
					bucket["placement_ids"].append(pl_id)

			# Planned reusable remnants with stable references
			for r_idx, rem in enumerate(res.get("remaining_rectangles") or [], start=1):
				if not rem.get("reusable"):
					continue
				inst_id = str(rem.get("sheet_instance_id") or "")
				inst_uid = inst_to_sheet_key.get(inst_id, inst_id)
				s_entry = sheet_map.get(inst_uid) or {}
				r_len = flt(rem.get("width_mm"))
				r_wid = flt(rem.get("height_mm"))
				r_area = flt(rem.get("area_m2"), 6) or calculate_sheet_area_m2(r_len, r_wid)
				rect_ref = str(rem.get("rect_id") or f"{inst_uid}:REM-{r_idx:03d}")
				planned_remnants.append(
					{
						"source_sheet_ref": s_entry.get("sheet_ref") or str(rem.get("source_sheet_id") or ""),
						"source_sheet_idx": int(s_entry.get("sheet_idx") or 0),
						"source_sheet_row_name": s_entry.get("row_name") or "",
						"source_sheet_instance_uid": inst_uid,
						"source_item_code": s_entry.get("item_code") or "",
						"planned_remnant_ref": f"{inst_uid}:{rect_ref}" if inst_uid and not rect_ref.startswith(inst_uid) else rect_ref,
						"planned_length_mm": r_len,
						"planned_width_mm": r_wid,
						"planned_qty": 1.0,
						"planned_area_m2": r_area,
					}
				)
	else:
		# Manual or COP/legacy Imported optimizer path
		for idx, src in enumerate(sources, start=1):
			ref = _sheet_ref(idx)
			qty = used_qty_by_ref.get(ref, 0.0) if opt_active else (1.0 if is_missing_qty(_get(src, "qty_consumed")) else flt(_get(src, "qty_consumed")))
			if qty <= 0:
				continue
			unit_area = _source_sheet_area_m2(src)
			length_mm = flt(_get(src, "length_mm"))
			width_mm = flt(_get(src, "width_mm"))
			inst_uid = f"{ref}#ROW"
			sheets.append(
				{
					"sheet_ref": ref,
					"sheet_idx": idx,
					"row_name": str(_get(src, "name") or ""),
					"sheet_instance_uid": inst_uid,
					"sheet_instance_id": inst_uid,
					"item_code": str(_get(src, "item_code") or ""),
					"warehouse": str(_get(src, "warehouse") or ""),
					"batch_no": str(_get(src, "batch_no") or ""),
					"qty_consumed": qty,
					"length_mm": length_mm,
					"width_mm": width_mm,
					"gross_area_m2": flt(unit_area * qty, 6),
					"kerf_loss_area_m2": 0.0,
					"trim_loss_area_m2": 0.0,
					"kerf_trim_area_m2": 0.0,
					"planned_small_scrap_area_m2": 0.0,
					"planned_piece_area_m2": 0.0,
					"planned_remnant_area_m2": 0.0,
				}
			)

		if opt_active and opt_placed:
			for pl in opt_placed:
				pl_qty = flt(_get(pl, "qty"))
				if pl_qty <= 0:
					continue
				p_idx = _match_opt_placed_to_piece_idx(pl, pieces)
				if p_idx is None:
					continue
				ref = str(_get(pl, "source_sheet_id") or "").strip()
				inst_uid = f"{ref}#ROW"
				key = (p_idx, inst_uid)
				bucket = piece_sheet_plan.setdefault(
					key,
					{
						"piece_idx": p_idx,
						"piece_row_ref": _piece_row_ref(pieces[p_idx - 1], p_idx),
						"piece_id": str(_get(pl, "piece_id") or ""),
						"sales_order_item": str(_get(pieces[p_idx - 1], "sales_order_item") or ""),
						"source_sheet_ref": ref,
						"source_sheet_instance_uid": inst_uid,
						"placement_ids": [],
						"qty_planned": 0.0,
					},
				)
				bucket["qty_planned"] += pl_qty
		elif len(sheets) == 1:
			only = sheets[0]
			for idx, p in enumerate(pieces, start=1):
				pq = resolve_piece_planned_qty(cutting_job, p, plan_payload=None)
				if pq > 0:
					piece_sheet_plan[(idx, only["sheet_instance_uid"])] = {
						"piece_idx": idx,
						"piece_row_ref": _piece_row_ref(p, idx),
						"piece_id": "",
						"sales_order_item": str(_get(p, "sales_order_item") or ""),
						"source_sheet_ref": only["sheet_ref"],
						"source_sheet_instance_uid": only["sheet_instance_uid"],
						"placement_ids": [],
						"qty_planned": pq,
					}

		if opt_active and opt_remnants:
			for r_idx, rem in enumerate(opt_remnants, start=1):
				r_qty = flt(_get(rem, "qty"))
				if r_qty <= 0:
					continue
				ref = str(_get(rem, "source_sheet_id") or "").strip()
				s_idx, s_doc = src_by_ref.get(ref, (0, {}))
				r_len = flt(_get(rem, "length_mm"))
				r_wid = flt(_get(rem, "width_mm"))
				r_name = str(_get(rem, "name") or f"{ref}-REM-{r_idx:03d}")
				planned_remnants.append(
					{
						"source_sheet_ref": ref,
						"source_sheet_idx": s_idx,
						"source_sheet_row_name": str(_get(s_doc, "name") or ""),
						"source_sheet_instance_uid": f"{ref}#ROW",
						"source_item_code": str(_get(s_doc, "item_code") or ""),
						"planned_remnant_ref": r_name,
						"planned_length_mm": r_len,
						"planned_width_mm": r_wid,
						"planned_qty": r_qty,
						"planned_area_m2": flt(calculate_sheet_area_m2(r_len, r_wid) * r_qty, 6),
					}
				)
		else:
			for idx, src in enumerate(sources, start=1):
				r_qty = flt(_get(src, "remnant_qty"))
				if r_qty <= 0:
					continue
				ref = _sheet_ref(idx)
				r_len = flt(_get(src, "remnant_length_mm"))
				r_wid = flt(_get(src, "remnant_width_mm"))
				r_area = calculate_sheet_area_m2(r_len, r_wid)
				if r_area <= 0 and _get(src, "remnant_item"):
					r_area = item_area_from_code_or_doc(_get(src, "remnant_item"))
				planned_remnants.append(
					{
						"source_sheet_ref": ref,
						"source_sheet_idx": idx,
						"source_sheet_row_name": str(_get(src, "name") or ""),
						"source_sheet_instance_uid": f"{ref}#ROW",
						"source_item_code": str(_get(src, "item_code") or ""),
						"planned_remnant_ref": f"{ref}-SRC-REM-{idx:03d}",
						"planned_length_mm": r_len,
						"planned_width_mm": r_wid,
						"planned_qty": r_qty,
						"planned_area_m2": flt(r_area * r_qty, 6),
					}
				)

	# Identify piece rows spanning >= 2 physical sheet instances
	sheets_by_piece: dict[int, list[dict[str, Any]]] = defaultdict(list)
	for entry in piece_sheet_plan.values():
		sheets_by_piece[entry["piece_idx"]].append(entry)
	spanning_piece_indices = {
		p_idx for p_idx, entries in sheets_by_piece.items() if len(entries) >= 2
	}

	return {
		"sheets": sheets,
		"piece_sheet_plan": list(piece_sheet_plan.values()),
		"sheets_by_piece": dict(sheets_by_piece),
		"spanning_piece_indices": sorted(spanning_piece_indices),
		"planned_remnants": planned_remnants,
		"opt_active": opt_active,
		"has_opt2_payload": has_opt2_payload,
	}


def resolve_piece_planned_qty(
	cutting_job: Any,
	piece: Any,
	*,
	piece_idx: int | None = None,
	plan_payload: Mapping[str, Any] | None = None,
) -> float:
	"""Derive immutable planned qty for a piece row without masking explicit zero."""
	raw_planned = _get(piece, "qty_planned")
	if not is_missing_qty(raw_planned) and flt(raw_planned) > 0:
		return flt(raw_planned)

	if plan_payload:
		pieces = list(_get(cutting_job, "pieces") or [])
		target_idx = piece_idx
		if target_idx is None:
			for idx, p in enumerate(pieces, start=1):
				if p is piece or (_get(piece, "name") and _get(p, "name") == _get(piece, "name")):
					target_idx = idx
					break
		if target_idx is not None:
			count = 0
			for grp in plan_payload.get("groups") or []:
				for pl in (grp.get("result") or {}).get("placements") or []:
					if _match_placement_to_piece_idx(pl, pieces) == target_idx:
						count += 1
			if count > 0:
				return float(count)

	raw_assigned = _get(piece, "qty_assigned")
	if not is_missing_qty(raw_assigned):
		return flt(raw_assigned)
	raw_req = _get(piece, "qty_required")
	return 0.0 if is_missing_qty(raw_req) else flt(raw_req)


# ---------------------------------------------------------------------------
# Material Reconciliation Engine (Per-Sheet & Job-Level)
# ---------------------------------------------------------------------------


def reconcile_cutting_execution(
	cutting_job: Any,
	*,
	plan_payload: Mapping[str, Any] | None = None,
	remnant_thresholds: Mapping[str, float] | None = None,
	strict_for_confirm: bool = False,
) -> dict[str, Any]:
	"""Validate and reconcile actual execution results independently of planning snapshots.

	Enforces A = B + C + D + E + F + G both per physical source sheet and for the whole job.
	"""
	payload = _load_plan_payload_for_job(cutting_job, plan_payload)
	thresholds = _load_remnant_thresholds(cutting_job, payload, remnant_thresholds)
	min_side_mm = thresholds["min_remnant_side_mm"]
	min_area_m2 = thresholds["min_remnant_area_m2"]

	blueprint = extract_plan_execution_blueprint(cutting_job, plan_payload=payload)
	sheets = blueprint["sheets"]
	planned_remnants = blueprint["planned_remnants"]
	sheets_by_piece = blueprint["sheets_by_piece"]
	spanning_indices = set(blueprint["spanning_piece_indices"])

	pieces = list(_get(cutting_job, "pieces") or [])
	actual_remnants = list(_get(cutting_job, "actual_remnants") or [])
	piece_allocs = list(_get(cutting_job, "piece_sheet_allocations") or [])

	errors: list[str] = []
	warnings: list[str] = []

	if not pieces:
		errors.append("Add at least one cutting piece before confirming execution.")
	if not (_get(cutting_job, "source_sheets") or []) or not sheets:
		errors.append("No eligible physical source sheets are available for execution reconciliation.")

	# Index sheets by UID and by source_sheet_ref
	sheet_by_uid: dict[str, dict[str, Any]] = {s["sheet_instance_uid"]: s for s in sheets}
	sheets_by_ref: dict[str, list[dict[str, Any]]] = defaultdict(list)
	for s in sheets:
		sheets_by_ref[s["sheet_ref"]].append(s)

	# 1. Validate piece quantities & build piece summary rows
	piece_results: list[dict[str, Any]] = []
	piece_by_idx: dict[int, dict[str, Any]] = {}
	total_planned_qty = 0.0
	total_accepted_qty = 0.0
	total_broken_qty = 0.0
	total_remaining_qty = 0.0
	total_unaccounted_qty = 0.0

	for idx, piece in enumerate(pieces, start=1):
		label = f"Piece row {idx}"
		raw_assigned = _get(piece, "qty_assigned")
		raw_req = _get(piece, "qty_required")
		assigned = _qty_or_zero(raw_req) if is_missing_qty(raw_assigned) else flt(raw_assigned)
		if is_missing_qty(_get(piece, "qty_planned")):
			planned = resolve_piece_planned_qty(cutting_job, piece, piece_idx=idx, plan_payload=payload)
		else:
			planned = flt(_get(piece, "qty_planned"))
		# Derive from placement blueprint if planned still zero and placements exist
		if planned == 0 and idx in sheets_by_piece:
			planned = sum(flt(e["qty_planned"]) for e in sheets_by_piece[idx])

		raw_cut = _get(piece, "qty_cut")
		raw_broken = _get(piece, "qty_broken")
		accepted = 0.0 if is_missing_qty(raw_cut) else flt(raw_cut)
		broken = 0.0 if is_missing_qty(raw_broken) else flt(raw_broken)
		broken_reason = str(_get(piece, "broken_reason") or "").strip()

		if assigned < 0:
			errors.append(f"{label}: assigned quantity cannot be negative.")
		elif not is_whole_nonnegative_int(assigned):
			errors.append(f"{label}: assigned quantity ({assigned}) must be a whole integer.")
		if planned < 0:
			errors.append(f"{label}: planned quantity cannot be negative.")
		elif not is_whole_nonnegative_int(planned):
			errors.append(f"{label}: planned quantity ({planned}) must be a whole integer.")
		if accepted < 0:
			errors.append(f"{label}: actual accepted quantity cannot be negative.")
		elif not is_whole_nonnegative_int(accepted):
			errors.append(f"{label}: actual accepted quantity ({accepted}) must be a whole integer.")
		if broken < 0:
			errors.append(f"{label}: broken quantity cannot be negative.")
		elif not is_whole_nonnegative_int(broken):
			errors.append(f"{label}: broken quantity ({broken}) must be a whole integer.")

		if planned > assigned + 1e-6:
			errors.append(f"{label}: planned quantity ({planned:g}) cannot exceed assigned quantity ({assigned:g}).")
		if accepted > planned + 1e-6:
			errors.append(f"{label}: accepted quantity ({accepted:g}) cannot exceed planned quantity ({planned:g}).")
		if accepted + broken > planned + 1e-6:
			errors.append(
				f"{label}: accepted ({accepted:g}) + broken ({broken:g}) cannot exceed planned quantity ({planned:g})."
			)

		unaccounted = flt(planned - accepted - broken, 6)
		remaining = max(0.0, flt(assigned - accepted, 6))
		if strict_for_confirm and abs(unaccounted) > 1e-6:
			errors.append(
				f"{label}: {unaccounted:g} planned piece(s) remain unaccounted "
				f"(accepted {accepted:g} + broken {broken:g} != planned {planned:g})."
			)
		if broken > 0 and not broken_reason:
			errors.append(f"{label}: breakage reason is required when broken quantity is greater than zero ({broken:g}).")

		unit_area = _piece_unit_area_m2(piece)
		p_res = {
			"piece_idx": idx,
			"piece_row_ref": _piece_row_ref(piece, idx),
			"sales_order_item": str(_get(piece, "sales_order_item") or ""),
			"cut_wip_item": str(_get(piece, "cut_wip_item") or ""),
			"length_mm": flt(_get(piece, "length_mm")),
			"width_mm": flt(_get(piece, "width_mm")),
			"unit_area_m2": unit_area,
			"qty_assigned": assigned,
			"qty_planned": planned,
			"qty_cut": accepted,
			"qty_broken": broken,
			"qty_remaining": remaining,
			"qty_unaccounted": unaccounted,
			"broken_reason": broken_reason,
			"accepted_area_m2": flt(unit_area * accepted, 6),
			"broken_area_m2": flt(unit_area * broken, 6),
			"planned_area_m2": flt(unit_area * planned, 6),
			"unaccounted_area_m2": flt(unit_area * max(0.0, unaccounted), 6),
		}
		piece_results.append(p_res)
		piece_by_idx[idx] = p_res
		total_planned_qty += planned
		total_accepted_qty += accepted
		total_broken_qty += broken
		total_remaining_qty += remaining
		total_unaccounted_qty += unaccounted

	# 2. Per-sheet piece attribution (automatic for single-sheet & non-spanning rows!)
	sheet_accepted_area: dict[str, float] = defaultdict(float)
	sheet_broken_area: dict[str, float] = defaultdict(float)
	sheet_planned_piece_area: dict[str, float] = defaultdict(float)
	sheet_unaccounted_area: dict[str, float] = defaultdict(float)

	alloc_by_piece_sheet: dict[tuple[str, str], Any] = {}
	for a_idx, alloc in enumerate(piece_allocs, start=1):
		p_ref = str(_get(alloc, "piece_row_ref") or "").strip()
		s_uid = str(_get(alloc, "source_sheet_instance_uid") or "").strip()
		s_ref = str(_get(alloc, "source_sheet_ref") or "").strip()
		if not s_uid and s_ref:
			cands = sheets_by_ref.get(s_ref) or []
			if len(cands) == 1:
				s_uid = cands[0]["sheet_instance_uid"]
		key = (p_ref, s_uid)
		if key in alloc_by_piece_sheet:
			errors.append(f"Per-sheet allocation row {a_idx}: duplicate entry for {p_ref} on {s_uid or s_ref}.")
		alloc_by_piece_sheet[key] = alloc

	for idx, p_res in piece_by_idx.items():
		p_ref = p_res["piece_row_ref"]
		unit_area = p_res["unit_area_m2"]
		plan_entries = sheets_by_piece.get(idx) or []

		if idx in spanning_indices:
			# Multi-sheet spanning piece: NEVER guess which sheet broke!
			sum_cut = 0.0
			sum_broken = 0.0
			sum_planned = 0.0
			for entry in plan_entries:
				s_uid = entry["source_sheet_instance_uid"]
				s_planned = flt(entry["qty_planned"])
				sum_planned += s_planned
				sheet_planned_piece_area[s_uid] += flt(unit_area * s_planned, 6)
				alloc = alloc_by_piece_sheet.get((p_ref, s_uid))
				if alloc is None:
					if strict_for_confirm:
						errors.append(
							f"Piece row {idx} ({p_ref}) spans multiple source sheets; "
							f"provide per-sheet execution breakdown for sheet {entry['source_sheet_ref']} ({s_uid})."
						)
					else:
						sheet_unaccounted_area[s_uid] += flt(unit_area * s_planned, 6)
					continue
				a_cut = _qty_or_zero(_get(alloc, "qty_cut"))
				a_broken = _qty_or_zero(_get(alloc, "qty_broken"))
				a_reason = str(_get(alloc, "broken_reason") or "").strip()
				if not is_whole_nonnegative_int(a_cut) or not is_whole_nonnegative_int(a_broken):
					errors.append(
						f"Per-sheet allocation ({p_ref} on {s_uid}): accepted and broken quantities must be whole non-negative integers."
					)
				if a_cut + a_broken > s_planned + 1e-6:
					errors.append(
						f"Per-sheet allocation ({p_ref} on {s_uid}): accepted ({a_cut:g}) + broken ({a_broken:g}) "
						f"exceeds planned ({s_planned:g}) on that sheet."
					)
				if strict_for_confirm and abs((a_cut + a_broken) - s_planned) > 1e-6:
					errors.append(
						f"Per-sheet allocation ({p_ref} on {s_uid}): accepted ({a_cut:g}) + broken ({a_broken:g}) "
						f"must equal planned ({s_planned:g})."
					)
				if a_broken > 0 and not a_reason and not p_res["broken_reason"]:
					errors.append(f"Per-sheet allocation ({p_ref} on {s_uid}): broken reason is required.")
				sum_cut += a_cut
				sum_broken += a_broken
				sheet_accepted_area[s_uid] += flt(unit_area * a_cut, 6)
				sheet_broken_area[s_uid] += flt(unit_area * a_broken, 6)
				sheet_unaccounted_area[s_uid] += flt(unit_area * max(0.0, s_planned - a_cut - a_broken), 6)

			if any((p_ref, e["source_sheet_instance_uid"]) in alloc_by_piece_sheet for e in plan_entries):
				if abs(sum_cut - p_res["qty_cut"]) > 1e-6:
					errors.append(
						f"Piece row {idx} ({p_ref}): per-sheet accepted sum ({sum_cut:g}) does not match row accepted qty ({p_res['qty_cut']:g})."
					)
				if abs(sum_broken - p_res["qty_broken"]) > 1e-6:
					errors.append(
						f"Piece row {idx} ({p_ref}): per-sheet broken sum ({sum_broken:g}) does not match row broken qty ({p_res['qty_broken']:g})."
					)
		elif len(plan_entries) == 1:
			s_uid = plan_entries[0]["source_sheet_instance_uid"]
			sheet_planned_piece_area[s_uid] += p_res["planned_area_m2"]
			sheet_accepted_area[s_uid] += p_res["accepted_area_m2"]
			sheet_broken_area[s_uid] += p_res["broken_area_m2"]
			sheet_unaccounted_area[s_uid] += p_res["unaccounted_area_m2"]
		elif len(sheets) == 1:
			s_uid = sheets[0]["sheet_instance_uid"]
			sheet_planned_piece_area[s_uid] += p_res["planned_area_m2"]
			sheet_accepted_area[s_uid] += p_res["accepted_area_m2"]
			sheet_broken_area[s_uid] += p_res["broken_area_m2"]
			sheet_unaccounted_area[s_uid] += p_res["unaccounted_area_m2"]
		elif len(sheets) > 1 and strict_for_confirm:
			errors.append(
				f"Piece row {idx} ({p_ref}) cannot be uniquely attributed across {len(sheets)} source sheets. "
				"Provide an applied optimization layout or explicit per-sheet execution breakdown."
			)

	# 3. Validate actual remnants & per-sheet recovered/lost areas
	planned_rem_by_ref: dict[str, dict[str, Any]] = {
		r["planned_remnant_ref"]: r for r in planned_remnants
	}
	seen_planned_refs: set[str] = set()
	seen_physical_rem_keys: set[tuple[str, int, int, str]] = set()
	remnant_results: list[dict[str, Any]] = []
	sheet_recovered_area: dict[str, float] = defaultdict(float)
	sheet_lost_remnant_area: dict[str, float] = defaultdict(float)

	for r_idx, row in enumerate(actual_remnants, start=1):
		label = f"Actual Remnant row {r_idx}"
		status = str(_get(row, "recovery_status") or REMNANT_STATUS_PENDING).strip()
		if status not in VALID_REMNANT_STATUSES:
			errors.append(f"{label}: invalid recovery status {status!r}.")
			continue

		planned_ref = str(_get(row, "planned_remnant_ref") or "").strip()
		s_ref = str(_get(row, "source_sheet_ref") or "").strip()
		s_uid = str(_get(row, "source_sheet_instance_uid") or "").strip()
		reason = str(_get(row, "variance_reason") or "").strip()

		planned_info = planned_rem_by_ref.get(planned_ref) if planned_ref else None
		if planned_ref:
			if planned_ref in seen_planned_refs:
				errors.append(f"{label}: duplicate recovery entry for planned remnant {planned_ref}.")
			seen_planned_refs.add(planned_ref)
			if planned_info is None:
				errors.append(f"{label}: unknown planned remnant reference {planned_ref!r}.")
			else:
				s_ref = s_ref or planned_info["source_sheet_ref"]
				s_uid = s_uid or planned_info["source_sheet_instance_uid"]

		# Resolve target physical sheet instance
		target_sheet = sheet_by_uid.get(s_uid) if s_uid else None
		if target_sheet is None and s_ref:
			cands = sheets_by_ref.get(s_ref) or []
			if len(cands) == 1:
				target_sheet = cands[0]
				s_uid = target_sheet["sheet_instance_uid"]
		if target_sheet is None:
			errors.append(f"{label}: invalid or missing source sheet reference ({s_ref!r} / {s_uid!r}).")

		p_len = flt(planned_info["planned_length_mm"]) if planned_info else flt(_get(row, "planned_length_mm"))
		p_wid = flt(planned_info["planned_width_mm"]) if planned_info else flt(_get(row, "planned_width_mm"))
		p_qty = flt(planned_info["planned_qty"]) if planned_info else flt(_get(row, "planned_qty"))
		p_area = flt(planned_info["planned_area_m2"], 6) if planned_info else flt(calculate_sheet_area_m2(p_len, p_wid) * p_qty, 6)

		a_len = _qty_or_zero(_get(row, "length_mm"))
		a_wid = _qty_or_zero(_get(row, "width_mm"))
		a_qty = _qty_or_zero(_get(row, "qty"))
		actual_area = 0.0
		lost_area = 0.0
		area_diff = 0.0

		if status == REMNANT_STATUS_PENDING:
			if strict_for_confirm:
				errors.append(f"{label}: remnant disposition is still Pending.")
		elif status == REMNANT_STATUS_DAMAGED_LOST:
			actual_area = 0.0
			lost_area = p_area
			area_diff = flt(-p_area, 6)
			if not reason:
				errors.append(f"{label}: variance reason is required for Damaged / Lost remnant.")
		elif status == REMNANT_STATUS_RECOVERED:
			if planned_info:
				# Default blanks to planned dims/qty ONLY when explicitly marked Recovered
				if is_missing_qty(_get(row, "length_mm")):
					a_len = p_len
				if is_missing_qty(_get(row, "width_mm")):
					a_wid = p_wid
				if is_missing_qty(_get(row, "qty")):
					a_qty = p_qty
				if abs(a_len - p_len) > 1e-3 or abs(a_wid - p_wid) > 1e-3 or abs(a_qty - p_qty) > 1e-6:
					errors.append(
						f"{label}: dimensions/qty differ from planned ({p_len:g}x{p_wid:g}x{p_qty:g}); "
						"use recovery status 'Modified' and provide a variance reason."
					)
			actual_area, lost_area, area_diff = _validate_inventory_remnant_row(
				label=label,
				a_len=a_len,
				a_wid=a_wid,
				a_qty=a_qty,
				p_area=p_area,
				target_sheet=target_sheet,
				min_side_mm=min_side_mm,
				min_area_m2=min_area_m2,
				errors=errors,
			)
		elif status == REMNANT_STATUS_MODIFIED:
			actual_area, lost_area, area_diff = _validate_inventory_remnant_row(
				label=label,
				a_len=a_len,
				a_wid=a_wid,
				a_qty=a_qty,
				p_area=p_area,
				target_sheet=target_sheet,
				min_side_mm=min_side_mm,
				min_area_m2=min_area_m2,
				errors=errors,
			)
			if abs(area_diff) > AREA_BALANCE_TOLERANCE_M2 and not reason:
				errors.append(
					f"{label}: variance reason is required for Modified remnant with area difference ({area_diff:+.6f} m²)."
				)
			if not planned_info and not reason:
				errors.append(f"{label}: variance reason is required for Modified remnant.")
			if area_diff > AREA_BALANCE_TOLERANCE_M2 and reason:
				warnings.append(f"{label}: recovered area exceeds planned by {area_diff:+.6f} m²; verified against source sheet.")
		elif status == REMNANT_STATUS_ADDITIONAL:
			if planned_ref:
				errors.append(f"{label}: Additional Recovery must not reference an existing planned remnant.")
			if not reason:
				errors.append(f"{label}: recovery explanation is required for Additional Recovery.")
			actual_area, _lost_unused, _diff_unused = _validate_inventory_remnant_row(
				label=label,
				a_len=a_len,
				a_wid=a_wid,
				a_qty=a_qty,
				p_area=0.0,
				target_sheet=target_sheet,
				min_side_mm=min_side_mm,
				min_area_m2=min_area_m2,
				errors=errors,
			)
			lost_area = 0.0
			area_diff = actual_area

		# Prevent duplicate physical remnant identity for inventory-producing rows
		if status in INVENTORY_PRODUCING_REMNANT_STATUSES and a_qty > 0 and is_whole_mm(a_len) and is_whole_mm(a_wid):
			phys_key = (s_uid or s_ref, int(a_len), int(a_wid), planned_ref or f"ADD-{r_idx}")
			if phys_key in seen_physical_rem_keys:
				errors.append(f"{label}: duplicate physical remnant identity {phys_key}.")
			seen_physical_rem_keys.add(phys_key)

		if s_uid:
			sheet_recovered_area[s_uid] += actual_area
			sheet_lost_remnant_area[s_uid] += lost_area

		remnant_results.append(
			{
				"row_idx": r_idx,
				"source_sheet_ref": s_ref,
				"source_sheet_instance_uid": s_uid,
				"planned_remnant_ref": planned_ref,
				"recovery_status": status,
				"planned_length_mm": p_len,
				"planned_width_mm": p_wid,
				"planned_qty": p_qty,
				"planned_area_m2": p_area,
				"length_mm": a_len if status != REMNANT_STATUS_DAMAGED_LOST else 0.0,
				"width_mm": a_wid if status != REMNANT_STATUS_DAMAGED_LOST else 0.0,
				"qty": a_qty if status != REMNANT_STATUS_DAMAGED_LOST else 0.0,
				"area_m2": actual_area,
				"area_diff_m2": area_diff,
				"lost_area_m2": lost_area,
				"variance_reason": reason,
			}
		)

	# Ensure every planned remnant has a disposition row at confirmation time
	missing_planned = [r["planned_remnant_ref"] for r in planned_remnants if r["planned_remnant_ref"] not in seen_planned_refs]
	if missing_planned:
		msg = "Missing actual recovery disposition for planned remnant(s): " + ", ".join(missing_planned) + "."
		if strict_for_confirm:
			errors.append(msg)
		else:
			warnings.append(msg)

	# 4. Per-sheet material reconciliation: A_s = B_s + C_s + D_s + E_s + F_s + G_s
	per_sheet_results: list[dict[str, Any]] = []
	total_raw_area = 0.0
	total_accepted_area = 0.0
	total_recovered_area = 0.0
	total_broken_area = 0.0
	total_kerf_trim_area = 0.0
	total_lost_remnant_area = 0.0
	total_other_scrap_area = 0.0

	for s in sheets:
		s_uid = s["sheet_instance_uid"]
		a_raw = flt(s["gross_area_m2"], 6)
		b_acc = flt(sheet_accepted_area.get(s_uid, 0.0), 6)
		c_rem = flt(sheet_recovered_area.get(s_uid, 0.0), 6)
		d_brk = flt(sheet_broken_area.get(s_uid, 0.0), 6)
		e_kt = flt(s["kerf_trim_area_m2"], 6)
		f_lost = flt(sheet_lost_remnant_area.get(s_uid, 0.0), 6)
		u_unacc = flt(sheet_unaccounted_area.get(s_uid, 0.0), 6)
		planned_p_area = flt(sheet_planned_piece_area.get(s_uid, 0.0), 6)

		if planned_p_area > 0 and d_brk > planned_p_area + AREA_BALANCE_TOLERANCE_M2:
			errors.append(
				f"Sheet {s['sheet_ref']} ({s_uid}): broken piece area ({d_brk:.6f} m²) "
				f"exceeds planned piece area ({planned_p_area:.6f} m²)."
			)

		if c_rem > a_raw + AREA_BALANCE_TOLERANCE_M2:
			errors.append(
				f"Sheet {s['sheet_ref']} ({s_uid}): recovered remnant area ({c_rem:.6f} m²) "
				f"exceeds gross sheet area ({a_raw:.6f} m²)."
			)

		residual_raw = flt(a_raw - b_acc - c_rem - d_brk - e_kt - f_lost - u_unacc, 6)
		if residual_raw < -AREA_BALANCE_TOLERANCE_M2:
			errors.append(
				f"Sheet {s['sheet_ref']} ({s_uid}): material balance error — accounted outputs "
				f"exceed gross sheet area ({a_raw:.6f} m²) by {abs(residual_raw):.6f} m²."
			)
			g_other = residual_raw
		elif residual_raw < 0:
			g_other = 0.0
		else:
			g_other = residual_raw

		irrec = flt(d_brk + e_kt + f_lost + max(0.0, g_other), 6)
		sheet_check_sum = flt(b_acc + c_rem + irrec + u_unacc, 6)
		if abs(sheet_check_sum - a_raw) > AREA_BALANCE_TOLERANCE_M2 and residual_raw >= -AREA_BALANCE_TOLERANCE_M2:
			errors.append(
				f"Sheet {s['sheet_ref']} ({s_uid}): unexplained area discrepancy "
				f"({sheet_check_sum - a_raw:+.6f} m²)."
			)

		per_sheet_results.append(
			{
				"sheet_ref": s["sheet_ref"],
				"sheet_instance_uid": s_uid,
				"item_code": s["item_code"],
				"gross_area_m2": a_raw,
				"accepted_area_m2": b_acc,
				"recovered_remnant_area_m2": c_rem,
				"broken_area_m2": d_brk,
				"kerf_trim_area_m2": e_kt,
				"lost_remnant_area_m2": f_lost,
				"other_scrap_area_m2": g_other,
				"unaccounted_area_m2": u_unacc,
				"irrecoverable_waste_m2": irrec,
				"balanced": residual_raw >= -AREA_BALANCE_TOLERANCE_M2 and abs(sheet_check_sum - a_raw) <= AREA_BALANCE_TOLERANCE_M2,
			}
		)

		total_raw_area += a_raw
		total_accepted_area += b_acc
		total_recovered_area += c_rem
		total_broken_area += d_brk
		total_kerf_trim_area += e_kt
		total_lost_remnant_area += f_lost
		total_other_scrap_area += max(0.0, g_other)

	total_raw_area = flt(total_raw_area, 6)
	total_accepted_area = flt(total_accepted_area, 6)
	total_recovered_area = flt(total_recovered_area, 6)
	total_broken_area = flt(total_broken_area, 6)
	total_kerf_trim_area = flt(total_kerf_trim_area, 6)
	total_lost_remnant_area = flt(total_lost_remnant_area, 6)
	total_other_scrap_area = flt(total_other_scrap_area, 6)
	total_irrecoverable = flt(
		total_broken_area + total_kerf_trim_area + total_lost_remnant_area + total_other_scrap_area,
		6,
	)

	scrap_precision = _get_scrap_precision()
	expected_posted_scrap = round_stock_area_m2(total_irrecoverable, scrap_precision)
	expected_rounding_diff = flt(total_irrecoverable - expected_posted_scrap, 6)

	# Scenario A / B total breakage classification
	if total_planned_qty > 0 and total_accepted_qty == 0:
		if total_recovered_area > 0:
			loss_scenario = TOTAL_LOSS_SCENARIO_WITH_REMNANTS
			warnings.append(
				"Total breakage with reusable remnants (Scenario A): zero Cut WIP will be created; "
				"eligible recovered remnants will receive the consumed sheet material value."
			)
		else:
			loss_scenario = TOTAL_LOSS_SCENARIO_FULL_LOSS
			warnings.append(
				"Total material loss (Scenario B): zero accepted pieces and zero usable remnants. "
				"Zero-valued Glass Scrap cannot absorb raw sheet value — standard Repack #1 posting will be blocked "
				"until a finance-approved total-loss accounting workflow is used."
			)
	else:
		loss_scenario = TOTAL_LOSS_SCENARIO_NONE

	# Deduplicate errors preserving order
	unique_errors = list(dict.fromkeys(errors))
	unique_warnings = list(dict.fromkeys(warnings))

	return {
		"ok": len(unique_errors) == 0,
		"blocking_errors": unique_errors,
		"warnings": unique_warnings,
		"requires_per_sheet_breakdown": len(spanning_indices) > 0,
		"spanning_piece_indices": sorted(spanning_indices),
		"total_planned_qty": flt(total_planned_qty, 6),
		"total_actual_cut_qty": flt(total_accepted_qty, 6),
		"total_broken_qty": flt(total_broken_qty, 6),
		"total_remaining_qty": flt(total_remaining_qty, 6),
		"total_unaccounted_qty": flt(total_unaccounted_qty, 6),
		"total_raw_area_m2": total_raw_area,
		"total_actual_cut_area_m2": total_accepted_area,
		"total_broken_area_m2": total_broken_area,
		"total_actual_remnant_area_m2": total_recovered_area,
		"total_kerf_trim_waste_m2": total_kerf_trim_area,
		"total_lost_remnant_area_m2": total_lost_remnant_area,
		"total_other_scrap_area_m2": total_other_scrap_area,
		"total_irrecoverable_waste_m2": total_irrecoverable,
		"expected_posted_scrap_m2": expected_posted_scrap,
		"expected_rounding_diff_m2": expected_rounding_diff,
		"scrap_precision": scrap_precision,
		"total_loss_scenario": loss_scenario,
		"equation_balanced": abs((total_accepted_area + total_recovered_area + total_irrecoverable) - total_raw_area) <= AREA_BALANCE_TOLERANCE_M2
		if total_unaccounted_qty == 0
		else False,
		"pieces": piece_results,
		"remnants": remnant_results,
		"per_sheet": per_sheet_results,
	}


def _validate_inventory_remnant_row(
	*,
	label: str,
	a_len: float,
	a_wid: float,
	a_qty: float,
	p_area: float,
	target_sheet: dict[str, Any] | None,
	min_side_mm: float,
	min_area_m2: float,
	errors: list[str],
) -> tuple[float, float, float]:
	if a_len <= 0 or a_wid <= 0:
		errors.append(f"{label}: recovered remnant requires positive length and width (mm).")
		return 0.0, p_area, flt(-p_area, 6)
	if not is_whole_mm(a_len) or not is_whole_mm(a_wid):
		errors.append(
			f"{label}: fractional remnant dimensions ({a_len} x {a_wid} mm) are unsupported "
			"by ensure_remnant_batch() (integer mm required)."
		)
	if not is_whole_positive_int(a_qty):
		errors.append(f"{label}: recovered remnant quantity ({a_qty}) must be a positive whole integer.")
	if target_sheet is not None:
		if not _fits_on_sheet(a_len, a_wid, flt(target_sheet["length_mm"]), flt(target_sheet["width_mm"])):
			errors.append(
				f"{label}: dimensions ({a_len:g} x {a_wid:g} mm) do not fit on source sheet "
				f"{target_sheet['sheet_ref']} ({flt(target_sheet['length_mm']):g} x {flt(target_sheet['width_mm']):g} mm)."
			)
	unit_area = calculate_sheet_area_m2(a_len, a_wid)
	if min_side_mm > 0 and min(a_len, a_wid) + 1e-6 < min_side_mm:
		errors.append(
			f"{label}: shortest side ({min(a_len, a_wid):g} mm) is below reusable remnant minimum ({min_side_mm:g} mm)."
		)
	if min_area_m2 > 0 and unit_area + 1e-6 < min_area_m2:
		errors.append(
			f"{label}: unit area ({unit_area:.6f} m²) is below reusable remnant minimum ({min_area_m2:.6f} m²)."
		)
	actual_area = flt(unit_area * max(0.0, a_qty), 6)
	area_diff = flt(actual_area - p_area, 6)
	lost_area = max(0.0, flt(p_area - actual_area, 6))
	return actual_area, lost_area, area_diff


def validate_execution_for_confirmation(
	cutting_job: Any,
	*,
	plan_payload: Mapping[str, Any] | None = None,
	remnant_thresholds: Mapping[str, float] | None = None,
) -> dict[str, Any]:
	"""Run strict reconciliation and throw a clear ValidationError on any blocker."""
	rec = reconcile_cutting_execution(
		cutting_job,
		plan_payload=plan_payload,
		remnant_thresholds=remnant_thresholds,
		strict_for_confirm=True,
	)
	if not rec["ok"]:
		frappe.throw("Cutting Execution validation failed: " + " | ".join(rec["blocking_errors"]))
	return rec


def sync_execution_totals_on_job(
	cutting_job: Any,
	*,
	plan_payload: Mapping[str, Any] | None = None,
	remnant_thresholds: Mapping[str, float] | None = None,
	strict_for_confirm: bool = False,
) -> dict[str, Any]:
	"""Update calculated read-only execution fields on ``cutting_job`` without touching planning data."""
	rec = reconcile_cutting_execution(
		cutting_job,
		plan_payload=plan_payload,
		remnant_thresholds=remnant_thresholds,
		strict_for_confirm=strict_for_confirm,
	)
	pieces = list(_get(cutting_job, "pieces") or [])
	for p_res in rec["pieces"]:
		p_doc = pieces[p_res["piece_idx"] - 1]
		for f in ("qty_planned", "qty_remaining", "qty_unaccounted"):
			if _has_field(p_doc, f):
				_set(p_doc, f, p_res[f])

	remnants = list(_get(cutting_job, "actual_remnants") or [])
	for r_res in rec["remnants"]:
		r_doc = remnants[r_res["row_idx"] - 1]
		for f in ("area_m2", "area_diff_m2", "lost_area_m2"):
			if _has_field(r_doc, f):
				_set(r_doc, f, r_res[f])
		if r_res["recovery_status"] == REMNANT_STATUS_DAMAGED_LOST:
			_set(r_doc, "length_mm", 0.0)
			_set(r_doc, "width_mm", 0.0)
			_set(r_doc, "qty", 0.0)

	header_map = (
		"total_planned_qty",
		"total_actual_cut_qty",
		"total_broken_qty",
		"total_remaining_qty",
		"total_unaccounted_qty",
		"total_actual_cut_area_m2",
		"total_broken_area_m2",
		"total_actual_remnant_area_m2",
		"total_kerf_trim_waste_m2",
		"total_lost_remnant_area_m2",
		"total_other_scrap_area_m2",
		"total_irrecoverable_waste_m2",
	)
	for f in header_map:
		if _has_field(cutting_job, f):
			_set(cutting_job, f, rec[f])
	return rec


# ---------------------------------------------------------------------------
# Execution fingerprint (independent of plan_digest / applied_rows_digest)
# ---------------------------------------------------------------------------


def compute_execution_fingerprint(
	cutting_job: Any,
	*,
	plan_payload: Mapping[str, Any] | None = None,
	remnant_thresholds: Mapping[str, float] | None = None,
) -> str:
	"""SHA-256 fingerprint of all posting-relevant confirmed actual execution data."""
	rec = reconcile_cutting_execution(
		cutting_job,
		plan_payload=plan_payload,
		remnant_thresholds=remnant_thresholds,
		strict_for_confirm=False,
	)
	sources_payload = [
		{
			"idx": idx,
			"item_code": str(_get(s, "item_code") or "").strip(),
			"source_role": str(_get(s, "source_role") or "").strip(),
			"warehouse": str(_get(s, "warehouse") or "").strip(),
			"batch_no": str(_get(s, "batch_no") or "").strip(),
			"length_mm": round(flt(_get(s, "length_mm")), 3),
			"width_mm": round(flt(_get(s, "width_mm")), 3),
			"qty_consumed": round(flt(_get(s, "qty_consumed")), 6),
		}
		for idx, s in enumerate(_get(cutting_job, "source_sheets") or [], start=1)
	]
	pieces_payload = [
		{
			"row_ref": p["piece_row_ref"],
			"sales_order_item": p["sales_order_item"],
			"cut_wip_item": p["cut_wip_item"],
			"length_mm": round(p["length_mm"], 3),
			"width_mm": round(p["width_mm"], 3),
			"qty_planned": round(p["qty_planned"], 6),
			"qty_cut": round(p["qty_cut"], 6),
			"qty_broken": round(p["qty_broken"], 6),
		}
		for p in rec["pieces"]
	]
	remnants_payload = [
		{
			"source_sheet_ref": r["source_sheet_ref"],
			"source_sheet_instance_uid": r["source_sheet_instance_uid"],
			"planned_remnant_ref": r["planned_remnant_ref"],
			"recovery_status": r["recovery_status"],
			"length_mm": round(r["length_mm"], 3),
			"width_mm": round(r["width_mm"], 3),
			"qty": round(r["qty"], 6),
		}
		for r in rec["remnants"]
	]
	allocs_payload = [
		{
			"piece_row_ref": str(_get(a, "piece_row_ref") or ""),
			"source_sheet_ref": str(_get(a, "source_sheet_ref") or ""),
			"source_sheet_instance_uid": str(_get(a, "source_sheet_instance_uid") or ""),
			"qty_cut": round(_qty_or_zero(_get(a, "qty_cut")), 6),
			"qty_broken": round(_qty_or_zero(_get(a, "qty_broken")), 6),
		}
		for a in (_get(cutting_job, "piece_sheet_allocations") or [])
	]
	canonical = {
		"cutting_job": str(_get(cutting_job, "name") or ""),
		"applied_cutting_plan": str(_get(cutting_job, "applied_cutting_plan") or ""),
		"applied_rows_digest": str(_get(cutting_job, "applied_rows_digest") or ""),
		"sources": sources_payload,
		"pieces": pieces_payload,
		"actual_remnants": remnants_payload,
		"piece_sheet_allocations": allocs_payload,
		"total_irrecoverable_waste_m2": round(rec["total_irrecoverable_waste_m2"], 6),
	}
	return _canonical_sha256(canonical)


def assert_execution_confirmed_for_posting(
	cutting_job: Any,
	*,
	plan_payload: Mapping[str, Any] | None = None,
	remnant_thresholds: Mapping[str, float] | None = None,
) -> dict[str, Any]:
	"""Enforce Confirmed status, valid execution fingerprint, and strict reconciliation."""
	mode = resolve_cutting_execution_mode(cutting_job)
	if mode == "legacy":
		return {"mode": "legacy", "reconciled": None}
	if mode != "confirmed":
		frappe.throw(
			"Cutting execution must be confirmed before submitting or posting Repack #1 "
			f"(current execution status: {_get(cutting_job, 'execution_status') or 'Not Started'})."
		)
	stored_fp = str(_get(cutting_job, "execution_fingerprint") or "").strip()
	if not stored_fp:
		frappe.throw("Confirmed Cutting Job is missing its execution fingerprint. Reopen and re-confirm execution.")
	actual_fp = compute_execution_fingerprint(
		cutting_job,
		plan_payload=plan_payload,
		remnant_thresholds=remnant_thresholds,
	)
	if stored_fp != actual_fp:
		frappe.throw(
			"Execution fingerprint mismatch: confirmed actual cutting results were modified or stale. "
			"Reopen and re-confirm execution before posting stock."
		)
	rec = validate_execution_for_confirmation(
		cutting_job,
		plan_payload=plan_payload,
		remnant_thresholds=remnant_thresholds,
	)
	return {"mode": "confirmed", "reconciled": rec}


# ---------------------------------------------------------------------------
# Cross-job outstanding demand & concurrency locking
# ---------------------------------------------------------------------------


def effective_piece_demand_consumption(job_meta: Mapping[str, Any], piece_row: Any) -> float:
	"""Single authoritative demand consumption rule per Cutting Job Piece row.

	- Cancelled job: 0
	- Execution Confirmed: explicit qty_cut (broken shortfall is released!)
	- Draft / In Progress / Not Started / Legacy: qty_assigned (fallback qty_required only if missing)
	"""
	if cint(_get(job_meta, "docstatus")) == 2 or str(_get(job_meta, "status") or "") == "Cancelled":
		return 0.0
	if str(_get(job_meta, "execution_status") or "") == EXECUTION_STATUS_CONFIRMED:
		raw_cut = _get(piece_row, "qty_cut")
		return 0.0 if is_missing_qty(raw_cut) else flt(raw_cut)
	raw_assigned = _get(piece_row, "qty_assigned")
	return _qty_or_zero(_get(piece_row, "qty_required")) if is_missing_qty(raw_assigned) else flt(raw_assigned)


def lock_sales_order_items(so_item_names: Sequence[str]) -> None:
	"""Acquire deterministic row locks on Sales Order Item rows to prevent over-allocation races."""
	clean = sorted({str(n) for n in so_item_names if n})
	if not clean:
		return
	sql = getattr(getattr(frappe, "db", None), "sql", None)
	if not callable(sql):
		return
	sql(
		"SELECT name FROM `tabSales Order Item` WHERE name IN %s ORDER BY name ASC FOR UPDATE",
		(tuple(clean),),
	)


def get_sales_order_item_demand_summary(
	so_item_names: Sequence[str],
	*,
	exclude_cutting_job: str | None = None,
	lock_rows: bool = False,
	records_override: Sequence[Mapping[str, Any]] | None = None,
	ordered_qty_override: Mapping[str, float] | None = None,
) -> dict[str, dict[str, Any]]:
	"""Return authoritative cross-job demand & breakage summary per ``sales_order_item``."""
	clean = sorted({str(n) for n in so_item_names if n})
	out: dict[str, dict[str, Any]] = {}
	if not clean:
		return out

	if lock_rows and records_override is None:
		lock_sales_order_items(clean)

	if records_override is not None:
		rows = list(records_override)
	else:
		rows = _fetch_cutting_job_piece_demand_rows(clean, lock_rows=lock_rows)

	grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
	for r in rows:
		soi = str(r.get("sales_order_item") or "")
		if soi not in clean:
			continue
		if exclude_cutting_job and str(r.get("parent") or "") == exclude_cutting_job:
			continue
		grouped[soi].append(r)

	for soi in clean:
		if ordered_qty_override is not None:
			ordered = flt(ordered_qty_override.get(soi))
		else:
			from glass_factory.glass_factory.selling_uom import sales_order_item_pieces

			ordered = flt(sales_order_item_pieces(soi))

		consumed = 0.0
		total_planned = 0.0
		total_accepted = 0.0
		known_broken_total = 0.0
		has_known_broken = False
		has_confirmed = False
		has_submitted_cj = False
		has_legacy = False
		has_in_progress = False
		has_total_loss = False
		active_jobs: list[str] = []
		cancelled_jobs: list[str] = []
		cj_meta_by_name: dict[str, dict[str, Any]] = {}

		for r in grouped.get(soi, []):
			docstatus = cint(r.get("docstatus"))
			status = str(r.get("status") or "")
			job_name = str(r.get("parent") or "")
			if docstatus == 2 or status == "Cancelled":
				if job_name and job_name not in cancelled_jobs:
					cancelled_jobs.append(job_name)
				continue
			if job_name and job_name not in active_jobs:
				active_jobs.append(job_name)
			if job_name and job_name not in cj_meta_by_name:
				cj_meta_by_name[job_name] = {
					"name": job_name,
					"docstatus": docstatus,
					"status": status,
					"execution_status": str(r.get("execution_status") or ""),
					"linked_stock_entry": str(r.get("linked_stock_entry") or ""),
					"total_planned_qty": flt(r.get("total_planned_qty")),
					"total_actual_cut_qty": flt(r.get("total_actual_cut_qty")),
					"total_actual_remnant_area_m2": flt(r.get("total_actual_remnant_area_m2")),
				}
			if docstatus == 1:
				has_submitted_cj = True
			exec_status = str(r.get("execution_status") or "")
			if exec_status == EXECUTION_STATUS_IN_PROGRESS:
				has_in_progress = True
			if (
				exec_status == EXECUTION_STATUS_CONFIRMED
				and flt(r.get("total_planned_qty")) > 0
				and flt(r.get("total_actual_cut_qty")) <= 1e-6
				and flt(r.get("total_actual_remnant_area_m2")) <= 1e-6
			):
				has_total_loss = True
			consumed += effective_piece_demand_consumption(r, r)

			raw_planned = r.get("qty_planned")
			raw_assigned = r.get("qty_assigned")
			if not is_missing_qty(raw_planned) and flt(raw_planned) > 0:
				total_planned += flt(raw_planned)
			elif not is_missing_qty(raw_assigned):
				total_planned += flt(raw_assigned)
			else:
				total_planned += _qty_or_zero(r.get("qty_required"))

			if exec_status == EXECUTION_STATUS_CONFIRMED:
				has_confirmed = True
				total_accepted += 0.0 if is_missing_qty(r.get("qty_cut")) else flt(r.get("qty_cut"))
				known_broken_total += 0.0 if is_missing_qty(r.get("qty_broken")) else flt(r.get("qty_broken"))
				has_known_broken = True
			elif exec_status == EXECUTION_STATUS_LEGACY or (docstatus == 1 and not exec_status):
				has_legacy = True
				raw_cut = r.get("qty_cut")
				if not is_missing_qty(raw_cut):
					total_accepted += flt(raw_cut)
				else:
					total_accepted += _qty_or_zero(raw_assigned if not is_missing_qty(raw_assigned) else r.get("qty_required"))
			else:
				# Draft / Not Started / In Progress: NEVER count unconfirmed physical entries as accepted
				if not is_missing_qty(r.get("qty_broken")) and flt(r.get("qty_broken")) > 0:
					known_broken_total += flt(r.get("qty_broken"))
					has_known_broken = True

		consumed = flt(consumed, 6)
		remaining = max(0.0, flt(ordered - consumed, 6))
		out[soi] = {
			"sales_order_item": soi,
			"ordered_qty": flt(ordered, 6),
			"consumed_qty": consumed,
			"remaining_qty": remaining,
			"total_planned_qty": flt(total_planned, 6),
			"total_accepted_qty": flt(total_accepted, 6),
			"total_broken_qty": flt(known_broken_total, 6) if has_known_broken else None,
			"active_cutting_jobs": sorted(active_jobs),
			"cancelled_cutting_jobs": sorted(cancelled_jobs),
			"cutting_jobs_meta": [cj_meta_by_name[k] for k in sorted(cj_meta_by_name)],
			"has_confirmed_execution": has_confirmed,
			"has_submitted_cutting_job": has_submitted_cj,
			"has_execution_in_progress": has_in_progress,
			"has_total_material_loss": has_total_loss,
			"has_cancelled_cutting_job": bool(cancelled_jobs) and not active_jobs,
			"has_legacy_jobs": has_legacy,
		}
	return out


def _fetch_cutting_job_piece_demand_rows(so_item_names: Sequence[str], *, lock_rows: bool = False) -> list[dict[str, Any]]:
	if not so_item_names:
		return []
	sql = getattr(getattr(frappe, "db", None), "sql", None)
	if lock_rows and callable(sql):
		return sql(
			"""
			SELECT cjp.parent, cjp.sales_order_item, cjp.qty_required, cjp.qty_assigned,
			       cjp.qty_planned, cjp.qty_cut, cjp.qty_broken,
			       cj.docstatus, cj.status, cj.execution_status, cj.linked_stock_entry,
			       cj.total_planned_qty, cj.total_actual_cut_qty, cj.total_actual_remnant_area_m2
			FROM `tabCutting Job Piece` cjp
			INNER JOIN `tabCutting Job` cj ON cj.name = cjp.parent
			WHERE cjp.parenttype = 'Cutting Job'
			  AND cjp.sales_order_item IN %s
			  AND cj.docstatus < 2
			LOCK IN SHARE MODE
			""",
			(tuple(so_item_names),),
			as_dict=True,
		) or []

	piece_rows = frappe.get_all(
		"Cutting Job Piece",
		filters={"sales_order_item": ["in", list(so_item_names)], "parenttype": "Cutting Job"},
		fields=["parent", "sales_order_item", "qty_required", "qty_assigned", "qty_planned", "qty_cut", "qty_broken"],
	)
	if not piece_rows:
		return []
	parent_names = sorted({r.get("parent") for r in piece_rows if r.get("parent")})
	parent_meta: dict[str, dict[str, Any]] = {}
	if parent_names:
		cj_fields = ["name", "docstatus", "status", "execution_status", "linked_stock_entry"]
		cj_meta_obj = frappe.get_meta("Cutting Job") if hasattr(frappe, "get_meta") else None
		for opt_f in ("total_planned_qty", "total_actual_cut_qty", "total_actual_remnant_area_m2"):
			if cj_meta_obj is None or cj_meta_obj.has_field(opt_f):
				cj_fields.append(opt_f)
		for cj in frappe.get_all(
			"Cutting Job",
			filters={"name": ["in", parent_names]},
			fields=cj_fields,
		):
			parent_meta[cj["name"]] = cj
	merged: list[dict[str, Any]] = []
	for p in piece_rows:
		meta = parent_meta.get(p.get("parent")) or {}
		merged.append(
			{
				**dict(p),
				"docstatus": meta.get("docstatus", 0),
				"status": meta.get("status", "Draft"),
				"execution_status": meta.get("execution_status", ""),
				"linked_stock_entry": meta.get("linked_stock_entry", ""),
				"total_planned_qty": meta.get("total_planned_qty", 0.0),
				"total_actual_cut_qty": meta.get("total_actual_cut_qty", 0.0),
				"total_actual_remnant_area_m2": meta.get("total_actual_remnant_area_m2", 0.0),
			}
		)
	return merged


def consumed_demand_for_sales_order_item(
	so_item_name: str,
	*,
	exclude_cutting_job: str | None = None,
	lock_rows: bool = False,
) -> float:
	summary = get_sales_order_item_demand_summary(
		[so_item_name],
		exclude_cutting_job=exclude_cutting_job,
		lock_rows=lock_rows,
	)
	return flt((summary.get(so_item_name) or {}).get("consumed_qty"))


# ---------------------------------------------------------------------------
# Downstream Processing Job Helpers
# ---------------------------------------------------------------------------


def eligible_processing_qty_for_piece(cutting_job: Any, piece: Any) -> float:
	"""Accepted Cut WIP quantity eligible to move into Glass Processing Job.

	NEVER falls back to qty_required / qty_assigned / qty_planned on Confirmed jobs.
	"""
	mode = resolve_cutting_execution_mode(cutting_job)
	raw_cut = _get(piece, "qty_cut")
	if mode == "confirmed":
		return 0.0 if is_missing_qty(raw_cut) else max(0.0, flt(raw_cut))
	if mode == "blocked":
		return 0.0
	# Legacy compatibility
	if not is_missing_qty(raw_cut):
		return max(0.0, flt(raw_cut))
	raw_assigned = _get(piece, "qty_assigned")
	if not is_missing_qty(raw_assigned):
		return max(0.0, flt(raw_assigned))
	return max(0.0, _qty_or_zero(_get(piece, "qty_required")))


def allocated_processing_qty_by_so_item(
	cutting_job_name: str,
	*,
	exclude_processing_job: str | None = None,
) -> dict[str, float]:
	"""Sum Cut WIP input qty across active non-cancelled Processing Jobs and Repack #2s for one Cutting Job.

	Uses ``max(processing_job_input_qty, repack2_consumed_qty)`` per ``(sales_order_item, processing_job)``
	so submitted Repack #2 consumption is never double-counted or undercounted, and excludes
	both ``docstatus=2`` and ``status='Cancelled'`` Processing Jobs.
	"""
	if not cutting_job_name:
		return {}
	pj_rows = frappe.get_all(
		"Glass Processing Job",
		filters={"cutting_job": cutting_job_name, "docstatus": ["!=", 2]},
		fields=["name", "status"],
	)
	pj_names = [
		str(r["name"])
		for r in (pj_rows or [])
		if r.get("name")
		and str(r.get("status") or "") != "Cancelled"
		and (not exclude_processing_job or str(r["name"]) != exclude_processing_job)
	]
	if not pj_names:
		return {}
	pji_by_key: dict[tuple[str, str], float] = defaultdict(float)
	rows = frappe.get_all(
		"Glass Processing Job Input",
		filters={"parent": ["in", pj_names], "parenttype": "Glass Processing Job"},
		fields=["parent", "sales_order_item", "qty"],
	)
	for r in rows or []:
		soi = str(r.get("sales_order_item") or "")
		pj = str(r.get("parent") or "")
		if soi and pj:
			pji_by_key[(soi, pj)] = flt(pji_by_key[(soi, pj)] + flt(r.get("qty")), 6)

	repack2_by_key: dict[tuple[str, str], float] = defaultdict(float)
	se2_rows = frappe.get_all(
		"Stock Entry",
		filters={
			"docstatus": 1,
			"gf_created_by_glass_factory": 1,
			"gf_glass_stock_flow": "Cut WIP to Final",
			"gf_processing_job": ["in", pj_names],
		},
		fields=["name", "gf_processing_job"],
	)
	se2_to_pj = {str(s["name"]): str(s["gf_processing_job"]) for s in (se2_rows or []) if s.get("name")}
	if se2_to_pj:
		sed2_rows = frappe.get_all(
			"Stock Entry Detail",
			filters={"parent": ["in", sorted(se2_to_pj.keys())], "parenttype": "Stock Entry"},
			fields=["parent", "s_warehouse", "gf_source_item_role", "gf_sales_order_item", "qty"],
		)
		for r in sed2_rows or []:
			if str(r.get("gf_source_item_role") or "") != "Cut WIP" or not r.get("s_warehouse"):
				continue
			soi = str(r.get("gf_sales_order_item") or "")
			pj = se2_to_pj.get(str(r.get("parent") or ""), "")
			if soi and pj:
				repack2_by_key[(soi, pj)] = flt(repack2_by_key[(soi, pj)] + flt(r.get("qty")), 6)

	totals: dict[str, float] = {}
	for soi, pj in set(pji_by_key.keys()) | set(repack2_by_key.keys()):
		eff = max(flt(pji_by_key.get((soi, pj), 0.0)), flt(repack2_by_key.get((soi, pj), 0.0)))
		if eff > 0:
			totals[soi] = flt(totals.get(soi, 0.0) + eff, 6)
	return totals


def accepted_cut_wip_qty_by_so_item(cutting_job: Any) -> dict[str, float]:
	totals: dict[str, float] = {}
	for piece in _get(cutting_job, "pieces") or []:
		soi = str(_get(piece, "sales_order_item") or "")
		if soi:
			totals[soi] = flt(totals.get(soi, 0.0) + eligible_processing_qty_for_piece(cutting_job, piece), 6)
	return totals


# ---------------------------------------------------------------------------
# Pure Domain Workflow Operations (reusable by API & unit tests)
# ---------------------------------------------------------------------------


def initialize_execution_on_job(
	cutting_job: Any,
	*,
	use_planned_as_actual: bool = False,
	overwrite_existing: bool = False,
	plan_payload: Mapping[str, Any] | None = None,
	remnant_thresholds: Mapping[str, float] | None = None,
) -> dict[str, Any]:
	"""Initialize actual execution rows without modifying the approved planning snapshot."""
	if cint(_get(cutting_job, "docstatus")) != 0:
		frappe.throw("Actual execution can only be initialized on a draft Cutting Job.")
	if _get(cutting_job, "linked_stock_entry"):
		frappe.throw("Cannot initialize actual execution after a stock movement is linked.")
	curr_status = str(_get(cutting_job, "execution_status") or EXECUTION_STATUS_NOT_STARTED)
	if curr_status == EXECUTION_STATUS_CONFIRMED:
		frappe.throw("Execution is already Confirmed. Reopen Execution before re-initializing.")
	if curr_status == EXECUTION_STATUS_LEGACY:
		frappe.throw("Legacy Cutting Jobs cannot be re-initialized for actual execution.")
	if curr_status == EXECUTION_STATUS_IN_PROGRESS and not overwrite_existing:
		frappe.throw(
			"Execution is already In Progress. Confirm overwrite explicitly before resetting recorded execution data."
		)
	if not (_get(cutting_job, "pieces") or []):
		frappe.throw("Add at least one piece row before initializing actual execution.")
	if not (_get(cutting_job, "source_sheets") or []):
		frappe.throw("Add or apply at least one physical source sheet before initializing actual execution.")

	payload = _load_plan_payload_for_job(cutting_job, plan_payload)
	blueprint = extract_plan_execution_blueprint(cutting_job, plan_payload=payload)
	if not blueprint["sheets"]:
		frappe.throw("No eligible consumed source sheets exist to initialize execution.")

	# Initialize piece rows (never overwrite immutable planning snapshot!)
	for idx, piece in enumerate(_get(cutting_job, "pieces") or [], start=1):
		planned_entries = blueprint["sheets_by_piece"].get(idx) or []
		if planned_entries:
			planned_qty = flt(sum(flt(e["qty_planned"]) for e in planned_entries))
		else:
			planned_qty = resolve_piece_planned_qty(cutting_job, piece, piece_idx=idx, plan_payload=payload)
		_set(piece, "qty_planned", planned_qty)
		if use_planned_as_actual:
			_set(piece, "qty_cut", planned_qty)
			_set(piece, "qty_broken", 0.0)
			_set(piece, "broken_reason", "")
		else:
			_set(piece, "qty_cut", 0.0)
			_set(piece, "qty_broken", 0.0)
			_set(piece, "broken_reason", "")

	# Build actual_remnants table from immutable planned_remnants
	new_rem_rows = []
	for rem in blueprint["planned_remnants"]:
		row = {
			"source_sheet_ref": rem["source_sheet_ref"],
			"source_sheet_idx": rem["source_sheet_idx"],
			"source_sheet_row_name": rem["source_sheet_row_name"],
			"source_sheet_instance_uid": rem["source_sheet_instance_uid"],
			"source_item_code": rem["source_item_code"],
			"planned_remnant_ref": rem["planned_remnant_ref"],
			"recovery_status": REMNANT_STATUS_RECOVERED if use_planned_as_actual else REMNANT_STATUS_PENDING,
			"planned_length_mm": rem["planned_length_mm"],
			"planned_width_mm": rem["planned_width_mm"],
			"planned_qty": rem["planned_qty"],
			"planned_area_m2": rem["planned_area_m2"],
			"length_mm": rem["planned_length_mm"] if use_planned_as_actual else 0.0,
			"width_mm": rem["planned_width_mm"] if use_planned_as_actual else 0.0,
			"qty": rem["planned_qty"] if use_planned_as_actual else 0.0,
			"area_m2": rem["planned_area_m2"] if use_planned_as_actual else 0.0,
			"area_diff_m2": 0.0,
			"lost_area_m2": 0.0,
			"variance_reason": "",
		}
		new_rem_rows.append(row)

	# Build piece_sheet_allocations ONLY for piece rows spanning >= 2 physical sheets!
	new_alloc_rows = []
	for p_idx in blueprint["spanning_piece_indices"]:
		for entry in blueprint["sheets_by_piece"].get(p_idx) or []:
			s_planned = flt(entry["qty_planned"])
			new_alloc_rows.append(
				{
					"piece_row_ref": entry["piece_row_ref"],
					"piece_id": entry["piece_id"],
					"sales_order_item": entry["sales_order_item"],
					"source_sheet_ref": entry["source_sheet_ref"],
					"source_sheet_instance_uid": entry["source_sheet_instance_uid"],
					"placement_ids_json": json.dumps(entry["placement_ids"]),
					"qty_planned": s_planned,
					"qty_cut": s_planned if use_planned_as_actual else 0.0,
					"qty_broken": 0.0,
					"broken_reason": "",
				}
			)

	_replace_child_table(cutting_job, "actual_remnants", new_rem_rows)
	_replace_child_table(cutting_job, "piece_sheet_allocations", new_alloc_rows)
	_set(cutting_job, "execution_status", EXECUTION_STATUS_IN_PROGRESS)
	_set(cutting_job, "execution_confirmed_by", None)
	_set(cutting_job, "execution_confirmed_on", None)
	_set(cutting_job, "execution_fingerprint", "")
	return sync_execution_totals_on_job(
		cutting_job,
		plan_payload=payload,
		remnant_thresholds=remnant_thresholds,
		strict_for_confirm=False,
	)


def reset_execution_on_job(cutting_job: Any) -> None:
	"""Explicitly reset in-progress execution fields before detaching/clearing a plan."""
	for piece in _get(cutting_job, "pieces") or []:
		_set(piece, "qty_planned", 0.0)
		_set(piece, "qty_cut", 0.0)
		_set(piece, "qty_broken", 0.0)
		_set(piece, "qty_remaining", _qty_or_zero(_get(piece, "qty_assigned")))
		_set(piece, "qty_unaccounted", 0.0)
		_set(piece, "broken_reason", "")
		_set(piece, "execution_notes", "")
	_replace_child_table(cutting_job, "actual_remnants", [])
	_replace_child_table(cutting_job, "piece_sheet_allocations", [])
	_set(cutting_job, "execution_status", EXECUTION_STATUS_NOT_STARTED)
	_set(cutting_job, "execution_confirmed_by", None)
	_set(cutting_job, "execution_confirmed_on", None)
	_set(cutting_job, "execution_fingerprint", "")
	for f in (
		"total_planned_qty",
		"total_actual_cut_qty",
		"total_broken_qty",
		"total_remaining_qty",
		"total_unaccounted_qty",
		"total_actual_cut_area_m2",
		"total_broken_area_m2",
		"total_actual_remnant_area_m2",
		"total_kerf_trim_waste_m2",
		"total_lost_remnant_area_m2",
		"total_other_scrap_area_m2",
		"total_irrecoverable_waste_m2",
	):
		if _has_field(cutting_job, f):
			_set(cutting_job, f, 0.0)


def _replace_child_table(job: Any, fieldname: str, rows: list[dict[str, Any]]) -> None:
	if hasattr(job, "set") and callable(job.set) and not isinstance(job, dict):
		job.set(fieldname, [])
		for r in rows:
			job.append(fieldname, dict(r))
	else:
		job[fieldname] = [dict(r) for r in rows]


def build_execution_summary_payload(
	cutting_job: Any,
	*,
	plan_payload: Mapping[str, Any] | None = None,
	remnant_thresholds: Mapping[str, float] | None = None,
) -> dict[str, Any]:
	"""Return a strictly cost-free execution summary dict for dialogs and API callers."""
	rec = reconcile_cutting_execution(
		cutting_job,
		plan_payload=plan_payload,
		remnant_thresholds=remnant_thresholds,
		strict_for_confirm=True,
	)
	return {
		"cutting_job": str(_get(cutting_job, "name") or ""),
		"docstatus": cint(_get(cutting_job, "docstatus")),
		"modified": str(_get(cutting_job, "modified") or ""),
		"execution_status": str(_get(cutting_job, "execution_status") or EXECUTION_STATUS_NOT_STARTED),
		"execution_confirmed_by": str(_get(cutting_job, "execution_confirmed_by") or ""),
		"execution_confirmed_on": str(_get(cutting_job, "execution_confirmed_on") or ""),
		"execution_remarks": str(_get(cutting_job, "execution_remarks") or ""),
		"ok": rec["ok"],
		"blocking_errors": rec["blocking_errors"],
		"warnings": rec["warnings"],
		"requires_per_sheet_breakdown": rec["requires_per_sheet_breakdown"],
		"total_planned_qty": rec["total_planned_qty"],
		"total_actual_cut_qty": rec["total_actual_cut_qty"],
		"total_broken_qty": rec["total_broken_qty"],
		"total_remaining_qty": rec["total_remaining_qty"],
		"total_unaccounted_qty": rec["total_unaccounted_qty"],
		"total_raw_area_m2": rec["total_raw_area_m2"],
		"total_actual_cut_area_m2": rec["total_actual_cut_area_m2"],
		"total_broken_area_m2": rec["total_broken_area_m2"],
		"total_actual_remnant_area_m2": rec["total_actual_remnant_area_m2"],
		"total_kerf_trim_waste_m2": rec["total_kerf_trim_waste_m2"],
		"total_lost_remnant_area_m2": rec["total_lost_remnant_area_m2"],
		"total_other_scrap_area_m2": rec["total_other_scrap_area_m2"],
		"total_irrecoverable_waste_m2": rec["total_irrecoverable_waste_m2"],
		"expected_posted_scrap_m2": rec["expected_posted_scrap_m2"],
		"expected_rounding_diff_m2": rec["expected_rounding_diff_m2"],
		"total_loss_scenario": rec["total_loss_scenario"],
		"equation_balanced": rec["equation_balanced"],
		"pieces": rec["pieces"],
		"remnants": rec["remnants"],
		"per_sheet": rec["per_sheet"],
	}


def build_execution_audit_comment(event: str, cutting_job: Any, *, user: str, timestamp: str, detail: str = "") -> str:
	"""Cost-free audit trail entry for Cutting Job execution events."""
	msg = f"[{event}] Cutting Job {_get(cutting_job, 'name') or ''!s} by {user} at {timestamp}."
	if detail:
		msg = f"{msg} {detail}"
	return msg


# ---------------------------------------------------------------------------
# Direct Stock Entry Integrity Guard
# ---------------------------------------------------------------------------


def assert_cutting_execution_stock_entry_valid(se_doc: Any, *, for_submit: bool = False) -> None:
	"""Prevent any Stock Entry path from bypassing Confirmed execution or duplicating Repack #1."""
	if _get(se_doc, "gf_glass_stock_flow") != "Raw to Cut WIP":
		return
	cj_name = str(_get(se_doc, "gf_cutting_job") or "").strip()
	if not cj_name or not frappe.db.exists("Cutting Job", cj_name):
		return
	cj = frappe.get_doc("Cutting Job", cj_name)
	if for_submit and cint(_get(cj, "docstatus")) != 1:
		frappe.throw(f"Submit Cutting Job {cj.name} before submitting cutting Stock Entry {se_doc.name or ''}.")

	# Prevent duplicate submitted Repack #1
	if for_submit:
		from glass_factory.glass_factory.stock_movements import CUTTING_FLOW, submitted_movements

		existing = [m for m in submitted_movements(flow=CUTTING_FLOW, cutting_job=cj.name) if m != _get(se_doc, "name")]
		if existing:
			frappe.throw(
				f"Cutting Job {cj.name} already has submitted Repack #1 Stock Entry {', '.join(existing)}. "
				"Duplicate cutting stock posting is blocked."
			)

	gate = assert_execution_confirmed_for_posting(cj)
	if gate["mode"] != "confirmed":
		return

	rec = gate["reconciled"]
	items = list(_get(se_doc, "items") or [])
	non_scrap_outputs = [
		r for r in items if _get(r, "t_warehouse") and not _get(r, "s_warehouse") and _get(r, "gf_source_item_role") != "Scrap"
	]
	if not non_scrap_outputs:
		frappe.throw(
			"Total material loss (Scenario B): zero accepted pieces and zero usable remnants exist. "
			"Zero-valued Glass Scrap cannot absorb raw sheet value. Confirmed physical loss is preserved; "
			"use a finance-approved total-loss accounting workflow."
		)

	# Verify Cut WIP output qty matches confirmed qty_cut strictly
	expected_wip: dict[tuple[str, str], float] = defaultdict(float)
	for p in rec["pieces"]:
		if flt(p["qty_cut"]) > 0:
			expected_wip[(p["cut_wip_item"], p["sales_order_item"])] += flt(p["qty_cut"])
	actual_wip: dict[tuple[str, str], float] = defaultdict(float)
	for r in items:
		if _get(r, "t_warehouse") and _get(r, "gf_source_item_role") == "Cut WIP":
			actual_wip[(str(_get(r, "item_code") or ""), str(_get(r, "gf_sales_order_item") or ""))] += flt(_get(r, "qty"))
	if dict(expected_wip) != dict(actual_wip):
		# Also allow matching by item_code alone if SO item trace omitted on synthetic row
		exp_by_item: dict[str, float] = defaultdict(float)
		act_by_item: dict[str, float] = defaultdict(float)
		for (ic, _soi), q in expected_wip.items():
			exp_by_item[ic] += q
		for (ic, _soi), q in actual_wip.items():
			act_by_item[ic] += q
		if dict(exp_by_item) != dict(act_by_item):
			frappe.throw(
				"Stock Entry Cut WIP quantities do not match confirmed actual accepted quantities "
				f"on Cutting Job {cj.name}."
			)

	# Verify Remnant output count & total area matches eligible confirmed actual_remnants
	expected_rem_qty = sum(
		flt(r["qty"]) for r in rec["remnants"] if r["recovery_status"] in INVENTORY_PRODUCING_REMNANT_STATUSES and flt(r["qty"]) > 0
	)
	actual_rem_qty = sum(
		flt(_get(r, "qty")) for r in items if _get(r, "t_warehouse") and _get(r, "gf_source_item_role") == "Remnant"
	)
	if abs(actual_rem_qty - expected_rem_qty) > 1e-6:
		frappe.throw(
			f"Stock Entry Remnant quantity ({actual_rem_qty:g}) does not match confirmed recovered "
			f"remnant quantity ({expected_rem_qty:g}) on Cutting Job {cj.name}."
		)


# ---------------------------------------------------------------------------
# Whitelisted Frappe API Endpoints
# ---------------------------------------------------------------------------


@frappe.whitelist()
def initialize_actual_execution(
	cutting_job_name: str,
	use_planned_as_actual: int = 0,
	overwrite_existing: int = 0,
	expected_modified: str | None = None,
) -> dict[str, Any]:
	from glass_factory.glass_factory.authorization import require_execution_access
	from glass_factory.glass_factory.optimization.lifecycle import check_expected_modified
	from glass_factory.glass_factory.stock_movements import lock_job

	job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_execution_access(job, ptype="write")
	locked = lock_job("Cutting Job", cutting_job_name)
	check_expected_modified(locked.modified, expected_modified)

	rec = initialize_execution_on_job(
		locked,
		use_planned_as_actual=bool(cint(use_planned_as_actual)),
		overwrite_existing=bool(cint(overwrite_existing)),
	)
	locked.flags.gf_exec_server_write = True
	locked.save(ignore_permissions=True)

	user = frappe.session.user or "Administrator"
	ts = str(now_datetime())
	if hasattr(locked, "add_comment"):
		locked.add_comment(
			"Info",
			build_execution_audit_comment(
				"Execution Initialized",
				locked,
				user=user,
				timestamp=ts,
				detail=(
					f"Mode={'use_planned_as_actual' if cint(use_planned_as_actual) else 'manual_entry'}; "
					f"planned={rec['total_planned_qty']:g}."
				),
			),
		)
	return {
		"ok": True,
		"execution_status": locked.execution_status,
		"modified": str(locked.modified or ""),
		"summary": build_execution_summary_payload(locked),
		"message": "Actual cutting execution initialized. Review actual results and confirm separately.",
	}


@frappe.whitelist()
def get_execution_summary(cutting_job_name: str) -> dict[str, Any]:
	from glass_factory.glass_factory.authorization import require_doc_permission

	job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_doc_permission(job, "read")
	return build_execution_summary_payload(job)


@frappe.whitelist()
def confirm_cutting_execution(
	cutting_job_name: str,
	execution_remarks: str | None = None,
	expected_modified: str | None = None,
) -> dict[str, Any]:
	from glass_factory.glass_factory.authorization import require_execution_access
	from glass_factory.glass_factory.optimization.lifecycle import (
		assert_cutting_job_handoff_valid,
		check_expected_modified,
	)
	from glass_factory.glass_factory.stock_movements import lock_job

	job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_execution_access(job, ptype="write")
	locked = lock_job("Cutting Job", cutting_job_name)
	check_expected_modified(locked.modified, expected_modified)

	if cint(locked.docstatus) != 0:
		frappe.throw("Execution can only be confirmed on a draft Cutting Job.")
	if locked.get("linked_stock_entry"):
		frappe.throw("Cannot confirm execution after a stock movement is linked.")
	curr_status = str(locked.get("execution_status") or EXECUTION_STATUS_NOT_STARTED)
	if curr_status == EXECUTION_STATUS_CONFIRMED:
		frappe.throw("Cutting Execution is already Confirmed.")
	if curr_status == EXECUTION_STATUS_LEGACY:
		frappe.throw("Legacy Cutting Jobs cannot be confirmed through the OPT-2.5 workflow.")
	if curr_status != EXECUTION_STATUS_IN_PROGRESS:
		frappe.throw("Initialize Actual Execution before confirming cutting results.")

	# Verify OPT-2 plan integrity (does NOT alter plan_digest or optimization tables)
	assert_cutting_job_handoff_valid(locked)

	if execution_remarks is not None:
		locked.execution_remarks = str(execution_remarks).strip()

	rec = sync_execution_totals_on_job(locked, strict_for_confirm=True)
	if not rec["ok"]:
		frappe.throw("Cannot confirm cutting execution: " + " | ".join(rec["blocking_errors"]))

	user = frappe.session.user or "Administrator"
	ts = now_datetime()
	fp = compute_execution_fingerprint(locked)
	locked.execution_status = EXECUTION_STATUS_CONFIRMED
	locked.execution_confirmed_by = user
	locked.execution_confirmed_on = ts
	locked.execution_fingerprint = fp
	locked.flags.gf_exec_server_write = True
	locked.save(ignore_permissions=True)

	if hasattr(locked, "add_comment"):
		locked.add_comment(
			"Info",
			build_execution_audit_comment(
				"Execution Confirmed",
				locked,
				user=user,
				timestamp=str(ts),
				detail=(
					f"Planned={rec['total_planned_qty']:g}, Accepted={rec['total_actual_cut_qty']:g}, "
					f"Broken={rec['total_broken_qty']:g}, Remaining={rec['total_remaining_qty']:g}, "
					f"RecoveredRemnantArea={rec['total_actual_remnant_area_m2']:.6f}m², "
					f"IrrecoverableWaste={rec['total_irrecoverable_waste_m2']:.6f}m²."
				),
			),
		)
		if rec["total_broken_qty"] > 0:
			locked.add_comment(
				"Info",
				build_execution_audit_comment(
					"Breakage Recorded",
					locked,
					user=user,
					timestamp=str(ts),
					detail=f"Total broken={rec['total_broken_qty']:g} ({rec['total_broken_area_m2']:.6f} m²).",
				),
			)
		if any(r["recovery_status"] in (REMNANT_STATUS_MODIFIED, REMNANT_STATUS_DAMAGED_LOST, REMNANT_STATUS_ADDITIONAL) for r in rec["remnants"]):
			locked.add_comment(
				"Info",
				build_execution_audit_comment(
					"Remnant Variance",
					locked,
					user=user,
					timestamp=str(ts),
					detail=(
						f"Recovered={rec['total_actual_remnant_area_m2']:.6f} m², "
						f"Lost={rec['total_lost_remnant_area_m2']:.6f} m²."
					),
				),
			)

	return {
		"ok": True,
		"execution_status": EXECUTION_STATUS_CONFIRMED,
		"execution_confirmed_by": user,
		"execution_confirmed_on": str(ts),
		"execution_fingerprint": fp,
		"modified": str(locked.modified or ""),
		"summary": build_execution_summary_payload(locked),
		"message": "Cutting execution confirmed. Inventory remains unchanged until Repack #1 is submitted.",
	}


@frappe.whitelist()
def reopen_cutting_execution(
	cutting_job_name: str,
	reason: str,
	expected_modified: str | None = None,
) -> dict[str, Any]:
	from glass_factory.glass_factory.authorization import require_execution_reopen_access
	from glass_factory.glass_factory.optimization.lifecycle import check_expected_modified
	from glass_factory.glass_factory.stock_movements import (
		CUTTING_FLOW,
		lock_job,
		non_cancelled_processing_jobs,
		submitted_movements,
	)

	clean_reason = str(reason or "").strip()
	if not clean_reason:
		frappe.throw("A reason is required to reopen confirmed cutting execution.")

	job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_execution_reopen_access(job, ptype="write")
	locked = lock_job("Cutting Job", cutting_job_name)
	check_expected_modified(locked.modified, expected_modified)

	if str(locked.get("execution_status") or "") != EXECUTION_STATUS_CONFIRMED:
		frappe.throw("Only Confirmed cutting execution can be reopened.")

	# Block if any submitted or draft stock movement or processing job exists
	submitted_se = submitted_movements(flow=CUTTING_FLOW, cutting_job=locked.name)
	if submitted_se:
		frappe.throw(
			f"Cannot reopen execution: submitted Repack #1 {', '.join(submitted_se)} exists. "
			"Cancel and recover the stock movement first."
		)
	if locked.get("linked_stock_entry"):
		se_status = frappe.db.get_value("Stock Entry", locked.linked_stock_entry, "docstatus")
		if se_status in (0, 1):
			frappe.throw(
				f"Cannot reopen execution: linked Stock Entry {locked.linked_stock_entry} exists. "
				"Delete or cancel/recover it before reopening execution."
			)
	pjs = non_cancelled_processing_jobs(locked.name)
	if pjs:
		frappe.throw(
			f"Cannot reopen execution: downstream Glass Processing Job {', '.join(pjs)} exists."
		)

	# Block if reopening would over-assign Sales Order demand already taken by replacement jobs
	so_items = sorted({str(p.sales_order_item) for p in locked.get("pieces") or [] if p.get("sales_order_item")})
	if so_items:
		lock_sales_order_items(so_items)
		summary = get_sales_order_item_demand_summary(
			so_items,
			exclude_cutting_job=locked.name,
			lock_rows=True,
		)
		self_assigned: dict[str, float] = defaultdict(float)
		for p in locked.get("pieces") or []:
			if p.get("sales_order_item"):
				raw_a = p.get("qty_assigned")
				self_assigned[p.sales_order_item] += flt(p.get("qty_required")) if is_missing_qty(raw_a) else flt(raw_a)
		for soi, assigned_qty in self_assigned.items():
			info = summary.get(soi) or {}
			ordered = flt(info.get("ordered_qty"))
			other_consumed = flt(info.get("consumed_qty"))
			if other_consumed + assigned_qty > ordered + 1e-6:
				conflicting = ", ".join(info.get("active_cutting_jobs") or []) or "another job"
				frappe.throw(
					f"Cannot reopen execution for Sales Order Item {soi}: replacement demand has already been "
					f"allocated by {conflicting} ({other_consumed:g} consumed + {assigned_qty:g} assigned > {ordered:g} ordered). "
					"Cancel or reduce the replacement job before reopening this execution."
				)

	user = frappe.session.user or "Administrator"
	ts = str(now_datetime())
	locked.execution_status = EXECUTION_STATUS_IN_PROGRESS
	locked.execution_confirmed_by = None
	locked.execution_confirmed_on = None
	locked.execution_fingerprint = ""
	locked.flags.gf_exec_server_write = True
	locked.save(ignore_permissions=True)

	if hasattr(locked, "add_comment"):
		locked.add_comment(
			"Info",
			build_execution_audit_comment(
				"Execution Reopened",
				locked,
				user=user,
				timestamp=ts,
				detail=f"Reason: {clean_reason}",
			),
		)

	return {
		"ok": True,
		"execution_status": EXECUTION_STATUS_IN_PROGRESS,
		"modified": str(locked.modified or ""),
		"message": "Cutting execution reopened for controlled editing.",
	}

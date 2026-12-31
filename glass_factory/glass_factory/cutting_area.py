"""Authoritative 6-decimal area balance and explicit stock-rounding helpers for Cutting Jobs.

Avoids changing ERPNext's global ``float_precision`` (3 decimals) while preserving
exact 6-decimal glass area reconciliation on Cutting Job and the Yield & Waste Report.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import frappe
from frappe.utils import flt

from glass_factory.glass_factory.item_resolver import _parse_raw_item_code, calculate_sheet_area_m2

# Physical area balance tolerance (0.0001 m² = 1 cm²)
AREA_BALANCE_TOLERANCE_M2 = 1e-4

# Half-ULP tolerance at 3-decimal ERPNext stock precision (0.0005 m² = 5 cm²)
STOCK_QTY_ROUNDING_TOLERANCE_M2 = 0.0005

AREA_RECONCILIATION_FIELDS: tuple[str, ...] = (
	"total_raw_area_m2",
	"total_produced_area_m2",
	"total_remnant_area_m2",
	"calculated_waste_area_m2",
	"posted_scrap_area_m2",
	"area_reconciliation_diff_m2",
)


def round_stock_area_m2(value: float, precision: int = 3) -> float:
	"""Explicit ROUND_HALF_UP rounding for stock-posted scrap areas (e.g., 0.640800 -> 0.641)."""
	val = flt(value)
	if val <= 0:
		return 0.0
	quant = Decimal("1").scaleb(-max(0, int(precision)))
	return float(Decimal(str(val)).quantize(quant, rounding=ROUND_HALF_UP))


def item_area_from_code_or_doc(item_code: str | None, cache: dict[str, float] | None = None) -> float:
	if not item_code:
		return 0.0
	if cache is not None and item_code in cache:
		return cache[item_code]
	parsed = _parse_raw_item_code(item_code)
	if parsed:
		area = calculate_sheet_area_m2(parsed.get("length_mm"), parsed.get("width_mm"))
		if area > 0:
			if cache is not None:
				cache[item_code] = area
			return area
	meta = frappe.db.get_value(
		"Item",
		item_code,
		["gf_length_mm", "gf_width_mm"],
		as_dict=True,
	) or {}
	area = calculate_sheet_area_m2(meta.get("gf_length_mm"), meta.get("gf_width_mm"))
	if cache is not None:
		cache[item_code] = area
	return area


def is_missing_qty(value: Any) -> bool:
	"""Return True only for None or blank strings; preserve explicit numeric zero (0 / 0.0 / '0')."""
	return value is None or (isinstance(value, str) and not value.strip())


def stock_row_effective_qty(row: Any) -> float:
	"""Return ``transfer_qty`` when present (preserving explicit 0), else fall back to ``qty``."""
	raw_transfer = row.get("transfer_qty")
	if not is_missing_qty(raw_transfer):
		return flt(raw_transfer)
	raw_qty = row.get("qty")
	return 0.0 if is_missing_qty(raw_qty) else flt(raw_qty)


def resolve_piece_quantities(piece: Any) -> dict[str, float | None]:
	"""Resolve Cutting Job Piece quantities while distinguishing missing values from explicit 0."""
	raw_req = piece.get("qty_required")
	raw_assigned = piece.get("qty_assigned")
	raw_planned = piece.get("qty_planned")
	raw_cut = piece.get("qty_cut")
	raw_broken = piece.get("qty_broken")

	qty_required = 0.0 if is_missing_qty(raw_req) else flt(raw_req)
	qty_assigned = qty_required if is_missing_qty(raw_assigned) else flt(raw_assigned)
	qty_cut_explicit = None if is_missing_qty(raw_cut) else flt(raw_cut)
	qty_broken = 0.0 if is_missing_qty(raw_broken) else flt(raw_broken)
	if not is_missing_qty(raw_planned) and flt(raw_planned) > 0:
		qty_planned = flt(raw_planned)
	else:
		qty_planned = qty_assigned if qty_assigned > 0 else qty_required
	qty_actual_or_fallback = (
		qty_cut_explicit
		if qty_cut_explicit is not None
		else (qty_assigned if not is_missing_qty(raw_assigned) else qty_required)
	)
	accepted_for_rem = qty_cut_explicit if qty_cut_explicit is not None else 0.0
	qty_remaining = max(0.0, flt(qty_assigned - accepted_for_rem, 6))
	qty_unaccounted = flt(qty_planned - accepted_for_rem - qty_broken, 6)
	return {
		"qty_required": qty_required,
		"qty_assigned": qty_assigned,
		"qty_cut_explicit": qty_cut_explicit,
		"qty_planned": qty_planned,
		"qty_broken": qty_broken,
		"qty_remaining": qty_remaining,
		"qty_unaccounted": qty_unaccounted,
		"qty_actual_or_fallback": qty_actual_or_fallback,
	}


def is_demand_only_planning_draft(cutting_job: Any) -> bool:
	"""Return True ONLY for an unposted, source-less pre-planning draft with zero physical output.

	Strict material validation remains active whenever source sheets exist, physical output
	exists, execution has started/confirmed, a plan is applied, a stock/processing link exists,
	or docstatus != 0.
	"""
	if int(cutting_job.get("docstatus") or 0) != 0:
		return False
	if cutting_job.get("source_sheets"):
		return False
	if cutting_job.get("applied_cutting_plan"):
		return False
	if str(cutting_job.get("execution_status") or "Not Started") in ("In Progress", "Confirmed"):
		return False
	if cutting_job.get("actual_remnants"):
		return False
	if str(cutting_job.get("optimization_status") or "Not Exported") == "Imported":
		return False
	if (
		cutting_job.get("optimization_used_sheets")
		or cutting_job.get("optimization_placed_pieces")
		or cutting_job.get("optimization_remnants")
	):
		return False
	if flt(cutting_job.get("optimization_waste_area_m2")) > 0:
		return False
	if flt(cutting_job.get("posted_scrap_area_m2")) > 0:
		return False
	if cutting_job.get("linked_stock_entry") or cutting_job.get("linked_processing_job"):
		return False
	if str(cutting_job.get("status") or "Draft") not in ("Draft", "Planned", ""):
		return False
	for piece in cutting_job.get("pieces") or []:
		raw_cut = piece.get("qty_cut")
		if not is_missing_qty(raw_cut) and flt(raw_cut) > 0:
			return False
		raw_broken = piece.get("qty_broken")
		if not is_missing_qty(raw_broken) and flt(raw_broken) > 0:
			return False
	return True


def compute_cutting_job_area_balance(
	cutting_job,
	*,
	posted_scrap_area_m2: float | None = None,
	area_cache: dict[str, float] | None = None,
) -> dict[str, Any]:
	"""Compute 6-decimal raw/produced/remnant/waste/diff totals for a Cutting Job."""
	raw_area = 0.0
	remnant_area = 0.0
	entered_scrap = 0.0

	for src in cutting_job.get("source_sheets") or []:
		length_mm = flt(src.get("length_mm"))
		width_mm = flt(src.get("width_mm"))
		unit_area = calculate_sheet_area_m2(length_mm, width_mm)
		if unit_area <= 0 and src.get("item_code"):
			unit_area = item_area_from_code_or_doc(src.get("item_code"), area_cache)
		qty = 1.0 if is_missing_qty(src.get("qty_consumed")) else flt(src.get("qty_consumed"))
		raw_area += unit_area * qty

		rem_qty = flt(src.get("remnant_qty"))
		if rem_qty > 0:
			rem_unit = calculate_sheet_area_m2(src.get("remnant_length_mm"), src.get("remnant_width_mm"))
			if rem_unit <= 0 and src.get("remnant_item"):
				rem_unit = item_area_from_code_or_doc(src.get("remnant_item"), area_cache)
			remnant_area += rem_unit * rem_qty

		entered_scrap += flt(src.get("scrap_qty"))

	required_area = 0.0
	assigned_area = 0.0
	planned_area = 0.0
	actual_produced_area = 0.0
	for p in cutting_job.get("pieces") or []:
		qtys = resolve_piece_quantities(p)
		unit_p = calculate_sheet_area_m2(p.get("length_mm"), p.get("width_mm")) or flt(p.get("area_m2"))
		if unit_p > 0:
			required_area += unit_p * flt(qtys["qty_required"])
			assigned_area += unit_p * flt(qtys["qty_assigned"])
			planned_area += unit_p * flt(qtys["qty_planned"])
			actual_produced_area += unit_p * flt(qtys["qty_actual_or_fallback"])
		else:
			fallback_total = flt(p.get("total_area_m2"))
			req = flt(qtys["qty_required"])
			required_area += fallback_total
			if req > 0:
				assigned_area += fallback_total * (flt(qtys["qty_assigned"]) / req)
				planned_area += fallback_total * (flt(qtys["qty_planned"]) / req)
				actual_produced_area += fallback_total * (flt(qtys["qty_actual_or_fallback"]) / req)
			elif flt(qtys["qty_actual_or_fallback"]) > 0:
				actual_produced_area += fallback_total

	opt_active = (
		cutting_job.get("optimization_status") == "Imported"
		and bool(cutting_job.get("optimization_used_sheets"))
	)
	opt_placed_area = 0.0
	if opt_active:
		# When an OPT-2 or optimizer plan is active, count reusable remnants from optimization_remnants
		# and waste from optimization_waste_area_m2 without modifying protected stock_posting.py.
		opt_rem_area = 0.0
		for rem in cutting_job.get("optimization_remnants") or []:
			r_qty = flt(rem.get("qty"))
			if r_qty > 0:
				opt_rem_area += calculate_sheet_area_m2(rem.get("length_mm"), rem.get("width_mm")) * r_qty
		for pl in cutting_job.get("optimization_placed_pieces") or []:
			pl_qty = flt(pl.get("qty"))
			if pl_qty > 0:
				opt_placed_area += calculate_sheet_area_m2(pl.get("length_mm"), pl.get("width_mm")) * pl_qty
		remnant_area = opt_rem_area
		entered_scrap = flt(cutting_job.get("optimization_waste_area_m2"))

	required_area = flt(required_area, 6)
	assigned_area = flt(assigned_area, 6)
	actual_produced_area = flt(actual_produced_area, 6)
	planned_area = flt(opt_placed_area, 6) if (opt_active and opt_placed_area > 0) else flt(planned_area, 6)

	if is_demand_only_planning_draft(cutting_job):
		return {
			"total_raw_area_m2": 0.0,
			"total_required_area_m2": required_area,
			"total_assigned_area_m2": assigned_area,
			"total_planned_area_m2": planned_area,
			"actual_produced_area_m2": 0.0,
			"total_produced_area_m2": 0.0,
			"total_remnant_area_m2": 0.0,
			"calculated_waste_area_m2": 0.0,
			"entered_scrap_area_m2": 0.0,
			"effective_scrap_area_m2": 0.0,
			"area_reconciliation_diff_m2": 0.0,
			"area_balance_status": "Planning Draft",
			"is_demand_only_draft": True,
		}

	exec_status = str(cutting_job.get("execution_status") or "")
	if exec_status in ("In Progress", "Confirmed") and not is_demand_only_planning_draft(cutting_job):
		from glass_factory.glass_factory.cutting_execution import reconcile_cutting_execution

		rec = reconcile_cutting_execution(
			cutting_job,
			strict_for_confirm=False,
		)
		raw_area = flt(rec["total_raw_area_m2"], 6)
		produced_area = flt(rec["total_actual_cut_area_m2"], 6)
		remnant_area = flt(rec["total_actual_remnant_area_m2"], 6)
		calc_waste = flt(rec["total_irrecoverable_waste_m2"], 6)
		effective_scrap = flt(posted_scrap_area_m2, 6) if posted_scrap_area_m2 is not None else calc_waste
		diff = flt(calc_waste - effective_scrap, 6)
		if rec["blocking_errors"]:
			status = "Invalid Area Balance"
		elif abs(diff) <= AREA_BALANCE_TOLERANCE_M2:
			status = "OK"
		elif abs(diff) <= STOCK_QTY_ROUNDING_TOLERANCE_M2:
			status = "OK (Stock Rounding)"
		else:
			status = "Scrap Variance"
		return {
			"total_raw_area_m2": raw_area,
			"total_required_area_m2": required_area,
			"total_assigned_area_m2": assigned_area,
			"total_planned_area_m2": planned_area,
			"actual_produced_area_m2": produced_area,
			"total_produced_area_m2": produced_area,
			"total_remnant_area_m2": remnant_area,
			"calculated_waste_area_m2": calc_waste,
			"entered_scrap_area_m2": calc_waste,
			"effective_scrap_area_m2": effective_scrap,
			"area_reconciliation_diff_m2": diff,
			"area_balance_status": status,
			"is_demand_only_draft": False,
		}

	if opt_active:
		produced_area = (
			actual_produced_area
			if actual_produced_area > 0
			else (flt(opt_placed_area, 6) if opt_placed_area > 0 else planned_area)
		)
	else:
		produced_area = actual_produced_area

	raw_area = flt(raw_area, 6)
	produced_area = flt(produced_area, 6)
	remnant_area = flt(remnant_area, 6)
	calc_waste = flt(raw_area - produced_area - remnant_area, 6)
	effective_scrap = flt(posted_scrap_area_m2, 6) if posted_scrap_area_m2 is not None else flt(entered_scrap, 6)
	diff = flt(calc_waste - effective_scrap, 6)

	if calc_waste < -AREA_BALANCE_TOLERANCE_M2:
		status = "Invalid Area Balance"
	elif abs(diff) <= AREA_BALANCE_TOLERANCE_M2:
		status = "OK"
	elif abs(diff) <= STOCK_QTY_ROUNDING_TOLERANCE_M2:
		status = "OK (Stock Rounding)"
	else:
		status = "Scrap Variance"

	return {
		"total_raw_area_m2": raw_area,
		"total_required_area_m2": required_area,
		"total_assigned_area_m2": assigned_area,
		"total_planned_area_m2": planned_area,
		"actual_produced_area_m2": actual_produced_area,
		"total_produced_area_m2": produced_area,
		"total_remnant_area_m2": remnant_area,
		"calculated_waste_area_m2": max(calc_waste, 0.0) if -AREA_BALANCE_TOLERANCE_M2 <= calc_waste < 0 else calc_waste,
		"entered_scrap_area_m2": flt(entered_scrap, 6),
		"effective_scrap_area_m2": effective_scrap,
		"area_reconciliation_diff_m2": diff,
		"area_balance_status": status,
		"is_demand_only_draft": False,
	}


def classify_area_reconciliation(
	*,
	raw_area_m2: float,
	finished_area_m2: float,
	remnant_area_m2: float,
	posted_scrap_m2: float | None = None,
	optimizer_active: bool = False,
	optimization_waste_area_m2: float | None = None,
) -> tuple[float, float, str]:
	"""Return (calculated_waste_m2, diff_m2, status) using documented tolerances."""
	raw = flt(raw_area_m2, 6)
	finished = flt(finished_area_m2, 6)
	remnant = flt(remnant_area_m2, 6)
	balance_waste = flt(raw - finished - remnant, 6)

	if optimizer_active and optimization_waste_area_m2 is not None:
		waste = flt(optimization_waste_area_m2, 6)
		diff = flt(waste - flt(posted_scrap_m2, 6), 6) if posted_scrap_m2 is not None else 0.0
		if balance_waste < -AREA_BALANCE_TOLERANCE_M2 or waste < -AREA_BALANCE_TOLERANCE_M2:
			return waste, diff, "Invalid Area Balance"
		if abs((finished + remnant + waste) - raw) > max(AREA_BALANCE_TOLERANCE_M2, raw * 0.01):
			return waste, diff, "Balance Warning"
		if posted_scrap_m2 is not None and abs(diff) > STOCK_QTY_ROUNDING_TOLERANCE_M2:
			return waste, diff, "Scrap Variance"
		if posted_scrap_m2 is not None and abs(diff) > AREA_BALANCE_TOLERANCE_M2:
			return waste, diff, "OK (Stock Rounding)"
		return waste, diff, "OK"

	if -AREA_BALANCE_TOLERANCE_M2 <= balance_waste < 0:
		calc_waste = 0.0
	elif balance_waste < -AREA_BALANCE_TOLERANCE_M2:
		diff = flt(balance_waste - flt(posted_scrap_m2, 6), 6) if posted_scrap_m2 is not None else 0.0
		return balance_waste, diff, "Invalid Area Balance"
	else:
		calc_waste = balance_waste

	if posted_scrap_m2 is None:
		return calc_waste, 0.0, "OK"

	diff = flt(calc_waste - flt(posted_scrap_m2, 6), 6)
	if abs(diff) <= AREA_BALANCE_TOLERANCE_M2:
		return calc_waste, diff, "OK"
	if abs(diff) <= STOCK_QTY_ROUNDING_TOLERANCE_M2:
		return calc_waste, diff, "OK (Stock Rounding)"
	return calc_waste, diff, "Scrap Variance"


def needs_historical_area_reconciliation(cutting_job: Any) -> bool:
	"""Return True for submitted Cutting Jobs whose persisted area summary fields are still zero."""
	if int(cutting_job.get("docstatus") or 0) != 1:
		return False
	if flt(cutting_job.get("total_raw_area_m2")) != 0.0:
		return False
	if flt(cutting_job.get("total_produced_area_m2")) != 0.0:
		return False
	return bool(cutting_job.get("source_sheets") or cutting_job.get("pieces"))


def fetch_submitted_cutting_se_details_for_job(cutting_job_name: str) -> list[dict[str, Any]] | None:
	"""Fetch submitted (docstatus=1) Raw-to-Cut-WIP Stock Entry Detail rows for one Cutting Job."""
	from frappe.query_builder import DocType

	if not cutting_job_name:
		return None
	se = DocType("Stock Entry")
	sed = DocType("Stock Entry Detail")
	submitted = (
		frappe.qb.from_(se)
		.select(se.name)
		.where(se.gf_cutting_job == cutting_job_name)
		.where(se.docstatus == 1)
		.where(se.gf_created_by_glass_factory == 1)
		.where(se.gf_glass_stock_flow == "Raw to Cut WIP")
		.run(as_dict=True)
	)
	if not submitted:
		return None
	se_names = [row["name"] for row in submitted]
	return (
		frappe.qb.from_(sed)
		.select(
			sed.parent,
			sed.item_code,
			sed.qty,
			sed.transfer_qty,
			sed.basic_amount,
			sed.s_warehouse,
			sed.t_warehouse,
			sed.gf_source_item_role,
		)
		.where(sed.parent.isin(se_names))
		.run(as_dict=True)
	)


def compute_historical_cutting_job_area_balance(
	cutting_job: Any,
	*,
	se_details: list[dict[str, Any]] | None = None,
	area_cache: dict[str, float] | None = None,
) -> dict[str, Any]:
	"""Reconcile a historical submitted Cutting Job identically to the Yield & Waste Report.

	Matches ``glass_cutting_yield_and_waste_report.py``:
	- Raw area from ``source_sheets`` (or ``optimization_used_sheets`` when optimizer active)
	- Produced area from ``pieces``, preferring ``qty_cut`` when ``is not None``
	- Remnant & posted scrap from submitted Repack #1 ``Stock Entry Detail`` rows when present
	"""
	used_sheet_rows = list(cutting_job.get("optimization_used_sheets") or [])
	optimizer_active = (
		cutting_job.get("optimization_status") == "Imported"
		and bool(used_sheet_rows)
	)
	used_qty_by_sheet_id = {
		str(row.get("sheet_id") or ""): flt(row.get("used_qty"))
		for row in used_sheet_rows
	}

	raw_area = 0.0
	for idx, src in enumerate(cutting_job.get("source_sheets") or [], start=1):
		unit_area = calculate_sheet_area_m2(src.get("length_mm"), src.get("width_mm"))
		if unit_area <= 0 and src.get("item_code"):
			unit_area = item_area_from_code_or_doc(src.get("item_code"), area_cache)
		if optimizer_active:
			qty = used_qty_by_sheet_id.get(f"SHEET-{idx:03d}", 0.0)
		else:
			qty = flt(src.get("qty_consumed")) if src.get("qty_consumed") is not None else 1.0
		raw_area += unit_area * qty

	produced_area = 0.0
	for p in cutting_job.get("pieces") or []:
		p_qty = (
			flt(p.get("qty_cut"))
			if p.get("qty_cut") is not None
			else flt(p.get("qty_assigned") if p.get("qty_assigned") is not None else p.get("qty_required"))
		)
		unit_p = calculate_sheet_area_m2(p.get("length_mm"), p.get("width_mm")) or flt(p.get("area_m2"))
		if unit_p > 0:
			produced_area += unit_p * p_qty
		else:
			produced_area += flt(p.get("total_area_m2"))

	posted_scrap: float | None = None
	if se_details is not None:
		remnant_area = sum(
			item_area_from_code_or_doc(row.get("item_code"), area_cache) * flt(row.get("qty"))
			for row in se_details
			if row.get("gf_source_item_role") == "Remnant" and row.get("t_warehouse")
		)
		posted_scrap = flt(
			sum(
				stock_row_effective_qty(row)
				for row in se_details
				if row.get("gf_source_item_role") == "Scrap" and row.get("t_warehouse")
			),
			6,
		)
	elif optimizer_active:
		remnant_area = sum(
			calculate_sheet_area_m2(rem.get("length_mm"), rem.get("width_mm")) * flt(rem.get("qty"))
			for rem in (cutting_job.get("optimization_remnants") or [])
			if flt(rem.get("qty")) > 0
		)
	else:
		remnant_area = 0.0
		for src in cutting_job.get("source_sheets") or []:
			rem_qty = flt(src.get("remnant_qty"))
			if rem_qty <= 0:
				continue
			rem_unit_area = calculate_sheet_area_m2(src.get("remnant_length_mm"), src.get("remnant_width_mm"))
			if rem_unit_area <= 0 and src.get("remnant_item"):
				rem_unit_area = item_area_from_code_or_doc(src.get("remnant_item"), area_cache)
			remnant_area += rem_unit_area * rem_qty
		posted_scrap = flt(sum(flt(src.get("scrap_qty")) for src in (cutting_job.get("source_sheets") or [])), 6)

	raw_area = flt(raw_area, 6)
	produced_area = flt(produced_area, 6)
	remnant_area = flt(remnant_area, 6)
	waste, diff, status = classify_area_reconciliation(
		raw_area_m2=raw_area,
		finished_area_m2=produced_area,
		remnant_area_m2=remnant_area,
		posted_scrap_m2=posted_scrap,
		optimizer_active=optimizer_active,
		optimization_waste_area_m2=flt(cutting_job.get("optimization_waste_area_m2")) if optimizer_active else None,
	)
	return {
		"total_raw_area_m2": raw_area,
		"total_produced_area_m2": produced_area,
		"total_remnant_area_m2": remnant_area,
		"calculated_waste_area_m2": flt(waste, 6),
		"posted_scrap_area_m2": flt(posted_scrap, 6) if posted_scrap is not None else 0.0,
		"area_reconciliation_diff_m2": flt(diff, 6),
		"area_balance_status": status,
	}


def sync_cutting_job_posted_scrap(
	cutting_job: Any,
	*,
	exclude_stock_entry: str | None = None,
) -> dict[str, Any]:
	"""Synchronize ``posted_scrap_area_m2`` and ``area_reconciliation_diff_m2`` strictly from submitted Repack #1.

	- Draft Repack #1, unposted Confirmed execution, and cancelled Repack #1 leave
	  ``posted_scrap_area_m2 = 0.0`` and ``area_reconciliation_diff_m2 = 0.0`` while
	  preserving physical waste fields.
	- Submitted Repack #1 persists exact ``transfer_qty`` (fallback ``qty``) scrap sum
	  and ``calculated_waste_area_m2 - posted_scrap_area_m2``.
	"""
	cj_name = cutting_job.get("name") if hasattr(cutting_job, "get") else getattr(cutting_job, "name", None)
	se_details = fetch_submitted_cutting_se_details_for_job(cj_name) if cj_name else None
	if se_details is not None and exclude_stock_entry:
		se_details = [r for r in se_details if r.get("parent") != exclude_stock_entry]
		if not se_details:
			se_details = None

	calc_waste = flt(cutting_job.get("calculated_waste_area_m2"), 6)
	if calc_waste <= 0 and str(cutting_job.get("execution_status") or "") == "Confirmed":
		calc_waste = flt(cutting_job.get("total_irrecoverable_waste_m2"), 6)

	if se_details is not None:
		scrap_item = (
			frappe.db.get_single_value("Glass Factory Settings", "scrap_item") or "Glass Scrap"
			if hasattr(frappe, "db") and frappe.db.exists("DocType", "Glass Factory Settings")
			else "Glass Scrap"
		)
		posted_scrap = flt(
			sum(
				stock_row_effective_qty(row)
				for row in se_details
				if row.get("t_warehouse")
				and (row.get("gf_source_item_role") == "Scrap" or row.get("item_code") == scrap_item)
			),
			6,
		)
		diff = flt(calc_waste - posted_scrap, 6)
		is_posted = True
	else:
		posted_scrap = 0.0
		diff = 0.0
		is_posted = False

	cj_meta = getattr(cutting_job, "meta", None)
	has_posted = cj_meta is None or (hasattr(cj_meta, "has_field") and cj_meta.has_field("posted_scrap_area_m2"))
	has_diff = cj_meta is None or (hasattr(cj_meta, "has_field") and cj_meta.has_field("area_reconciliation_diff_m2"))
	updates: dict[str, float] = {}
	if has_posted:
		updates["posted_scrap_area_m2"] = posted_scrap
	if has_diff:
		updates["area_reconciliation_diff_m2"] = diff
	if updates and cj_name and hasattr(cutting_job, "db_set"):
		cutting_job.db_set(updates, update_modified=False)
	elif updates:
		for k, v in updates.items():
			if isinstance(cutting_job, dict):
				cutting_job[k] = v
			else:
				setattr(cutting_job, k, v)

	return {
		"is_posted": is_posted,
		"posted_scrap_area_m2": posted_scrap,
		"area_reconciliation_diff_m2": diff,
		"projected_scrap_area_m2": round_stock_area_m2(calc_waste, 3),
	}

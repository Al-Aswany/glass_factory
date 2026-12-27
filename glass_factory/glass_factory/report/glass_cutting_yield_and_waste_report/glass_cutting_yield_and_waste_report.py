"""Glass Cutting Yield and Waste script report.

Material balance:
    Raw Input Area = Produced Piece Area + Reusable Remnant Area + Actual Waste Area

Reusable remnants are accounted separately from actual scrap/kerf waste so factory
utilization and waste percentages reflect real material performance.
"""
from __future__ import annotations

from typing import Dict, List, Optional

import frappe
from frappe import _
from frappe.query_builder import DocType
from frappe.utils import cint, flt

from glass_factory.glass_factory.item_resolver import _parse_raw_item_code, calculate_sheet_area_m2
from glass_factory.glass_factory.report.report_utils import (
	apply_company_permission_filter,
	apply_creation_date_filter,
	pct,
	totals_summary,
)

# Floating-point rounding tolerance for area balance checks (0.0001 m² = 1 cm²)
AREA_BALANCE_TOLERANCE_M2 = 1e-4


def _item_code_or_doc_area_m2(item_code: Optional[str], cache: Optional[Dict[str, float]] = None) -> float:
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


def execute(filters=None):
	filters = filters or {}
	columns = _columns()
	data = _data(filters)
	summary = totals_summary(
		data,
		field_map={
			"raw_area_m2": "Total Raw Input Area (m²)",
			"finished_area_m2": "Total Produced Area (m²)",
			"remnant_area_m2": "Total Reusable Remnant Area (m²)",
			"waste_area_m2": "Total Actual Waste Area (m²)",
		},
	)
	valid_rows = [r for r in data if flt(r.get("raw_area_m2")) > 0]
	if valid_rows:
		total_raw = sum(flt(r.get("raw_area_m2")) for r in valid_rows)
		total_finished = sum(flt(r.get("finished_area_m2")) for r in valid_rows)
		total_remnant = sum(flt(r.get("remnant_area_m2")) for r in valid_rows)
		total_waste = sum(flt(r.get("waste_area_m2")) for r in valid_rows)
		summary.extend([
			{
				"label": _("Production Yield %"),
				"value": f"{pct(total_finished, total_raw):.2f}%",
				"indicator": "Green",
				"datatype": "Data",
			},
			{
				"label": _("Total Utilization %"),
				"value": f"{pct(total_finished + total_remnant, total_raw):.2f}%",
				"indicator": "Blue",
				"datatype": "Data",
			},
			{
				"label": _("Actual Waste %"),
				"value": f"{pct(total_waste, total_raw):.2f}%",
				"indicator": "Orange",
				"datatype": "Data",
			},
		])
	return columns, data, None, None, summary


def _columns() -> List[Dict]:
	return [
		{"fieldname": "cutting_job", "label": _("Cutting Job"), "fieldtype": "Link",
		 "options": "Cutting Job", "width": 130},
		{"fieldname": "company", "label": _("Company"), "fieldtype": "Link",
		 "options": "Company", "width": 110},
		{"fieldname": "raw_sheet_item", "label": _("Raw Sheet Item"), "fieldtype": "Link",
		 "options": "Item", "width": 180},
		{"fieldname": "raw_dimensions", "label": _("Raw Dimensions (mm)"), "fieldtype": "Data", "width": 130},
		{"fieldname": "raw_area_m2", "label": _("Raw Input Area (m²)"), "fieldtype": "Float",
		 "precision": 5, "width": 130},
		{"fieldname": "finished_area_m2", "label": _("Produced Piece Area (m²)"), "fieldtype": "Float",
		 "precision": 5, "width": 145},
		{"fieldname": "remnant_area_m2", "label": _("Reusable Remnant Area (m²)"), "fieldtype": "Float",
		 "precision": 5, "width": 155},
		{"fieldname": "waste_area_m2", "label": _("Actual Waste Area (m²)"), "fieldtype": "Float",
		 "precision": 5, "width": 140},
		{"fieldname": "qty_produced", "label": _("Qty Produced"), "fieldtype": "Float", "width": 95},
		{"fieldname": "production_yield_percent", "label": _("Production Yield %"), "fieldtype": "Percent", "width": 120},
		{"fieldname": "remnant_percent", "label": _("Reusable Remnant %"), "fieldtype": "Percent", "width": 125},
		{"fieldname": "waste_percent", "label": _("Actual Waste %"), "fieldtype": "Percent", "width": 110},
		{"fieldname": "utilization_percent", "label": _("Total Material Utilization %"), "fieldtype": "Percent", "width": 150},
		{"fieldname": "area_balance_status", "label": _("Area Balance"), "fieldtype": "Data", "width": 135},
		{"fieldname": "source_warehouse", "label": _("Source Warehouse"), "fieldtype": "Link",
		 "options": "Warehouse", "width": 150},
		{"fieldname": "wip_warehouse", "label": _("WIP Warehouse"), "fieldtype": "Link",
		 "options": "Warehouse", "width": 150},
		{"fieldname": "cutting_stock_entry", "label": _("Cutting Stock Entry"), "fieldtype": "Link",
		 "options": "Stock Entry", "width": 140},
	]


def compute_cutting_yield_metrics(
	*,
	raw_area_m2: float,
	finished_area_m2: float,
	remnant_area_m2: float,
	optimizer_active: bool = False,
	optimization_waste_area_m2: Optional[float] = None,
) -> Dict[str, float | str]:
	"""Compute authoritative material balance and yield percentages.

	- Never double-subtracts remnants when optimizer_waste_area_m2 is authoritative.
	- Never silently hides a material negative balance beyond floating-point tolerance.
	"""
	raw = flt(raw_area_m2, 6)
	finished = flt(finished_area_m2, 6)
	remnant = flt(remnant_area_m2, 6)

	if raw <= 0:
		status = "Invalid Area Balance" if (finished > AREA_BALANCE_TOLERANCE_M2 or remnant > AREA_BALANCE_TOLERANCE_M2) else "No Input"
		return {
			"raw_area_m2": 0.0,
			"finished_area_m2": flt(finished, 5),
			"remnant_area_m2": flt(remnant, 5),
			"waste_area_m2": 0.0,
			"production_yield_percent": 0.0,
			"remnant_percent": 0.0,
			"waste_percent": 0.0,
			"utilization_percent": 0.0,
			"area_balance_status": status,
		}

	balance_waste = raw - finished - remnant

	if optimizer_active and optimization_waste_area_m2 is not None:
		# Optimizer waste already excludes reusable remnants; do not subtract remnants again.
		waste = flt(optimization_waste_area_m2, 6)
		if balance_waste < -AREA_BALANCE_TOLERANCE_M2 or waste < -AREA_BALANCE_TOLERANCE_M2:
			status = "Invalid Area Balance"
		elif abs((finished + remnant + waste) - raw) > max(AREA_BALANCE_TOLERANCE_M2, raw * 0.01):
			status = "Balance Warning"
		else:
			status = "OK"
	else:
		waste = balance_waste
		if -AREA_BALANCE_TOLERANCE_M2 <= waste < 0:
			waste = 0.0
			status = "OK"
		elif waste < -AREA_BALANCE_TOLERANCE_M2:
			# Surface negative waste explicitly — never silently clamp material inconsistencies to zero.
			status = "Invalid Area Balance"
		else:
			status = "OK"

	return {
		"raw_area_m2": flt(raw, 5),
		"finished_area_m2": flt(finished, 5),
		"remnant_area_m2": flt(remnant, 5),
		"waste_area_m2": flt(waste, 5),
		"production_yield_percent": pct(finished, raw),
		"remnant_percent": pct(remnant, raw),
		"waste_percent": pct(waste, raw),
		"utilization_percent": pct(finished + remnant, raw),
		"area_balance_status": status,
	}


def _data(filters: Dict) -> List[Dict]:
	CJ = DocType("Cutting Job")
	query = (
		frappe.qb.from_(CJ)
		.select(
			CJ.name,
			CJ.company,
			CJ.status,
			CJ.docstatus,
			CJ.linked_stock_entry,
			CJ.optimization_status,
			CJ.optimization_waste_area_m2,
			CJ.creation,
		)
		.where(CJ.docstatus < 2)
		.where(CJ.status != "Cancelled")
	)
	query = apply_company_permission_filter(query, CJ, filters.get("company"))
	if filters.get("cutting_job"):
		query = query.where(CJ.name == filters["cutting_job"])
	query = apply_creation_date_filter(query, CJ, filters.get("from_date"), filters.get("to_date"))
	jobs = query.orderby(CJ.creation, order=frappe.qb.desc).run(as_dict=True)

	if not jobs:
		return []

	job_names = [j["name"] for j in jobs]
	sources = _source_sheets_by_job(job_names)
	pieces = _pieces_by_job(job_names)
	opt_used_sheets = _opt_used_sheets_by_job(job_names)
	opt_remnants = _opt_remnants_by_job(job_names)
	posted_se_by_job = _submitted_cutting_se_details(job_names)
	wip_wh = _wip_warehouse()

	# Batch-fetch docstatus for all linked Stock Entries in one query (eliminates N+1)
	linked_se_names = [j["linked_stock_entry"] for j in jobs if j.get("linked_stock_entry")]
	se_docstatus_map: Dict[str, int] = {}
	if linked_se_names:
		for se_row in frappe.get_all(
			"Stock Entry",
			filters={"name": ["in", linked_se_names]},
			fields=["name", "docstatus"],
		):
			se_docstatus_map[se_row["name"]] = cint(se_row["docstatus"])

	area_cache: Dict[str, float] = {}
	out: List[Dict] = []
	for job in jobs:
		job_name = job["name"]
		source_rows = sources.get(job_name, [])
		piece_rows = pieces.get(job_name, [])
		if not source_rows and not piece_rows:
			continue

		used_sheet_rows = opt_used_sheets.get(job_name, [])
		optimizer_active = job.get("optimization_status") == "Imported" and bool(used_sheet_rows)
		used_qty_by_sheet_id = {row["sheet_id"]: flt(row.get("used_qty")) for row in used_sheet_rows}

		raw_area = 0.0
		raw_item = ""
		raw_dims = "—"
		source_wh = ""
		for idx, src in enumerate(source_rows, start=1):
			area = calculate_sheet_area_m2(src.get("length_mm"), src.get("width_mm"))
			if not area and src.get("item_code"):
				area = _item_code_or_doc_area_m2(src.get("item_code"), area_cache)
			if optimizer_active:
				qty = used_qty_by_sheet_id.get(f"SHEET-{idx:03d}", 0.0)
			else:
				qty = flt(src.get("qty_consumed")) if src.get("qty_consumed") is not None else 1.0
			raw_area += area * qty
			raw_item = raw_item or src.get("item_code") or ""
			source_wh = source_wh or src.get("warehouse") or ""
			length = int(flt(src.get("length_mm")))
			width = int(flt(src.get("width_mm")))
			if length and width and raw_dims == "—":
				raw_dims = f"{length}×{width}"

		# Produced pieces: prefer actual qty_cut when present (handles partial cutting cleanly)
		finished_area = 0.0
		qty_produced = 0.0
		for p in piece_rows:
			p_qty = (
				flt(p.get("qty_cut"))
				if p.get("qty_cut") is not None
				else flt(p.get("qty_assigned") if p.get("qty_assigned") is not None else p.get("qty_required"))
			)
			piece_unit_area = calculate_sheet_area_m2(p.get("length_mm"), p.get("width_mm")) or flt(p.get("area_m2"))
			if piece_unit_area > 0:
				finished_area += piece_unit_area * p_qty
			else:
				finished_area += flt(p.get("total_area_m2"))
			qty_produced += p_qty

		# Authoritative remnant area:
		# 1. Submitted non-cancelled Repack #1 remnant rows (if posted)
		# 2. Imported optimizer remnants (if optimizer active)
		# 3. Manual source sheet remnant entries (draft / unposted cutting jobs)
		se_details = posted_se_by_job.get(job_name)
		if se_details is not None:
			remnant_area = sum(
				_item_code_or_doc_area_m2(row.get("item_code"), area_cache) * flt(row.get("qty"))
				for row in se_details
				if row.get("gf_source_item_role") == "Remnant" and row.get("t_warehouse")
			)
		elif optimizer_active:
			remnant_area = sum(
				calculate_sheet_area_m2(rem.get("length_mm"), rem.get("width_mm")) * flt(rem.get("qty"))
				for rem in opt_remnants.get(job_name, [])
				if flt(rem.get("qty")) > 0
			)
		else:
			remnant_area = 0.0
			for src in source_rows:
				rem_qty = flt(src.get("remnant_qty"))
				if rem_qty <= 0:
					continue
				rem_unit_area = calculate_sheet_area_m2(src.get("remnant_length_mm"), src.get("remnant_width_mm"))
				if not rem_unit_area and src.get("remnant_item"):
					rem_unit_area = _item_code_or_doc_area_m2(src.get("remnant_item"), area_cache)
				remnant_area += rem_unit_area * rem_qty

		metrics = compute_cutting_yield_metrics(
			raw_area_m2=raw_area,
			finished_area_m2=finished_area,
			remnant_area_m2=remnant_area,
			optimizer_active=optimizer_active,
			optimization_waste_area_m2=flt(job.get("optimization_waste_area_m2")) if optimizer_active else None,
		)

		linked_se = job.get("linked_stock_entry") or ""
		if linked_se and se_docstatus_map.get(linked_se) == 2:
			linked_se = ""

		out.append({
			"cutting_job": job_name,
			"company": job.get("company") or "",
			"raw_sheet_item": raw_item,
			"raw_dimensions": raw_dims,
			**metrics,
			"qty_produced": flt(qty_produced, 3),
			"source_warehouse": source_wh,
			"wip_warehouse": wip_wh,
			"cutting_stock_entry": linked_se,
		})
	return out


def _source_sheets_by_job(job_names: List[str]) -> Dict[str, List[Dict]]:
	child = DocType("Cutting Job Source Sheet")
	parent = DocType("Cutting Job")
	rows = (
		frappe.qb.from_(child)
		.inner_join(parent)
		.on(child.parent == parent.name)
		.select(
			parent.name.as_("job_name"),
			child.idx,
			child.item_code,
			child.warehouse,
			child.length_mm,
			child.width_mm,
			child.qty_consumed,
			child.remnant_item,
			child.remnant_length_mm,
			child.remnant_width_mm,
			child.remnant_qty,
			child.scrap_qty,
		)
		.where(parent.name.isin(job_names))
		.orderby(child.idx, order=frappe.qb.asc)
		.run(as_dict=True)
	)
	out: Dict[str, List[Dict]] = {}
	for r in rows:
		out.setdefault(r["job_name"], []).append(r)
	return out


def _pieces_by_job(job_names: List[str]) -> Dict[str, List[Dict]]:
	child = DocType("Cutting Job Piece")
	parent = DocType("Cutting Job")
	rows = (
		frappe.qb.from_(child)
		.inner_join(parent)
		.on(child.parent == parent.name)
		.select(
			parent.name.as_("job_name"),
			child.length_mm,
			child.width_mm,
			child.area_m2,
			child.total_area_m2,
			child.qty_required,
			child.qty_assigned,
			child.qty_cut,
		)
		.where(parent.name.isin(job_names))
		.run(as_dict=True)
	)
	out: Dict[str, List[Dict]] = {}
	for r in rows:
		out.setdefault(r["job_name"], []).append(r)
	return out


def _opt_used_sheets_by_job(job_names: List[str]) -> Dict[str, List[Dict]]:
	child = DocType("Cutting Job Optimization Used Sheet")
	rows = (
		frappe.qb.from_(child)
		.select(child.parent.as_("job_name"), child.sheet_id, child.used_qty)
		.where(child.parent.isin(job_names))
		.run(as_dict=True)
	)
	out: Dict[str, List[Dict]] = {}
	for r in rows:
		out.setdefault(r["job_name"], []).append(r)
	return out


def _opt_remnants_by_job(job_names: List[str]) -> Dict[str, List[Dict]]:
	child = DocType("Cutting Job Optimization Remnant")
	rows = (
		frappe.qb.from_(child)
		.select(child.parent.as_("job_name"), child.length_mm, child.width_mm, child.qty)
		.where(child.parent.isin(job_names))
		.run(as_dict=True)
	)
	out: Dict[str, List[Dict]] = {}
	for r in rows:
		out.setdefault(r["job_name"], []).append(r)
	return out


def _submitted_cutting_se_details(job_names: List[str]) -> Dict[str, List[Dict]]:
	"""Return submitted (docstatus=1) cutting repack Stock Entry output rows per Cutting Job.

	Cancelled Stock Entries (docstatus=2) are ignored.
	"""
	se = DocType("Stock Entry")
	sed = DocType("Stock Entry Detail")
	submitted = (
		frappe.qb.from_(se)
		.select(se.name, se.gf_cutting_job)
		.where(se.gf_cutting_job.isin(job_names))
		.where(se.docstatus == 1)
		.where(se.gf_created_by_glass_factory == 1)
		.where(se.gf_glass_stock_flow == "Raw to Cut WIP")
		.run(as_dict=True)
	)
	if not submitted:
		return {}

	se_to_job = {row["name"]: row["gf_cutting_job"] for row in submitted}
	out: Dict[str, List[Dict]] = {job: [] for job in se_to_job.values()}
	details = (
		frappe.qb.from_(sed)
		.select(sed.parent, sed.item_code, sed.qty, sed.t_warehouse, sed.gf_source_item_role)
		.where(sed.parent.isin(list(se_to_job.keys())))
		.run(as_dict=True)
	)
	for row in details:
		out[se_to_job[row["parent"]]].append(row)
	return out


def _wip_warehouse() -> str:
	if frappe.db.exists("DocType", "Glass Factory Settings"):
		return frappe.db.get_single_value("Glass Factory Settings", "cut_wip_warehouse") or ""
	return ""

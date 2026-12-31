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

from glass_factory.glass_factory.cutting_area import (
	AREA_BALANCE_TOLERANCE_M2,
	classify_area_reconciliation,
	is_missing_qty,
	item_area_from_code_or_doc,
	round_stock_area_m2,
	stock_row_effective_qty,
)
from glass_factory.glass_factory.item_resolver import calculate_sheet_area_m2
from glass_factory.glass_factory.manufacturing_outcomes import (
	classify_cutting_job_outcome,
	get_cutting_job_stock_outcomes,
)
from glass_factory.glass_factory.report.report_utils import (
	apply_company_permission_filter,
	apply_creation_date_filter,
	pct,
	totals_summary,
)


def _item_code_or_doc_area_m2(item_code: Optional[str], cache: Optional[Dict[str, float]] = None) -> float:
	return item_area_from_code_or_doc(item_code, cache)


def execute(filters=None):
	from glass_factory.glass_factory.authorization import can_view_costs

	filters = filters or {}
	show_costs = can_view_costs()
	columns = _columns(show_costs=show_costs)
	data = _data(filters, show_costs=show_costs)
	# Aggregate factory performance KPIs strictly from CONFIRMED/LEGACY posted rows (never unconfirmed plans!)
	kpi_rows = [
		r
		for r in data
		if flt(r.get("raw_area_m2")) > 0
		and str(r.get("metric_basis") or "") in ("Posted Actual", "Confirmed Execution", "Legacy Posted", "Legacy")
	]
	field_map = {
		"raw_area_m2": "Total Raw Input Area (m²)",
		"finished_area_m2": "Total Actual Accepted Area (m²)",
		"remnant_area_m2": "Total Actual Recovered Remnant Area (m²)",
		"waste_area_m2": "Total Irrecoverable Waste (m²)",
	}
	if show_costs:
		field_map["total_scrap_cost"] = "Total Scrap Cost"
	summary = totals_summary(
		kpi_rows if kpi_rows else [],
		field_map=field_map,
	)
	if kpi_rows:
		total_raw = sum(flt(r.get("raw_area_m2")) for r in kpi_rows)
		total_finished = sum(flt(r.get("finished_area_m2")) for r in kpi_rows)
		total_remnant = sum(flt(r.get("remnant_area_m2")) for r in kpi_rows)
		total_waste = sum(flt(r.get("waste_area_m2")) for r in kpi_rows)
		summary.extend([
			{
				"label": _("Finished Piece Yield %"),
				"value": f"{pct(total_finished, total_raw):.2f}%",
				"indicator": "Green",
				"datatype": "Data",
			},
			{
				"label": _("Reusable Remnant Recovery %"),
				"value": f"{pct(total_remnant, total_raw):.2f}%",
				"indicator": "Blue",
				"datatype": "Data",
			},
			{
				"label": _("Irrecoverable Waste %"),
				"value": f"{pct(total_waste, total_raw):.2f}%",
				"indicator": "Orange",
				"datatype": "Data",
			},
		])
	has_unconfirmed = any(
		str(r.get("metric_basis") or "") not in ("Posted Actual", "Confirmed Execution", "Legacy Posted", "Legacy")
		for r in data
	)
	message = (
		_(
			"KPI cards aggregate summed compatible areas across confirmed/legacy jobs only (never averaged job percentages). "
			"Unconfirmed rows show <b>Planned</b> / <b>Projected Scrap</b> (3-decimal stock precision) separately from <b>Posted Scrap</b> and exact <b>Rounding Difference</b>."
		)
		if has_unconfirmed
		else None
	)
	return columns, data, message, None, summary


def _columns(*, show_costs: bool = True) -> List[Dict]:
	cols = [
		{"fieldname": "cutting_job", "label": _("Cutting Job"), "fieldtype": "Link",
		 "options": "Cutting Job", "width": 135},
		{"fieldname": "manufacturing_outcome", "label": _("Manufacturing Outcome"), "fieldtype": "Data", "width": 220},
		{"fieldname": "metric_basis", "label": _("Metric Basis"), "fieldtype": "Data", "width": 150},
		{"fieldname": "scrap_posting_status", "label": _("Scrap Posting Status"), "fieldtype": "Data",
		 "width": 155},
		{"fieldname": "raw_area_m2", "label": _("Raw Input Area (m²)"), "fieldtype": "Float",
		 "precision": 6, "width": 135},
		{"fieldname": "finished_area_m2", "label": _("Actual Accepted Area (m²)"), "fieldtype": "Float",
		 "precision": 6, "width": 155},
		{"fieldname": "remnant_area_m2", "label": _("Actual Recovered Remnant Area (m²)"), "fieldtype": "Float",
		 "precision": 6, "width": 175},
		{"fieldname": "waste_area_m2", "label": _("Total Irrecoverable Waste (m²)"), "fieldtype": "Float",
		 "precision": 6, "width": 165},
		{"fieldname": "projected_scrap_m2", "label": _("Projected Scrap Area (m²)"), "fieldtype": "Float",
		 "precision": 3, "width": 150},
		{"fieldname": "posted_scrap_m2", "label": _("Posted Scrap Area (m²)"), "fieldtype": "Float",
		 "precision": 6, "width": 145},
		{"fieldname": "reconciliation_diff_m2", "label": _("Rounding Difference (m²)"), "fieldtype": "Float",
		 "precision": 6, "width": 145},
		{"fieldname": "production_yield_percent", "label": _("Finished Piece Yield %"), "fieldtype": "Percent", "width": 140},
		{"fieldname": "remnant_percent", "label": _("Reusable Remnant Recovery %"), "fieldtype": "Percent", "width": 160},
		{"fieldname": "waste_percent", "label": _("Irrecoverable Waste %"), "fieldtype": "Percent", "width": 135},
		{"fieldname": "utilization_percent", "label": _("Total Material Utilization %"), "fieldtype": "Percent", "width": 150},
		{"fieldname": "execution_status", "label": _("Execution Status"), "fieldtype": "Data", "width": 120},
		{"fieldname": "company", "label": _("Company"), "fieldtype": "Link",
		 "options": "Company", "width": 110},
		{"fieldname": "raw_sheet_item", "label": _("Raw Sheet Item"), "fieldtype": "Link",
		 "options": "Item", "width": 180},
		{"fieldname": "raw_dimensions", "label": _("Raw Dimensions (mm)"), "fieldtype": "Data", "width": 130},
		{"fieldname": "qty_planned", "label": _("Planned Qty"), "fieldtype": "Float", "width": 95},
		{"fieldname": "qty_accepted", "label": _("Accepted Qty"), "fieldtype": "Float", "width": 95},
		{"fieldname": "qty_broken", "label": _("Broken Qty"), "fieldtype": "Float", "width": 90},
		{"fieldname": "qty_remaining", "label": _("Remaining Qty"), "fieldtype": "Float", "width": 100},
		{"fieldname": "broken_area_m2", "label": _("Broken Area (m²)"), "fieldtype": "Float",
		 "precision": 6, "width": 125},
		{"fieldname": "kerf_trim_area_m2", "label": _("Kerf and Trim Area (m²)"), "fieldtype": "Float",
		 "precision": 6, "width": 145},
		{"fieldname": "lost_remnant_area_m2", "label": _("Lost Remnant Area (m²)"), "fieldtype": "Float",
		 "precision": 6, "width": 145},
		{"fieldname": "other_scrap_area_m2", "label": _("Other Scrap Area (m²)"), "fieldtype": "Float",
		 "precision": 6, "width": 140},
	]
	if show_costs:
		cols.append({"fieldname": "total_scrap_cost", "label": _("Total Scrap Cost"), "fieldtype": "Currency", "width": 130})
	cols.extend([
		{"fieldname": "qty_produced", "label": _("Qty Produced"), "fieldtype": "Float", "width": 95},
		{"fieldname": "area_balance_status", "label": _("Area Balance"), "fieldtype": "Data", "width": 135},
		{"fieldname": "source_warehouse", "label": _("Source Warehouse"), "fieldtype": "Link",
		 "options": "Warehouse", "width": 150},
		{"fieldname": "wip_warehouse", "label": _("WIP Warehouse"), "fieldtype": "Link",
		 "options": "Warehouse", "width": 150},
		{"fieldname": "cutting_stock_entry", "label": _("Cutting Stock Entry"), "fieldtype": "Link",
		 "options": "Stock Entry", "width": 140},
		{"fieldname": "currency", "label": _("Currency"), "fieldtype": "Link",
		 "options": "Currency", "hidden": 1},
	])
	return cols


def compute_cutting_yield_metrics(
	*,
	raw_area_m2: float,
	finished_area_m2: float,
	remnant_area_m2: float,
	posted_scrap_m2: Optional[float] = None,
	optimizer_active: bool = False,
	optimization_waste_area_m2: Optional[float] = None,
) -> Dict[str, float | str]:
	"""Compute authoritative 6-decimal material balance, variance, and yield percentages."""
	raw = flt(raw_area_m2, 6)
	finished = flt(finished_area_m2, 6)
	remnant = flt(remnant_area_m2, 6)

	if raw <= 0:
		status = "Invalid Area Balance" if (finished > AREA_BALANCE_TOLERANCE_M2 or remnant > AREA_BALANCE_TOLERANCE_M2) else "No Input"
		return {
			"raw_area_m2": 0.0,
			"finished_area_m2": flt(finished, 6),
			"remnant_area_m2": flt(remnant, 6),
			"waste_area_m2": 0.0,
			"posted_scrap_m2": flt(posted_scrap_m2, 6) if posted_scrap_m2 is not None else 0.0,
			"reconciliation_diff_m2": 0.0,
			"production_yield_percent": 0.0,
			"remnant_percent": 0.0,
			"waste_percent": 0.0,
			"utilization_percent": 0.0,
			"area_balance_status": status,
		}

	waste, diff, status = classify_area_reconciliation(
		raw_area_m2=raw,
		finished_area_m2=finished,
		remnant_area_m2=remnant,
		posted_scrap_m2=posted_scrap_m2,
		optimizer_active=optimizer_active,
		optimization_waste_area_m2=optimization_waste_area_m2,
	)

	return {
		"raw_area_m2": flt(raw, 6),
		"finished_area_m2": flt(finished, 6),
		"remnant_area_m2": flt(remnant, 6),
		"waste_area_m2": flt(waste, 6),
		"posted_scrap_m2": flt(posted_scrap_m2, 6) if posted_scrap_m2 is not None else 0.0,
		"reconciliation_diff_m2": flt(diff, 6),
		"production_yield_percent": pct(finished, raw),
		"remnant_percent": pct(remnant, raw),
		"waste_percent": pct(waste, raw),
		"utilization_percent": pct(finished + remnant, raw),
		"area_balance_status": status,
	}


def _data(filters: Dict, *, show_costs: bool = True) -> List[Dict]:
	CJ = DocType("Cutting Job")
	cj_meta = frappe.get_meta("Cutting Job") if hasattr(frappe, "get_meta") else None
	select_fields = [
		CJ.name,
		CJ.company,
		CJ.status,
		CJ.docstatus,
		CJ.linked_stock_entry,
		CJ.optimization_status,
		CJ.optimization_waste_area_m2,
		CJ.creation,
	]
	for opt_field in (
		"execution_status",
		"total_planned_qty",
		"total_actual_cut_qty",
		"total_broken_qty",
		"total_remaining_qty",
		"total_actual_cut_area_m2",
		"total_broken_area_m2",
		"total_actual_remnant_area_m2",
		"total_kerf_trim_waste_m2",
		"total_lost_remnant_area_m2",
		"total_other_scrap_area_m2",
		"total_irrecoverable_waste_m2",
	):
		if cj_meta is None or cj_meta.has_field(opt_field):
			select_fields.append(getattr(CJ, opt_field))
	query = (
		frappe.qb.from_(CJ)
		.select(*select_fields)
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
	opt_placed_pieces = _opt_placed_pieces_by_job(job_names)
	opt_remnants = _opt_remnants_by_job(job_names)
	if _submitted_cutting_se_details is _DEFAULT_SUBMITTED_SE_DETAILS:
		stock_outcomes = get_cutting_job_stock_outcomes(job_names)
		posted_se_by_job = {
			name: outcome["se_details"]
			for name, outcome in stock_outcomes.items()
			if outcome.get("has_submitted_cutting_repack")
		}
	else:
		posted_se_by_job = _submitted_cutting_se_details(job_names) or {}
		stock_outcomes = {}
		for name in job_names:
			if name not in posted_se_by_job:
				continue
			rows_se = posted_se_by_job[name] or []
			wip_qty = sum(
				flt(r.get("qty"))
				for r in rows_se
				if r.get("gf_source_item_role") == "Cut WIP" and r.get("t_warehouse")
			)
			rem_qty = sum(
				flt(r.get("qty"))
				for r in rows_se
				if r.get("gf_source_item_role") == "Remnant" and r.get("t_warehouse")
			)
			scrap_area = flt(
				sum(
					stock_row_effective_qty(r)
					for r in rows_se
					if r.get("gf_source_item_role") == "Scrap" and r.get("t_warehouse")
				),
				6,
			)
			stock_outcomes[name] = {
				"has_submitted_cutting_repack": True,
				"posted_cut_wip_qty": wip_qty,
				"posted_remnant_qty": rem_qty,
				"posted_scrap_area": scrap_area,
				"se_details": rows_se,
			}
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
	company_currency_cache: Dict[str, str] = {}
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

		# When an OPT-2 plan is applied onto an unposted draft with qty_cut=0, use
		# optimization_placed_pieces so the report reconciles consistently with Cutting Job.
		placed_rows = opt_placed_pieces.get(job_name, [])
		if optimizer_active and finished_area <= 0 and placed_rows:
			for pl in placed_rows:
				pl_qty = flt(pl.get("qty"))
				if pl_qty <= 0:
					continue
				finished_area += calculate_sheet_area_m2(pl.get("length_mm"), pl.get("width_mm")) * pl_qty
				qty_produced += pl_qty

		# Authoritative remnant area:
		# 1. Submitted non-cancelled Repack #1 remnant rows (if posted)
		# 2. Imported optimizer remnants (if optimizer active)
		# 3. Manual source sheet remnant entries (draft / unposted cutting jobs)
		se_details = posted_se_by_job.get(job_name)
		posted_scrap: Optional[float] = None
		if se_details is not None:
			remnant_area = sum(
				_item_code_or_doc_area_m2(row.get("item_code"), area_cache) * flt(row.get("qty"))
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
			# Unposted manual jobs have no submitted Repack #1 scrap; keep posted_scrap=None.
			posted_scrap = None

		exec_status = str(job.get("execution_status") or "").strip()
		if not exec_status:
			exec_status = "Legacy" if cint(job.get("docstatus")) == 1 else "Not Started"

		is_confirmed = exec_status == "Confirmed"
		is_legacy = exec_status == "Legacy"

		if is_confirmed:
			metric_basis = "Posted Actual" if se_details is not None else "Confirmed Execution"
			qty_planned = flt(job.get("total_planned_qty"))
			qty_accepted = flt(job.get("total_actual_cut_qty"))
			qty_broken: Optional[float] = flt(job.get("total_broken_qty"))
			qty_remaining = flt(job.get("total_remaining_qty"))
			finished_area = flt(job.get("total_actual_cut_area_m2"), 6)
			remnant_area = flt(job.get("total_actual_remnant_area_m2"), 6)
			broken_area: Optional[float] = flt(job.get("total_broken_area_m2"), 6)
			kerf_trim_area: Optional[float] = flt(job.get("total_kerf_trim_waste_m2"), 6)
			lost_remnant_area: Optional[float] = flt(job.get("total_lost_remnant_area_m2"), 6)
			other_scrap_area: Optional[float] = flt(job.get("total_other_scrap_area_m2"), 6)
			irrecoverable_waste = flt(job.get("total_irrecoverable_waste_m2"), 6)
			qty_produced = qty_accepted
			metrics = compute_cutting_yield_metrics(
				raw_area_m2=raw_area,
				finished_area_m2=finished_area,
				remnant_area_m2=remnant_area,
				posted_scrap_m2=posted_scrap,
				optimizer_active=True,
				optimization_waste_area_m2=irrecoverable_waste,
			)
		elif is_legacy:
			metric_basis = "Legacy Posted" if se_details is not None else "Legacy"
			qty_planned = sum(
				flt(p.get("qty_assigned") if not is_missing_qty(p.get("qty_assigned")) else p.get("qty_required"))
				for p in piece_rows
			)
			qty_accepted = qty_produced
			# Never fabricate zero historical breakage where it was never captured!
			qty_broken = None
			qty_remaining = max(0.0, flt(qty_planned - qty_accepted, 6))
			broken_area = None
			kerf_trim_area = None
			lost_remnant_area = None
			other_scrap_area = None
			metrics = compute_cutting_yield_metrics(
				raw_area_m2=raw_area,
				finished_area_m2=finished_area,
				remnant_area_m2=remnant_area,
				posted_scrap_m2=posted_scrap,
				optimizer_active=optimizer_active,
				optimization_waste_area_m2=flt(job.get("optimization_waste_area_m2")) if optimizer_active else None,
			)
		else:
			metric_basis = "In Progress (Unconfirmed)" if exec_status == "In Progress" else "Planned (Unconfirmed)"
			qty_planned = sum(
				flt(p.get("qty_assigned") if not is_missing_qty(p.get("qty_assigned")) else p.get("qty_required"))
				for p in piece_rows
			)
			qty_accepted = sum(0.0 if is_missing_qty(p.get("qty_cut")) else flt(p.get("qty_cut")) for p in piece_rows)
			qty_broken = sum(0.0 if is_missing_qty(p.get("qty_broken")) else flt(p.get("qty_broken")) for p in piece_rows) if exec_status == "In Progress" else None
			qty_remaining = max(0.0, flt(qty_planned - qty_accepted, 6))
			broken_area = flt(job.get("total_broken_area_m2"), 6) if exec_status == "In Progress" else None
			kerf_trim_area = flt(job.get("total_kerf_trim_waste_m2"), 6) if exec_status == "In Progress" else None
			lost_remnant_area = flt(job.get("total_lost_remnant_area_m2"), 6) if exec_status == "In Progress" else None
			other_scrap_area = flt(job.get("total_other_scrap_area_m2"), 6) if exec_status == "In Progress" else None
			metrics = compute_cutting_yield_metrics(
				raw_area_m2=raw_area,
				finished_area_m2=finished_area,
				remnant_area_m2=remnant_area,
				posted_scrap_m2=posted_scrap,
				optimizer_active=optimizer_active,
				optimization_waste_area_m2=flt(job.get("optimization_waste_area_m2")) if optimizer_active else None,
			)

		job_outcome = stock_outcomes.get(job_name) or {}
		linked_se_raw = job.get("linked_stock_entry") or ""
		linked_se_ds = se_docstatus_map.get(linked_se_raw) if linked_se_raw else None
		if job_outcome.get("has_submitted_cutting_repack") and job_outcome.get("cutting_stock_entry"):
			linked_se = job_outcome["cutting_stock_entry"]
		elif job_outcome.get("has_draft_cutting_repack") and job_outcome.get("draft_cutting_stock_entry"):
			linked_se = job_outcome["draft_cutting_stock_entry"]
		else:
			linked_se = "" if linked_se_ds == 2 else linked_se_raw
		if se_details is not None:
			scrap_posting_status = "Posted"
		elif job_outcome.get("has_draft_cutting_repack") or (linked_se_raw and linked_se_ds == 0):
			scrap_posting_status = "Unposted (Draft Repack)"
		else:
			scrap_posting_status = "Unposted"
		outcome_info = classify_cutting_job_outcome(
			cj_docstatus=cint(job.get("docstatus")),
			cj_status=str(job.get("status") or ""),
			execution_status=exec_status,
			total_planned_qty=qty_planned,
			total_actual_cut_qty=qty_accepted,
			total_actual_remnant_area_m2=remnant_area,
			has_submitted_cutting_repack=bool(job_outcome.get("has_submitted_cutting_repack")),
			has_draft_cutting_repack=bool(job_outcome.get("has_draft_cutting_repack")),
			has_cancelled_cutting_repack=bool(job_outcome.get("has_cancelled_cutting_repack")),
			posted_cut_wip_qty=flt(job_outcome.get("posted_cut_wip_qty")),
			posted_remnant_qty=flt(job_outcome.get("posted_remnant_qty")),
		)
		projected_scrap_m2 = round_stock_area_m2(flt(metrics.get("waste_area_m2")), 3)

		# Informational Total Scrap Cost using actual issued material valuation per m2
		# multiplied by exact unrounded physical scrap area (waste_area_m2).
		comp = job.get("company") or ""
		if comp not in company_currency_cache:
			company_currency_cache[comp] = frappe.get_cached_value("Company", comp, "default_currency") or "" if comp else ""

		row_out = {
			"cutting_job": job_name,
			"execution_status": exec_status,
			"manufacturing_outcome": outcome_info["stage_label"],
			"metric_basis": metric_basis,
			"company": comp,
			"raw_sheet_item": raw_item,
			"raw_dimensions": raw_dims,
			"qty_planned": flt(qty_planned, 3),
			"qty_accepted": flt(qty_accepted, 3),
			"qty_broken": flt(qty_broken, 3) if qty_broken is not None else None,
			"qty_remaining": flt(qty_remaining, 3),
			"broken_area_m2": broken_area,
			"kerf_trim_area_m2": kerf_trim_area,
			"lost_remnant_area_m2": lost_remnant_area,
			"other_scrap_area_m2": other_scrap_area,
			"projected_scrap_m2": projected_scrap_m2,
			"scrap_posting_status": scrap_posting_status,
			**metrics,
			"qty_produced": flt(qty_produced, 3),
			"source_warehouse": source_wh,
			"wip_warehouse": wip_wh,
			"cutting_stock_entry": linked_se,
			"currency": company_currency_cache[comp],
		}
		if show_costs:
			total_scrap_cost: Optional[float] = None
			if se_details:
				issued_area = 0.0
				issued_value = 0.0
				for row in se_details:
					if row.get("s_warehouse") and not row.get("t_warehouse"):
						u_area = _item_code_or_doc_area_m2(row.get("item_code"), area_cache)
						qty = flt(row.get("transfer_qty") or row.get("qty"))
						issued_area += u_area * qty
						issued_value += flt(row.get("basic_amount"))
				if issued_area > 0 and issued_value > 0:
					rate_per_m2 = issued_value / issued_area
					waste_m2 = flt(metrics.get("waste_area_m2"))
					total_scrap_cost = flt(rate_per_m2 * max(waste_m2, 0.0), 2) if waste_m2 >= 0 else 0.0
			row_out["total_scrap_cost"] = total_scrap_cost
		out.append(row_out)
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


def _opt_placed_pieces_by_job(job_names: list[str]) -> dict[str, list[dict]]:
	child = DocType("Cutting Job Optimization Placed Piece")
	rows = (
		frappe.qb.from_(child)
		.select(child.parent.as_("job_name"), child.length_mm, child.width_mm, child.qty)
		.where(child.parent.isin(job_names))
		.run(as_dict=True)
	)
	out: dict[str, list[dict]] = {}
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

	Delegates to the shared authoritative ``get_cutting_job_stock_outcomes`` helper.
	Cancelled and Draft Stock Entries are ignored.
	"""
	outcomes = get_cutting_job_stock_outcomes(job_names)
	return {
		name: oc["se_details"]
		for name, oc in outcomes.items()
		if oc.get("has_submitted_cutting_repack")
	}


_DEFAULT_SUBMITTED_SE_DETAILS = _submitted_cutting_se_details


def _wip_warehouse() -> str:
	if frappe.db.exists("DocType", "Glass Factory Settings"):
		return frappe.db.get_single_value("Glass Factory Settings", "cut_wip_warehouse") or ""
	return ""

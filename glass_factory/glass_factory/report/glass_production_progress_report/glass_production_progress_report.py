"""Glass Production Progress script report.

Strictly separates confirmed physical acceptance from posted inventory (submitted
Repack #1 Cut WIP) and downstream processing consumption (active Glass Processing Jobs
and submitted Repack #2 entries).
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, Dict, List

import frappe
from frappe import _
from frappe.query_builder import DocType
from frappe.utils import cint, flt

from glass_factory.glass_factory.report.report_utils import (
	apply_company_permission_filter,
	apply_creation_date_filter,
	derive_production_stage,
	fetch_delivery_note_for_so_item,
	fetch_linked_quotation,
)
from glass_factory.glass_factory.selling_uom import delivered_pieces
from glass_factory.glass_factory.stock_movements import (
	CUTTING_FLOW,
	CUTTING_OUTPUT_ROLE,
	PROCESSING_FLOW,
	PROCESSING_OUTPUT_ROLE,
)


def execute(filters=None):
	filters = filters or {}
	columns = _columns()
	data = _data(filters)
	return columns, data


def _columns() -> List[Dict]:
	return [
		{"fieldname": "customer", "label": _("Customer"), "fieldtype": "Link",
		 "options": "Customer", "width": 130},
		{"fieldname": "sales_order", "label": _("Sales Order"), "fieldtype": "Link",
		 "options": "Sales Order", "width": 130},
		{"fieldname": "specification", "label": _("Glass Product Specification"), "fieldtype": "Link",
		 "options": "Glass Product Specification", "width": 160},
		{"fieldname": "cutting_job", "label": _("Cutting Job"), "fieldtype": "Link",
		 "options": "Cutting Job", "width": 130},
		{"fieldname": "processing_job", "label": _("Processing Job"), "fieldtype": "Link",
		 "options": "Glass Processing Job", "width": 140},
		{"fieldname": "cutting_stock_entry", "label": _("Cutting Stock Entry"), "fieldtype": "Link",
		 "options": "Stock Entry", "width": 140},
		{"fieldname": "processing_stock_entry", "label": _("Processing Stock Entry"), "fieldtype": "Link",
		 "options": "Stock Entry", "width": 150},
		{"fieldname": "delivery_note", "label": _("Delivery Note"), "fieldtype": "Link",
		 "options": "Delivery Note", "width": 130},
		{"fieldname": "qty_ordered", "label": _("Qty Ordered"), "fieldtype": "Float", "width": 90},
		{"fieldname": "qty_planned", "label": _("Qty Planned"), "fieldtype": "Float", "width": 95},
		{"fieldname": "qty_accepted", "label": _("Accepted Qty"), "fieldtype": "Float", "width": 100},
		{"fieldname": "qty_awaiting_repack", "label": _("Awaiting Repack Qty"), "fieldtype": "Float", "width": 135},
		{"fieldname": "qty_posted_cut_wip", "label": _("Posted Cut WIP Qty"), "fieldtype": "Float", "width": 130},
		{"fieldname": "qty_ready_for_processing", "label": _("Ready for Processing Qty"), "fieldtype": "Float", "width": 155},
		{"fieldname": "qty_broken", "label": _("Broken Qty"), "fieldtype": "Float", "width": 90},
		{"fieldname": "qty_remaining_demand", "label": _("Remaining Demand"), "fieldtype": "Float", "width": 120},
		{"fieldname": "qty_processed", "label": _("Qty Processed"), "fieldtype": "Float", "width": 100},
		{"fieldname": "qty_remaining_processing", "label": _("Remaining Processing"), "fieldtype": "Float", "width": 135},
		{"fieldname": "qty_delivered", "label": _("Qty Delivered"), "fieldtype": "Float", "width": 100},
		{"fieldname": "active_cutting_jobs", "label": _("Cutting Jobs"), "fieldtype": "Data", "width": 140},
		{"fieldname": "current_stage", "label": _("Current Stage"), "fieldtype": "Data", "width": 220},
		{"fieldname": "company", "label": _("Company"), "fieldtype": "Link",
		 "options": "Company", "width": 110},
	]


def _resolve_legacy_se_so_item_map(
	job_doctype: str,
	child_doctype: str,
	item_field: str,
	job_names: Sequence[str],
) -> dict[str, dict[str, set[str]]]:
	"""Map job -> item_code -> {sales_order_item} strictly for legacy SE rows missing gf_sales_order_item."""
	clean = sorted({str(n) for n in job_names if n})
	if not clean:
		return {}
	rows = frappe.get_all(
		child_doctype,
		filters={"parent": ["in", clean], "parenttype": job_doctype},
		fields=["parent", item_field, "sales_order_item"],
	)
	out: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
	for r in rows:
		parent = str(r.get("parent") or "")
		ic = str(r.get(item_field) or "")
		soi = str(r.get("sales_order_item") or "")
		if parent and ic and soi:
			out[parent][ic].add(soi)
	return out


def get_sales_order_item_stock_progress(
	so_item_names: Sequence[str],
	*,
	repack1_rows_override: Sequence[Mapping[str, Any]] | None = None,
	repack2_rows_override: Sequence[Mapping[str, Any]] | None = None,
	processing_input_rows_override: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
	"""Compute authoritative posted Cut WIP, consumed WIP, and processed qty per Sales Order Item.

	Uses separate non-joining queries per movement type so multiple child rows or jobs
	never duplicate quantities. Draft (docstatus=0) and Cancelled (docstatus=2) documents
	contribute zero to posted inventory.
	"""
	clean = sorted({str(n) for n in so_item_names if n})
	clean_set = set(clean)
	out: dict[str, dict[str, Any]] = {
		soi: {
			"posted_cut_wip_qty": 0.0,
			"consumed_wip_qty": 0.0,
			"processed_qty": 0.0,
			"ready_for_processing_qty": 0.0,
			"cutting_stock_entry": "",
			"processing_stock_entry": "",
			"processing_job": "",
			"processing_job_status": "",
			"has_processing_job": False,
		}
		for soi in clean
	}
	if not clean:
		return out

	# --- Query A: Submitted Repack #1 (Raw to Cut WIP) ---
	repack1_posted: dict[str, float] = defaultdict(float)
	repack1_latest_se: dict[str, str] = {}
	if repack1_rows_override is not None:
		for r in repack1_rows_override:
			if cint(r.get("docstatus", 1)) != 1:
				continue
			soi = str(r.get("sales_order_item") or r.get("gf_sales_order_item") or "")
			if soi not in clean_set:
				continue
			if r.get("t_warehouse", "set") and str(r.get("gf_source_item_role") or CUTTING_OUTPUT_ROLE) == CUTTING_OUTPUT_ROLE:
				repack1_posted[soi] += flt(r.get("qty"))
				if r.get("stock_entry") or r.get("parent"):
					repack1_latest_se[soi] = str(r.get("stock_entry") or r.get("parent"))
	else:
		se1_list = frappe.get_all(
			"Stock Entry",
			filters={
				"docstatus": 1,
				"gf_created_by_glass_factory": 1,
				"gf_glass_stock_flow": CUTTING_FLOW,
			},
			fields=["name", "gf_cutting_job"],
			order_by="posting_date asc, creation asc, name asc",
		)
		if se1_list:
			se1_meta = {s["name"]: s for s in se1_list}
			se1_names = [s["name"] for s in se1_list]
			sed1_rows = frappe.get_all(
				"Stock Entry Detail",
				filters={
					"parent": ["in", se1_names],
					"parenttype": "Stock Entry",
					"gf_source_item_role": CUTTING_OUTPUT_ROLE,
					"t_warehouse": ["is", "set"],
				},
				fields=["parent", "item_code", "qty", "gf_sales_order_item"],
			)
			# Prepare legacy fallback only for rows missing gf_sales_order_item
			legacy_cj_names = [
				se1_meta[r["parent"]].get("gf_cutting_job")
				for r in sed1_rows
				if not r.get("gf_sales_order_item") and se1_meta.get(r["parent"], {}).get("gf_cutting_job")
			]
			legacy_cj_map = (
				_resolve_legacy_se_so_item_map("Cutting Job", "Cutting Job Piece", "cut_wip_item", legacy_cj_names)
				if legacy_cj_names
				else {}
			)
			for r in sed1_rows:
				soi = str(r.get("gf_sales_order_item") or "")
				if not soi:
					cj_name = str(se1_meta.get(r["parent"], {}).get("gf_cutting_job") or "")
					matches = legacy_cj_map.get(cj_name, {}).get(str(r.get("item_code") or ""), set())
					if len(matches) == 1:
						soi = next(iter(matches))
				if soi not in clean_set:
					continue
				repack1_posted[soi] += flt(r.get("qty"))
				repack1_latest_se[soi] = str(r["parent"])

	# --- Query B: Submitted Repack #2 (Cut WIP to Final) ---
	repack2_processed: dict[str, float] = defaultdict(float)
	repack2_latest_se: dict[str, str] = {}
	repack2_consumed_by_pj: dict[tuple[str, str], float] = defaultdict(float)
	repack2_consumed_unlinked: dict[str, float] = defaultdict(float)
	if repack2_rows_override is not None:
		for r in repack2_rows_override:
			if cint(r.get("docstatus", 1)) != 1:
				continue
			soi = str(r.get("sales_order_item") or r.get("gf_sales_order_item") or "")
			if soi not in clean_set:
				continue
			role = str(r.get("gf_source_item_role") or "")
			pj_name = str(r.get("processing_job") or r.get("gf_processing_job") or "")
			if role == PROCESSING_OUTPUT_ROLE and r.get("t_warehouse", "set"):
				repack2_processed[soi] += flt(r.get("qty"))
				if r.get("stock_entry") or r.get("parent"):
					repack2_latest_se[soi] = str(r.get("stock_entry") or r.get("parent"))
			elif role == CUTTING_OUTPUT_ROLE and r.get("s_warehouse", "set"):
				if pj_name:
					repack2_consumed_by_pj[(soi, pj_name)] += flt(r.get("qty"))
				else:
					repack2_consumed_unlinked[soi] += flt(r.get("qty"))
	else:
		se2_list = frappe.get_all(
			"Stock Entry",
			filters={
				"docstatus": 1,
				"gf_created_by_glass_factory": 1,
				"gf_glass_stock_flow": PROCESSING_FLOW,
			},
			fields=["name", "gf_processing_job"],
			order_by="posting_date asc, creation asc, name asc",
		)
		if se2_list:
			se2_meta = {s["name"]: s for s in se2_list}
			se2_names = [s["name"] for s in se2_list]
			sed2_rows = frappe.get_all(
				"Stock Entry Detail",
				filters={"parent": ["in", se2_names], "parenttype": "Stock Entry"},
				fields=["parent", "item_code", "qty", "s_warehouse", "t_warehouse", "gf_source_item_role", "gf_sales_order_item"],
			)
			legacy_pj_names = [
				se2_meta[r["parent"]].get("gf_processing_job")
				for r in sed2_rows
				if not r.get("gf_sales_order_item") and se2_meta.get(r["parent"], {}).get("gf_processing_job")
			]
			legacy_pj_out_map = (
				_resolve_legacy_se_so_item_map("Glass Processing Job", "Glass Processing Job Output", "final_item", legacy_pj_names)
				if legacy_pj_names
				else {}
			)
			legacy_pj_in_map = (
				_resolve_legacy_se_so_item_map("Glass Processing Job", "Glass Processing Job Input", "cut_wip_item", legacy_pj_names)
				if legacy_pj_names
				else {}
			)
			for r in sed2_rows:
				role = str(r.get("gf_source_item_role") or "")
				pj_name = str(se2_meta.get(r["parent"], {}).get("gf_processing_job") or "")
				soi = str(r.get("gf_sales_order_item") or "")
				if not soi and pj_name:
					lmap = legacy_pj_out_map if role == PROCESSING_OUTPUT_ROLE else legacy_pj_in_map
					matches = lmap.get(pj_name, {}).get(str(r.get("item_code") or ""), set())
					if len(matches) == 1:
						soi = next(iter(matches))
				if soi not in clean_set:
					continue
				if role == PROCESSING_OUTPUT_ROLE and r.get("t_warehouse"):
					repack2_processed[soi] += flt(r.get("qty"))
					repack2_latest_se[soi] = str(r["parent"])
				elif role == CUTTING_OUTPUT_ROLE and r.get("s_warehouse"):
					if pj_name:
						repack2_consumed_by_pj[(soi, pj_name)] += flt(r.get("qty"))
					else:
						repack2_consumed_unlinked[soi] += flt(r.get("qty"))

	# --- Query C: Active non-cancelled Glass Processing Job allocations (no double-count with Repack #2) ---
	pj_input_by_soi_pj: dict[tuple[str, str], float] = defaultdict(float)
	pj_latest_by_soi: dict[str, dict[str, Any]] = {}
	if processing_input_rows_override is not None:
		for r in processing_input_rows_override:
			if cint(r.get("docstatus", 0)) == 2 or str(r.get("status") or "") == "Cancelled":
				continue
			soi = str(r.get("sales_order_item") or "")
			pj_name = str(r.get("parent") or r.get("processing_job") or "")
			if soi not in clean_set or not pj_name:
				continue
			pj_input_by_soi_pj[(soi, pj_name)] += flt(r.get("qty"))
			pj_latest_by_soi[soi] = {"name": pj_name, "status": str(r.get("status") or "")}
	else:
		pji_rows = frappe.get_all(
			"Glass Processing Job Input",
			filters={"sales_order_item": ["in", clean], "parenttype": "Glass Processing Job"},
			fields=["parent", "sales_order_item", "qty"],
		)
		if pji_rows:
			pj_names = sorted({str(r["parent"]) for r in pji_rows if r.get("parent")})
			pj_meta_map: dict[str, dict[str, Any]] = {}
			if pj_names:
				for pj in frappe.get_all(
					"Glass Processing Job",
					filters={"name": ["in", pj_names], "docstatus": ["<", 2]},
					fields=["name", "status", "docstatus", "creation"],
					order_by="creation asc, name asc",
				):
					if str(pj.get("status") or "") != "Cancelled":
						pj_meta_map[pj["name"]] = pj
			for r in pji_rows:
				pj_name = str(r.get("parent") or "")
				if pj_name not in pj_meta_map:
					continue
				soi = str(r.get("sales_order_item") or "")
				if soi not in clean_set:
					continue
				pj_input_by_soi_pj[(soi, pj_name)] += flt(r.get("qty"))
				pj_latest_by_soi[soi] = pj_meta_map[pj_name]

	# Combine per-SOI without double-counting Repack #2 against its Processing Job input
	all_soi_pj_keys = set(pj_input_by_soi_pj.keys()) | set(repack2_consumed_by_pj.keys())
	consumed_by_soi: dict[str, float] = defaultdict(float)
	for soi, pj_name in all_soi_pj_keys:
		consumed_by_soi[soi] += max(
			flt(pj_input_by_soi_pj.get((soi, pj_name), 0.0)),
			flt(repack2_consumed_by_pj.get((soi, pj_name), 0.0)),
		)
	for soi, qty in repack2_consumed_unlinked.items():
		consumed_by_soi[soi] += flt(qty)

	for soi in clean:
		posted_wip = flt(repack1_posted.get(soi, 0.0), 6)
		consumed = flt(consumed_by_soi.get(soi, 0.0), 6)
		processed = flt(repack2_processed.get(soi, 0.0), 6)
		pj_info = pj_latest_by_soi.get(soi)
		out[soi] = {
			"posted_cut_wip_qty": posted_wip,
			"consumed_wip_qty": consumed,
			"processed_qty": processed,
			"ready_for_processing_qty": max(0.0, flt(posted_wip - consumed, 6)),
			"cutting_stock_entry": repack1_latest_se.get(soi, ""),
			"processing_stock_entry": repack2_latest_se.get(soi, ""),
			"processing_job": pj_info["name"] if pj_info else "",
			"processing_job_status": pj_info.get("status", "") if pj_info else "",
			"has_processing_job": bool(pj_info),
		}
	return out


def _data(filters: Dict) -> List[Dict]:
	Spec = DocType("Glass Product Specification")
	query = (
		frappe.qb.from_(Spec)
		.select(Spec.name, Spec.customer, Spec.company, Spec.creation)
		.where(Spec.docstatus < 2)
	)
	query = apply_company_permission_filter(query, Spec, filters.get("company"))
	if filters.get("customer"):
		query = query.where(Spec.customer == filters["customer"])
	query = apply_creation_date_filter(query, Spec, filters.get("from_date"), filters.get("to_date"))
	spec_rows = query.orderby(Spec.creation, order=frappe.qb.desc).run(as_dict=True)
	if not spec_rows:
		return []

	so_rows_by_spec = _fetch_so_rows_for_specs([s["name"] for s in spec_rows], filters)
	all_so_item_names = sorted(
		{
			str(r["name"])
			for rows in so_rows_by_spec.values()
			for r in rows
			if r.get("name")
		}
	)
	demand_map: dict[str, dict[str, Any]] = {}
	stock_map: dict[str, dict[str, Any]] = {}
	if all_so_item_names:
		from glass_factory.glass_factory.cutting_execution import get_sales_order_item_demand_summary

		demand_map = get_sales_order_item_demand_summary(all_so_item_names)
		stock_map = get_sales_order_item_stock_progress(all_so_item_names)

	out: List[Dict] = []
	for spec in spec_rows:
		so_rows = so_rows_by_spec.get(spec["name"]) or [None]
		for so_row in so_rows:
			soi_name = (so_row or {}).get("name") or ""
			row = build_progress_row(
				spec,
				so_row,
				filters,
				demand_summary=demand_map.get(soi_name) if soi_name else None,
				stock_summary=stock_map.get(soi_name) if soi_name else None,
			)
			if row:
				out.append(row)
	return out


def build_progress_row(
	spec: Dict,
	so_row: Dict | None,
	filters: Dict | None = None,
	*,
	demand_summary: Dict[str, Any] | None = None,
	stock_summary: Dict[str, Any] | None = None,
) -> Dict:
	"""Build one production-progress row from spec + optional SO line."""
	filters = filters or {}
	quotation = fetch_linked_quotation(spec["name"])
	cutting_job = (so_row or {}).get("gf_cutting_job") or ""
	processing_job = (so_row or {}).get("gf_processing_job") or ""
	cutting_se = _linked_stock_entry("Cutting Job", cutting_job) if cutting_job else ""
	processing_se = _linked_stock_entry("Glass Processing Job", processing_job) if processing_job else ""
	so_item_name = (so_row or {}).get("name") or ""
	delivery_note = fetch_delivery_note_for_so_item(so_item_name) if so_item_name else ""

	cj_meta = frappe.db.get_value("Cutting Job", cutting_job, ["status", "docstatus"], as_dict=True) if cutting_job else None
	pj_meta = frappe.db.get_value("Glass Processing Job", processing_job, ["status", "docstatus"], as_dict=True) if processing_job else None
	if isinstance(cj_meta, dict) and cint(cj_meta.get("docstatus")) == 2:
		cutting_job = ""
		cutting_se = ""
		cj_status = ""
		cj_docstatus = None
	elif isinstance(cj_meta, dict):
		cj_status = str(cj_meta.get("status") or "")
		cj_docstatus = cint(cj_meta.get("docstatus"))
	else:
		cj_status = str(cj_meta or "")
		cj_docstatus = None
	if isinstance(pj_meta, dict) and cint(pj_meta.get("docstatus")) == 2:
		processing_job = ""
		processing_se = ""
		pj_status = ""
	elif isinstance(pj_meta, dict):
		pj_status = str(pj_meta.get("status") or "")
	else:
		pj_status = str(pj_meta or "")

	# Ordered pieces (stock qty): all manufacturing quantities are piece counts.
	qty_ordered = flt((so_row or {}).get("stock_qty") or (so_row or {}).get("qty"))
	is_db_soi = bool(so_item_name) and bool(frappe.db.exists("Sales Order Item", so_item_name))

	# Authoritative demand / physical acceptance summary
	ds = demand_summary
	if ds is None and so_item_name:
		try:
			from glass_factory.glass_factory.cutting_execution import get_sales_order_item_demand_summary

			ds = get_sales_order_item_demand_summary([so_item_name]).get(so_item_name) or {}
		except Exception:
			ds = {}
	ds = ds or {}

	# Authoritative posted inventory & processing summary (from submitted Stock Entries)
	ss = stock_summary
	if ss is None and so_item_name and is_db_soi:
		try:
			ss = get_sales_order_item_stock_progress([so_item_name]).get(so_item_name) or {}
		except Exception:
			ss = None

	qty_planned = flt(ds.get("total_planned_qty"))
	qty_broken = ds.get("total_broken_qty")
	active_jobs = list(ds.get("active_cutting_jobs") or [])
	active_cj_list = ", ".join(active_jobs)
	has_confirmed_exec = bool(ds.get("has_confirmed_execution"))
	has_submitted_cj = bool(ds.get("has_submitted_cutting_job")) or (cj_docstatus == 1)

	if not cutting_job and active_jobs:
		cutting_job = active_jobs[-1]

	if ss is not None:
		qty_posted_cut_wip = flt(ss.get("posted_cut_wip_qty"), 6)
		qty_processed = flt(ss.get("processed_qty"), 6)
		qty_ready_for_processing = flt(ss.get("ready_for_processing_qty"), 6)
		cutting_se = ss.get("cutting_stock_entry") or ""
		processing_se = ss.get("processing_stock_entry") or ""
		if ss.get("processing_job"):
			processing_job = ss["processing_job"]
			pj_status = ss.get("processing_job_status") or pj_status
	else:
		# Non-DB unit-test fallback only (synthetic dict rows without DB backing)
		legacy_posted_status = cj_status in ("Cut Stock Posted", "Processing Started", "Completed")
		qty_posted_cut_wip = flt((so_row or {}).get("gf_cut_qty")) if legacy_posted_status else 0.0
		qty_processed = flt((so_row or {}).get("gf_processed_qty"))
		qty_ready_for_processing = max(0.0, flt(qty_posted_cut_wip - qty_processed, 6))

	# Confirmed physical acceptance vs posted inventory (NEVER inflate posted WIP!)
	if ds and (has_confirmed_exec or ds.get("has_legacy_jobs")):
		qty_accepted = flt(ds.get("total_accepted_qty"), 6)
	else:
		qty_accepted = qty_posted_cut_wip

	qty_awaiting_repack = max(0.0, flt(qty_accepted - qty_posted_cut_wip, 6))
	if ds:
		qty_remaining_demand = flt(ds.get("remaining_qty"), 6)
	else:
		qty_remaining_demand = max(0.0, flt(qty_ordered - qty_accepted, 6))
	qty_remaining_processing = max(0.0, flt(qty_posted_cut_wip - qty_processed, 6))

	if is_db_soi:
		try:
			qty_delivered = flt(delivered_pieces(so_item_name), 6)
		except Exception:
			qty_delivered = flt((so_row or {}).get("gf_delivered_qty"))
	else:
		qty_delivered = flt((so_row or {}).get("gf_delivered_qty"))

	has_any_cj = bool(cutting_job) or bool(active_jobs)
	has_any_pj = bool(processing_job) or bool((ss or {}).get("has_processing_job"))
	stage = derive_production_stage(
		quotation=quotation,
		sales_order=(so_row or {}).get("sales_order") or "",
		qty_ordered=qty_ordered,
		cut_qty=qty_posted_cut_wip,
		processed_qty=qty_processed,
		delivered_qty=qty_delivered,
		cutting_job_status=cj_status or "",
		processing_job_status=pj_status or "",
		has_cutting_job=has_any_cj,
		has_processing_job=has_any_pj,
		accepted_qty=qty_accepted,
		posted_cut_wip_qty=qty_posted_cut_wip,
		ready_for_processing_qty=qty_ready_for_processing,
		has_confirmed_execution=has_confirmed_exec,
		has_submitted_cutting_job=has_submitted_cj,
		use_detailed_stages=True,
	)

	if filters.get("stage") and stage != filters["stage"]:
		return {}

	return {
		"customer": spec.get("customer") or (so_row or {}).get("customer") or "",
		"sales_order": (so_row or {}).get("sales_order") or "",
		"specification": spec["name"],
		"cutting_job": cutting_job,
		"processing_job": processing_job,
		"cutting_stock_entry": cutting_se,
		"processing_stock_entry": processing_se,
		"delivery_note": delivery_note,
		"qty_ordered": qty_ordered,
		"qty_planned": qty_planned,
		"qty_accepted": qty_accepted,
		"qty_awaiting_repack": qty_awaiting_repack,
		"qty_posted_cut_wip": qty_posted_cut_wip,
		"qty_ready_for_processing": qty_ready_for_processing,
		"qty_cut": qty_posted_cut_wip,
		"qty_broken": qty_broken,
		"qty_remaining_demand": qty_remaining_demand,
		"qty_processed": qty_processed,
		"qty_remaining_processing": qty_remaining_processing,
		"qty_delivered": qty_delivered,
		"active_cutting_jobs": active_cj_list or cutting_job,
		"current_stage": stage,
		"company": spec.get("company") or (so_row or {}).get("company") or "",
	}


def _fetch_so_rows_for_specs(spec_names: Sequence[str], filters: Dict) -> dict[str, list[Dict]]:
	"""Fetch all non-cancelled Sales Order Item rows linked to the given specifications."""
	if not spec_names:
		return {}
	soi = DocType("Sales Order Item")
	so = DocType("Sales Order")
	query = (
		frappe.qb.from_(soi)
		.inner_join(so)
		.on(soi.parent == so.name)
		.select(
			soi.name,
			soi.parent.as_("sales_order"),
			soi.gf_glass_specification.as_("specification"),
			soi.qty,
			soi.stock_qty,
			soi.gf_cut_qty,
			soi.gf_processed_qty,
			soi.gf_delivered_qty,
			soi.gf_cutting_job,
			soi.gf_processing_job,
			so.customer,
			so.company,
		)
		.where(soi.gf_glass_specification.isin(list(spec_names)))
		.where(so.docstatus < 2)
	)
	if filters.get("company"):
		query = query.where(so.company == filters["company"])
	rows = query.orderby(so.creation, order=frappe.qb.desc).orderby(soi.idx, order=frappe.qb.asc).run(as_dict=True)
	grouped: dict[str, list[Dict]] = defaultdict(list)
	for r in rows:
		grouped[str(r.get("specification") or "")].append(r)
	return dict(grouped)


def _fetch_best_so_row(spec_name: str, filters: Dict) -> Dict | None:
	rows = _fetch_so_rows_for_specs([spec_name], filters).get(spec_name) or []
	return rows[0] if rows else None


def _linked_stock_entry(doctype: str, name: str) -> str:
	if not name:
		return ""
	se = frappe.db.get_value(doctype, name, "linked_stock_entry") or ""
	if se and cint(frappe.db.get_value("Stock Entry", se, "docstatus")) == 2:
		return ""
	return se

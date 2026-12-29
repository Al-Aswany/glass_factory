"""Glass Production Progress script report."""
from __future__ import annotations

from typing import Dict, List

import frappe
from frappe import _
from frappe.query_builder import DocType
from frappe.utils import flt

from glass_factory.glass_factory.report.report_utils import (
	apply_company_permission_filter,
	apply_creation_date_filter,
	derive_production_stage,
	fetch_delivery_note_for_so_item,
	fetch_linked_quotation,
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
		{"fieldname": "qty_cut", "label": _("Accepted Qty"), "fieldtype": "Float", "width": 95},
		{"fieldname": "qty_broken", "label": _("Broken Qty"), "fieldtype": "Float", "width": 90},
		{"fieldname": "qty_remaining_demand", "label": _("Remaining Demand"), "fieldtype": "Float", "width": 120},
		{"fieldname": "qty_processed", "label": _("Qty Processed"), "fieldtype": "Float", "width": 100},
		{"fieldname": "qty_remaining_processing", "label": _("Remaining Processing"), "fieldtype": "Float", "width": 135},
		{"fieldname": "qty_delivered", "label": _("Qty Delivered"), "fieldtype": "Float", "width": 100},
		{"fieldname": "active_cutting_jobs", "label": _("Cutting Jobs"), "fieldtype": "Data", "width": 140},
		{"fieldname": "current_stage", "label": _("Current Stage"), "fieldtype": "Data", "width": 140},
		{"fieldname": "company", "label": _("Company"), "fieldtype": "Link",
		 "options": "Company", "width": 110},
	]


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

	out: List[Dict] = []
	for spec in spec_rows:
		so_row = _fetch_best_so_row(spec["name"], filters)
		row = build_progress_row(spec, so_row, filters)
		if row:
			out.append(row)
	return out


def build_progress_row(spec: Dict, so_row: Dict | None, filters: Dict | None = None) -> Dict:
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
	if isinstance(cj_meta, dict) and cj_meta.get("docstatus") == 2:
		cutting_job = ""
		cutting_se = ""
		cj_status = ""
	else:
		cj_status = cj_meta.get("status") if isinstance(cj_meta, dict) else (cj_meta or "")
	if isinstance(pj_meta, dict) and pj_meta.get("docstatus") == 2:
		processing_job = ""
		processing_se = ""
		pj_status = ""
	else:
		pj_status = pj_meta.get("status") if isinstance(pj_meta, dict) else (pj_meta or "")

	# Ordered pieces (stock qty): cut, processed, and delivered are all piece counts.
	qty_ordered = flt((so_row or {}).get("stock_qty") or (so_row or {}).get("qty"))
	qty_cut = flt((so_row or {}).get("gf_cut_qty"))
	qty_processed = flt((so_row or {}).get("gf_processed_qty"))
	qty_delivered = flt((so_row or {}).get("gf_delivered_qty"))

	qty_planned = 0.0
	qty_broken = None
	qty_remaining_demand = max(0.0, flt(qty_ordered - qty_cut, 6))
	active_cj_list = ""
	if so_item_name:
		try:
			from glass_factory.glass_factory.cutting_execution import get_sales_order_item_demand_summary

			ds = get_sales_order_item_demand_summary([so_item_name]).get(so_item_name) or {}
			if ds:
				qty_planned = flt(ds.get("total_planned_qty"))
				qty_broken = ds.get("total_broken_qty")
				qty_remaining_demand = flt(ds.get("remaining_qty"))
				if ds.get("has_confirmed_execution"):
					# Confirmed cross-job accepted count is capped at customer order fulfillment
					# only in remaining display; show actual accepted fulfillment accurately.
					qty_cut = max(qty_cut, flt(ds.get("total_accepted_qty")))
				active_cj_list = ", ".join(ds.get("active_cutting_jobs") or [])
		except Exception:
			active_cj_list = cutting_job
	qty_remaining_processing = max(0.0, flt(qty_cut - qty_processed, 6))

	stage = derive_production_stage(
		quotation=quotation,
		sales_order=(so_row or {}).get("sales_order") or "",
		qty_ordered=qty_ordered,
		cut_qty=qty_cut,
		processed_qty=qty_processed,
		delivered_qty=qty_delivered,
		cutting_job_status=cj_status or "",
		processing_job_status=pj_status or "",
		has_cutting_job=bool(cutting_job),
		has_processing_job=bool(processing_job),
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
		"qty_cut": qty_cut,
		"qty_broken": qty_broken,
		"qty_remaining_demand": qty_remaining_demand,
		"qty_processed": qty_processed,
		"qty_remaining_processing": qty_remaining_processing,
		"qty_delivered": qty_delivered,
		"active_cutting_jobs": active_cj_list or cutting_job,
		"current_stage": stage,
		"company": spec.get("company") or (so_row or {}).get("company") or "",
	}


def _fetch_best_so_row(spec_name: str, filters: Dict) -> Dict | None:
	soi = DocType("Sales Order Item")
	so = DocType("Sales Order")
	query = (
		frappe.qb.from_(soi)
		.inner_join(so)
		.on(soi.parent == so.name)
		.select(
			soi.name,
			soi.parent.as_("sales_order"),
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
		.where(soi.gf_glass_specification == spec_name)
		.where(so.docstatus < 2)
	)
	if filters.get("company"):
		query = query.where(so.company == filters["company"])
	rows = query.orderby(so.creation, order=frappe.qb.desc).limit(1).run(as_dict=True)
	return rows[0] if rows else None


def _linked_stock_entry(doctype: str, name: str) -> str:
	if not name:
		return ""
	se = frappe.db.get_value(doctype, name, "linked_stock_entry") or ""
	if se and frappe.db.get_value("Stock Entry", se, "docstatus") == 2:
		return ""
	return se

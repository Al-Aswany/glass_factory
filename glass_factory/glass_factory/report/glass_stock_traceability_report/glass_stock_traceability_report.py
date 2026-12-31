"""Glass Stock Traceability script report.

Derives actual manufacturing outcomes from submitted Stock Entry Detail rows so
remnant-only Repack #1 events are never falsely displayed as Cut WIP or marked
processing-eligible. Emits one row per (Specification, Sales Order Item, Cutting Job)
manufacturing event when multiple jobs support the same order.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import Any, Dict, List

import frappe
from frappe import _
from frappe.query_builder import DocType
from frappe.utils import cint, flt

from glass_factory.glass_factory.manufacturing_outcomes import (
	classify_cutting_job_outcome,
	get_cutting_job_stock_outcomes,
	get_processing_outcomes_by_cutting_job,
)
from glass_factory.glass_factory.report.report_utils import (
	apply_company_permission_filter,
	apply_creation_date_filter,
	derive_production_stage,
	fetch_delivery_note_for_so_item,
)


def execute(filters=None):
	filters = filters or {}
	columns = _columns()
	data = _data(filters)
	message = _(
		"<b>Historical receipt note:</b> <i>Processing Eligible</i> = <b>Yes</b> records that the cutting event (Repack #1) "
		"posted positive Cut WIP stock. It does <b>not</b> mean pieces are still waiting to be processed now. "
		"See <i>Glass Production Progress Report</i> or the Cutting Job workspace for current <i>Ready for Processing Qty</i>."
	)
	summary = _summary(data)
	return columns, data, message, None, summary


def _summary(rows: List[Dict]) -> List[Dict]:
	if not rows:
		return []
	eligible_events = sum(1 for r in rows if r.get("processing_eligible") == "Yes")
	posted_wip = sum(flt(r.get("posted_cut_wip_qty")) for r in rows)
	posted_rem = sum(flt(r.get("posted_remnant_qty")) for r in rows)
	posted_scrap = sum(flt(r.get("posted_scrap_area")) for r in rows)
	return [
		{"label": _("Events Shown"), "value": len(rows), "indicator": "Blue", "datatype": "Int"},
		{"label": _("Historical Cut WIP Receipts"), "value": eligible_events, "indicator": "Green", "datatype": "Int"},
		{"label": _("Posted Cut WIP (pcs)"), "value": f"{posted_wip:,.0f}", "indicator": "Green", "datatype": "Data"},
		{"label": _("Posted Remnants (pcs)"), "value": f"{posted_rem:,.0f}", "indicator": "Blue", "datatype": "Data"},
		{"label": _("Posted Scrap (m²)"), "value": f"{posted_scrap:,.3f}", "indicator": "Orange", "datatype": "Data"},
	]


def _columns() -> List[Dict]:
	return [
		{"fieldname": "sales_order", "label": _("Sales Order"), "fieldtype": "Link",
		 "options": "Sales Order", "width": 135},
		{"fieldname": "cutting_job", "label": _("Cutting Job"), "fieldtype": "Link",
		 "options": "Cutting Job", "width": 140},
		{"fieldname": "processing_job", "label": _("Processing Job"), "fieldtype": "Link",
		 "options": "Glass Processing Job", "width": 140},
		{"fieldname": "status", "label": _("Status"), "fieldtype": "Data", "width": 230},
		{"fieldname": "posted_cut_wip_qty", "label": _("Posted Cut WIP Qty"), "fieldtype": "Float", "width": 135},
		{"fieldname": "processing_eligible", "label": _("Processing Eligible (Historical Receipt)"), "fieldtype": "Data", "width": 175},
		{"fieldname": "posted_remnant_qty", "label": _("Posted Remnant Qty"), "fieldtype": "Float", "width": 135},
		{"fieldname": "posted_scrap_area", "label": _("Posted Scrap (m²)"), "fieldtype": "Float",
		 "precision": 3, "width": 125},
		{"fieldname": "specification", "label": _("Specification"), "fieldtype": "Link",
		 "options": "Glass Product Specification", "width": 150},
		{"fieldname": "customer", "label": _("Customer"), "fieldtype": "Link",
		 "options": "Customer", "width": 130},
		{"fieldname": "raw_item", "label": _("Raw Item"), "fieldtype": "Link",
		 "options": "Item", "width": 170},
		{"fieldname": "wip_item", "label": _("WIP Item"), "fieldtype": "Link",
		 "options": "Item", "width": 170},
		{"fieldname": "finished_item", "label": _("Finished Item"), "fieldtype": "Link",
		 "options": "Item", "width": 170},
		{"fieldname": "raw_warehouse", "label": _("Raw Warehouse"), "fieldtype": "Link",
		 "options": "Warehouse", "width": 140},
		{"fieldname": "wip_warehouse", "label": _("WIP Warehouse"), "fieldtype": "Link",
		 "options": "Warehouse", "width": 140},
		{"fieldname": "finished_warehouse", "label": _("Finished Warehouse"), "fieldtype": "Link",
		 "options": "Warehouse", "width": 150},
		{"fieldname": "posted_remnant_items", "label": _("Posted Remnant Items"), "fieldtype": "Data", "width": 200},
		{"fieldname": "cutting_stock_entry", "label": _("Cutting Stock Entry"), "fieldtype": "Link",
		 "options": "Stock Entry", "width": 140},
		{"fieldname": "processing_stock_entry", "label": _("Processing Stock Entry"), "fieldtype": "Link",
		 "options": "Stock Entry", "width": 150},
		{"fieldname": "delivery_note", "label": _("Delivery Note"), "fieldtype": "Link",
		 "options": "Delivery Note", "width": 130},
		{"fieldname": "company", "label": _("Company"), "fieldtype": "Link",
		 "options": "Company", "width": 110},
	]


def _fetch_so_rows_for_specs(spec_names: Sequence[str], filters: Dict) -> dict[str, list[Dict]]:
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


def _fetch_cutting_jobs_by_so_item(so_item_names: Sequence[str]) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
	"""Return (active_cjs_by_soi, cancelled_cjs_by_soi) using 2 bounded batched queries."""
	clean = sorted({str(n) for n in so_item_names if n})
	if not clean:
		return {}, {}
	p_rows = frappe.get_all(
		"Cutting Job Piece",
		filters={"sales_order_item": ["in", clean], "parenttype": "Cutting Job"},
		fields=["parent", "sales_order_item"],
	)
	if not p_rows:
		return {}, {}
	cj_names = sorted({str(r["parent"]) for r in p_rows if r.get("parent")})
	cj_fields = ["name", "docstatus", "status", "creation"]
	cj_meta_obj = frappe.get_meta("Cutting Job") if hasattr(frappe, "get_meta") else None
	for opt_f in ("execution_status", "total_planned_qty", "total_actual_cut_qty", "total_actual_remnant_area_m2"):
		if cj_meta_obj is None or cj_meta_obj.has_field(opt_f):
			cj_fields.append(opt_f)
	cj_rows = frappe.get_all(
		"Cutting Job",
		filters={"name": ["in", cj_names]},
		fields=cj_fields,
		order_by="creation asc, name asc",
	)
	cj_by_name = {str(c["name"]): dict(c) for c in cj_rows}

	active: dict[str, list[dict[str, Any]]] = defaultdict(list)
	cancelled: dict[str, list[dict[str, Any]]] = defaultdict(list)
	seen: set[tuple[str, str]] = set()
	for r in p_rows:
		soi = str(r.get("sales_order_item") or "")
		cj_name = str(r.get("parent") or "")
		if not soi or not cj_name or (soi, cj_name) in seen:
			continue
		seen.add((soi, cj_name))
		meta = cj_by_name.get(cj_name)
		if not meta:
			continue
		if cint(meta.get("docstatus")) == 2 or str(meta.get("status") or "") == "Cancelled":
			cancelled[soi].append(meta)
		else:
			active[soi].append(meta)
	for lst in active.values():
		lst.sort(key=lambda m: (str(m.get("creation") or ""), str(m.get("name") or "")))
	return dict(active), dict(cancelled)


def _batch_delivery_info(so_item_names: Sequence[str]) -> tuple[dict[str, str], dict[str, float]]:
	clean = sorted({str(n) for n in so_item_names if n})
	if not clean:
		return {}, {}
	dni = DocType("Delivery Note Item")
	dn = DocType("Delivery Note")
	rows = (
		frappe.qb.from_(dni)
		.inner_join(dn)
		.on(dni.parent == dn.name)
		.select(dni.so_detail, dn.name.as_("delivery_note"), dni.stock_qty, dni.qty, dn.creation)
		.where(dni.so_detail.isin(clean))
		.where(dn.docstatus == 1)
		.orderby(dn.creation, order=frappe.qb.desc)
	).run(as_dict=True)
	dn_map: dict[str, str] = {}
	qty_map: dict[str, float] = defaultdict(float)
	for r in rows:
		soi = str(r.get("so_detail") or "")
		if not soi:
			continue
		if soi not in dn_map:
			dn_map[soi] = str(r["delivery_note"])
		qty_map[soi] += flt(r.get("stock_qty") or r.get("qty"))

	sii = DocType("Sales Invoice Item")
	si = DocType("Sales Invoice")
	si_rows = (
		frappe.qb.from_(sii)
		.inner_join(si)
		.on(sii.parent == si.name)
		.select(sii.so_detail, sii.stock_qty, sii.qty)
		.where(sii.so_detail.isin(clean))
		.where(si.docstatus == 1)
		.where(si.update_stock == 1)
	).run(as_dict=True)
	for r in si_rows:
		soi = str(r.get("so_detail") or "")
		if soi:
			qty_map[soi] += flt(r.get("stock_qty") or r.get("qty"))
	return dn_map, {k: flt(v, 6) for k, v in qty_map.items()}


def _data(filters: Dict) -> List[Dict]:
	Spec = DocType("Glass Product Specification")
	query = (
		frappe.qb.from_(Spec)
		.select(
			Spec.name,
			Spec.customer,
			Spec.company,
			Spec.raw_item_code,
			Spec.cut_wip_item_code,
			Spec.final_item_code,
			Spec.raw_sheet_item,
			Spec.creation,
		)
		.where(Spec.docstatus < 2)
	)
	query = apply_company_permission_filter(query, Spec, filters.get("company"))
	if filters.get("customer"):
		query = query.where(Spec.customer == filters["customer"])
	query = apply_creation_date_filter(query, Spec, filters.get("from_date"), filters.get("to_date"))
	spec_rows = query.orderby(Spec.creation, order=frappe.qb.desc).run(as_dict=True)
	if not spec_rows:
		return []

	settings = _glass_settings()
	so_rows_by_spec = _fetch_so_rows_for_specs([s["name"] for s in spec_rows], filters)
	all_so_item_names = sorted(
		{str(r["name"]) for rows in so_rows_by_spec.values() for r in rows if r.get("name")}
	)
	active_cjs_by_soi, cancelled_cjs_by_soi = _fetch_cutting_jobs_by_so_item(all_so_item_names)
	all_active_cj_names = sorted(
		{str(c["name"]) for lst in active_cjs_by_soi.values() for c in lst if c.get("name")}
	)
	cutting_outcomes = get_cutting_job_stock_outcomes(all_active_cj_names)
	processing_outcomes = get_processing_outcomes_by_cutting_job(all_active_cj_names)
	dn_map, delivered_qty_map = _batch_delivery_info(all_so_item_names)

	cj_filter = str(filters.get("cutting_job") or "").strip()
	status_filter = str(filters.get("status") or "").strip()

	out: List[Dict] = []
	for spec in spec_rows:
		so_rows = so_rows_by_spec.get(spec["name"]) or [None]
		for so_row in so_rows:
			soi_name = str((so_row or {}).get("name") or "")
			active_cjs = active_cjs_by_soi.get(soi_name, []) if soi_name else []
			has_only_cancelled = bool(cancelled_cjs_by_soi.get(soi_name)) and not active_cjs

			if active_cjs:
				for cj_meta in active_cjs:
					cj_name = str(cj_meta["name"])
					if cj_filter and cj_name != cj_filter:
						continue
					row = build_traceability_row(
						spec,
						so_row,
						settings,
						cutting_job_meta=cj_meta,
						cutting_job_outcome=cutting_outcomes.get(cj_name),
						processing_outcome=processing_outcomes.get(cj_name),
						delivery_note=dn_map.get(soi_name, ""),
						delivered_qty=delivered_qty_map.get(soi_name, 0.0),
					)
					if status_filter and row.get("status") != status_filter:
						continue
					out.append(row)
			else:
				if cj_filter:
					continue
				row = build_traceability_row(
					spec,
					so_row,
					settings,
					cutting_job_outcome=None,
					has_cancelled_cutting_job=has_only_cancelled,
					delivery_note=dn_map.get(soi_name, ""),
					delivered_qty=delivered_qty_map.get(soi_name, 0.0),
					use_authoritative_empty=True,
				)
				if status_filter and row.get("status") != status_filter:
					continue
				out.append(row)
	return out


def build_traceability_row(
	spec: Dict,
	so_row: Dict | None,
	settings: Dict | None = None,
	*,
	cutting_job_meta: Dict[str, Any] | None = None,
	cutting_job_outcome: Dict[str, Any] | None = None,
	processing_outcome: Dict[str, Any] | None = None,
	has_cancelled_cutting_job: bool = False,
	delivery_note: str | None = None,
	delivered_qty: float | None = None,
	use_authoritative_empty: bool = False,
) -> Dict:
	"""Build one stock-traceability row strictly from actual stock outcomes when supplied."""
	settings = settings or {}
	so_item = str((so_row or {}).get("name") or "")
	qty_ordered = flt((so_row or {}).get("stock_qty") or (so_row or {}).get("qty"))

	if cutting_job_outcome is not None and cutting_job_meta is not None:
		cj_name = str(cutting_job_meta.get("name") or "")
		cj_docstatus = cint(cutting_job_meta.get("docstatus"))
		cj_status = str(cutting_job_meta.get("status") or "")
		exec_status = str(cutting_job_meta.get("execution_status") or "")

		has_sub = bool(cutting_job_outcome.get("has_submitted_cutting_repack"))
		has_draft = bool(cutting_job_outcome.get("has_draft_cutting_repack"))
		has_canc = bool(cutting_job_outcome.get("has_cancelled_cutting_repack"))
		cutting_se = str(cutting_job_outcome.get("cutting_stock_entry") or "")

		wip_by_soi = cutting_job_outcome.get("posted_cut_wip_by_so_item") or {}
		if so_item and so_item in wip_by_soi:
			posted_wip = flt(wip_by_soi.get(so_item, 0.0), 6)
		elif wip_by_soi:
			posted_wip = 0.0
		else:
			posted_wip = flt(cutting_job_outcome.get("posted_cut_wip_qty", 0.0), 6)

		posted_rem_qty = flt(cutting_job_outcome.get("posted_remnant_qty", 0.0), 6)
		posted_rem_items = ", ".join(cutting_job_outcome.get("posted_remnant_items") or [])
		posted_scrap = flt(cutting_job_outcome.get("posted_scrap_area", 0.0), 6)

		po = processing_outcome or {}
		pj_name = str(po.get("processing_job") or "")
		pj_status = str(po.get("processing_job_status") or "")
		has_pj = bool(po.get("has_processing_job"))
		processing_se = str(po.get("processing_stock_entry") or "")
		processed_qty = flt((po.get("processed_qty_by_so_item") or {}).get(so_item, 0.0), 6) if so_item else 0.0
		deliv_qty = flt(delivered_qty if delivered_qty is not None else (so_row or {}).get("gf_delivered_qty"), 6)
		dn_name = delivery_note if delivery_note is not None else (fetch_delivery_note_for_so_item(so_item) if so_item else "")

		outcome = classify_cutting_job_outcome(
			cj_docstatus=cj_docstatus,
			cj_status=cj_status,
			execution_status=exec_status,
			total_planned_qty=flt(cutting_job_meta.get("total_planned_qty")),
			total_actual_cut_qty=flt(cutting_job_meta.get("total_actual_cut_qty")),
			total_actual_remnant_area_m2=flt(cutting_job_meta.get("total_actual_remnant_area_m2")),
			has_submitted_cutting_repack=has_sub,
			has_draft_cutting_repack=has_draft,
			has_cancelled_cutting_repack=has_canc,
			posted_cut_wip_qty=posted_wip,
			posted_remnant_qty=posted_rem_qty,
			processing_job_status=pj_status,
			has_processing_job=has_pj,
			processed_qty=processed_qty,
			delivered_qty=deliv_qty,
			ordered_qty=qty_ordered,
		)

		raw_items = cutting_job_outcome.get("raw_source_items") or []
		raw_whs = cutting_job_outcome.get("raw_source_warehouses") or []
		wip_items = cutting_job_outcome.get("posted_cut_wip_items") or []
		wip_whs = cutting_job_outcome.get("posted_cut_wip_warehouses") or []
		fin_items = (po.get("finished_items_by_so_item") or {}).get(so_item, []) if so_item else []
		fin_whs = (po.get("finished_whs_by_so_item") or {}).get(so_item, []) if so_item else []

		raw_item = ", ".join(raw_items) if raw_items else (spec.get("raw_item_code") or spec.get("raw_sheet_item") or "")
		raw_wh = ", ".join(raw_whs) if raw_whs else (settings.get("raw_warehouse") or "")

		# NEVER display Cut WIP item/warehouse or processing eligibility when posted WIP is zero!
		if posted_wip > 0:
			wip_item = ", ".join(wip_items) if wip_items else (spec.get("cut_wip_item_code") or "")
			wip_wh = ", ".join(wip_whs) if wip_whs else (settings.get("cut_wip_warehouse") or "")
			processing_eligible = "Yes"
		else:
			wip_item = ""
			wip_wh = ""
			processing_eligible = "No"

		if processed_qty > 0:
			finished_item = ", ".join(fin_items) if fin_items else (spec.get("final_item_code") or "")
			finished_wh = ", ".join(fin_whs) if fin_whs else (settings.get("final_goods_warehouse") or "")
		else:
			finished_item = ""
			finished_wh = ""

		return {
			"specification": spec["name"],
			"customer": spec.get("customer") or (so_row or {}).get("customer") or "",
			"sales_order": (so_row or {}).get("sales_order") or "",
			"cutting_job": cj_name,
			"processing_job": pj_name if posted_wip > 0 else "",
			"raw_item": raw_item,
			"wip_item": wip_item,
			"finished_item": finished_item,
			"raw_warehouse": raw_wh,
			"wip_warehouse": wip_wh,
			"finished_warehouse": finished_wh,
			"posted_cut_wip_qty": posted_wip,
			"posted_remnant_qty": posted_rem_qty,
			"posted_remnant_items": posted_rem_items,
			"posted_scrap_area": posted_scrap,
			"processing_eligible": processing_eligible,
			"cutting_stock_entry": cutting_se,
			"processing_stock_entry": processing_se if processed_qty > 0 else "",
			"delivery_note": dn_name if processed_qty > 0 or deliv_qty > 0 else "",
			"status": outcome["stage_label"],
			"company": spec.get("company") or (so_row or {}).get("company") or "",
		}

	if use_authoritative_empty:
		dn_name = delivery_note if delivery_note is not None else ""
		deliv_qty = flt(delivered_qty or 0.0, 6)
		status = derive_production_stage(
			sales_order=(so_row or {}).get("sales_order") or "",
			qty_ordered=qty_ordered,
			cut_qty=0.0,
			processed_qty=0.0,
			delivered_qty=deliv_qty,
			posted_cut_wip_qty=0.0,
			has_cancelled_cutting_job=has_cancelled_cutting_job,
			use_detailed_stages=True,
		)
		return {
			"specification": spec["name"],
			"customer": spec.get("customer") or (so_row or {}).get("customer") or "",
			"sales_order": (so_row or {}).get("sales_order") or "",
			"cutting_job": "",
			"processing_job": "",
			"raw_item": spec.get("raw_item_code") or spec.get("raw_sheet_item") or "",
			"wip_item": "",
			"finished_item": "",
			"raw_warehouse": settings.get("raw_warehouse") or "",
			"wip_warehouse": "",
			"finished_warehouse": "",
			"posted_cut_wip_qty": 0.0,
			"posted_remnant_qty": 0.0,
			"posted_remnant_items": "",
			"posted_scrap_area": 0.0,
			"processing_eligible": "No",
			"cutting_stock_entry": "",
			"processing_stock_entry": "",
			"delivery_note": dn_name if deliv_qty > 0 else "",
			"status": status,
			"company": spec.get("company") or (so_row or {}).get("company") or "",
		}

	# Backward-compatible non-DB unit test path (e.g. TestStockTraceabilityLinks)
	cutting_job = (so_row or {}).get("gf_cutting_job") or ""
	processing_job = (so_row or {}).get("gf_processing_job") or ""
	cutting_se = _linked_stock_entry("Cutting Job", cutting_job)
	processing_se = _linked_stock_entry("Glass Processing Job", processing_job)
	dn_name = delivery_note if delivery_note is not None else (fetch_delivery_note_for_so_item(so_item) if so_item else "")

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

	cut_qty = flt((so_row or {}).get("gf_cut_qty"))
	proc_qty = flt((so_row or {}).get("gf_processed_qty"))
	status = derive_production_stage(
		sales_order=(so_row or {}).get("sales_order") or "",
		qty_ordered=qty_ordered,
		cut_qty=cut_qty,
		processed_qty=proc_qty,
		delivered_qty=flt((so_row or {}).get("gf_delivered_qty")),
		cutting_job_status=cj_status or "",
		processing_job_status=pj_status or "",
		has_cutting_job=bool(cutting_job),
		has_processing_job=bool(processing_job),
	)

	return {
		"specification": spec["name"],
		"customer": spec.get("customer") or (so_row or {}).get("customer") or "",
		"sales_order": (so_row or {}).get("sales_order") or "",
		"cutting_job": cutting_job,
		"processing_job": processing_job,
		"raw_item": spec.get("raw_item_code") or spec.get("raw_sheet_item") or "",
		"wip_item": spec.get("cut_wip_item_code") or "",
		"finished_item": spec.get("final_item_code") or "",
		"raw_warehouse": settings.get("raw_warehouse") or "",
		"wip_warehouse": settings.get("cut_wip_warehouse") or "",
		"finished_warehouse": settings.get("final_goods_warehouse") or "",
		"posted_cut_wip_qty": cut_qty,
		"posted_remnant_qty": 0.0,
		"posted_remnant_items": "",
		"posted_scrap_area": 0.0,
		"processing_eligible": "Yes" if cut_qty > 0 else "No",
		"cutting_stock_entry": cutting_se,
		"processing_stock_entry": processing_se,
		"delivery_note": dn_name,
		"status": status,
		"company": spec.get("company") or (so_row or {}).get("company") or "",
	}


def _linked_stock_entry(doctype: str, name: str) -> str:
	if not name:
		return ""
	se = frappe.db.get_value(doctype, name, "linked_stock_entry") or ""
	if se and frappe.db.get_value("Stock Entry", se, "docstatus") == 2:
		return ""
	return se


def _glass_settings() -> Dict:
	if not frappe.db.exists("DocType", "Glass Factory Settings"):
		return {}
	return frappe.db.get_value(
		"Glass Factory Settings",
		"Glass Factory Settings",
		["raw_warehouse", "cut_wip_warehouse", "final_goods_warehouse"],
		as_dict=True,
	) or {}

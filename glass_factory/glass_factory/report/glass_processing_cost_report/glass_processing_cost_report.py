"""Glass Processing Cost script report — cost vs selling by operation."""
from __future__ import annotations

from typing import Dict, List

import frappe
from frappe import _
from frappe.query_builder import DocType
from frappe.utils import cint, flt

from glass_factory.glass_factory.report.report_utils import (
	apply_company_permission_filter,
	apply_creation_date_filter,
	apply_document_status_filter,
	document_status_label,
	resolve_operation_row_internal_cost,
	totals_summary,
)
from glass_factory.glass_factory.spec_pricing import get_operation_cost_rate


def execute(filters=None):
	from glass_factory.glass_factory.authorization import require_cost_access

	require_cost_access()
	filters = filters or {}
	columns = _columns()
	data = _data(filters)
	currency = data[0].get("currency") if data else ""
	summary = totals_summary(
		data,
		currency=currency,
		field_map={
			"cost_amount": "Total Cost Amount",
			"selling_amount": "Total Selling Amount",
			"profit": "Total Profit",
		},
	)
	return columns, data, None, None, summary


def _columns() -> List[Dict]:
	return [
		{"fieldname": "specification", "label": _("Specification"), "fieldtype": "Link",
		 "options": "Glass Product Specification", "width": 150},
		{"fieldname": "document_status", "label": _("Document Status"), "fieldtype": "Data", "width": 115},
		{"fieldname": "customer", "label": _("Customer"), "fieldtype": "Link",
		 "options": "Customer", "width": 130},
		{"fieldname": "company", "label": _("Company"), "fieldtype": "Link",
		 "options": "Company", "width": 110},
		{"fieldname": "operation", "label": _("Operation"), "fieldtype": "Data", "width": 110},
		{"fieldname": "pricing_basis", "label": _("Pricing Basis"), "fieldtype": "Data", "width": 120},
		{"fieldname": "quantity", "label": _("Qty / Area / Edge m"), "fieldtype": "Float",
		 "precision": 4, "width": 120},
		{"fieldname": "cost_rate", "label": _("Cost Rate"), "fieldtype": "Currency", "width": 100},
		{"fieldname": "cost_amount", "label": _("Cost Amount"), "fieldtype": "Currency", "width": 110},
		{"fieldname": "selling_rate", "label": _("Selling Rate"), "fieldtype": "Currency", "width": 110},
		{"fieldname": "selling_amount", "label": _("Selling Amount"), "fieldtype": "Currency", "width": 120},
		{"fieldname": "profit", "label": _("Profit"), "fieldtype": "Currency", "width": 100},
		{"fieldname": "currency", "label": _("Currency"), "fieldtype": "Link",
		 "options": "Currency", "hidden": 1},
	]


def _data(filters: Dict) -> List[Dict]:
	Spec = DocType("Glass Product Specification")
	Op = DocType("Glass Spec Operation Pricing")
	has_cost_rate_set = frappe.get_meta("Glass Spec Operation Pricing").has_field("cost_rate_set")
	fields = [
		Spec.name.as_("specification"),
		Spec.customer,
		Spec.company,
		Spec.currency,
		Spec.docstatus,
		Spec.creation,
		Op.operation,
		Op.pricing_basis,
		Op.quantity,
		Op.rate,
		Op.amount,
		Op.cost_rate,
		Op.cost_amount,
	]
	if has_cost_rate_set:
		fields.append(Op.cost_rate_set)

	query = (
		frappe.qb.from_(Op)
		.inner_join(Spec)
		.on(Op.parent == Spec.name)
		.select(*fields)
	)
	query = apply_document_status_filter(query, Spec, filters.get("document_status"))
	query = apply_company_permission_filter(query, Spec, filters.get("company"))
	if filters.get("customer"):
		query = query.where(Spec.customer == filters["customer"])
	if filters.get("operation"):
		query = query.where(Op.operation == filters["operation"])
	query = apply_creation_date_filter(query, Spec, filters.get("from_date"), filters.get("to_date"))
	rows = query.orderby(Spec.creation, order=frappe.qb.desc).run(as_dict=True)

	out: List[Dict] = []
	specs_with_rows: set[str] = set()
	for row in rows:
		specs_with_rows.add(row["specification"])
		out.append(build_operation_cost_row(row))

	# Historical specifications missing operation_pricing child rows: display saved parent totals
	# without ever reconstructing from live Glass Factory Settings.
	if not filters.get("operation"):
		hist_query = (
			frappe.qb.from_(Spec)
			.select(
				Spec.name.as_("specification"),
				Spec.customer,
				Spec.company,
				Spec.currency,
				Spec.docstatus,
				Spec.creation,
				Spec.processing_cost_per_piece,
				Spec.processing_amount_per_piece,
				Spec.qty,
			)
			.where((Spec.processing_cost_per_piece > 0) | (Spec.processing_amount_per_piece > 0))
		)
		hist_query = apply_document_status_filter(hist_query, Spec, filters.get("document_status"))
		hist_query = apply_company_permission_filter(hist_query, Spec, filters.get("company"))
		if filters.get("customer"):
			hist_query = hist_query.where(Spec.customer == filters["customer"])
		hist_query = apply_creation_date_filter(hist_query, Spec, filters.get("from_date"), filters.get("to_date"))
		hist_specs = hist_query.orderby(Spec.creation, order=frappe.qb.desc).run(as_dict=True)

		if hist_specs:
			hist_names = [s["specification"] for s in hist_specs]
			has_child = set(
				frappe.get_all(
					"Glass Spec Operation Pricing",
					filters={"parent": ["in", hist_names], "parenttype": "Glass Product Specification"},
					pluck="parent",
				)
			)
			for s in hist_specs:
				if s["specification"] in has_child or s["specification"] in specs_with_rows:
					continue
				cost_amount = flt(s.get("processing_cost_per_piece"), 2)
				selling_amount = flt(s.get("processing_amount_per_piece"), 2)
				out.append({
					"specification": s["specification"],
					"document_status": document_status_label(s.get("docstatus")),
					"customer": s.get("customer") or "",
					"company": s.get("company") or "",
					"operation": _("Historical Total (Missing Rows)"),
					"pricing_basis": "—",
					"quantity": flt(s.get("qty")) or 1.0,
					"cost_rate": cost_amount,
					"cost_amount": cost_amount,
					"selling_rate": selling_amount,
					"selling_amount": selling_amount,
					"profit": flt(selling_amount - cost_amount, 2),
					"currency": s.get("currency") or "",
				})
	return out


def build_operation_cost_row(row: Dict) -> Dict:
	"""Map a joined spec/operation-pricing row to report output using unified snapshot logic."""
	currency = row.get("currency") or ""
	qty = flt(row.get("quantity"))
	cost_rate, cost_amount, _cost_source = resolve_operation_row_internal_cost(
		row,
		currency=currency,
		docstatus=cint(row.get("docstatus")),
		fallback_rate_fn=get_operation_cost_rate,
	)
	selling_rate = flt(row.get("rate"))
	selling_amount = flt(row.get("amount")) or flt(selling_rate * qty, 2)
	return {
		"specification": row["specification"],
		"document_status": document_status_label(row.get("docstatus")) if row.get("docstatus") is not None else "",
		"customer": row.get("customer") or "",
		"company": row.get("company") or "",
		"operation": row.get("operation") or "",
		"pricing_basis": row.get("pricing_basis") or "",
		"quantity": qty,
		"cost_rate": cost_rate,
		"cost_amount": cost_amount,
		"selling_rate": selling_rate,
		"selling_amount": selling_amount,
		"profit": flt(selling_amount - cost_amount, 2),
		"currency": currency,
	}

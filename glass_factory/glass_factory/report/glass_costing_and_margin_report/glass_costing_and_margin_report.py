"""Glass Costing and Margin script report.

Row granularity:
- One row per non-cancelled Sales Order Item linked to a Glass Product Specification
  (preserving separate Sales Orders, separate rows, and separate selling rates without
  dropping or duplicating revenue).
- If a specification has no non-cancelled Sales Order lines, one row per non-cancelled
  Quotation Item linked to that specification.
- If a specification has no commercial transactions yet, one standalone row for the
  specification itself.

Estimated material and internal processing costs are always scaled by the exact physical
piece count (stock_qty via selling_uom.row_pieces) of the transaction row so revenue and
estimated cost share the same quantity basis. Estimated costs remain intentionally separate
from actual posted stock valuation.
"""
from __future__ import annotations

from typing import Dict, List, Optional

import frappe
from frappe import _
from frappe.query_builder import DocType
from frappe.utils import flt

from glass_factory.glass_factory.report.report_utils import (
	apply_company_permission_filter,
	apply_creation_date_filter,
	compute_spec_internal_processing_cost,
	margin_summary_card,
	pct,
	totals_summary,
)
from glass_factory.glass_factory.selling_uom import row_pieces


def execute(filters=None):
	from glass_factory.glass_factory.authorization import require_cost_access

	require_cost_access()
	filters = filters or {}
	columns = _columns()
	data = _data(filters)

	currencies = {r.get("currency") for r in data if r.get("currency") and "Mismatch" not in str(r.get("currency"))}
	has_mismatch = any("Mismatch" in str(r.get("currency") or "") for r in data)
	summary_currency = next(iter(currencies)) if len(currencies) == 1 and not has_mismatch else ""

	summary: List[Dict] = []
	if summary_currency or not has_mismatch:
		comparable_rows = [r for r in data if "Mismatch" not in str(r.get("currency") or "")]
		if len(currencies) <= 1:
			summary = totals_summary(
				comparable_rows,
				currency=summary_currency,
				field_map={
					"material_cost": "Total Material Cost",
					"processing_cost": "Total Processing Cost",
					"finished_cost": "Total Finished Cost",
					"selling_amount": "Total Selling Amount",
					"gross_profit": "Gross Profit",
				},
			)
			margin_card = margin_summary_card(comparable_rows, "margin_percent")
			if margin_card:
				summary.append(margin_card)

	return columns, data, None, None, summary


def _columns() -> List[Dict]:
	return [
		{"fieldname": "specification", "label": _("Specification"), "fieldtype": "Link",
		 "options": "Glass Product Specification", "width": 150},
		{"fieldname": "customer", "label": _("Customer"), "fieldtype": "Link",
		 "options": "Customer", "width": 130},
		{"fieldname": "company", "label": _("Company"), "fieldtype": "Link",
		 "options": "Company", "width": 110},
		{"fieldname": "qty_pieces", "label": _("Pieces"), "fieldtype": "Float", "width": 80},
		{"fieldname": "material_cost", "label": _("Material Cost"), "fieldtype": "Currency", "width": 110},
		{"fieldname": "processing_cost", "label": _("Processing Cost"), "fieldtype": "Currency", "width": 120},
		{"fieldname": "finished_cost", "label": _("Finished Cost"), "fieldtype": "Currency", "width": 110},
		{"fieldname": "selling_amount", "label": _("Selling Amount"), "fieldtype": "Currency", "width": 120},
		{"fieldname": "gross_profit", "label": _("Gross Profit"), "fieldtype": "Currency", "width": 110},
		{"fieldname": "margin_percent", "label": _("Margin %"), "fieldtype": "Percent", "width": 80},
		{"fieldname": "currency", "label": _("Currency"), "fieldtype": "Data", "width": 90},
		{"fieldname": "quotation", "label": _("Quotation"), "fieldtype": "Link",
		 "options": "Quotation", "width": 130},
		{"fieldname": "sales_order", "label": _("Sales Order"), "fieldtype": "Link",
		 "options": "Sales Order", "width": 130},
	]


def _data(filters: Dict) -> List[Dict]:
	Spec = DocType("Glass Product Specification")
	query = (
		frappe.qb.from_(Spec)
		.select(
			Spec.name,
			Spec.customer,
			Spec.company,
			Spec.currency,
			Spec.qty,
			Spec.raw_cost_per_finished_piece,
			Spec.rate_per_piece,
			Spec.amount,
			Spec.creation,
		)
		.where(Spec.docstatus < 2)
		.where(Spec.status != "Cancelled")
	)
	query = apply_company_permission_filter(query, Spec, filters.get("company"))
	if filters.get("customer"):
		query = query.where(Spec.customer == filters["customer"])
	query = apply_creation_date_filter(query, Spec, filters.get("from_date"), filters.get("to_date"))
	spec_rows = query.orderby(Spec.creation, order=frappe.qb.desc).run(as_dict=True)

	if not spec_rows:
		return []

	spec_names = [r["name"] for r in spec_rows]
	op_pricing = _operation_pricing_by_spec(spec_names)
	so_rows_by_spec = _so_rows_by_spec(spec_names)
	q_rows_by_spec = _quotation_rows_by_spec(spec_names)

	company_currency_cache: Dict[str, str] = {}
	out: List[Dict] = []
	for spec in spec_rows:
		spec_dict = {**spec, "operation_pricing": op_pricing.get(spec["name"], [])}
		unit_material = flt(spec.get("raw_cost_per_finished_piece"))
		unit_processing = compute_spec_internal_processing_cost(spec_dict)
		comp = spec.get("company") or ""
		if comp not in company_currency_cache:
			company_currency_cache[comp] = _company_currency(comp)
		company_currency = company_currency_cache[comp]

		so_rows = so_rows_by_spec.get(spec["name"], [])
		q_rows = q_rows_by_spec.get(spec["name"], [])

		if so_rows:
			for so_row in so_rows:
				linked_q = so_row.get("prevdoc_docname") or (q_rows[0].get("quotation") if q_rows else "")
				out.append(
					build_costing_row(
						spec=spec,
						unit_material=unit_material,
						unit_processing=unit_processing,
						so_row=so_row,
						quotation_row=None,
						linked_quotation=linked_q,
						company_currency=company_currency,
					)
				)
		elif q_rows:
			for q_row in q_rows:
				out.append(
					build_costing_row(
						spec=spec,
						unit_material=unit_material,
						unit_processing=unit_processing,
						so_row=None,
						quotation_row=q_row,
						linked_quotation=q_row.get("quotation") or "",
						company_currency=company_currency,
					)
				)
		else:
			out.append(
				build_costing_row(
					spec=spec,
					unit_material=unit_material,
					unit_processing=unit_processing,
					so_row=None,
					quotation_row=None,
					linked_quotation="",
					company_currency=company_currency,
				)
			)

	return out


def build_costing_row(
	*,
	spec: Dict,
	unit_material: float,
	unit_processing: float,
	so_row: Optional[Dict] = None,
	quotation_row: Optional[Dict] = None,
	linked_quotation: str = "",
	company_currency: str = "",
) -> Dict:
	"""Build one estimated costing & margin row on a consistent physical-piece quantity basis."""
	spec_currency = spec.get("currency") or company_currency or ""
	tx_row = so_row or quotation_row

	if tx_row:
		pieces = flt(row_pieces(tx_row), 6)
		if pieces <= 0:
			pieces = flt(tx_row.get("stock_qty") or tx_row.get("qty") or spec.get("qty") or 1, 6)
		tx_currency = tx_row.get("currency") or spec_currency
		raw_amount = _transaction_row_amount(tx_row)
		base_amount = flt(tx_row.get("base_amount"))
		selling_amount, display_currency, currency_mismatch = _reconcile_currency_amount(
			raw_amount=raw_amount,
			base_amount=base_amount,
			tx_currency=tx_currency,
			spec_currency=spec_currency,
			company_currency=company_currency,
		)
	else:
		pieces = flt(spec.get("qty") or 1, 6)
		selling_amount = flt(spec.get("amount")) or flt(flt(spec.get("rate_per_piece")) * pieces, 2)
		display_currency = spec_currency
		currency_mismatch = False

	material = flt(unit_material * pieces, 2)
	processing = flt(unit_processing * pieces, 2)
	finished = flt(material + processing, 2)

	if currency_mismatch:
		gross_profit = 0.0
		margin_percent = 0.0
	else:
		gross_profit = flt(selling_amount - finished, 2)
		margin_percent = pct(gross_profit, selling_amount) if selling_amount else 0.0

	customer = (
		(so_row or {}).get("customer")
		or (quotation_row or {}).get("party_name")
		or spec.get("customer")
		or ""
	)
	company = (
		(so_row or {}).get("company")
		or (quotation_row or {}).get("company")
		or spec.get("company")
		or ""
	)

	return {
		"specification": spec["name"],
		"customer": customer,
		"company": company,
		"qty_pieces": flt(pieces, 3),
		"material_cost": material,
		"processing_cost": processing,
		"finished_cost": finished,
		"selling_amount": flt(selling_amount, 2),
		"gross_profit": gross_profit,
		"margin_percent": margin_percent,
		"currency": display_currency,
		"quotation": linked_quotation or (quotation_row or {}).get("quotation") or "",
		"sales_order": (so_row or {}).get("sales_order") or "",
	}


def _transaction_row_amount(tx_row: Dict) -> float:
	amount = tx_row.get("amount")
	if amount is not None and flt(amount) != 0:
		return flt(amount, 2)
	rate = flt(tx_row.get("rate"))
	qty = flt(tx_row.get("qty"))
	return flt(rate * qty, 2)


def _reconcile_currency_amount(
	*,
	raw_amount: float,
	base_amount: float,
	tx_currency: str,
	spec_currency: str,
	company_currency: str,
) -> tuple[float, str, bool]:
	"""Return (selling_amount, display_currency, currency_mismatch)."""
	if not spec_currency or not tx_currency or tx_currency == spec_currency:
		return flt(raw_amount, 2), tx_currency or spec_currency, False

	if company_currency and spec_currency == company_currency and (base_amount > 0 or raw_amount == 0):
		return flt(base_amount, 2), spec_currency, False

	return flt(raw_amount, 2), f"{tx_currency} ≠ {spec_currency} (Mismatch)", True


def _resolve_selling(
	spec: Dict,
	so_row: Optional[Dict],
	quotation: str,
) -> tuple[float, str]:
	"""Backward-compatible helper: selling price from SO, Quotation, or spec — never stock valuation."""
	qty = flt(spec.get("qty")) or 1
	currency = spec.get("currency") or ""

	if so_row:
		amount = flt(so_row.get("amount"))
		if amount:
			return amount, so_row.get("currency") or currency
		rate = flt(so_row.get("rate"))
		if rate:
			return rate * flt(so_row.get("qty") or qty), so_row.get("currency") or currency

	if quotation:
		amount = _quotation_selling_amount(quotation, spec["name"], qty)
		if amount:
			return amount, currency

	amount = flt(spec.get("amount"))
	if amount:
		return amount, currency
	return flt(spec.get("rate_per_piece")) * qty, currency


def _quotation_selling_amount(quotation: str, spec_name: str, qty: float) -> float:
	qi = DocType("Quotation Item")
	row = (
		frappe.qb.from_(qi)
		.select(qi.amount, qi.rate, qi.qty)
		.where(qi.parent == quotation)
		.where(qi.gf_glass_specification == spec_name)
		.limit(1)
	).run(as_dict=True)
	if not row:
		return 0
	item = row[0]
	amount = flt(item.get("amount"))
	if amount:
		return amount
	return flt(item.get("rate")) * flt(item.get("qty") or qty)


def _so_rows_by_spec(spec_names: List[str]) -> Dict[str, List[Dict]]:
	if not spec_names:
		return {}
	soi = DocType("Sales Order Item")
	so = DocType("Sales Order")
	rows = (
		frappe.qb.from_(soi)
		.inner_join(so)
		.on(soi.parent == so.name)
		.select(
			soi.name,
			soi.gf_glass_specification.as_("spec_name"),
			soi.parent.as_("sales_order"),
			soi.qty,
			soi.stock_qty,
			soi.conversion_factor,
			soi.rate,
			soi.amount,
			soi.base_amount,
			soi.prevdoc_docname,
			so.customer,
			so.currency,
			so.company,
		)
		.where(soi.gf_glass_specification.isin(spec_names))
		.where(so.docstatus < 2)
		.where(so.status != "Cancelled")
		.orderby(so.creation, order=frappe.qb.desc)
		.orderby(soi.idx, order=frappe.qb.asc)
		.run(as_dict=True)
	)
	out: Dict[str, List[Dict]] = {}
	for r in rows:
		out.setdefault(r["spec_name"], []).append(r)
	return out


def _quotation_rows_by_spec(spec_names: List[str]) -> Dict[str, List[Dict]]:
	if not spec_names:
		return {}
	qi = DocType("Quotation Item")
	q = DocType("Quotation")
	rows = (
		frappe.qb.from_(qi)
		.inner_join(q)
		.on(qi.parent == q.name)
		.select(
			qi.name,
			qi.gf_glass_specification.as_("spec_name"),
			qi.parent.as_("quotation"),
			qi.qty,
			qi.stock_qty,
			qi.conversion_factor,
			qi.rate,
			qi.amount,
			qi.base_amount,
			q.party_name,
			q.currency,
			q.company,
		)
		.where(qi.gf_glass_specification.isin(spec_names))
		.where(q.docstatus < 2)
		.where(q.status != "Cancelled")
		.orderby(q.creation, order=frappe.qb.desc)
		.orderby(qi.idx, order=frappe.qb.asc)
		.run(as_dict=True)
	)
	out: Dict[str, List[Dict]] = {}
	for r in rows:
		out.setdefault(r["spec_name"], []).append(r)
	return out


def _operation_pricing_by_spec(spec_names: List[str]) -> Dict[str, List[Dict]]:
	if not spec_names:
		return {}
	child = DocType("Glass Spec Operation Pricing")
	parent = DocType("Glass Product Specification")
	rows = (
		frappe.qb.from_(child)
		.inner_join(parent)
		.on(child.parent == parent.name)
		.select(
			parent.name.as_("spec_name"),
			child.operation,
			child.pricing_basis,
			child.quantity,
			child.cost_rate,
			child.cost_amount,
		)
		.where(parent.name.isin(spec_names))
		.run(as_dict=True)
	)
	out: Dict[str, List[Dict]] = {}
	for r in rows:
		out.setdefault(r["spec_name"], []).append(r)
	return out


def _company_currency(company: Optional[str]) -> str:
	if not company:
		return ""
	return frappe.get_cached_value("Company", company, "default_currency") or ""

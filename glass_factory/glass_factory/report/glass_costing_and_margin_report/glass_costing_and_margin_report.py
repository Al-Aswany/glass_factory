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
from frappe.utils import cint, flt

from glass_factory.glass_factory.cutting_area import item_area_from_code_or_doc
from glass_factory.glass_factory.report.report_utils import (
	apply_company_permission_filter,
	apply_creation_date_filter,
	apply_document_status_filter,
	compute_spec_internal_processing_cost,
	document_status_label,
	effective_spec_unit_material_cost,
	fetch_spec_operation_pricing_by_spec,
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
		{"fieldname": "document_status", "label": _("Document Status"), "fieldtype": "Data", "width": 115},
		{"fieldname": "customer", "label": _("Customer"), "fieldtype": "Link",
		 "options": "Customer", "width": 130},
		{"fieldname": "company", "label": _("Company"), "fieldtype": "Link",
		 "options": "Company", "width": 110},
		{"fieldname": "qty_pieces", "label": _("Pieces"), "fieldtype": "Float", "width": 80},
		{"fieldname": "material_cost", "label": _("Estimated Material Cost"), "fieldtype": "Currency", "width": 130},
		{"fieldname": "processing_cost", "label": _("Estimated Processing Cost"), "fieldtype": "Currency", "width": 140},
		{"fieldname": "finished_cost", "label": _("Estimated Finished Cost"), "fieldtype": "Currency", "width": 135},
		{"fieldname": "selling_amount", "label": _("Selling Amount"), "fieldtype": "Currency", "width": 120},
		{"fieldname": "gross_profit", "label": _("Estimated Gross Profit"), "fieldtype": "Currency", "width": 135},
		{"fieldname": "margin_percent", "label": _("Estimated Margin %"), "fieldtype": "Percent", "width": 115},
		{"fieldname": "actual_material_cost", "label": _("Actual Material Cost"), "fieldtype": "Currency", "width": 130},
		{"fieldname": "actual_processing_cost", "label": _("Actual Processing Cost"), "fieldtype": "Currency", "width": 135},
		{"fieldname": "actual_finished_cost", "label": _("Actual Finished Cost"), "fieldtype": "Currency", "width": 130},
		{"fieldname": "allocated_scrap_cost", "label": _("Allocated Scrap Cost"), "fieldtype": "Currency", "width": 130},
		{"fieldname": "cost_variance", "label": _("Variance"), "fieldtype": "Currency", "width": 110},
		{"fieldname": "cost_variance_percent", "label": _("Variance %"), "fieldtype": "Percent", "width": 95},
		{"fieldname": "actual_gross_profit", "label": _("Actual Gross Profit"), "fieldtype": "Currency", "width": 130},
		{"fieldname": "actual_margin_percent", "label": _("Actual Margin %"), "fieldtype": "Percent", "width": 105},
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
			Spec.waste_percent,
			Spec.adjusted_material_cost_per_piece,
			Spec.processing_cost_per_piece,
			Spec.rate_per_piece,
			Spec.amount,
			Spec.docstatus,
			Spec.status,
			Spec.creation,
		)
	)
	query = apply_document_status_filter(query, Spec, filters.get("document_status"))
	query = apply_company_permission_filter(query, Spec, filters.get("company"))
	if filters.get("customer"):
		query = query.where(Spec.customer == filters["customer"])
	query = apply_creation_date_filter(query, Spec, filters.get("from_date"), filters.get("to_date"))
	spec_rows = query.orderby(Spec.creation, order=frappe.qb.desc).run(as_dict=True)

	if not spec_rows:
		return []

	spec_names = [r["name"] for r in spec_rows]
	op_pricing = fetch_spec_operation_pricing_by_spec(spec_names)
	so_rows_by_spec = _so_rows_by_spec(spec_names)
	q_rows_by_spec = _quotation_rows_by_spec(spec_names)

	# Batch-fetch actual manufacturing, allocated scrap, and invoiced profit strictly by so_detail.
	all_so_details = [r["name"] for rows in so_rows_by_spec.values() for r in rows if r.get("name")]
	repack2_by_soi = _repack2_actuals_by_so_detail(all_so_details)
	scrap_by_soi = _allocated_scrap_by_so_detail(all_so_details)
	company_currency_cache: Dict[str, str] = {}
	for s in spec_rows:
		comp = s.get("company") or ""
		if comp not in company_currency_cache:
			company_currency_cache[comp] = _company_currency(comp)
	invoice_by_soi = _invoiced_profit_by_so_detail(all_so_details)

	out: List[Dict] = []
	for spec in spec_rows:
		spec_dict = {**spec, "operation_pricing": op_pricing.get(spec["name"], [])}
		unit_material = effective_spec_unit_material_cost(spec_dict)
		unit_processing = compute_spec_internal_processing_cost(spec_dict)
		comp = spec.get("company") or ""
		company_currency = company_currency_cache.get(comp, "")

		so_rows = so_rows_by_spec.get(spec["name"], [])
		q_rows = q_rows_by_spec.get(spec["name"], [])

		if so_rows:
			for so_row in so_rows:
				soi = so_row.get("name") or ""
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
						repack2_actual=repack2_by_soi.get(soi),
						allocated_scrap=scrap_by_soi.get(soi),
						invoice_actual=invoice_by_soi.get(soi),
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
	repack2_actual: Optional[Dict] = None,
	allocated_scrap: Optional[float] = None,
	invoice_actual: Optional[Dict] = None,
) -> Dict:
	"""Build one estimated vs actual costing & margin row on a consistent physical-piece basis."""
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

	# Actuals from submitted Repack #2 finished outputs (strictly by so_detail).
	same_currency = (not currency_mismatch) and (
		not display_currency or not company_currency or display_currency == company_currency
	)
	actual_material = actual_processing = actual_finished = None
	cost_variance = cost_variance_percent = None
	if repack2_actual and flt(repack2_actual.get("produced_qty")) > 0:
		produced_qty = flt(repack2_actual["produced_qty"], 6)
		actual_material = flt(repack2_actual.get("actual_material_cost"), 2)
		actual_processing = flt(repack2_actual.get("actual_processing_cost"), 2)
		actual_finished = flt(repack2_actual.get("actual_finished_cost"), 2)
		if same_currency:
			est_for_produced = flt((unit_material + unit_processing) * produced_qty, 2)
			cost_variance = flt(actual_finished - est_for_produced, 2)
			cost_variance_percent = pct(cost_variance, est_for_produced) if est_for_produced else None

	# Actual Gross Profit from submitted Sales Invoice net sales minus outgoing stock COGS.
	# Leave blank whenever any invoice row lacks unambiguous outgoing stock cost (e.g., advance invoice).
	actual_gross_profit = actual_margin_percent = None
	if (
		same_currency
		and invoice_actual
		and invoice_actual.get("has_invoice")
		and invoice_actual.get("has_cogs")
		and not invoice_actual.get("has_unmatched_cogs")
	):
		net_sales = flt(invoice_actual.get("net_sales"), 2)
		cogs = flt(invoice_actual.get("cogs"), 2)
		actual_gross_profit = flt(net_sales - cogs, 2)
		actual_margin_percent = pct(actual_gross_profit, net_sales) if net_sales else 0.0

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
		"document_status": document_status_label(spec.get("docstatus")) if spec.get("docstatus") is not None else "",
		"customer": customer,
		"company": company,
		"qty_pieces": flt(pieces, 3),
		"material_cost": material,
		"processing_cost": processing,
		"finished_cost": finished,
		"selling_amount": flt(selling_amount, 2),
		"gross_profit": gross_profit,
		"margin_percent": margin_percent,
		"actual_material_cost": actual_material,
		"actual_processing_cost": actual_processing,
		"actual_finished_cost": actual_finished,
		"allocated_scrap_cost": flt(allocated_scrap, 2) if allocated_scrap is not None else None,
		"cost_variance": cost_variance,
		"cost_variance_percent": cost_variance_percent,
		"actual_gross_profit": actual_gross_profit,
		"actual_margin_percent": actual_margin_percent,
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
	return fetch_spec_operation_pricing_by_spec(spec_names)


def _repack2_actuals_by_so_detail(so_detail_names: List[str]) -> Dict[str, Dict[str, float]]:
	"""Aggregate submitted Repack #2 finished outputs strictly by gf_sales_order_item (never item_code)."""
	if not so_detail_names:
		return {}
	se = DocType("Stock Entry")
	sed = DocType("Stock Entry Detail")
	rows = (
		frappe.qb.from_(sed)
		.inner_join(se)
		.on(sed.parent == se.name)
		.select(
			sed.gf_sales_order_item.as_("so_detail"),
			sed.transfer_qty,
			sed.qty,
			sed.basic_amount,
			sed.additional_cost,
			sed.amount,
		)
		.where(se.docstatus == 1)
		.where(se.gf_created_by_glass_factory == 1)
		.where(se.gf_glass_stock_flow == "Cut WIP to Final")
		.where(sed.t_warehouse.isnotnull())
		.where(sed.t_warehouse != "")
		.where(sed.gf_sales_order_item.isin(so_detail_names))
		.run(as_dict=True)
	)
	out: Dict[str, Dict[str, float]] = {}
	for r in rows:
		key = r["so_detail"]
		bucket = out.setdefault(
			key,
			{
				"produced_qty": 0.0,
				"actual_material_cost": 0.0,
				"actual_processing_cost": 0.0,
				"actual_finished_cost": 0.0,
			},
		)
		bucket["produced_qty"] += flt(r.get("transfer_qty") or r.get("qty"))
		bucket["actual_material_cost"] += flt(r.get("basic_amount"))
		bucket["actual_processing_cost"] += flt(r.get("additional_cost"))
		bucket["actual_finished_cost"] += flt(r.get("amount"))
	return out


def _allocated_scrap_by_so_detail(so_detail_names: List[str]) -> Dict[str, float]:
	"""Compute informational absorbed cutting loss per so_detail from submitted Repack #1.

	Formula per Repack #1 entry:
	    source_rate_per_m2 = sum(outgoing basic_amount) / sum(outgoing area_m2)
	    allocated_scrap(row) = row.basic_amount - (row_area_m2 * source_rate_per_m2)
	"""
	if not so_detail_names:
		return {}
	se = DocType("Stock Entry")
	sed = DocType("Stock Entry Detail")
	se_names = (
		frappe.qb.from_(sed)
		.inner_join(se)
		.on(sed.parent == se.name)
		.select(se.name)
		.distinct()
		.where(se.docstatus == 1)
		.where(se.gf_created_by_glass_factory == 1)
		.where(se.gf_glass_stock_flow == "Raw to Cut WIP")
		.where(sed.gf_source_item_role == "Cut WIP")
		.where(sed.t_warehouse.isnotnull())
		.where(sed.t_warehouse != "")
		.where(sed.gf_sales_order_item.isin(so_detail_names))
		.run(pluck=True)
	)
	if not se_names:
		return {}

	all_rows = (
		frappe.qb.from_(sed)
		.select(
			sed.parent,
			sed.item_code,
			sed.s_warehouse,
			sed.t_warehouse,
			sed.transfer_qty,
			sed.qty,
			sed.basic_amount,
			sed.gf_source_item_role,
			sed.gf_sales_order_item,
		)
		.where(sed.parent.isin(se_names))
		.run(as_dict=True)
	)
	rows_by_se: Dict[str, List[Dict]] = {}
	for r in all_rows:
		rows_by_se.setdefault(r["parent"], []).append(r)

	area_cache: Dict[str, float] = {}
	target_set = set(so_detail_names)
	out: Dict[str, float] = {}

	for _se_name, se_rows in rows_by_se.items():
		out_area = 0.0
		out_value = 0.0
		for r in se_rows:
			if r.get("s_warehouse") and not r.get("t_warehouse"):
				unit_area = item_area_from_code_or_doc(r.get("item_code"), area_cache)
				qty = flt(r.get("transfer_qty") or r.get("qty"))
				out_area += unit_area * qty
				out_value += flt(r.get("basic_amount"))
		if out_area <= 0 or out_value <= 0:
			continue
		source_rate_per_m2 = out_value / out_area

		for r in se_rows:
			soi = r.get("gf_sales_order_item") or ""
			if (
				soi in target_set
				and r.get("t_warehouse")
				and not r.get("s_warehouse")
				and r.get("gf_source_item_role") == "Cut WIP"
			):
				good_area = item_area_from_code_or_doc(r.get("item_code"), area_cache) * flt(
					r.get("transfer_qty") or r.get("qty")
				)
				nominal = good_area * source_rate_per_m2
				out[soi] = flt(out.get(soi, 0.0) + (flt(r.get("basic_amount")) - nominal), 2)
	return out


def _signed_stock_qty(row: Dict) -> float:
	stock_qty = flt(row.get("stock_qty"))
	if stock_qty != 0:
		return stock_qty
	qty = flt(row.get("qty"))
	cf = flt(row.get("conversion_factor"))
	if cf > 0:
		return qty * cf
	return qty


def _invoiced_profit_by_so_detail(so_detail_names: List[str]) -> Dict[str, Dict]:
	"""Aggregate submitted Sales Invoice net sales and matching outgoing stock COGS by so_detail."""
	if not so_detail_names:
		return {}
	si = DocType("Sales Invoice")
	sii = DocType("Sales Invoice Item")
	has_sii_ref = frappe.get_meta("Sales Invoice Item").has_field("sales_invoice_item")
	fields = [
		sii.name,
		sii.parent.as_("sales_invoice"),
		sii.so_detail,
		sii.dn_detail,
		sii.stock_qty,
		sii.qty,
		sii.conversion_factor,
		sii.net_amount,
		sii.base_net_amount,
		si.update_stock,
		si.is_return,
		si.currency,
		si.company,
	]
	if has_sii_ref:
		fields.append(sii.sales_invoice_item)
	inv_rows = (
		frappe.qb.from_(sii)
		.inner_join(si)
		.on(sii.parent == si.name)
		.select(*fields)
		.where(si.docstatus == 1)
		.where(sii.so_detail.isin(so_detail_names))
		.run(as_dict=True)
	)
	if not inv_rows:
		return {}

	# Include return Credit Note lines whose so_detail was cleared, matched strictly via sales_invoice_item.
	if has_sii_ref:
		orig_map = {
			r["name"]: (r["so_detail"], r.get("dn_detail"))
			for r in inv_rows
			if not cint(r.get("is_return"))
		}
		if orig_map:
			seen_names = {r["name"] for r in inv_rows}
			ret_rows = (
				frappe.qb.from_(sii)
				.inner_join(si)
				.on(sii.parent == si.name)
				.select(*fields)
				.where(si.docstatus == 1)
				.where(si.is_return == 1)
				.where((sii.so_detail.isnull()) | (sii.so_detail == ""))
				.where(sii.sales_invoice_item.isin(list(orig_map.keys())))
				.run(as_dict=True)
			)
			for rr in ret_rows:
				if rr["name"] in seen_names:
					continue
				orig_soi, orig_dnd = orig_map[rr["sales_invoice_item"]]
				rr["so_detail"] = orig_soi
				if not rr.get("dn_detail") and orig_dnd:
					rr["dn_detail"] = orig_dnd
				inv_rows.append(rr)
				seen_names.add(rr["name"])

	dn_details = list({r["dn_detail"] for r in inv_rows if r.get("dn_detail")})
	dn_unit_cost: Dict[str, float] = {}
	if dn_details:
		sle = DocType("Stock Ledger Entry")
		dn_sles = (
			frappe.qb.from_(sle)
			.select(sle.voucher_detail_no, sle.actual_qty, sle.stock_value_difference)
			.where(sle.voucher_type == "Delivery Note")
			.where(sle.is_cancelled == 0)
			.where(sle.voucher_detail_no.isin(dn_details))
			.run(as_dict=True)
		)
		agg: Dict[str, list[float]] = {}
		for s in dn_sles:
			k = s["voucher_detail_no"]
			pair = agg.setdefault(k, [0.0, 0.0])
			pair[0] += abs(flt(s.get("stock_value_difference")))
			pair[1] += abs(flt(s.get("actual_qty")))
		for k, (abs_val, abs_qty) in agg.items():
			if abs_qty > 0:
				dn_unit_cost[k] = abs_val / abs_qty

	stock_si_items = [r["name"] for r in inv_rows if cint(r.get("update_stock")) and not r.get("dn_detail")]
	si_sle_cogs: Dict[str, float] = {}
	if stock_si_items:
		sle = DocType("Stock Ledger Entry")
		si_sles = (
			frappe.qb.from_(sle)
			.select(sle.voucher_detail_no, sle.stock_value_difference)
			.where(sle.voucher_type == "Sales Invoice")
			.where(sle.is_cancelled == 0)
			.where(sle.voucher_detail_no.isin(stock_si_items))
			.run(as_dict=True)
		)
		for s in si_sles:
			k = s["voucher_detail_no"]
			si_sle_cogs[k] = si_sle_cogs.get(k, 0.0) + (-flt(s.get("stock_value_difference")))

	# Fallback for invoices billed directly from SO without dn_detail link: weighted avg DN unit cost by so_detail,
	# strictly capped so advance invoices exceeding net delivered qty never get estimated COGS.
	needs_so_fallback = list(
		{
			r["so_detail"]
			for r in inv_rows
			if (not r.get("dn_detail") or r["dn_detail"] not in dn_unit_cost)
			and r["name"] not in si_sle_cogs
		}
	)
	so_unit_cost: Dict[str, float] = {}
	so_delivered_qty: Dict[str, float] = {}
	if needs_so_fallback:
		dn = DocType("Delivery Note")
		dni = DocType("Delivery Note Item")
		sle = DocType("Stock Ledger Entry")
		dn_rows = (
			frappe.qb.from_(dni)
			.inner_join(dn)
			.on(dni.parent == dn.name)
			.inner_join(sle)
			.on((sle.voucher_type == "Delivery Note") & (sle.voucher_detail_no == dni.name) & (sle.is_cancelled == 0))
			.select(dni.so_detail, sle.actual_qty, sle.stock_value_difference)
			.where(dn.docstatus == 1)
			.where(dni.so_detail.isin(needs_so_fallback))
			.run(as_dict=True)
		)
		agg_so: Dict[str, list[float]] = {}
		for d in dn_rows:
			k = d["so_detail"]
			pair = agg_so.setdefault(k, [0.0, 0.0])
			pair[0] += -flt(d.get("stock_value_difference"))
			pair[1] += -flt(d.get("actual_qty"))
		for k, (val, qty) in agg_so.items():
			so_delivered_qty[k] = qty
			if qty > 0:
				so_unit_cost[k] = val / qty

	net_invoiced_qty_by_so: Dict[str, float] = {}
	for r in inv_rows:
		soi = r["so_detail"]
		net_invoiced_qty_by_so[soi] = net_invoiced_qty_by_so.get(soi, 0.0) + _signed_stock_qty(r)

	out: Dict[str, Dict] = {}
	for r in inv_rows:
		soi = r["so_detail"]
		bucket = out.setdefault(
			soi,
			{"has_invoice": True, "has_cogs": False, "has_unmatched_cogs": False, "net_sales": 0.0, "cogs": 0.0},
		)
		bucket["net_sales"] += (
			flt(r.get("base_net_amount"))
			if flt(r.get("base_net_amount")) or flt(r.get("net_amount")) == 0
			else flt(r.get("net_amount"))
		)
		signed_stock_qty = _signed_stock_qty(r)

		if r.get("dn_detail") and r["dn_detail"] in dn_unit_cost:
			bucket["cogs"] += dn_unit_cost[r["dn_detail"]] * signed_stock_qty
			bucket["has_cogs"] = True
		elif r["name"] in si_sle_cogs:
			bucket["cogs"] += si_sle_cogs[r["name"]]
			bucket["has_cogs"] = True
		elif (
			soi in so_unit_cost
			and so_delivered_qty.get(soi, 0.0) > 0
			and abs(net_invoiced_qty_by_so.get(soi, 0.0)) <= abs(so_delivered_qty[soi]) + 1e-4
		):
			bucket["cogs"] += so_unit_cost[soi] * signed_stock_qty
			bucket["has_cogs"] = True
		else:
			bucket["has_unmatched_cogs"] = True
	return out


def _company_currency(company: Optional[str]) -> str:
	if not company:
		return ""
	return frappe.get_cached_value("Company", company, "default_currency") or ""

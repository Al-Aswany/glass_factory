"""Shared helpers for Glass Factory script reports."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import frappe
from frappe import _
from frappe.query_builder import DocType
from frappe.utils import cint, flt, getdate

from glass_factory.glass_factory.spec_pricing import get_operation_cost_rate

PRODUCTION_STAGES = (
	"Spec Created",
	"Quoted",
	"Sales Order Created",
	"Planned",
	"Cutting Pending",
	"Execution In Progress",
	"Execution Confirmed — Awaiting Repack",
	"Cutting Submitted — Awaiting Repack",
	"Cutting Repack Draft",
	"Cutting Repack Cancelled",
	"Total Material Loss — Awaiting Finance",
	"Cutting Posted — Remnants Only",
	"Cutting Posted — No Usable Output",
	"Cutting Job Cancelled",
	"Cut WIP",
	"Processing Pending",
	"Partially Processed",
	"Processed",
	"Finished Goods",
	"Delivered",
)


def default_company() -> str:
	return frappe.defaults.get_user_default("Company") or frappe.db.get_single_value(
		"Global Defaults", "default_company"
	)


def apply_creation_date_filter(query, doctype_table, from_date: Optional[str], to_date: Optional[str]):
	"""Restrict a frappe.qb query by creation date (inclusive)."""
	if from_date:
		query = query.where(doctype_table.creation >= getdate(from_date))
	if to_date:
		query = query.where(doctype_table.creation <= f"{getdate(to_date)} 23:59:59")
	return query


def get_permitted_companies() -> Optional[List[str]]:
	"""Return explicitly restricted companies from User Permissions, or None if unrestricted."""
	if frappe.session.user == "Administrator":
		return None
	rows = frappe.get_all(
		"User Permission",
		filters={"user": frappe.session.user, "allow": "Company"},
		pluck="for_value",
	)
	if not rows:
		return None
	return sorted(set(rows))


def apply_company_permission_filter(query, doctype_table, requested_company: Optional[str] = None):
	"""Enforce Company User Permission restrictions inside script report queries."""
	permitted = get_permitted_companies()
	if requested_company:
		if permitted is not None and requested_company not in permitted:
			frappe.throw(
				_("You do not have permission to view report data for company {0}.").format(
					requested_company
				),
				frappe.PermissionError,
			)
		return query.where(doctype_table.company == requested_company)
	if permitted is not None:
		return query.where(doctype_table.company.isin(permitted))
	return query


def apply_document_status_filter(query, doctype_table, document_status: Optional[str] = None):
	"""Filter Glass Product Specifications by Document Status, always excluding Cancelled.

	- Default (blank / 'Submitted'): docstatus == 1
	- 'Draft': docstatus == 0
	- 'All': docstatus in (0, 1)
	"""
	choice = (document_status or "Submitted").strip()
	query = query.where(doctype_table.docstatus < 2).where(doctype_table.status != "Cancelled")
	if choice == "Draft":
		return query.where(doctype_table.docstatus == 0)
	if choice == "All":
		return query.where(doctype_table.docstatus.isin([0, 1]))
	return query.where(doctype_table.docstatus == 1)


def document_status_label(docstatus: int) -> str:
	ds = cint(docstatus)
	if ds == 1:
		return "Submitted"
	if ds == 0:
		return "Draft"
	return "Cancelled"


def operations_summary_from_spec(spec: Dict[str, Any]) -> str:
	"""Compact operations label from spec boolean/count fields."""
	parts: List[str] = []
	for label, field in (
		("Polish", "polish"),
		("Bevel", "bevel"),
		("Temper", "temper"),
		("Sandblast", "sandblast"),
		("Laminate", "laminate"),
	):
		if cint(spec.get(field)):
			parts.append(label)
	for label, field in (
		("Hole", "hole_count"),
		("Sp.Hole", "special_hole_count"),
		("Slot", "slot_count"),
		("Sp.Slot", "special_slot_count"),
	):
		count = cint(spec.get(field))
		if count:
			parts.append(f"{label}×{count}")
	return ", ".join(parts) if parts else "—"


def fetch_spec_operation_pricing_by_spec(spec_names: List[str]) -> Dict[str, List[Dict]]:
	"""Batch-fetch operation pricing snapshot rows for many specs in one query (no N+1)."""
	if not spec_names:
		return {}
	child = DocType("Glass Spec Operation Pricing")
	parent = DocType("Glass Product Specification")
	has_cost_rate_set = frappe.get_meta("Glass Spec Operation Pricing").has_field("cost_rate_set")
	fields = [
		parent.name.as_("spec_name"),
		child.operation,
		child.pricing_basis,
		child.quantity,
		child.rate,
		child.amount,
		child.cost_rate,
		child.cost_amount,
	]
	if has_cost_rate_set:
		fields.append(child.cost_rate_set)
	rows = (
		frappe.qb.from_(child)
		.inner_join(parent)
		.on(child.parent == parent.name)
		.select(*fields)
		.where(parent.name.isin(spec_names))
		.run(as_dict=True)
	)
	out: Dict[str, List[Dict]] = {}
	for r in rows:
		out.setdefault(r["spec_name"], []).append(r)
	return out


def resolve_operation_row_internal_cost(
	row: Dict[str, Any],
	*,
	currency: str = "",
	docstatus: int = 0,
	settings=None,
	fallback_rate_fn=None,
) -> tuple[float, float, str]:
	"""Resolve (cost_rate, cost_amount, source) for a spec operation pricing row.

	Snapshot-first rules:
	1. Stored positive cost_amount / cost_rate always wins (selling overrides never touch it).
	2. Explicitly configured zero cost (cost_rate_set == 1) returns (0.0, 0.0, "Zero Configured")
	   and NEVER falls back to live Glass Factory Settings.
	3. Submitted historical specs (docstatus == 1) with zero/missing snapshot NEVER silently
	   substitute current Glass Factory Settings — they return (0.0, 0.0, "Missing").
	4. Synthetic in-memory dicts that omit both cost_rate and cost_amount keys (unit tests)
	   fall back to fallback_rate_fn / get_operation_cost_rate.
	5. Draft rows carrying explicit cost_rate=0 and cost_amount=0 with cost_rate_set=0 return
	   (0.0, 0.0, "Missing").
	"""
	qty = flt(row.get("quantity"))
	has_cost_amount = "cost_amount" in row and row.get("cost_amount") is not None
	has_cost_rate = "cost_rate" in row and row.get("cost_rate") is not None

	stored_amount = flt(row.get("cost_amount")) if has_cost_amount else 0.0
	stored_rate = flt(row.get("cost_rate")) if has_cost_rate else 0.0

	if has_cost_amount and stored_amount > 0:
		rate = stored_rate if stored_rate > 0 else (flt(stored_amount / qty, 6) if qty else 0.0)
		return rate, flt(stored_amount, 2), "Snapshot"

	if has_cost_rate and stored_rate > 0:
		return stored_rate, flt(stored_rate * qty, 2), "Snapshot"

	if cint(row.get("cost_rate_set")) == 1:
		return 0.0, 0.0, "Zero Configured"

	if cint(docstatus) == 1:
		return 0.0, 0.0, "Missing"

	if not has_cost_rate and not has_cost_amount:
		fn = fallback_rate_fn or get_operation_cost_rate
		if fn is get_operation_cost_rate and settings is not None:
			rate = flt(fn(row.get("operation"), currency, row.get("pricing_basis"), settings=settings))
		else:
			rate = flt(fn(row.get("operation"), currency, row.get("pricing_basis")))
		return rate, flt(rate * qty, 2), "Settings Fallback"

	return 0.0, 0.0, "Missing"


def effective_spec_unit_material_cost(spec: Dict[str, Any]) -> float:
	"""Return saved waste-adjusted material cost / piece for reports (never alters historical specs)."""
	adjusted = flt(spec.get("adjusted_material_cost_per_piece"))
	if adjusted > 0:
		return adjusted
	raw = flt(spec.get("raw_cost_per_finished_piece"))
	waste = flt(spec.get("waste_percent"))
	if raw > 0 and 0 < waste < 100:
		return flt(raw / (1.0 - waste / 100.0), 6)
	return raw


def compute_spec_internal_processing_cost(spec: Dict[str, Any], *, settings=None) -> float:
	"""Internal processing cost per piece from operation snapshot (never selling rates).

	For historical specifications missing operation_pricing child rows, fall back to the
	saved parent processing_cost_per_piece — never reconstruct from live Settings.
	"""
	op_rows = spec.get("operation_pricing") or []
	if not op_rows:
		return flt(spec.get("processing_cost_per_piece"), 2)

	currency = spec.get("currency") or frappe.get_cached_value(
		"Company", spec.get("company"), "default_currency"
	) or "USD"
	docstatus = cint(spec.get("docstatus"))
	total = 0.0
	for row in op_rows:
		_cost_rate, cost_amount, _source = resolve_operation_row_internal_cost(
			row,
			currency=currency,
			docstatus=docstatus,
			settings=settings,
		)
		total += cost_amount
	return flt(total, 2)


def compute_spec_estimated_costing(
	spec: Dict[str, Any],
	*,
	qty: float | None = None,
	selling_amount: float | None = None,
	settings=None,
) -> Dict[str, float]:
	"""Unified snapshot-first estimated costing calculation for specification reports."""
	pieces = flt(qty) if qty is not None else (flt(spec.get("qty")) or 1.0)
	unit_material = effective_spec_unit_material_cost(spec)
	unit_processing = compute_spec_internal_processing_cost(spec, settings=settings)
	material_cost = flt(unit_material * pieces, 2)
	processing_cost = flt(unit_processing * pieces, 2)
	total_cost = flt(material_cost + processing_cost, 2)
	if selling_amount is None:
		selling_per_piece = flt(spec.get("rate_per_piece"))
		selling_total = flt(spec.get("amount")) or flt(selling_per_piece * pieces, 2)
	else:
		selling_total = flt(selling_amount, 2)
	gross_profit = flt(selling_total - total_cost, 2)
	margin_percent = pct(gross_profit, selling_total) if selling_total else 0.0
	return {
		"unit_material": unit_material,
		"unit_processing": unit_processing,
		"material_cost": material_cost,
		"processing_cost": processing_cost,
		"total_cost": total_cost,
		"selling_amount": flt(selling_total, 2),
		"gross_profit": gross_profit,
		"margin_percent": margin_percent,
	}


def derive_production_stage(
	*,
	quotation: str = "",
	sales_order: str = "",
	qty_ordered: float = 0,
	cut_qty: float = 0,
	processed_qty: float = 0,
	delivered_qty: float = 0,
	cutting_job_status: str = "",
	processing_job_status: str = "",
	has_cutting_job: bool = False,
	has_processing_job: bool = False,
	accepted_qty: float | None = None,
	posted_cut_wip_qty: float | None = None,
	ready_for_processing_qty: float | None = None,
	has_confirmed_execution: bool = False,
	has_submitted_cutting_job: bool = False,
	has_submitted_cutting_repack: bool = False,
	has_draft_cutting_repack: bool = False,
	has_cancelled_cutting_repack: bool = False,
	posted_remnant_qty: float = 0.0,
	has_total_material_loss: bool = False,
	has_execution_in_progress: bool = False,
	has_cancelled_cutting_job: bool = False,
	use_detailed_stages: bool = False,
) -> str:
	"""Return the most advanced production stage for an order/spec line.

	When ``use_detailed_stages=True``, separates confirmed physical acceptance from
	submitted Repack #1 existence, positive Cut WIP receipts, remnant-only postings,
	total material loss, draft/cancelled repacks, cancelled cutting jobs, and partial
	vs. complete processing.
	"""
	ordered = flt(qty_ordered)
	delivered = flt(delivered_qty)
	processed = flt(processed_qty)
	posted_wip = flt(posted_cut_wip_qty) if posted_cut_wip_qty is not None else flt(cut_qty)
	posted_rem = flt(posted_remnant_qty)

	if ordered > 0 and delivered >= ordered:
		return "Delivered"

	if use_detailed_stages:
		if processed > 0:
			if ordered > 0 and processed >= ordered:
				return "Processed"
			return "Partially Processed"
		if (
			has_processing_job
			and processing_job_status not in ("", "Draft", "Cancelled")
			and posted_wip > 0
		):
			return "Processing Pending"
		if posted_wip > 0 or (
			posted_cut_wip_qty is None
			and not has_submitted_cutting_repack
			and cutting_job_status in (
				"Cut Stock Posted",
				"Processing Started",
				"Completed",
			)
		):
			return "Cut WIP"
		# Active confirmed/submitted accepted pieces still awaiting Repack #1
		if accepted_qty is not None and flt(accepted_qty) > posted_wip + 1e-6:
			if has_draft_cutting_repack:
				return "Cutting Repack Draft"
			if has_cancelled_cutting_repack and has_submitted_cutting_job:
				return "Cutting Repack Cancelled"
			if has_submitted_cutting_job:
				return "Cutting Submitted — Awaiting Repack"
			if has_confirmed_execution:
				return "Execution Confirmed — Awaiting Repack"
		if has_submitted_cutting_repack and posted_rem > 0:
			return "Cutting Posted — Remnants Only"
		if has_submitted_cutting_repack:
			return "Cutting Posted — No Usable Output"
		if has_draft_cutting_repack:
			return "Cutting Repack Draft"
		if has_cancelled_cutting_repack and has_submitted_cutting_job:
			return "Cutting Repack Cancelled"
		if has_total_material_loss:
			return "Total Material Loss — Awaiting Finance"
		if has_submitted_cutting_job:
			return "Cutting Submitted — Awaiting Repack"
		if has_confirmed_execution:
			return "Execution Confirmed — Awaiting Repack"
		if has_execution_in_progress:
			return "Execution In Progress"
		if has_cutting_job:
			return "Planned"
		if has_cancelled_cutting_job and sales_order:
			return "Cutting Job Cancelled"
		if sales_order:
			return "Sales Order Created"
		if quotation:
			return "Quoted"
		return "Spec Created"

	if processed > 0:
		return "Finished Goods"
	if has_processing_job and processing_job_status not in ("", "Draft", "Cancelled") and (
		posted_wip > 0 or (posted_cut_wip_qty is None and not has_submitted_cutting_repack)
	):
		return "Processing Pending"
	if has_submitted_cutting_repack and posted_wip <= 0 and posted_rem > 0:
		return "Cutting Posted — Remnants Only"
	if posted_wip > 0 or (
		posted_cut_wip_qty is None
		and not has_submitted_cutting_repack
		and cutting_job_status in (
			"Cut Stock Posted",
			"Processing Started",
			"Completed",
		)
	):
		return "Cut WIP"
	if has_cutting_job:
		return "Cutting Pending"
	if has_cancelled_cutting_job and sales_order:
		return "Cutting Job Cancelled"
	if sales_order:
		return "Sales Order Created"
	if quotation:
		return "Quoted"
	return "Spec Created"


def pct(numerator: float, denominator: float) -> float:
	if not denominator:
		return 0.0
	return flt(numerator / denominator * 100, 2)


def totals_summary(
	rows: List[Dict],
	*,
	currency: str = "",
	field_map: Optional[Dict[str, str]] = None,
) -> List[Dict]:
	"""Build report_summary cards from numeric row fields."""
	if not rows:
		return []
	field_map = field_map or {}
	cards: List[Dict] = []
	for field, label in field_map.items():
		total = sum(flt(r.get(field)) for r in rows)
		cards.append(
			{
				"label": _(label),
				"value": f"{total:,.2f} {currency}".strip(),
				"indicator": "Blue",
				"datatype": "Data",
			}
		)
	return cards


def margin_summary_card(rows: List[Dict], margin_field: str = "margin_percent") -> Optional[Dict]:
	if not rows:
		return None
	avg = sum(flt(r.get(margin_field)) for r in rows) / len(rows)
	return {
		"label": _("Average Margin %"),
		"value": f"{avg:.2f}%",
		"indicator": "Green",
		"datatype": "Data",
	}


def fetch_linked_quotation(spec_name: str) -> str:
	"""Return the most recent Quotation linked to a glass spec."""
	if not spec_name:
		return ""
	qi = DocType("Quotation Item")
	q = DocType("Quotation")
	row = (
		frappe.qb.from_(qi)
		.inner_join(q)
		.on(qi.parent == q.name)
		.select(q.name)
		.where(qi.gf_glass_specification == spec_name)
		.where(q.docstatus < 2)
		.orderby(q.creation, order=frappe.qb.desc)
		.limit(1)
	).run()
	return row[0][0] if row else ""


def fetch_so_for_spec(spec_name: str) -> Optional[Dict[str, Any]]:
	"""Return the primary Sales Order Item row for a glass spec."""
	if not spec_name:
		return None
	soi = DocType("Sales Order Item")
	so = DocType("Sales Order")
	rows = (
		frappe.qb.from_(soi)
		.inner_join(so)
		.on(soi.parent == so.name)
		.select(
			soi.name,
			soi.parent.as_("sales_order"),
			soi.qty,
			soi.stock_qty,
			soi.rate,
			soi.amount,
			soi.gf_cut_qty,
			soi.gf_processed_qty,
			soi.gf_delivered_qty,
			soi.gf_cutting_job,
			soi.gf_processing_job,
			so.customer,
			so.currency,
			so.company,
		)
		.where(soi.gf_glass_specification == spec_name)
		.where(so.docstatus < 2)
		.orderby(so.creation, order=frappe.qb.desc)
		.limit(1)
	).run(as_dict=True)
	return rows[0] if rows else None


def fetch_delivery_note_for_so_item(so_item_name: str) -> str:
	if not so_item_name:
		return ""
	dni = DocType("Delivery Note Item")
	dn = DocType("Delivery Note")
	row = (
		frappe.qb.from_(dni)
		.inner_join(dn)
		.on(dni.parent == dn.name)
		.select(dn.name)
		.where(dni.so_detail == so_item_name)
		.where(dn.docstatus == 1)
		.orderby(dn.creation, order=frappe.qb.desc)
		.limit(1)
	).run()
	return row[0][0] if row else ""


def raw_sheet_area_m2(length_mm: float, width_mm: float) -> float:
	length = flt(length_mm)
	width = flt(width_mm)
	if length <= 0 or width <= 0:
		return 0.0
	return flt(length * width / 1_000_000, 4)

"""Order-traced batch selection and validation for batched finished glass Delivery Notes.

Supports ERPNext v16 Serial and Batch Bundles as well as legacy ``batch_no`` fields
(``use_serial_batch_fields = 1``). Guarantees that automatic batch assignment only
fires when a single eligible batch traced to the exact Sales Order row covers the
required quantity, never silently picking stock produced for another customer order.
"""

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, nowdate, today

from glass_factory.glass_factory.item_resolver import item_role
from glass_factory.glass_factory.selling_uom import row_pieces
from glass_factory.glass_factory.stock_movements import PROCESSING_FLOW


def _item_uses_batches(item_code: str | None) -> bool:
	return bool(item_code and frappe.db.get_value("Item", item_code, "has_batch_no"))


def _batch_is_usable(batch_no: str, item_code: str, posting_date: str | None = None) -> tuple[bool, str]:
	meta = frappe.db.get_value(
		"Batch",
		batch_no,
		["name", "item", "disabled", "expiry_date"],
		as_dict=True,
	)
	if not meta:
		return False, _("Batch {0} does not exist.").format(batch_no)
	if meta.item != item_code:
		return False, _("Batch {0} belongs to Item {1}, not {2}.").format(batch_no, meta.item, item_code)
	if cint(meta.disabled):
		return False, _("Batch {0} is disabled.").format(batch_no)
	ref_date = getdate(posting_date or today())
	if meta.expiry_date and getdate(meta.expiry_date) < ref_date:
		return False, _("Batch {0} expired on {1}.").format(batch_no, meta.expiry_date)
	return True, ""


def _live_batch_qty(
	batch_no: str,
	item_code: str,
	warehouse: str,
	*,
	posting_date: str | None = None,
) -> float:
	if not batch_no or not item_code or not warehouse:
		return 0.0
	from erpnext.stock.doctype.batch.batch import get_batch_qty

	kwargs: dict[str, Any] = {
		"batch_no": batch_no,
		"warehouse": warehouse,
		"item_code": item_code,
	}
	if posting_date:
		kwargs["posting_date"] = posting_date
		kwargs["posting_time"] = "23:59:59"
	return flt(get_batch_qty(**kwargs), 6)


def _batches_from_stock_entry_detail(sed_row: dict[str, Any]) -> list[str]:
	batches: list[str] = []
	if sed_row.get("batch_no"):
		batches.append(sed_row["batch_no"])
	sbb = sed_row.get("serial_and_batch_bundle")
	if sbb:
		entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": sbb, "parenttype": "Serial and Batch Bundle"},
			pluck="batch_no",
		)
		for b in entries:
			if b and b not in batches:
				batches.append(b)
	return batches


def _batch_owning_so_details(batch_no: str) -> set[str]:
	"""Return all Sales Order Item names that produced ``batch_no`` in submitted Repack #2 entries."""
	owners: set[str] = set()
	se = frappe.qb.DocType("Stock Entry")
	sed = frappe.qb.DocType("Stock Entry Detail")

	direct = (
		frappe.qb.from_(sed)
		.inner_join(se)
		.on(se.name == sed.parent)
		.select(sed.gf_sales_order_item)
		.where(se.docstatus == 1)
		.where(se.gf_created_by_glass_factory == 1)
		.where(se.gf_glass_stock_flow == PROCESSING_FLOW)
		.where(sed.t_warehouse.isnotnull())
		.where(sed.t_warehouse != "")
		.where(sed.batch_no == batch_no)
	).run(pluck=True)
	owners.update(v for v in direct if v)

	sbe = frappe.qb.DocType("Serial and Batch Entry")
	bundled = (
		frappe.qb.from_(sbe)
		.inner_join(sed)
		.on(sed.serial_and_batch_bundle == sbe.parent)
		.inner_join(se)
		.on(se.name == sed.parent)
		.select(sed.gf_sales_order_item)
		.where(se.docstatus == 1)
		.where(se.gf_created_by_glass_factory == 1)
		.where(se.gf_glass_stock_flow == PROCESSING_FLOW)
		.where(sed.t_warehouse.isnotnull())
		.where(sed.t_warehouse != "")
		.where(sbe.batch_no == batch_no)
	).run(pluck=True)
	owners.update(v for v in bundled if v)
	return owners


def get_traced_finished_batches(
	so_detail: str | None,
	item_code: str,
	warehouse: str | None,
	*,
	posting_date: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
	"""Return order-traced finished glass batches in ``warehouse`` and diagnostic hints."""
	result: dict[str, list[dict[str, Any]]] = {
		"eligible": [],
		"other_warehouse": [],
	}
	if not so_detail or not item_code or not _item_uses_batches(item_code):
		return result

	se = frappe.qb.DocType("Stock Entry")
	sed = frappe.qb.DocType("Stock Entry Detail")
	rows = (
		frappe.qb.from_(sed)
		.inner_join(se)
		.on(se.name == sed.parent)
		.select(
			sed.batch_no,
			sed.serial_and_batch_bundle,
			sed.t_warehouse,
			se.name.as_("stock_entry"),
			se.gf_processing_job.as_("processing_job"),
			se.gf_cutting_job.as_("cutting_job"),
			se.posting_date,
		)
		.where(se.docstatus == 1)
		.where(se.gf_created_by_glass_factory == 1)
		.where(se.gf_glass_stock_flow == PROCESSING_FLOW)
		.where(sed.item_code == item_code)
		.where(sed.gf_sales_order_item == so_detail)
		.where(sed.t_warehouse.isnotnull())
		.where(sed.t_warehouse != "")
		.orderby(se.posting_date, order=frappe.qb.asc)
		.orderby(se.name, order=frappe.qb.asc)
	).run(as_dict=True)

	seen_eligible: set[str] = set()
	seen_other: set[tuple[str, str]] = set()
	for r in rows:
		wh = r.get("t_warehouse") or ""
		for batch_no in _batches_from_stock_entry_detail(r):
			usable, _reason = _batch_is_usable(batch_no, item_code, posting_date=posting_date)
			if not usable:
				continue
			if warehouse and wh == warehouse:
				if batch_no in seen_eligible:
					continue
				qty = _live_batch_qty(batch_no, item_code, warehouse, posting_date=posting_date)
				if qty > 0:
					seen_eligible.add(batch_no)
					result["eligible"].append(
						{
							"batch_no": batch_no,
							"qty": qty,
							"warehouse": warehouse,
							"stock_entry": r.get("stock_entry") or "",
							"processing_job": r.get("processing_job") or "",
							"cutting_job": r.get("cutting_job") or "",
						}
					)
			elif wh:
				key = (batch_no, wh)
				if key in seen_other:
					continue
				qty = _live_batch_qty(batch_no, item_code, wh, posting_date=posting_date)
				if qty > 0:
					seen_other.add(key)
					result["other_warehouse"].append(
						{
							"batch_no": batch_no,
							"qty": qty,
							"warehouse": wh,
							"stock_entry": r.get("stock_entry") or "",
						}
					)

	return result


def _selected_batch_allocations(row) -> list[tuple[str, float]]:
	"""Extract [(batch_no, abs_qty)] from either batch_no or serial_and_batch_bundle."""
	if row.get("batch_no"):
		return [(row.batch_no, flt(row_pieces(row), 6))]
	sbb = row.get("serial_and_batch_bundle")
	if not sbb:
		return []
	entries = frappe.get_all(
		"Serial and Batch Entry",
		filters={"parent": sbb, "parenttype": "Serial and Batch Bundle"},
		fields=["batch_no", "qty"],
	)
	out: list[tuple[str, float]] = []
	for e in entries:
		if e.batch_no:
			out.append((e.batch_no, abs(flt(e.qty, 6))))
	return out


def validate_selected_delivery_batch(row, required_pieces: float, *, posting_date: str | None = None) -> None:
	"""Validate manually selected batch(es) on a batched Final glass Delivery Note row."""
	allocations = _selected_batch_allocations(row)
	if not allocations:
		return

	item_code = row.item_code
	warehouse = row.warehouse
	so_detail = row.get("so_detail")

	if not warehouse:
		frappe.throw(
			_("Delivery Note row {0}: Warehouse is required for batched finished glass Item {1}.").format(
				row.idx, item_code
			)
		)

	total_alloc = 0.0
	for batch_no, alloc_qty in allocations:
		usable, reason = _batch_is_usable(batch_no, item_code, posting_date=posting_date)
		if not usable:
			frappe.throw(_("Delivery Note row {0}: {1}").format(row.idx, reason))

		if so_detail:
			owners = _batch_owning_so_details(batch_no)
			if owners and so_detail not in owners:
				frappe.throw(
					_(
						"Delivery Note row {0}: Batch {1} belongs to a different Sales Order line ({2}) "
						"and cannot be delivered against {3}."
					).format(row.idx, batch_no, ", ".join(sorted(owners)), so_detail)
				)

		available = _live_batch_qty(batch_no, item_code, warehouse, posting_date=posting_date)
		if flt(available, 6) <= 0:
			frappe.throw(
				_(
					"Delivery Note row {0}: Batch {1} has no available stock of {2} in warehouse {3}."
				).format(row.idx, batch_no, item_code, warehouse)
			)
		if flt(alloc_qty, 6) > flt(available, 6) + 1e-6:
			frappe.throw(
				_(
					"Delivery Note row {0}: Batch {1} has only {2} piece(s) available in warehouse {3}, "
					"but {4} piece(s) are required."
				).format(row.idx, batch_no, flt(available, 3), warehouse, flt(alloc_qty, 3))
			)
		total_alloc += alloc_qty

	if flt(total_alloc, 6) + 1e-6 < flt(required_pieces, 6):
		frappe.throw(
			_(
				"Delivery Note row {0}: Selected batch quantity ({1}) is less than required quantity "
				"({2} piece(s)) for {3}."
			).format(row.idx, flt(total_alloc, 3), flt(required_pieces, 3), item_code)
		)


def _format_shortage_message(row, required_pieces: float, info: dict[str, list[dict[str, Any]]]) -> str:
	eligible = info["eligible"]
	other_wh = info["other_warehouse"]
	total_avail = sum(flt(b["qty"]) for b in eligible)

	if eligible:
		batch_summary = ", ".join(f"{b['batch_no']} ({flt(b['qty'], 3)} pcs)" for b in eligible)
		return _(
			"Delivery Note row {0}: {1} requires {2} piece(s) in warehouse {3}, "
			"but eligible traced batch(es) hold only {4} piece(s) total: {5}."
		).format(row.idx, row.item_code, flt(required_pieces, 3), row.warehouse, flt(total_avail, 3), batch_summary)

	if other_wh:
		wh_summary = ", ".join(f"{b['batch_no']} in {b['warehouse']} ({flt(b['qty'], 3)} pcs)" for b in other_wh)
		return _(
			"Delivery Note row {0}: No eligible batch of {1} found in warehouse {2} "
			"(required {3} piece(s)). Stock for this order exists in: {4}."
		).format(row.idx, row.item_code, row.warehouse, flt(required_pieces, 3), wh_summary)

	return _(
		"Delivery Note row {0}: No eligible finished batch found for {1} in warehouse {2} "
		"(required {3} piece(s)). Complete the Glass Processing Job repack for this Sales Order first."
	).format(row.idx, row.item_code, row.warehouse or _("(no warehouse)"), flt(required_pieces, 3))


def resolve_delivery_note_glass_batches(doc, method: str | None = None) -> None:
	"""Auto-select unambiguous traced batches and enforce batch integrity on Delivery Notes."""
	if doc.doctype != "Delivery Note" or cint(doc.get("is_return")):
		return

	is_submit = method == "before_submit"
	posting_date = doc.get("posting_date") or today()

	for row in doc.get("items") or []:
		if not row.get("item_code") or not row.get("so_detail"):
			continue
		if item_role(row.item_code) != "Final" or not _item_uses_batches(row.item_code):
			continue

		required_pieces = flt(row_pieces(row), 6)
		if required_pieces <= 0:
			continue

		# Preserve manually chosen valid batches (legacy batch_no or v16 Serial and Batch Bundle)
		if row.get("batch_no") or row.get("serial_and_batch_bundle"):
			validate_selected_delivery_batch(row, required_pieces, posting_date=posting_date)
			continue

		info = get_traced_finished_batches(
			row.so_detail,
			row.item_code,
			row.warehouse,
			posting_date=posting_date,
		)
		sufficient = [b for b in info["eligible"] if flt(b["qty"], 6) + 1e-6 >= required_pieces]

		if len(sufficient) == 1:
			row.use_serial_batch_fields = 1
			row.batch_no = sufficient[0]["batch_no"]
			continue

		if is_submit:
			if len(sufficient) > 1:
				choices = ", ".join(f"{b['batch_no']} ({flt(b['qty'], 3)} pcs)" for b in sufficient)
				frappe.throw(
					_(
						"Delivery Note row {0}: Multiple eligible finished batches exist for {1} in {2} "
						"(required {3} piece(s)): {4}. Use Glass > Select Glass Batch to choose one before submitting."
					).format(row.idx, row.item_code, row.warehouse, flt(required_pieces, 3), choices),
					title=_("Batch Selection Required"),
				)
			frappe.throw(
				_format_shortage_message(row, required_pieces, info),
				title=_("Insufficient Glass Batch Stock"),
			)


@frappe.whitelist()
def get_delivery_note_batch_candidates(
	items: str | list[dict[str, Any]],
	company: str | None = None,
	posting_date: str | None = None,
) -> list[dict[str, Any]]:
	"""Return traced finished batch candidates per Delivery Note row for client-side selection UX."""
	if isinstance(items, str):
		parsed_items = json.loads(items or "[]")
	else:
		parsed_items = list(items or [])

	results: list[dict[str, Any]] = []
	for raw in parsed_items:
		item_code = raw.get("item_code")
		so_detail = raw.get("so_detail")
		warehouse = raw.get("warehouse")
		required = flt(raw.get("required_pieces") or raw.get("stock_qty") or raw.get("qty"), 6)
		if not item_code or not so_detail or item_role(item_code) != "Final" or not _item_uses_batches(item_code):
			continue
		if raw.get("batch_no") or raw.get("serial_and_batch_bundle"):
			continue

		info = get_traced_finished_batches(so_detail, item_code, warehouse, posting_date=posting_date)
		sufficient = [b for b in info["eligible"] if flt(b["qty"], 6) + 1e-6 >= required]
		if len(sufficient) == 1:
			status = "single"
			message = ""
		elif len(sufficient) > 1:
			status = "multiple"
			message = _("Multiple eligible batches found. Select a batch for this row.")
		else:
			status = "missing"
			mock_row = frappe._dict(idx=raw.get("idx") or 0, item_code=item_code, warehouse=warehouse)
			message = _format_shortage_message(mock_row, required, info)

		results.append(
			{
				"row_name": raw.get("name"),
				"idx": raw.get("idx"),
				"item_code": item_code,
				"warehouse": warehouse,
				"so_detail": so_detail,
				"required_pieces": required,
				"status": status,
				"eligible": info["eligible"],
				"sufficient": sufficient,
				"other_warehouse": info["other_warehouse"],
				"message": message,
			}
		)
	return results


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_delivery_glass_batch_query(doctype, txt, searchfield, start, page_len, filters):
	"""Link query listing only order-traced available batches for a Delivery Note glass row."""
	filters = frappe._dict(filters or {})
	item_code = filters.get("item_code")
	warehouse = filters.get("warehouse")
	so_detail = filters.get("so_detail")
	posting_date = filters.get("posting_date") or nowdate()
	if not item_code or not warehouse or not _item_uses_batches(item_code):
		return []

	if so_detail:
		info = get_traced_finished_batches(so_detail, item_code, warehouse, posting_date=posting_date)
		needle = (txt or "").lower()
		matches = [
			(b["batch_no"], f"{flt(b['qty'], 3)} pcs available")
			for b in info["eligible"]
			if not needle or needle in b["batch_no"].lower()
		]
		return matches[cint(start) : cint(start) + cint(page_len or 20)]

	from erpnext.controllers.queries import get_batch_no

	return get_batch_no(
		"Batch",
		txt,
		searchfield,
		start,
		page_len,
		{"item_code": item_code, "warehouse": warehouse, "posting_date": posting_date},
	)

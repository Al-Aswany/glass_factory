"""OPT-2.5.2 Controlled, dependency-ordered manufacturing cancellation service.

Keeps commercial Sales Orders and upstream manufacturing records intact when cancelling
individual Glass Factory manufacturing vouchers (Repack #2 -> Processing Job -> Repack #1
-> Cutting Job). Does not weaken cancellation checks for unrelated ERPNext documents.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime

CUTTING_FLOW = "Raw to Cut WIP"
PROCESSING_FLOW = "Cut WIP to Final"

# Scoped ignore lists applied ONLY to verified Glass Factory manufacturing documents.
# Ordinary unrelated Stock Entries continue using standard Frappe/ERPNext discovery.
GLASS_CANCEL_IGNORE_BY_FLOW: dict[str, tuple[str, ...]] = {
	PROCESSING_FLOW: (
		"Serial and Batch Bundle",
		"Glass Processing Job",
		"Cutting Job",
		"Sales Order",
	),
	CUTTING_FLOW: (
		"Serial and Batch Bundle",
		"Cutting Job",
		"Sales Order",
	),
}

GLASS_CANCEL_IGNORE_PROCESSING_JOB: tuple[str, ...] = (
	"Serial and Batch Bundle",
	"Cutting Job",
	"Sales Order",
	"Stock Entry",
)

GLASS_CANCEL_IGNORE_CUTTING_JOB: tuple[str, ...] = (
	"Serial and Batch Bundle",
	"Sales Order",
	"Glass Payment Override",
	"Stock Entry",
	"Glass Processing Job",
)

MANUFACTURING_CANCELLABLE_DOCTYPES: tuple[str, ...] = (
	"Stock Entry",
	"Glass Processing Job",
	"Cutting Job",
)


def _merge_ignore_doctypes(existing: Any, additions: Sequence[str]) -> list[str]:
	parsed = frappe.parse_json(existing) if isinstance(existing, str) else existing
	merged: list[str] = []
	for item in list(parsed or []) + list(additions):
		if item and item not in merged:
			merged.append(item)
	return merged


def glass_manufacturing_cancel_ignore_doctypes(doctype: str | None, name: str | None) -> tuple[str, ...] | None:
	"""Return scoped upstream/backlink ignore doctypes ONLY for Glass Factory vouchers.

	Returns ``None`` for all non-Glass-Factory documents so standard ERPNext behavior
	remains completely unchanged.
	"""
	if not doctype or not name:
		return None
	if doctype == "Glass Processing Job":
		return GLASS_CANCEL_IGNORE_PROCESSING_JOB
	if doctype == "Cutting Job":
		return GLASS_CANCEL_IGNORE_CUTTING_JOB
	if doctype == "Stock Entry":
		row = frappe.db.get_value(
			"Stock Entry",
			name,
			["gf_created_by_glass_factory", "gf_glass_stock_flow"],
			as_dict=True,
		)
		if not row or not cint(row.get("gf_created_by_glass_factory")):
			return None
		flow = str(row.get("gf_glass_stock_flow") or "")
		return GLASS_CANCEL_IGNORE_BY_FLOW.get(flow)
	return None


@frappe.whitelist()
def get_submitted_linked_docs(
	doctype: str,
	name: str,
	ignore_doctypes_on_cancel_all: str | list[str] | None = None,
):
	"""Scoped wrapper around ``frappe.desk.form.linked_with.get_submitted_linked_docs``.

	Excludes upstream commercial/manufacturing backlinks for Glass Factory vouchers so
	standard Desk Cancel never presents an unsafe Cancel All cascade spanning Sales Order
	or upstream manufacturing jobs. Genuine downstream dependencies remain discoverable.
	"""
	from frappe.desk.form import linked_with as core_linked_with

	scoped = glass_manufacturing_cancel_ignore_doctypes(doctype, name)
	if scoped is None:
		return core_linked_with.get_submitted_linked_docs(
			doctype, name, ignore_doctypes_on_cancel_all=ignore_doctypes_on_cancel_all
		)
	merged = _merge_ignore_doctypes(ignore_doctypes_on_cancel_all, scoped)
	return core_linked_with.get_submitted_linked_docs(
		doctype, name, ignore_doctypes_on_cancel_all=merged
	)


@frappe.whitelist()
def cancel_all_linked_docs(
	docs: str | list | None = None,
	ignore_doctypes_on_cancel_all: str | list[str] | None = None,
	root_doctype: str | None = None,
	root_name: str | None = None,
):
	"""Scoped wrapper around ``frappe.desk.form.linked_with.cancel_all_linked_docs``.

	Prevents accidental bulk cancellation of Sales Orders or upstream manufacturing
	documents when invoked from a Glass Factory voucher. Non-Glass documents pass
	through unchanged.
	"""
	from frappe.desk.form import linked_with as core_linked_with

	scoped = glass_manufacturing_cancel_ignore_doctypes(root_doctype, root_name)
	if scoped is None:
		return core_linked_with.cancel_all_linked_docs(
			docs=docs,
			ignore_doctypes_on_cancel_all=ignore_doctypes_on_cancel_all,
			root_doctype=root_doctype,
			root_name=root_name,
		)

	parsed_docs = frappe.parse_json(docs) if docs is not None else None
	if isinstance(parsed_docs, list):
		protected = []
		for entry in parsed_docs:
			if not isinstance(entry, dict):
				continue
			e_dt = entry.get("doctype")
			e_name = entry.get("name")
			if e_dt in scoped and e_dt != "Serial and Batch Bundle":
				protected.append(entry)
			elif (
				e_dt == "Stock Entry"
				and e_name
				and not (root_doctype == "Stock Entry" and e_name == root_name)
			):
				se_row = frappe.db.get_value(
					"Stock Entry",
					e_name,
					["gf_created_by_glass_factory", "gf_glass_stock_flow"],
					as_dict=True,
				)
				if (
					se_row
					and cint(se_row.get("gf_created_by_glass_factory"))
					and se_row.get("gf_glass_stock_flow") in (CUTTING_FLOW, PROCESSING_FLOW)
				):
					protected.append(entry)
		if protected:
			labels = sorted({f"{e.get('doctype')} {e.get('name')}" for e in protected})
			frappe.throw(
				_(
					"Bulk cancellation of upstream commercial or manufacturing documents ({0}) is not allowed. "
					"Cancel Glass Factory documents independently in reverse order: "
					"Repack #2 → Processing Job → Repack #1 → Cutting Job. "
					"The Sales Order remains submitted."
				).format(", ".join(labels))
			)

	merged = _merge_ignore_doctypes(ignore_doctypes_on_cancel_all, scoped)
	return core_linked_with.cancel_all_linked_docs(
		docs=docs,
		ignore_doctypes_on_cancel_all=merged,
		root_doctype=root_doctype,
		root_name=root_name,
	)


def format_visible_documents(doctype: str, names: Sequence[str]) -> str:
	"""Format blocking document names respecting current user's read permission."""
	clean = sorted({str(n) for n in names if n})
	if not clean:
		return ""
	visible: list[str] = []
	hidden_count = 0
	for docname in clean:
		try:
			can_read = frappe.has_permission(doctype, "read", doc=docname)
		except Exception:
			can_read = False
		if can_read:
			visible.append(docname)
		else:
			hidden_count += 1
	parts = list(visible)
	if hidden_count:
		parts.append(_("{0} restricted {1}(s)").format(hidden_count, doctype))
	return ", ".join(parts)


def is_empty_legacy_processing_draft(processing_job_name: str) -> bool:
	"""True ONLY for draft Processing Jobs with zero stock links, inputs, outputs, and operations."""
	if not processing_job_name or not frappe.db.exists("Glass Processing Job", processing_job_name):
		return False
	row = frappe.db.get_value(
		"Glass Processing Job",
		processing_job_name,
		["docstatus", "linked_stock_entry"],
		as_dict=True,
	)
	if not row or cint(row.get("docstatus")) != 0 or row.get("linked_stock_entry"):
		return False
	for child_dt in (
		"Glass Processing Job Input",
		"Glass Processing Job Output",
		"Glass Processing Operation",
	):
		if frappe.db.count(child_dt, {"parent": processing_job_name, "parenttype": "Glass Processing Job"}) > 0:
			return False
	return True


def classify_linked_processing_jobs(cutting_job: str) -> tuple[list[str], list[str]]:
	"""Partition non-cancelled linked Processing Jobs into (active_jobs, empty_legacy_drafts)."""
	all_jobs = frappe.get_all(
		"Glass Processing Job",
		filters={"cutting_job": cutting_job, "docstatus": ["!=", 2]},
		pluck="name",
		order_by="creation asc, name asc",
	)
	active: list[str] = []
	empty_drafts: list[str] = []
	for pj_name in all_jobs:
		if is_empty_legacy_processing_draft(pj_name):
			empty_drafts.append(pj_name)
		else:
			active.append(pj_name)
	return active, empty_drafts


def received_batches_for_stock_entry(
	stock_entry,
	*,
	roles: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
	"""Extract incoming (item_code, warehouse, batch_no, qty, role, sales_order_item) entries.

	Supports both direct ``row.batch_no`` and ERPNext v16 ``Serial and Batch Bundle`` entries.
	"""
	role_set = set(roles) if roles else None
	results: list[dict[str, Any]] = []
	for row in stock_entry.get("items") or []:
		if not row.get("t_warehouse") or row.get("s_warehouse"):
			continue
		role = str(row.get("gf_source_item_role") or "")
		if role_set is not None and role not in role_set:
			continue
		sabb = row.get("serial_and_batch_bundle")
		if sabb:
			entries = frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": sabb, "parenttype": "Serial and Batch Bundle"},
				fields=["batch_no", "warehouse", "qty"],
			)
			for entry in entries:
				if entry.get("batch_no") and flt(entry.get("qty")) > 0:
					results.append(
						{
							"item_code": row.item_code,
							"warehouse": entry.get("warehouse") or row.t_warehouse,
							"batch_no": entry["batch_no"],
							"qty": flt(entry["qty"]),
							"role": role,
							"sales_order_item": row.get("gf_sales_order_item") or "",
						}
					)
		elif row.get("batch_no"):
			results.append(
				{
					"item_code": row.item_code,
					"warehouse": row.t_warehouse,
					"batch_no": row.batch_no,
					"qty": flt(row.get("transfer_qty") or row.get("qty")),
					"role": role,
					"sales_order_item": row.get("gf_sales_order_item") or "",
				}
			)
	return results


def find_batch_outgoing_vouchers(
	item_code: str,
	warehouse: str,
	batch_no: str,
	*,
	exclude_voucher: str | None = None,
) -> list[tuple[str, str]]:
	"""Return submitted outward vouchers consuming ``batch_no`` in ``warehouse``."""
	found: set[tuple[str, str]] = set()
	if not batch_no:
		return []

	# 1. ERPNext v16 Serial and Batch Bundle outward entries
	sabb_rows = frappe.db.sql(
		"""
		SELECT sabb.voucher_type, sabb.voucher_no
		FROM `tabSerial and Batch Entry` sbe
		INNER JOIN `tabSerial and Batch Bundle` sabb ON sabb.name = sbe.parent
		WHERE sbe.batch_no = %s
		  AND sbe.qty < 0
		  AND sabb.docstatus = 1
		  AND sabb.is_cancelled = 0
		  AND sabb.type_of_transaction = 'Outward'
		  AND (%s = '' OR sbe.warehouse = %s)
		  AND (%s = '' OR sabb.voucher_no != %s)
		""",
		(batch_no, warehouse or "", warehouse or "", exclude_voucher or "", exclude_voucher or ""),
		as_dict=True,
	)
	for r in sabb_rows:
		if r.get("voucher_type") and r.get("voucher_no"):
			found.add((str(r["voucher_type"]), str(r["voucher_no"])))

	# 2. Legacy direct batch_no on Stock Ledger Entry
	sle_rows = frappe.db.sql(
		"""
		SELECT voucher_type, voucher_no
		FROM `tabStock Ledger Entry`
		WHERE item_code = %s
		  AND batch_no = %s
		  AND actual_qty < 0
		  AND is_cancelled = 0
		  AND (%s = '' OR warehouse = %s)
		  AND (%s = '' OR voucher_no != %s)
		""",
		(item_code or "", batch_no, warehouse or "", warehouse or "", exclude_voucher or "", exclude_voucher or ""),
		as_dict=True,
	)
	for r in sle_rows:
		if r.get("voucher_type") and r.get("voucher_no"):
			found.add((str(r["voucher_type"]), str(r["voucher_no"])))

	return sorted(found)


def _format_voucher_list(vouchers: Sequence[tuple[str, str]]) -> str:
	by_dt: dict[str, list[str]] = {}
	for dt, name in vouchers:
		by_dt.setdefault(dt, []).append(name)
	parts = [f"{dt} ({format_visible_documents(dt, names)})" for dt, names in sorted(by_dt.items())]
	return "; ".join(parts)


def find_remnant_downstream_dependencies(cutting_job: str, stock_entry) -> list[str]:
	"""Detect downstream consumption or active allocation of Repack #1 Remnant/Cut WIP batches."""
	blockers: list[str] = []
	if not stock_entry:
		return blockers

	received = received_batches_for_stock_entry(stock_entry, roles=("Remnant", "Cut WIP"))
	for entry in received:
		batch_no = entry["batch_no"]
		role = entry["role"]
		out_vouchers = find_batch_outgoing_vouchers(
			entry["item_code"],
			entry["warehouse"],
			batch_no,
			exclude_voucher=stock_entry.name,
		)
		if out_vouchers:
			blockers.append(
				_("{0} batch {1} has already been consumed by: {2}").format(
					role, batch_no, _format_voucher_list(out_vouchers)
				)
			)

		if role == "Remnant":
			other_cj_rows = frappe.db.sql(
				"""
				SELECT DISTINCT cj.name
				FROM `tabCutting Job Source Sheet` src
				INNER JOIN `tabCutting Job` cj ON cj.name = src.parent
				WHERE src.batch_no = %s
				  AND cj.name != %s
				  AND cj.docstatus < 2
				  AND cj.status != 'Cancelled'
				""",
				(batch_no, cutting_job or ""),
				as_dict=True,
			)
			if other_cj_rows:
				blockers.append(
					_("Recovered remnant batch {0} is referenced by Cutting Job {1}").format(
						batch_no, format_visible_documents("Cutting Job", [r["name"] for r in other_cj_rows])
					)
				)
			plan_alloc_rows = frappe.db.sql(
				"""
				SELECT DISTINCT gcp.name, gcp.cutting_job
				FROM `tabGlass Cutting Plan Allocation` a
				INNER JOIN `tabGlass Cutting Plan` gcp ON gcp.name = a.parent
				WHERE a.batch_no = %s
				  AND a.is_active = 1
				  AND gcp.cutting_job != %s
				""",
				(batch_no, cutting_job or ""),
				as_dict=True,
			)
			if plan_alloc_rows:
				blockers.append(
					_("Recovered remnant batch {0} is actively allocated by Cutting Plan {1}").format(
						batch_no,
						format_visible_documents("Glass Cutting Plan", [r["name"] for r in plan_alloc_rows]),
					)
				)

	return blockers


def _find_submitted_deliveries_for_so_item(so_item_name: str) -> list[tuple[str, str]]:
	vouchers: set[tuple[str, str]] = set()
	dn_rows = frappe.db.sql(
		"""
		SELECT DISTINCT dn.name
		FROM `tabDelivery Note Item` dni
		INNER JOIN `tabDelivery Note` dn ON dn.name = dni.parent
		WHERE dni.so_detail = %s AND dn.docstatus = 1
		""",
		(so_item_name,),
		as_dict=True,
	)
	for r in dn_rows:
		vouchers.add(("Delivery Note", str(r["name"])))
	si_rows = frappe.db.sql(
		"""
		SELECT DISTINCT si.name
		FROM `tabSales Invoice Item` sii
		INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
		WHERE sii.so_detail = %s AND si.docstatus = 1 AND si.update_stock = 1
		""",
		(so_item_name,),
		as_dict=True,
	)
	for r in si_rows:
		vouchers.add(("Sales Invoice", str(r["name"])))
	return sorted(vouchers)


def find_finished_goods_downstream_dependencies(stock_entry, processing_job=None) -> list[str]:
	"""Detect deliveries, transfers, or consumption blocking Repack #2 cancellation."""
	from glass_factory.glass_factory.selling_uom import delivered_pieces
	from glass_factory.glass_factory.stock_movements import output_qty_for_sales_order_items

	blockers: list[str] = []
	if not stock_entry:
		return blockers

	received_finals = received_batches_for_stock_entry(stock_entry, roles=("Final",))
	for entry in received_finals:
		out_vouchers = find_batch_outgoing_vouchers(
			entry["item_code"],
			entry["warehouse"],
			entry["batch_no"],
			exclude_voucher=stock_entry.name,
		)
		if out_vouchers:
			blockers.append(
				_("Finished goods batch {0} has already been delivered or consumed by: {1}. Cancel that movement first.").format(
					entry["batch_no"], _format_voucher_list(out_vouchers)
				)
			)

	so_items: list[str] = []
	for row in stock_entry.get("items") or []:
		soi = row.get("gf_sales_order_item")
		if row.get("t_warehouse") and row.get("gf_source_item_role") == "Final" and soi and soi not in so_items:
			so_items.append(soi)
	if not so_items and processing_job:
		for row in processing_job.get("outputs") or []:
			if row.get("sales_order_item") and row.sales_order_item not in so_items:
				so_items.append(row.sales_order_item)

	if so_items:
		remaining_processed = output_qty_for_sales_order_items(
			PROCESSING_FLOW,
			so_items,
			exclude_stock_entry=stock_entry.name,
		)
		for soi in so_items:
			delivered = flt(delivered_pieces(soi))
			rem_proc = flt(remaining_processed.get(soi, 0.0))
			if delivered > 0 and delivered > rem_proc + 1e-6:
				deliveries = _find_submitted_deliveries_for_so_item(soi)
				detail = f" ({_format_voucher_list(deliveries)})" if deliveries else ""
				blockers.append(
					_(
						"Sales Order Item {0} has delivered quantity {1}{2}, exceeding remaining processed quantity {3}. "
						"Cancel that delivery before cancelling the final stock movement."
					).format(soi, delivered, detail, rem_proc)
				)

	return blockers


def _remaining_active_processing_job_for_cj(cutting_job: str, exclude_pj: str) -> str | None:
	active, _empty = classify_linked_processing_jobs(cutting_job)
	others = [n for n in active if n != exclude_pj]
	return others[-1] if others else None


def _remaining_submitted_pj_for_so_item(so_item_name: str, exclude_pj: str) -> str | None:
	rows = frappe.db.sql(
		"""
		SELECT gpj.name
		FROM `tabGlass Processing Job Output` out_row
		INNER JOIN `tabGlass Processing Job` gpj ON gpj.name = out_row.parent
		WHERE out_row.sales_order_item = %s
		  AND gpj.docstatus = 1
		  AND gpj.name != %s
		ORDER BY gpj.creation DESC, gpj.name DESC
		LIMIT 1
		""",
		(so_item_name, exclude_pj),
		as_dict=True,
	)
	return str(rows[0]["name"]) if rows else None


def _remaining_submitted_cj_for_so_item(so_item_name: str, exclude_cj: str) -> str | None:
	rows = frappe.db.sql(
		"""
		SELECT cj.name
		FROM `tabCutting Job Piece` piece
		INNER JOIN `tabCutting Job` cj ON cj.name = piece.parent
		WHERE piece.sales_order_item = %s
		  AND cj.docstatus = 1
		  AND cj.name != %s
		ORDER BY cj.creation DESC, cj.name DESC
		LIMIT 1
		""",
		(so_item_name, exclude_cj),
		as_dict=True,
	)
	return str(rows[0]["name"]) if rows else None


def release_processing_job_references_on_cancel(processing_job) -> None:
	"""Re-point or clear active references when a Glass Processing Job is cancelled."""
	from glass_factory.glass_factory.stock_movements import (
		CUTTING_FLOW,
		sales_order_items_for_job,
		submitted_movements,
		sync_sales_order_quantities,
	)

	pj_name = processing_job.name
	cj_name = processing_job.get("cutting_job")
	replacement_pj = _remaining_active_processing_job_for_cj(cj_name, pj_name) if cj_name else None

	if cj_name and frappe.db.exists("Cutting Job", cj_name):
		cj_row = frappe.db.get_value("Cutting Job", cj_name, ["linked_processing_job", "status", "docstatus"], as_dict=True)
		if cj_row:
			if cj_row.get("linked_processing_job") == pj_name:
				frappe.db.set_value(
					"Cutting Job",
					cj_name,
					"linked_processing_job",
					replacement_pj,
					update_modified=False,
				)
			if not replacement_pj and cint(cj_row.get("docstatus")) == 1 and cj_row.get("status") in ("Processing Started", "Completed"):
				has_repack1 = bool(submitted_movements(flow=CUTTING_FLOW, cutting_job=cj_name))
				frappe.db.set_value(
					"Cutting Job",
					cj_name,
					"status",
					"Cut Stock Posted" if has_repack1 else "Ready for Cutting",
					update_modified=False,
				)

	# Re-point or clear gf_processing_job on Repack #1 Stock Entries referencing this PJ
	se1_names = frappe.get_all(
		"Stock Entry",
		filters={"gf_glass_stock_flow": CUTTING_FLOW, "gf_processing_job": pj_name},
		pluck="name",
	)
	for se1 in se1_names:
		frappe.db.set_value("Stock Entry", se1, "gf_processing_job", replacement_pj, update_modified=False)

	# Re-point or clear Sales Order Item active link
	for soi in sales_order_items_for_job(processing_job):
		curr = frappe.db.get_value("Sales Order Item", soi, "gf_processing_job")
		if curr == pj_name:
			frappe.db.set_value(
				"Sales Order Item",
				soi,
				"gf_processing_job",
				_remaining_submitted_pj_for_so_item(soi, pj_name),
				update_modified=False,
			)

	sync_sales_order_quantities(processing_job, flow=PROCESSING_FLOW)


def release_cutting_job_references_on_cancel(cutting_job) -> None:
	"""Deactivate OPT-2 allocations and re-point/clear active SO links on Cutting Job cancel."""
	from glass_factory.glass_factory.stock_movements import (
		sales_order_items_for_job,
		sync_sales_order_quantities,
	)

	cj_name = cutting_job.name
	if frappe.db.exists("DocType", "Glass Cutting Plan") and frappe.db.exists("DocType", "Glass Cutting Plan Allocation"):
		plans = frappe.get_all("Glass Cutting Plan", filters={"cutting_job": cj_name}, pluck="name")
		if plans:
			frappe.db.set_value(
				"Glass Cutting Plan Allocation",
				{"parent": ["in", plans], "parenttype": "Glass Cutting Plan", "is_active": 1},
				"is_active",
				0,
				update_modified=False,
			)

	for soi in sales_order_items_for_job(cutting_job):
		curr = frappe.db.get_value("Sales Order Item", soi, "gf_cutting_job")
		if curr == cj_name:
			frappe.db.set_value(
				"Sales Order Item",
				soi,
				"gf_cutting_job",
				_remaining_submitted_cj_for_so_item(soi, cj_name),
				update_modified=False,
			)

	sync_sales_order_quantities(cutting_job, flow=CUTTING_FLOW)


def record_cancellation_audit(
	doc,
	*,
	parent_doctype: str | None = None,
	parent_name: str | None = None,
	reason: str | None = None,
) -> None:
	"""Persist actor, timestamp, and optional cancellation reason in Frappe timeline comments."""
	user = frappe.session.user or "Administrator"
	ts = str(now_datetime())
	clean_reason = str(reason or "").strip()
	msg = f"[Cancelled] {doc.doctype} {doc.name} by {user} at {ts}."
	if clean_reason:
		msg = f"{msg} Reason: {clean_reason}"
	if hasattr(doc, "add_comment"):
		doc.add_comment("Info", msg)
	if parent_doctype and parent_name and frappe.db.exists(parent_doctype, parent_name):
		parent_doc = frappe.get_doc(parent_doctype, parent_name)
		if hasattr(parent_doc, "add_comment"):
			parent_doc.add_comment("Info", msg)


@frappe.whitelist()
def cancel_glass_manufacturing_document(
	doctype: str,
	name: str,
	reason: str | None = None,
) -> dict[str, Any]:
	"""Controlled single-document cancellation endpoint using standard ERPNext doc.cancel()."""
	from glass_factory.glass_factory.authorization import require_doc_permission
	from glass_factory.glass_factory.stock_movements import assert_movement_belongs, lock_job

	if doctype not in MANUFACTURING_CANCELLABLE_DOCTYPES:
		frappe.throw(
			_("Controlled manufacturing cancellation is not supported for {0}.").format(doctype)
		)
	clean_reason = str(reason or "").strip()
	if not clean_reason:
		frappe.throw(_("Cancellation reason is required."))

	# Acquire fresh-snapshot deterministic row locks BEFORE doc.cancel() enters
	# Frappe's _disable_transaction_control phase, preventing stale reads immediately
	# after a preceding cancellation and avoiding ignored-rollback warnings.
	preview = frappe.get_doc(doctype, name)
	require_doc_permission(preview, "cancel")

	if doctype == "Stock Entry":
		if not cint(preview.get("gf_created_by_glass_factory")):
			frappe.throw(
				_("Stock Entry {0} is not a Glass Factory manufacturing movement.").format(name)
			)
		flow = str(preview.get("gf_glass_stock_flow") or "")
		if flow not in (CUTTING_FLOW, PROCESSING_FLOW):
			frappe.throw(_("Stock Entry {0} flow {1!r} is not supported.").format(name, flow))
		if flow == CUTTING_FLOW and preview.get("gf_cutting_job") and frappe.db.exists("Cutting Job", preview.gf_cutting_job):
			lock_job("Cutting Job", preview.gf_cutting_job, allow_snapshot_reset=False)
		elif flow == PROCESSING_FLOW and preview.get("gf_processing_job") and frappe.db.exists("Glass Processing Job", preview.gf_processing_job):
			lock_job("Glass Processing Job", preview.gf_processing_job, allow_snapshot_reset=False)
		doc = frappe.get_doc("Stock Entry", name, for_update=True)
		require_doc_permission(doc, "cancel")
		assert_movement_belongs(
			doc,
			flow=flow,
			cutting_job=doc.get("gf_cutting_job") if flow == CUTTING_FLOW else None,
			processing_job=doc.get("gf_processing_job") if flow == PROCESSING_FLOW else None,
		)
	elif doctype == "Glass Processing Job":
		doc = lock_job("Glass Processing Job", name, allow_snapshot_reset=False)
		if doc.get("cutting_job") and frappe.db.exists("Cutting Job", doc.cutting_job):
			lock_job("Cutting Job", doc.cutting_job, allow_snapshot_reset=False)
		require_doc_permission(doc, "cancel")
	else:
		doc = lock_job("Cutting Job", name, allow_snapshot_reset=False)
		require_doc_permission(doc, "cancel")

	if cint(doc.docstatus) == 2:
		frappe.throw(_("{0} {1} is already cancelled.").format(doctype, name))
	if cint(doc.docstatus) != 1:
		frappe.throw(_("Only submitted documents can be cancelled ({0} {1}).").format(doctype, name))

	prev_reason = getattr(frappe.flags, "gf_cancel_reason", None)
	frappe.flags.gf_cancel_reason = clean_reason
	try:
		doc.cancel()
	finally:
		if prev_reason is None:
			if hasattr(frappe.flags, "gf_cancel_reason"):
				del frappe.flags.gf_cancel_reason
		else:
			frappe.flags.gf_cancel_reason = prev_reason

	return {
		"ok": True,
		"doctype": doctype,
		"name": name,
		"docstatus": 2,
		"message": _("{0} {1} cancelled successfully.").format(doctype, name),
	}

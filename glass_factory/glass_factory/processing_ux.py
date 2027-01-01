"""UX-1B Processing Job workspace, drawing access, and reviewed R2 output services.

Thin adapter over the existing Glass Processing Job controller, stock movement helpers,
processing cost calculations, design attachments, and authorization boundaries.

Guarantees:
- Read endpoints perform ZERO database writes (no drafts, no batches, no ledger rows).
- Non-cost payloads use explicit allowlists plus recursive cost-key omission.
- Valuation details are emitted ONLY when ``can_view_costs()`` is True.
- Reviewed Repack #2 submission enforces strict acknowledgement, lock-guarded revision
  checks for both documents, company/link/flow verification, operation completion,
  source WIP cap revalidation, and fail-closed rejection with zero auto-creation.
- Zero manual ``frappe.db.commit()`` calls, zero DocType schema changes.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, flt

from glass_factory.glass_factory.authorization import (
	can_view_costs,
	has_stock_movement_authority,
	require_doc_permission,
	require_stock_movement_authority,
)
from glass_factory.glass_factory.cutting_execution import (
	accepted_cut_wip_qty_by_so_item,
	allocated_processing_qty_by_so_item,
)
from glass_factory.glass_factory.cutting_ux import (
	_resolve_read_only_source_valuation,
	_safe_can_read,
	get_cancellation_blockers,
	omit_cost_fields,
)
from glass_factory.glass_factory.doctype.glass_processing_job.glass_processing_job import (
	_movement_state,
	_operation_label,
	get_valid_actions_for_doc,
)
from glass_factory.glass_factory.item_resolver import calculate_sheet_area_m2
from glass_factory.glass_factory.manufacturing_cancellation import (
	is_empty_legacy_processing_draft,
)
from glass_factory.glass_factory.processing_cost import (
	compute_processing_job_internal_cost,
	compute_processing_job_line_costs,
	missing_operation_cost_rates,
)
from glass_factory.glass_factory.stock_movements import (
	CUTTING_FLOW,
	CUTTING_OUTPUT_ROLE,
	PROCESSING_FLOW,
	assert_movement_belongs,
	guard_linked_movement,
	lock_job,
	mark_posted_after_submit,
	output_qty_by_sales_order_item,
	submitted_movements,
)
from glass_factory.glass_factory.stock_valuation import posted_cut_wip_material_rate

_CONFIRMED_TRUE_STRINGS = frozenset({"1", "true", "yes"})


def _can_post_processing_stock(job) -> bool:
	try:
		return bool(has_stock_movement_authority(job, PROCESSING_FLOW))
	except Exception:
		return False


def _assert_strict_confirmed(confirmed: Any) -> None:
	"""Strictly require explicit inventory/GL acknowledgement."""
	if confirmed is True:
		return
	if isinstance(confirmed, bool):
		# confirmed is False
		frappe.throw(
			_("Explicit acknowledgement of inventory and GL impact is required before submitting."),
			frappe.ValidationError,
		)
	if isinstance(confirmed, int) and confirmed == 1:
		return
	if isinstance(confirmed, str) and confirmed.strip().lower() in _CONFIRMED_TRUE_STRINGS:
		return
	frappe.throw(
		_("Explicit acknowledgement of inventory and GL impact is required before submitting."),
		frappe.ValidationError,
	)


def _check_expected_modified_strict(actual: Any, expected: Any, label: str) -> None:
	from glass_factory.glass_factory.optimization.lifecycle import (
		check_expected_modified,
		raise_for_opt_error,
	)

	exp_str = str(expected or "").strip()
	if not exp_str:
		frappe.throw(_("Missing reviewed revision for {0}. Refresh and review before submitting.").format(label))
	try:
		check_expected_modified(actual, exp_str)
	except Exception as exc:
		raise_for_opt_error(exc)
		raise


def _readable_doc_info(doctype: str, name: str | None, *, fallback_label: str | None = None) -> dict[str, Any]:
	clean = str(name or "").strip()
	if not clean:
		return {"name": None, "label": "—", "readable": False}
	if _safe_can_read(doctype, clean):
		return {"name": clean, "label": clean, "readable": True}
	return {
		"name": None,
		"label": fallback_label or _("Restricted {0}").format(doctype),
		"readable": False,
	}


def _file_is_accessible(file_doc) -> bool:
	"""Check File access strictly without guessing URLs or leaking private names."""
	if not file_doc:
		return False
	if not cint(file_doc.get("is_private")):
		return True
	if frappe.session.user == "Administrator":
		return True
	try:
		if hasattr(file_doc, "is_downloadable") and file_doc.is_downloadable():
			return True
	except Exception:
		pass
	try:
		return bool(frappe.has_permission("File", "read", doc=file_doc))
	except Exception:
		return False


def _collect_permitted_drawings(job) -> dict[str, Any]:
	"""Gather permitted design drawings from the job, readable specs, and readable items.

	Private files the caller cannot read are counted in ``restricted_count`` without
	disclosing ``file_name`` or ``file_url``. Never fabricates or guesses URLs.
	"""
	drawings: list[dict[str, Any]] = []
	restricted_count = 0
	seen_file_names: set[str] = set()
	seen_urls: set[str] = set()
	by_spec: dict[str, list[str]] = defaultdict(list)
	by_item: dict[str, list[str]] = defaultdict(list)

	def _consider_file_doc(file_doc, source_doctype: str, source_name: str, *, spec_name: str = "", item_code: str = "") -> None:
		nonlocal restricted_count
		fname = str(file_doc.get("name") or "").strip()
		furl = str(file_doc.get("file_url") or "").strip()
		if not fname or not furl:
			return
		if fname in seen_file_names or furl in seen_urls:
			if spec_name and fname in seen_file_names and fname not in by_spec[spec_name]:
				by_spec[spec_name].append(fname)
			if item_code and fname in seen_file_names and fname not in by_item[item_code]:
				by_item[item_code].append(fname)
			return
		seen_file_names.add(fname)
		seen_urls.add(furl)
		if not _file_is_accessible(file_doc):
			restricted_count += 1
			return
		drawings.append(
			{
				"id": fname,
				"file_name": str(file_doc.get("file_name") or furl.rsplit("/", 1)[-1]),
				"file_url": furl,
				"is_private": cint(file_doc.get("is_private")),
				"source_doctype": source_doctype,
				"source_label": source_name,
			}
		)
		if spec_name and fname not in by_spec[spec_name]:
			by_spec[spec_name].append(fname)
		if item_code and fname not in by_item[item_code]:
			by_item[item_code].append(fname)

	def _scan_attached_files(dt: str, dn: str, *, spec_name: str = "", item_code: str = "") -> None:
		file_names = frappe.get_all(
			"File",
			filters={"attached_to_doctype": dt, "attached_to_name": dn},
			pluck="name",
			order_by="creation asc, name asc",
		)
		for fn in file_names:
			try:
				fdoc = frappe.get_doc("File", fn)
			except Exception:
				continue
			_consider_file_doc(fdoc, dt, dn, spec_name=spec_name, item_code=item_code)

	# 1. Directly attached to this Glass Processing Job
	if job.get("name"):
		_scan_attached_files("Glass Processing Job", job.name)

	# 2. Linked Glass Product Specifications (ONLY if caller can read the spec)
	spec_names = sorted(
		{
			str(r.get("glass_specification") or "").strip()
			for r in list(job.get("inputs") or []) + list(job.get("outputs") or []) + list(job.get("operations") or [])
			if str(r.get("glass_specification") or "").strip()
		}
	)
	for spec_name in spec_names:
		if not _safe_can_read("Glass Product Specification", spec_name):
			continue
		try:
			spec_doc = frappe.get_doc("Glass Product Specification", spec_name)
			for att in spec_doc.get("design_attachments") or []:
				url = str(att.get("design_file") or "").strip()
				if not url:
					continue
				existing_fn = frappe.db.get_value("File", {"file_url": url}, "name", order_by="creation asc")
				if not existing_fn:
					# Never fabricate or guess unverified File URLs.
					continue
				fdoc = frappe.get_doc("File", existing_fn)
				_consider_file_doc(fdoc, "Glass Product Specification", spec_name, spec_name=spec_name)
		except Exception:
			continue
		_scan_attached_files("Glass Product Specification", spec_name, spec_name=spec_name)

	# 3. Linked Items (ONLY if caller can read the item)
	item_codes = sorted(
		{
			str(r.get("cut_wip_item") or "").strip()
			for r in (job.get("inputs") or [])
			if str(r.get("cut_wip_item") or "").strip()
		}
		| {
			str(r.get("final_item") or "").strip()
			for r in (job.get("outputs") or [])
			if str(r.get("final_item") or "").strip()
		}
	)
	for ic in item_codes:
		if not _safe_can_read("Item", ic):
			continue
		_scan_attached_files("Item", ic, item_code=ic)

	# Map permitted drawing IDs per operation row
	by_operation: dict[str, list[str]] = {}
	all_job_drawing_ids = [d["id"] for d in drawings if d["source_doctype"] == "Glass Processing Job"]
	for op in job.get("operations") or []:
		op_id = str(op.get("name") or "")
		if not op_id:
			continue
		ids: list[str] = list(all_job_drawing_ids)
		sp = str(op.get("glass_specification") or "").strip()
		if sp and sp in by_spec:
			for fid in by_spec[sp]:
				if fid not in ids:
					ids.append(fid)
		# Also link drawings from matching SO item inputs/outputs
		soi = str(op.get("sales_order_item") or "").strip()
		if soi:
			for r in list(job.get("inputs") or []):
				if str(r.get("sales_order_item") or "").strip() == soi:
					r_sp = str(r.get("glass_specification") or "").strip()
					r_ic = str(r.get("cut_wip_item") or "").strip()
					for fid in list(by_spec.get(r_sp, [])) + list(by_item.get(r_ic, [])):
						if fid not in ids:
							ids.append(fid)
			for r in list(job.get("outputs") or []):
				if str(r.get("sales_order_item") or "").strip() == soi:
					r_ic = str(r.get("final_item") or "").strip()
					for fid in by_item.get(r_ic, []):
						if fid not in ids:
							ids.append(fid)
		by_operation[op_id] = ids

	return {
		"drawings": drawings,
		"restricted_count": restricted_count,
		"by_operation": by_operation,
	}


def _default_processing_warehouses() -> tuple[str, str]:
	"""Read-only lookup of configured Cut WIP and Final Goods warehouses (cost-free)."""
	if not frappe.db.exists("DocType", "Glass Factory Settings"):
		return "", ""
	vals = (
		frappe.db.get_value(
			"Glass Factory Settings",
			"Glass Factory Settings",
			["cut_wip_warehouse", "final_goods_warehouse"],
			as_dict=True,
		)
		or {}
	)
	return (
		str(vals.get("cut_wip_warehouse") or "").strip(),
		str(vals.get("final_goods_warehouse") or "").strip(),
	)


def _resolve_readonly_warehouses_from_stock_entry(
	se_name: str,
	*,
	role: str = "",
	outgoing: bool = False,
) -> dict[tuple[str, str], str]:
	"""Read-only non-cost warehouse lookup from Stock Entry Detail rows."""
	out: dict[tuple[str, str], str] = {}
	if not se_name or not frappe.db.exists("Stock Entry", se_name):
		return out
	rows = frappe.get_all(
		"Stock Entry Detail",
		filters={"parent": se_name, "parenttype": "Stock Entry"},
		fields=["item_code", "s_warehouse", "t_warehouse", "gf_source_item_role", "gf_sales_order_item"],
	)
	for r in rows:
		if outgoing:
			if not r.get("s_warehouse") or r.get("t_warehouse"):
				continue
			wh = str(r.get("s_warehouse") or "").strip()
		else:
			if not r.get("t_warehouse") or r.get("s_warehouse"):
				continue
			wh = str(r.get("t_warehouse") or "").strip()
		if not wh:
			continue
		if role and str(r.get("gf_source_item_role") or "") != role:
			continue
		ic = str(r.get("item_code") or "").strip()
		soi = str(r.get("gf_sales_order_item") or "").strip()
		out.setdefault((ic, soi), wh)
		out.setdefault((ic, ""), wh)
		out.setdefault(("", ""), wh)
	return out


def _pick_warehouse(
	wh_map: dict[tuple[str, str], str],
	item_code: str,
	soi: str,
	*fallbacks: str,
) -> str:
	"""Pick the best resolved warehouse name without ever inventing a fake warehouse."""
	ic = str(item_code or "").strip()
	soi_s = str(soi or "").strip()
	for key in ((ic, soi_s), (ic, "")):
		val = str(wh_map.get(key) or "").strip()
		if val:
			return val
	for fb in fallbacks:
		val = str(fb or "").strip()
		if val:
			return val
	return ""


def _resolve_readonly_batches_from_stock_entry(se_name: str, *, role: str, outgoing: bool) -> dict[tuple[str, str], list[str]]:
	"""Read-only batch lookup from an existing Stock Entry (supports SABB & direct batch_no)."""
	out: dict[tuple[str, str], list[str]] = defaultdict(list)
	if not se_name or not frappe.db.exists("Stock Entry", se_name):
		return out
	rows = frappe.get_all(
		"Stock Entry Detail",
		filters={"parent": se_name, "parenttype": "Stock Entry"},
		fields=["item_code", "s_warehouse", "t_warehouse", "batch_no", "serial_and_batch_bundle", "gf_source_item_role", "gf_sales_order_item"],
	)
	for r in rows:
		if outgoing and (not r.get("s_warehouse") or r.get("t_warehouse")):
			continue
		if not outgoing and (not r.get("t_warehouse") or r.get("s_warehouse")):
			continue
		if role and str(r.get("gf_source_item_role") or "") != role:
			continue
		key = (str(r.get("item_code") or ""), str(r.get("gf_sales_order_item") or ""))
		sabb = r.get("serial_and_batch_bundle")
		if sabb:
			for bn in frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": sabb, "parenttype": "Serial and Batch Bundle"},
				pluck="batch_no",
			):
				if bn and bn not in out[key]:
					out[key].append(str(bn))
		elif r.get("batch_no"):
			bn = str(r["batch_no"])
			if bn not in out[key]:
				out[key].append(bn)
	return out


def _resolve_readonly_cut_wip_batches(job, source_repack_names: list[str]) -> dict[tuple[str, str], list[str]]:
	"""Strictly read-only Cut WIP batch lookup (never calls ensure_output_batch)."""
	batches: dict[tuple[str, str], list[str]] = defaultdict(list)
	for se_name in source_repack_names:
		found = _resolve_readonly_batches_from_stock_entry(se_name, role=CUTTING_OUTPUT_ROLE, outgoing=False)
		for key, bns in found.items():
			for bn in bns:
				if bn not in batches[key]:
					batches[key].append(bn)
	# Also check existing Batch rows scoped to cutting_job for items without SE batch hits
	if job.get("cutting_job"):
		for row in job.get("inputs") or []:
			key = (str(row.get("cut_wip_item") or ""), str(row.get("sales_order_item") or ""))
			if batches.get(key):
				continue
			existing = frappe.get_all(
				"Batch",
				filters={"item": key[0], "gf_cutting_job": job.cutting_job},
				pluck="name",
				order_by="creation desc",
				limit=1,
			)
			for bn in existing:
				batches[key].append(str(bn))
	return dict(batches)


def _compute_source_wip_breakdown(job) -> tuple[list[dict[str, Any]], list[str], list[str]]:
	"""Compute per-source Cut WIP details, remaining WIP caps, and row-specific blockers.

	Never attributes all quantities to the first input row.
	"""
	cj_name = str(job.get("cutting_job") or "").strip()
	source_repacks: list[str] = []
	accepted_map: dict[str, float] = {}
	posted_map: dict[str, float] = {}
	other_alloc_map: dict[str, float] = {}
	cj_docstatus: int | None = None
	job_blockers: list[str] = []

	if cj_name and frappe.db.exists("Cutting Job", cj_name):
		cj = frappe.get_doc("Cutting Job", cj_name)
		cj_docstatus = cint(cj.docstatus)
		source_repacks = submitted_movements(flow=CUTTING_FLOW, cutting_job=cj_name)
		if cj_docstatus != 1:
			job_blockers.append(_("Source Cutting Job is not submitted."))
		if not source_repacks:
			job_blockers.append(_("No submitted cutting stock movement (Repack #1) exists for this source job."))
		accepted_map = accepted_cut_wip_qty_by_so_item(cj)
		other_alloc_map = allocated_processing_qty_by_so_item(cj_name, exclude_processing_job=job.name)
		posted_map = output_qty_by_sales_order_item(flow=CUTTING_FLOW, cutting_job=cj_name, job=cj) if source_repacks else {}
	elif cj_name:
		job_blockers.append(_("Linked Cutting Job was not found."))

	# Sum this job's input qty per sales_order_item to detect over-allocation honestly
	this_job_qty_by_soi: dict[str, float] = defaultdict(float)
	for row in job.get("inputs") or []:
		soi = str(row.get("sales_order_item") or "").strip()
		if soi:
			this_job_qty_by_soi[soi] += flt(row.get("qty"))

	item_meta_cache: dict[str, dict[str, Any]] = {}
	for row in job.get("inputs") or []:
		ic = str(row.get("cut_wip_item") or "").strip()
		if ic and ic not in item_meta_cache:
			item_meta_cache[ic] = frappe.db.get_value(
				"Item",
				ic,
				["gf_thickness_mm", "gf_base_glass_type"],
				as_dict=True,
			) or {}

	default_cut_wip_wh, _default_final_wh = _default_processing_warehouses()
	r1_wh_map: dict[tuple[str, str], str] = {}
	for se_name in source_repacks:
		found_wh = _resolve_readonly_warehouses_from_stock_entry(
			se_name, role=CUTTING_OUTPUT_ROLE, outgoing=False
		)
		for k, v in found_wh.items():
			r1_wh_map.setdefault(k, v)

	batches_map = _resolve_readonly_cut_wip_batches(job, source_repacks)
	inputs_out: list[dict[str, Any]] = []
	for row in job.get("inputs") or []:
		ic = str(row.get("cut_wip_item") or "").strip()
		soi = str(row.get("sales_order_item") or "").strip()
		so_name = str(row.get("sales_order") or "").strip()
		so_info = _readable_doc_info("Sales Order", so_name)
		im = item_meta_cache.get(ic) or {}
		qty = flt(row.get("qty"))
		length_mm = flt(row.get("length_mm"))
		width_mm = flt(row.get("width_mm"))
		unit_area = calculate_sheet_area_m2(length_mm, width_mm) or flt(row.get("area_m2"))
		total_area = flt(unit_area * qty, 6)
		resolved_wh = str(row.get("warehouse") or "").strip() or _pick_warehouse(
			r1_wh_map, ic, soi, default_cut_wip_wh
		)

		row_blockers: list[str] = []
		remaining_wip: float | None = None
		eligible_cap: float | None = None
		if cj_name and cj_docstatus == 1 and soi:
			accepted = flt(accepted_map.get(soi, 0.0))
			posted = flt(posted_map.get(soi, 0.0))
			other_used = flt(other_alloc_map.get(soi, 0.0))
			eligible_cap = min(accepted, posted)
			remaining_wip = max(0.0, flt(eligible_cap - other_used - flt(this_job_qty_by_soi.get(soi, 0.0)), 6))
			if posted <= 0:
				row_blockers.append(_("Zero posted Cut WIP available from Repack #1 for this order line."))
			elif other_used + flt(this_job_qty_by_soi.get(soi, 0.0)) > eligible_cap + 1e-6:
				row_blockers.append(
					_("Requested {0:g} piece(s) exceed available source WIP cap ({1:g} eligible, {2:g} allocated elsewhere).").format(
						flt(this_job_qty_by_soi.get(soi, 0.0)), eligible_cap, other_used
					)
				)
		elif cj_name and cj_docstatus != 1:
			row_blockers.append(_("Source Cutting Job is not submitted."))

		batch_nos = batches_map.get((ic, soi)) or batches_map.get((ic, "")) or []
		spec_name = str(row.get("glass_specification") or "").strip()
		spec_info = _readable_doc_info("Glass Product Specification", spec_name) if spec_name else {"name": None, "label": "", "readable": False}
		inputs_out.append(
			{
				"id": str(row.get("name") or ""),
				"idx": cint(row.get("idx")),
				"cut_wip_item": ic,
				"warehouse": resolved_wh,
				"batch_nos": batch_nos,
				"sales_order": so_info["name"],
				"sales_order_label": so_info["label"],
				"sales_order_readable": so_info["readable"],
				"sales_order_item": soi,
				"glass_specification": spec_info["name"],
				"glass_specification_label": spec_info["label"],
				"glass_specification_readable": spec_info["readable"],
				"length_mm": length_mm,
				"width_mm": width_mm,
				"thickness_mm": flt(im.get("gf_thickness_mm")),
				"glass_type": str(im.get("gf_base_glass_type") or ""),
				"qty": qty,
				"unit_area_m2": flt(unit_area, 6),
				"total_area_m2": total_area,
				"eligible_wip_cap": eligible_cap,
				"remaining_wip_qty": remaining_wip,
				"blockers": row_blockers,
			}
		)
		for b in row_blockers:
			if b not in job_blockers:
				job_blockers.append(b)

	return inputs_out, source_repacks, job_blockers


def _customer_summary(job) -> dict[str, Any]:
	cust_code = str(job.get("customer") or "").strip()
	cust_disp = str(job.get("customer_name") or job.get("customer_display") or "").strip()
	if not cust_code and cust_disp == "Multiple Customers":
		return {
			"customer": None,
			"label": _("Multiple Customers"),
			"readable": False,
			"multiple": True,
		}
	if not cust_code:
		# Check distinct customers on inputs/outputs
		custs = sorted(
			{
				str(r.get("customer") or "").strip()
				for r in list(job.get("inputs") or []) + list(job.get("outputs") or [])
				if str(r.get("customer") or "").strip()
			}
		)
		if len(custs) > 1:
			return {
				"customer": None,
				"label": _("Multiple Customers"),
				"readable": False,
				"multiple": True,
			}
		if len(custs) == 1:
			cust_code = custs[0]
	if not cust_code:
		return {"customer": None, "label": cust_disp or "—", "readable": False, "multiple": False}
	readable = _safe_can_read("Customer", cust_code)
	return {
		"customer": cust_code if readable else None,
		"label": (cust_disp or cust_code) if readable else _("Restricted Customer"),
		"readable": readable,
		"multiple": False,
	}


def _build_operations_payload(job, valid_actions: list[dict[str, str]], *, can_write: bool, drawing_by_op: dict[str, list[str]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
	allowed_action_map = {a["action"]: a for a in valid_actions}
	is_editable = bool(can_write and cint(job.docstatus) == 1 and str(job.status or "") not in ("Completed", "Cancelled"))

	ops_in = list(job.get("operations") or [])
	ops_in.sort(key=lambda r: (cint(r.get("idx")), str(r.get("name") or "")))

	operations_out: list[dict[str, Any]] = []
	completed = 0
	in_progress = 0
	pending = 0
	recommended_assigned = False

	for row in ops_in:
		op_id = str(row.get("name") or "")
		status = str(row.get("status") or "Pending")
		if status == "Completed":
			completed += 1
			tone = "done"
		elif status == "In Progress":
			in_progress += 1
			tone = "active"
		else:
			pending += 1
			tone = "pending"

		op_count = max(1, cint(row.get("operation_count") or 1))
		piece_qty = flt(row.get("qty"))
		start_key = f"start_operation::{op_id}"
		comp_key = f"complete_operation::{op_id}"

		action: str | None = None
		blocker = ""
		if is_editable:
			if comp_key in allowed_action_map:
				action = "complete"
			elif start_key in allowed_action_map:
				action = "start"
		elif cint(job.docstatus) == 0:
			blocker = _("Submit the Processing Job before running operations.")
		elif cint(job.docstatus) == 2 or str(job.status or "") == "Cancelled":
			blocker = _("Job is cancelled.")
		elif str(job.status or "") == "Completed":
			blocker = ""
		elif not can_write and status != "Completed":
			blocker = _("Read-only access.")

		recommended = False
		if action and not recommended_assigned:
			recommended = True
			recommended_assigned = True
			tone = "active"

		operations_out.append(
			{
				"id": op_id,
				"idx": cint(row.get("idx")),
				"operation": str(row.get("operation") or ""),
				"label": _operation_label(row),
				"operation_count": op_count,
				"piece_qty": piece_qty,
				"total_repetitions": flt(piece_qty * op_count, 3),
				"status": status,
				"tone": tone,
				"action": action,
				"action_key": start_key if action == "start" else (comp_key if action == "complete" else ""),
				"recommended": recommended,
				"blocker": blocker,
				"notes": str(row.get("notes") or ""),
				"sales_order_item": str(row.get("sales_order_item") or ""),
				"modified_by": str(row.get("modified_by") or ""),
				"modified": str(row.get("modified") or ""),
				"drawing_ids": list(drawing_by_op.get(op_id, [])),
				"supports_actual_qty": False,
				"supports_reject": False,
				"supports_qc": False,
			}
		)

	req_count = len(ops_in)
	progress_pct = round((completed / req_count) * 100, 1) if req_count > 0 else None
	progress = {
		"has_required_operations": req_count > 0,
		"required_count": req_count,
		"completed_count": completed,
		"in_progress_count": in_progress,
		"pending_count": pending,
		"progress_percent": progress_pct,
		"all_completed": completed == req_count,
	}
	return operations_out, progress


@frappe.whitelist()
def get_processing_job_workspace_context(processing_job: str) -> dict[str, Any]:
	"""Strictly read-only, cost-free workspace snapshot for Glass Processing Job."""
	job = frappe.get_doc("Glass Processing Job", processing_job)
	require_doc_permission(job, "read")

	docstatus = cint(job.docstatus)
	status = str(job.status or "Draft")
	can_write = bool(frappe.has_permission("Glass Processing Job", "write", doc=job))
	can_submit = bool(frappe.has_permission("Glass Processing Job", "submit", doc=job))
	can_cancel = bool(frappe.has_permission("Glass Processing Job", "cancel", doc=job))
	can_post = _can_post_processing_stock(job)

	inputs_out, source_repack_names, job_blockers = _compute_source_wip_breakdown(job)
	default_cut_wip_wh, default_final_wh = _default_processing_warehouses()
	linked_se = str(job.get("linked_stock_entry") or "").strip()
	movement_ds = _movement_state(job) if linked_se else None
	se_in_wh = (
		_resolve_readonly_warehouses_from_stock_entry(linked_se, role=CUTTING_OUTPUT_ROLE, outgoing=True)
		if linked_se and movement_ds in (0, 1)
		else {}
	)
	se_out_wh = (
		_resolve_readonly_warehouses_from_stock_entry(linked_se, role="Final", outgoing=False)
		if linked_se and movement_ds in (0, 1)
		else {}
	)
	for inp in inputs_out:
		inp["warehouse"] = _pick_warehouse(
			se_in_wh,
			inp["cut_wip_item"],
			inp["sales_order_item"],
			inp.get("warehouse") or "",
			default_cut_wip_wh,
		)
	outputs_out = [
		{
			"id": str(r.get("name") or ""),
			"idx": cint(r.get("idx")),
			"final_item": str(r.get("final_item") or ""),
			"warehouse": _pick_warehouse(
				se_out_wh,
				str(r.get("final_item") or ""),
				str(r.get("sales_order_item") or ""),
				str(r.get("warehouse") or ""),
				default_final_wh,
			),
			"sales_order": _readable_doc_info("Sales Order", r.get("sales_order"))["name"],
			"sales_order_label": _readable_doc_info("Sales Order", r.get("sales_order"))["label"],
			"sales_order_item": str(r.get("sales_order_item") or ""),
			"length_mm": flt(r.get("length_mm")),
			"width_mm": flt(r.get("width_mm")),
			"qty": flt(r.get("qty")),
			"area_m2": flt((calculate_sheet_area_m2(r.get("length_mm"), r.get("width_mm")) or flt(r.get("area_m2"))) * flt(r.get("qty")), 6),
		}
		for r in (job.get("outputs") or [])
	]

	drawings_info = _collect_permitted_drawings(job)
	valid_actions = get_valid_actions_for_doc(job)
	operations_out, progress = _build_operations_payload(
		job,
		valid_actions,
		can_write=can_write,
		drawing_by_op=drawings_info["by_operation"],
	)

	se_readable = _safe_can_read("Stock Entry", linked_se) if linked_se else False

	# 3 separate state domains: Document, Operations, Finished Stock
	doc_state = "Cancelled" if docstatus == 2 else ("Submitted" if docstatus == 1 else "Draft")
	if not progress["has_required_operations"]:
		ops_state = "No Operations Required"
	elif progress["all_completed"]:
		ops_state = "All Completed"
	elif progress["in_progress_count"] > 0:
		ops_state = "In Progress"
	elif progress["completed_count"] > 0:
		ops_state = "Partially Completed"
	else:
		ops_state = "Pending"

	if docstatus == 2 or status == "Cancelled":
		stock_state = "Cancelled"
	elif movement_ds == 2:
		stock_state = "Movement Cancelled"
	elif status in ("Final Stock Posted", "Completed") or movement_ds == 1:
		stock_state = "Posted"
	elif movement_ds == 0:
		stock_state = "Draft Movement"
	elif docstatus == 1 and progress["all_completed"]:
		stock_state = "Ready for Review"
	else:
		stock_state = "Unposted"

	# Summaries across inputs
	total_input_nos = flt(sum(i["qty"] for i in inputs_out), 3)
	total_input_area = flt(sum(i["total_area_m2"] for i in inputs_out), 6)
	total_output_nos = flt(sum(o["qty"] for o in outputs_out), 3)
	total_output_area = flt(sum(o["area_m2"] for o in outputs_out), 6)
	dims_set = list(dict.fromkeys(f"{i['length_mm']:g}×{i['width_mm']:g} mm" for i in inputs_out if i["length_mm"] > 0 and i["width_mm"] > 0))
	thick_set = list(dict.fromkeys(f"{i['thickness_mm']:g} mm" for i in inputs_out if i["thickness_mm"] > 0))
	types_set = list(dict.fromkeys(i["glass_type"] for i in inputs_out if i["glass_type"]))

	cj_info = _readable_doc_info("Cutting Job", job.get("cutting_job"))
	src_moves = [_readable_doc_info("Stock Entry", se_name) for se_name in source_repack_names]
	empty_legacy = bool(docstatus == 0 and job.get("name") and is_empty_legacy_processing_draft(job.name))
	cancel_blockers = (
		get_cancellation_blockers("Glass Processing Job", job.name)
		if docstatus == 1
		else {"applicable": False, "blocked": False, "blockers": [], "reversal_order": ""}
	)

	can_complete = bool(can_write and docstatus == 1 and status == "Final Stock Posted")
	can_recover = bool(can_post and docstatus == 1 and linked_se and movement_ds == 2)
	can_review = bool(docstatus in (1, 2) or (docstatus == 0 and bool(inputs_out)))

	return omit_cost_fields(
		{
			"processing_job": job.name,
			"modified": str(job.modified or ""),
			"docstatus": docstatus,
			"status": status,
			"company": str(job.company or ""),
			"cutting_job": cj_info["name"],
			"cutting_job_label": cj_info["label"],
			"cutting_job_readable": cj_info["readable"],
			"source_movements": src_moves,
			"customer": _customer_summary(job),
			"inputs": inputs_out,
			"outputs": outputs_out,
			"total_input_nos": total_input_nos,
			"total_input_area_m2": total_input_area,
			"total_output_nos": total_output_nos,
			"total_output_area_m2": total_output_area,
			"size_summary": ", ".join(dims_set) if dims_set else "—",
			"thickness_summary": ", ".join(thick_set) if thick_set else "—",
			"glass_type_summary": ", ".join(types_set) if types_set else "Glass",
			"states": {
				"document": doc_state,
				"operations": ops_state,
				"stock": stock_state,
			},
			"progress": progress,
			"operations": operations_out,
			"drawings": drawings_info["drawings"],
			"restricted_drawings_count": drawings_info["restricted_count"],
			"linked_stock_entry": linked_se if se_readable else None,
			"linked_stock_entry_label": linked_se if se_readable else (_("Restricted Stock Entry") if linked_se else ""),
			"linked_stock_entry_readable": se_readable,
			"movement_docstatus": movement_ds,
			"is_empty_legacy_draft": empty_legacy,
			"job_blockers": job_blockers,
			"cancellation_blockers": cancel_blockers,
			"capabilities": {
				"can_write": can_write,
				"can_submit": can_submit,
				"can_cancel": can_cancel,
				"can_post_processing_stock": can_post,
				"can_open_stock_entry": bool(linked_se and se_readable),
				"can_review_output": can_review,
				"can_recover_cancelled_movement": can_recover,
				"can_complete_job": can_complete,
			},
		}
	)


@frappe.whitelist()
def run_processing_workspace_action(
	processing_job: str,
	action: str,
	expected_modified: str,
) -> dict[str, Any]:
	"""Revision-checked action runner for Processing Job workspace controls.

	Stock posting actions (create/submit Repack #2) are intentionally routed through
	the dedicated Output Review dialog and ``submit_reviewed_processing_stock_movement``.
	"""
	if action in ("create_final_stock_movement", "submit_final_stock_movement"):
		frappe.throw(_("Use Review Finished Goods Output to create or submit the final stock movement."))

	job = frappe.get_doc("Glass Processing Job", processing_job)
	require_doc_permission(job, "write")
	locked = lock_job("Glass Processing Job", processing_job)
	require_doc_permission(locked, "write")
	_check_expected_modified_strict(locked.modified, expected_modified, locked.name)

	if action == "recover_cancelled_movement":
		require_stock_movement_authority(locked, PROCESSING_FLOW)

	valid_actions = {row["action"] for row in get_valid_actions_for_doc(locked)}
	if action not in valid_actions:
		frappe.throw(_("This action is not valid for the current Processing Job state. Refresh and try again."))

	result = locked.run_action(action)
	locked.reload()
	return omit_cost_fields(
		{
			"ok": True,
			"message": (result or {}).get("message") or _("Action completed."),
			"processing_job": locked.name,
			"status": str(locked.status or ""),
			"modified": str(locked.modified or ""),
		}
	)


def _lookup_readonly_cut_wip_rate(
	job,
	item_code: str,
	warehouse: str,
	batch_no: str,
	qty: float,
) -> float:
	"""Strictly read-only provisional Cut WIP rate lookup (handles ERPNext v16 SABB).

	Order:
	1. ``get_incoming_rate`` (with batch_no when known)
	2. ``posted_cut_wip_material_rate`` (with batch_no when known)
	3. ``posted_cut_wip_material_rate`` (with empty batch_no — matches SABB-backed R1 receipts)
	4. ``_resolve_read_only_source_valuation`` (``Bin.valuation_rate`` fallback)
	"""
	if not item_code or not warehouse:
		return 0.0
	try:
		from erpnext.stock.utils import get_incoming_rate
		from frappe.utils import nowdate, nowtime

		rate = flt(
			get_incoming_rate(
				frappe._dict(
					{
						"item_code": item_code,
						"warehouse": warehouse,
						"posting_date": nowdate(),
						"posting_time": nowtime(),
						"qty": -abs(flt(qty) or 1.0),
						"company": job.company,
						"batch_no": batch_no or None,
					}
				),
				raise_error_if_no_rate=False,
			)
		)
		if rate > 0:
			return rate
	except Exception:
		pass

	for probe_bn in (batch_no, "") if batch_no else ("",):
		try:
			probe_row = frappe._dict(item_code=item_code, s_warehouse=warehouse, batch_no=probe_bn)
			rate = flt(posted_cut_wip_material_rate(frappe._dict(gf_cutting_job=job.cutting_job), probe_row))
			if rate > 0:
				return rate
		except Exception:
			pass

	try:
		ro = _resolve_read_only_source_valuation(job.company, item_code, warehouse, batch_no)
		rate = flt(ro.get("rate") or 0.0)
		if rate > 0:
			return rate
	except Exception:
		pass
	return 0.0


def _compute_read_only_processing_valuation(
	job,
	se_doc,
	movement_docstatus: int | None,
	*,
	resolved_inputs: list[dict[str, Any]] | None = None,
	resolved_outputs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
	"""Compute provisional vs posted 3-component valuation strictly for authorized cost viewers."""
	currency = frappe.get_cached_value("Company", job.company, "default_currency") or ""
	settings = frappe.get_single("Glass Factory Settings") if frappe.db.exists("DocType", "Glass Factory Settings") else None
	cap_enabled = bool(settings and cint(settings.get("capitalize_processing_costs")))
	default_cut_wip_wh, _default_final_wh = _default_processing_warehouses()
	inputs_src = resolved_inputs if resolved_inputs is not None else list(job.get("inputs") or [])
	outputs_src = resolved_outputs if resolved_outputs is not None else list(job.get("outputs") or [])
	total_out_qty = flt(sum(flt(o.get("qty")) for o in outputs_src), 6)

	if se_doc is not None and movement_docstatus in (0, 1):
		wip_val = 0.0
		proc_val = flt(sum(flt(c.get("amount")) for c in (se_doc.get("additional_costs") or [])), 2)
		fin_val = 0.0
		se_out_qty = 0.0
		in_vals: list[dict[str, Any]] = []
		out_vals: list[dict[str, Any]] = []
		for r in se_doc.get("items") or []:
			row_qty = flt(r.get("qty") or r.get("transfer_qty"))
			if r.get("s_warehouse") and not r.get("t_warehouse"):
				amt = flt(
					r.get("basic_amount")
					or r.get("amount")
					or (flt(r.get("basic_rate") or r.get("valuation_rate")) * row_qty),
					2,
				)
				wip_val = flt(wip_val + amt, 2)
				in_vals.append(
					{
						"item_code": str(r.get("item_code") or ""),
						"sales_order_item": str(r.get("gf_sales_order_item") or ""),
						"qty": row_qty,
						"rate": flt(r.get("basic_rate") or (amt / row_qty if row_qty else 0.0), 2),
						"amount": amt,
					}
				)
			elif r.get("t_warehouse") and not r.get("s_warehouse"):
				# basic_amount holds material portion; ERPNext's amount includes additional_cost
				row_amt = flt(
					r.get("amount")
					or (flt(r.get("basic_amount")) + flt(r.get("additional_cost")))
					or (flt(r.get("valuation_rate")) * row_qty),
					2,
				)
				fin_val = flt(fin_val + row_amt, 2)
				se_out_qty = flt(se_out_qty + row_qty, 6)
				out_vals.append(
					{
						"item_code": str(r.get("item_code") or ""),
						"sales_order_item": str(r.get("gf_sales_order_item") or ""),
						"qty": row_qty,
						"rate": flt(row_amt / row_qty, 2) if row_qty else 0.0,
						"amount": row_amt,
					}
				)
		if wip_val <= 0 and flt(se_doc.get("total_outgoing_value")) > 0:
			wip_val = flt(se_doc.get("total_outgoing_value"), 2)
		# Read-only fallback if a draft voucher has unrated outgoing rows
		wip_val_out: float | None = wip_val
		if wip_val <= 0:
			fb_wip = 0.0
			all_fb_rated = bool(inputs_src)
			for row in inputs_src:
				qty = flt(row.get("qty"))
				ic = str(row.get("cut_wip_item") or "").strip()
				wh = str(row.get("warehouse") or default_cut_wip_wh).strip()
				bns = row.get("batch_nos") or []
				bn = str(bns[0]) if bns else ""
				rate = _lookup_readonly_cut_wip_rate(job, ic, wh, bn, qty)
				if rate > 0:
					fb_wip = flt(fb_wip + flt(rate * qty, 2), 2)
				else:
					all_fb_rated = False
			if all_fb_rated and fb_wip > 0:
				wip_val_out = fb_wip
			elif not all_fb_rated:
				wip_val_out = None
		if fin_val <= 0 and wip_val_out is not None and (wip_val_out + proc_val) > 0:
			fin_val = flt(wip_val_out + proc_val, 2)
		fin_val_out: float | None = fin_val if (fin_val > 0 or wip_val_out is not None) else None
		eff_out_qty = se_out_qty or total_out_qty
		unit_rate = flt(fin_val_out / eff_out_qty, 2) if (fin_val_out is not None and eff_out_qty > 0) else None
		return {
			"basis": _("Posted Voucher") if movement_docstatus == 1 else _("Provisional — Draft Voucher"),
			"is_provisional": movement_docstatus != 1,
			"currency": currency,
			"capitalize_processing_costs": cap_enabled,
			"consumed_wip_value": wip_val_out,
			"processing_cost_value": proc_val,
			"finished_goods_value": fin_val_out,
			"finished_goods_unit_rate": unit_rate,
			"total_output_qty": eff_out_qty,
			"input_valuations": in_vals,
			"output_valuations": out_vals,
		}

	# Read-only provisional estimate before any draft exists (or after cancelled movement; zero writes)
	wip_val = 0.0
	all_wip_rated = True
	in_vals = []
	for row in inputs_src:
		qty = flt(row.get("qty"))
		ic = str(row.get("cut_wip_item") or "").strip()
		wh = str(row.get("warehouse") or default_cut_wip_wh).strip()
		bns = row.get("batch_nos") or []
		bn = str(bns[0]) if bns else ""
		rate = _lookup_readonly_cut_wip_rate(job, ic, wh, bn, qty)
		if rate > 0:
			amt = flt(rate * qty, 2)
			wip_val = flt(wip_val + amt, 2)
			in_vals.append(
				{
					"item_code": ic,
					"sales_order_item": str(row.get("sales_order_item") or ""),
					"qty": qty,
					"rate": flt(rate, 2),
					"amount": amt,
				}
			)
		else:
			all_wip_rated = False
			in_vals.append(
				{
					"item_code": ic,
					"sales_order_item": str(row.get("sales_order_item") or ""),
					"qty": qty,
					"rate": None,
					"amount": None,
				}
			)

	proc_val = flt(compute_processing_job_internal_cost(job, job.company), 2) if cap_enabled else 0.0
	fin_val_pre = flt(wip_val + proc_val, 2) if all_wip_rated else None
	unit_rate_pre = flt(fin_val_pre / total_out_qty, 2) if (fin_val_pre is not None and total_out_qty > 0) else None
	line_costs = compute_processing_job_line_costs(job, job.company) if cap_enabled else {}
	out_vals = []
	for row in outputs_src:
		qty = flt(row.get("qty"))
		soi = str(row.get("sales_order_item") or "")
		out_vals.append(
			{
				"item_code": str(row.get("final_item") or ""),
				"sales_order_item": soi,
				"qty": qty,
				"estimated_processing_cost": flt(line_costs.get(soi, 0.0), 2) if cap_enabled else 0.0,
			}
		)

	return {
		"basis": _("Provisional Estimate"),
		"is_provisional": True,
		"currency": currency,
		"capitalize_processing_costs": cap_enabled,
		"consumed_wip_value": wip_val if all_wip_rated else None,
		"processing_cost_value": proc_val,
		"finished_goods_value": fin_val_pre,
		"finished_goods_unit_rate": unit_rate_pre,
		"total_output_qty": total_out_qty,
		"input_valuations": in_vals,
		"output_valuations": out_vals,
	}


@frappe.whitelist()
def get_processing_output_review(processing_job: str) -> dict[str, Any]:
	"""Read-only review of Finished Goods output & Repack #2 prior to draft creation or submit.

	Performs ZERO database writes (no draft creation, no batch creation).
	Uses strict server-side allowlist + recursive omission when ``not can_view_costs()``.
	"""
	job = frappe.get_doc("Glass Processing Job", processing_job)
	require_doc_permission(job, "read")

	allow_costs = bool(can_view_costs())
	can_post = _can_post_processing_stock(job)
	docstatus = cint(job.docstatus)
	status = str(job.status or "Draft")

	inputs_out, source_repack_names, wip_blockers = _compute_source_wip_breakdown(job)
	default_cut_wip_wh, default_final_wh = _default_processing_warehouses()

	linked_se = str(job.get("linked_stock_entry") or "").strip()
	movement_docstatus: int | None = None
	movement_modified = ""
	movement_readable = False
	se_doc = None
	if linked_se and frappe.db.exists("Stock Entry", linked_se):
		movement_docstatus = cint(frappe.db.get_value("Stock Entry", linked_se, "docstatus"))
		movement_readable = _safe_can_read("Stock Entry", linked_se)
		if movement_readable or can_post:
			movement_modified = str(frappe.db.get_value("Stock Entry", linked_se, "modified") or "")
		if movement_readable or allow_costs:
			try:
				se_doc = frappe.get_doc("Stock Entry", linked_se)
			except Exception:
				se_doc = None

	se_in_wh = (
		_resolve_readonly_warehouses_from_stock_entry(linked_se, role=CUTTING_OUTPUT_ROLE, outgoing=True)
		if linked_se and movement_docstatus in (0, 1)
		else {}
	)
	se_out_wh = (
		_resolve_readonly_warehouses_from_stock_entry(linked_se, role="Final", outgoing=False)
		if linked_se and movement_docstatus in (0, 1)
		else {}
	)

	final_batches_map = (
		_resolve_readonly_batches_from_stock_entry(linked_se, role="Final", outgoing=False)
		if linked_se and movement_docstatus in (0, 1)
		else {}
	)
	wip_batches_from_se = (
		_resolve_readonly_batches_from_stock_entry(linked_se, role=CUTTING_OUTPUT_ROLE, outgoing=True)
		if linked_se and movement_docstatus in (0, 1)
		else {}
	)
	for inp in inputs_out:
		se_bns = wip_batches_from_se.get((inp["cut_wip_item"], inp["sales_order_item"])) or []
		if se_bns:
			inp["batch_nos"] = se_bns
		inp["warehouse"] = _pick_warehouse(
			se_in_wh,
			inp["cut_wip_item"],
			inp["sales_order_item"],
			inp.get("warehouse") or "",
			default_cut_wip_wh,
		)

	outputs_out = []
	for row in job.get("outputs") or []:
		so_info = _readable_doc_info("Sales Order", row.get("sales_order"))
		ic = str(row.get("final_item") or "").strip()
		soi = str(row.get("sales_order_item") or "").strip()
		qty = flt(row.get("qty"))
		unit_area = calculate_sheet_area_m2(row.get("length_mm"), row.get("width_mm")) or flt(row.get("area_m2"))
		outputs_out.append(
			{
				"final_item": ic,
				"warehouse": _pick_warehouse(
					se_out_wh,
					ic,
					soi,
					str(row.get("warehouse") or ""),
					default_final_wh,
				),
				"batch_nos": list(final_batches_map.get((ic, soi)) or final_batches_map.get((ic, "")) or []),
				"sales_order": so_info["name"],
				"sales_order_label": so_info["label"],
				"sales_order_readable": so_info["readable"],
				"sales_order_item": soi,
				"length_mm": flt(row.get("length_mm")),
				"width_mm": flt(row.get("width_mm")),
				"qty": qty,
				"area_m2": flt(unit_area * qty, 6),
			}
		)

	ops = list(job.get("operations") or [])
	pending_labels = [_operation_label(r) for r in ops if str(r.get("status") or "Pending") != "Completed"]
	ops_summary = {
		"required_count": len(ops),
		"completed_count": len(ops) - len(pending_labels),
		"all_completed": len(pending_labels) == 0,
		"pending_labels": pending_labels,
	}

	blockers: list[str] = list(wip_blockers)
	if docstatus == 0:
		blockers.append(_("Submit the Glass Processing Job before creating or posting a final stock movement."))
	elif docstatus == 2 or status == "Cancelled":
		blockers.append(_("Glass Processing Job is cancelled."))
	if pending_labels:
		blockers.append(_("Complete all required operations first: {0}.").format(", ".join(pending_labels)))
	if movement_docstatus == 2:
		blockers.append(_("Linked final stock movement is cancelled. Recover it before creating a replacement."))

	# Check missing capitalization settings honestly without leaking rates/amounts
	if docstatus == 1 and not pending_labels and movement_docstatus != 1 and frappe.db.exists("DocType", "Glass Factory Settings"):
		if cint(frappe.db.get_single_value("Glass Factory Settings", "capitalize_processing_costs")):
			missing_ops = missing_operation_cost_rates(job, job.company)
			if missing_ops:
				blockers.append(
					_("Processing capitalization requires confirmed settings for: {0}.").format(", ".join(missing_ops))
				)

	is_posted = bool(movement_docstatus == 1 or status in ("Final Stock Posted", "Completed"))
	has_blocking_issues = bool(docstatus != 1 or pending_labels or wip_blockers)

	can_create_draft = bool(can_post and not linked_se and not has_blocking_issues and not is_posted)
	can_submit = bool(can_post and linked_se and movement_docstatus == 0 and not has_blocking_issues)
	can_open_se = bool(linked_se and movement_readable)
	can_recover = bool(can_post and docstatus == 1 and linked_se and movement_docstatus == 2)
	can_complete = bool(
		frappe.has_permission("Glass Processing Job", "write", doc=job)
		and docstatus == 1
		and status == "Final Stock Posted"
	)

	handoff_message = ""
	if not can_post and docstatus == 1 and not is_posted:
		handoff_message = _(
			"You can review this finished goods output, but you do not have processing stock-posting authority. "
			"Hand off to a Glass Processing Operator, Glass Stock User, or Glass Manager."
		)

	expose_se_id = bool(linked_se and (movement_readable or can_post))
	cj_info = _readable_doc_info("Cutting Job", job.get("cutting_job"))
	src_moves = [_readable_doc_info("Stock Entry", sn) for sn in source_repack_names]

	# Explicit non-cost allowlist
	payload: dict[str, Any] = {
		"processing_job": job.name,
		"job_modified": str(job.modified or ""),
		"docstatus": docstatus,
		"status": status,
		"company": str(job.company or ""),
		"cutting_job": cj_info["name"],
		"cutting_job_label": cj_info["label"],
		"cutting_job_readable": cj_info["readable"],
		"source_movements": src_moves,
		"inputs": inputs_out,
		"outputs": outputs_out,
		"operations_summary": ops_summary,
		"blockers": blockers,
		"is_posted": is_posted,
		"linked_stock_entry": linked_se if expose_se_id else None,
		"linked_stock_entry_label": linked_se if expose_se_id else (_("Restricted Stock Entry") if linked_se else ""),
		"movement_docstatus": movement_docstatus,
		"movement_modified": movement_modified if expose_se_id else "",
		"movement_readable": movement_readable,
		"can_create_draft_movement": can_create_draft,
		"can_open_stock_entry": can_open_se,
		"can_submit_movement": can_submit,
		"can_recover_cancelled_movement": can_recover,
		"can_complete_job": can_complete,
		"handoff_message": handoff_message,
	}

	if allow_costs:
		payload["can_view_costs"] = True
		payload["valuation"] = _compute_read_only_processing_valuation(
			job,
			se_doc,
			movement_docstatus,
			resolved_inputs=inputs_out,
			resolved_outputs=outputs_out,
		)
		return payload

	return omit_cost_fields(payload)


@frappe.whitelist()
def submit_reviewed_processing_stock_movement(
	processing_job: str,
	stock_entry: str,
	confirmed: Any,
	expected_job_modified: str,
	expected_stock_entry_modified: str,
) -> dict[str, Any]:
	"""Explicitly submit an already-created, reviewed draft Repack #2 Stock Entry.

	Required parameters with NO permissive defaults. Fails closed without silently
	creating a replacement draft if the voucher is missing, unlinked, replaced, or stale.
	Never trusts client amounts, item IDs, or quantities.
	"""
	_assert_strict_confirmed(confirmed)
	pj_name = str(processing_job or "").strip()
	se_name = str(stock_entry or "").strip()
	if not pj_name:
		frappe.throw(_("Processing Job ID is required."))
	if not se_name:
		frappe.throw(_("Create and review a draft finished goods movement before submitting."))
	if not str(expected_job_modified or "").strip():
		frappe.throw(_("Reviewed Processing Job revision is required. Refresh and review again."))
	if not str(expected_stock_entry_modified or "").strip():
		frappe.throw(_("Reviewed Stock Entry revision is required. Refresh and review again."))

	job = frappe.get_doc("Glass Processing Job", pj_name)
	require_doc_permission(job, "read")
	require_stock_movement_authority(job, PROCESSING_FLOW)

	locked = lock_job("Glass Processing Job", pj_name)
	require_stock_movement_authority(locked, PROCESSING_FLOW)

	if cint(locked.docstatus) != 1:
		frappe.throw(_("Submit the Processing Job before posting a final stock movement."))
	if str(locked.status or "") in ("Completed", "Cancelled"):
		frappe.throw(_("Processing Job {0} is {1} and cannot post stock.").format(locked.name, locked.status))

	# Strict linked draft identity check BEFORE any revision or submit call (zero auto-create!)
	current_linked = str(locked.get("linked_stock_entry") or "").strip()
	if not current_linked:
		frappe.throw(
			_("No draft finished goods movement is linked to {0}. Refresh and create a draft for review before submitting.").format(
				locked.name
			)
		)
	if current_linked != se_name:
		frappe.throw(
			_("The linked finished goods movement changed since your review. Refresh and review the current movement before submitting.")
		)

	_check_expected_modified_strict(locked.modified, expected_job_modified, locked.name)
	guard_linked_movement(locked, flow=PROCESSING_FLOW)

	if not frappe.db.exists("Stock Entry", se_name):
		frappe.throw(_("Draft Stock Entry {0} no longer exists. Refresh and review before submitting.").format(se_name))

	se = frappe.get_doc("Stock Entry", se_name, for_update=True)
	if str(se.company or "") != str(locked.company or ""):
		frappe.throw(
			_("Stock Entry company ({0}) does not match Processing Job company ({1}).").format(
				se.company, locked.company
			)
		)
	assert_movement_belongs(
		se,
		flow=PROCESSING_FLOW,
		cutting_job=locked.cutting_job,
		processing_job=locked.name,
	)
	if cint(se.docstatus) == 2:
		frappe.throw(_("Stock Entry {0} is cancelled and cannot be submitted.").format(se.name))
	if cint(se.docstatus) == 1:
		frappe.throw(
			_("Stock Entry {0} is already submitted. Refresh the review before retrying.").format(se.name)
		)
	if cint(se.docstatus) != 0:
		frappe.throw(_("Stock Entry {0} is not a draft movement.").format(se.name))

	_check_expected_modified_strict(se.modified, expected_stock_entry_modified, se.name)

	# Reject if any other submitted Repack #2 already exists for this job
	other_submitted = [
		n for n in submitted_movements(flow=PROCESSING_FLOW, processing_job=locked.name) if n != se.name
	]
	if other_submitted:
		frappe.throw(
			_("Submitted final stock movement {0} already exists for Processing Job {1}.").format(
				", ".join(other_submitted), locked.name
			)
		)

	# Revalidate company, inputs/outputs (source WIP cap), and operations under lock
	locked._validate_company_consistency()
	locked._validate_inputs_outputs()
	locked._validate_operations_completed()

	# Submit directly under the already-held row locks inside a savepoint so
	# we never re-enter lock_job() with allow_snapshot_reset=True (which would
	# roll back and drop both row locks and the savepoint while transaction_writes==0)
	# and never trigger an auto-create fallback. Any mid-submit exception rolls back
	# cleanly to the savepoint.
	sp_name = f"gf_proc_r2_{frappe.generate_hash(length=8)}"
	frappe.db.savepoint(sp_name)
	try:
		# Glass Processing Operator intentionally lacks Stock Entry DocPerms because
		# Stock Entry cost fields are permlevel=0. Set ignore_permissions strictly on
		# `se` ONLY after require_stock_movement_authority + belonging + company match
		# succeeded; Serial and Batch Bundle and Batch remain under real DocPerms.
		if not frappe.has_permission("Stock Entry", "submit", doc=se):
			se.flags.ignore_permissions = True
		se.submit()
		se.reload()
		if cint(se.docstatus) != 1:
			frappe.throw(
				_("Stock Entry {0} is not submitted, so the Processing Job was not marked as posted.").format(se.name)
			)
		for row in locked.get("outputs") or []:
			if row.sales_order_item:
				locked._update_so_item(row.sales_order_item, {"gf_processing_job": locked.name})
		mark_posted_after_submit(locked, se.name)
	except Exception:
		frappe.db.rollback(save_point=sp_name)
		raise
	locked.reload()
	return omit_cost_fields(
		{
			"ok": True,
			"stock_entry": se.name,
			"processing_job": locked.name,
			"status": str(locked.status or ""),
			"modified": str(locked.modified or ""),
			"message": _("Final stock movement submitted."),
		}
	)

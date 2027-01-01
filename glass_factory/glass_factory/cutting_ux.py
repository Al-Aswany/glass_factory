"""UX-1A operational simplification backend services for Glass Factory.

Provides:
- Read-only cutting execution preview (Defect 2A — never writes to DB, never mutates persisted fields)
- Transactional save helper for Record Cutting Results dialog (row-keyed, allowlisted, concurrency-safe)
- Shared server-side processing start eligibility (Defect 2B — Cutting Job & Glass Cutting Repack SE)
- Guided Cutting Job workspace context and deterministic primary-action resolver
- Read-only cutting output review with strict recursive cost omission and reviewed submission wrapper
- Read-only cancellation blocker discovery respecting caller read permissions

Zero manual commits, zero DocType schema changes, zero changes to protected posting/valuation modules.
"""

from __future__ import annotations

import copy
import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, flt

from glass_factory.glass_factory.authorization import (
	can_manage_optimization,
	can_record_execution,
	can_reopen_execution,
	can_view_costs,
	has_stock_movement_authority,
	require_doc_permission,
	require_execution_access,
	require_stock_movement_authority,
)
from glass_factory.glass_factory.cutting_area import (
	compute_cutting_job_area_balance,
	is_missing_qty,
)
from glass_factory.glass_factory.cutting_execution import (
	EXECUTION_STATUS_CONFIRMED,
	EXECUTION_STATUS_IN_PROGRESS,
	EXECUTION_STATUS_LEGACY,
	EXECUTION_STATUS_NOT_STARTED,
	INVENTORY_PRODUCING_REMNANT_STATUSES,
	REMNANT_STATUS_ADDITIONAL,
	REMNANT_STATUS_DAMAGED_LOST,
	REMNANT_STATUS_PENDING,
	REMNANT_STATUS_RECOVERED,
	VALID_REMNANT_STATUSES,
	assert_execution_confirmed_for_posting,
	build_execution_summary_payload,
	eligible_processing_qty_for_piece,
	extract_plan_execution_blueprint,
	get_sales_order_item_demand_summary,
	is_whole_mm,
	reconcile_cutting_execution,
)
from glass_factory.glass_factory.item_resolver import calculate_sheet_area_m2
from glass_factory.glass_factory.manufacturing_outcomes import (
	get_cutting_job_stock_outcomes,
	get_processing_outcomes_by_cutting_job,
	is_total_material_loss_job,
)
from glass_factory.glass_factory.stock_movements import (
	CUTTING_FLOW,
	CUTTING_OUTPUT_ROLE,
	PROCESSING_FLOW,
	assert_movement_belongs,
	guard_linked_movement,
	lock_job,
	mark_posted_after_submit,
	submitted_movements,
)

# Forbidden substrings stripped recursively when caller lacks cost access or endpoint is cost-free.
COST_KEY_SUBSTRINGS: tuple[str, ...] = (
	"cost",
	"rate",
	"valuation",
	"price",
	"profit",
	"currency",
	"amount",
	"margin",
	"bincost",
	"netcost",
	"leftovervalue",
)

EDITABLE_PIECE_FIELDS: tuple[str, ...] = (
	"qty_cut",
	"qty_broken",
	"broken_reason",
	"execution_notes",
)

EDITABLE_REMNANT_FIELDS: tuple[str, ...] = (
	"recovery_status",
	"length_mm",
	"width_mm",
	"qty",
	"rack_location",
	"variance_reason",
	"notes",
)

EDITABLE_ALLOC_FIELDS: tuple[str, ...] = (
	"qty_cut",
	"qty_broken",
	"broken_reason",
)


def _is_cost_key(key: Any) -> bool:
	kl = str(key).lower()
	return any(sub in kl for sub in COST_KEY_SUBSTRINGS)


def omit_cost_fields(obj: Any) -> Any:
	"""Recursively omit all cost, rate, valuation, price, profit, currency, amount, and margin keys."""
	if isinstance(obj, Mapping):
		return {
			k: omit_cost_fields(v)
			for k, v in obj.items()
			if not _is_cost_key(k)
		}
	if isinstance(obj, list):
		return [omit_cost_fields(item) for item in obj]
	if isinstance(obj, tuple):
		return [omit_cost_fields(item) for item in obj]
	return obj


def _parse_json_arg(val: Any, default: Any = None) -> Any:
	if val is None or val == "":
		return default
	if isinstance(val, str):
		parsed = json.loads(val)
		return parsed
	return val


def _safe_can_read(doctype: str, name: str | None) -> bool:
	if not name:
		return False
	try:
		if not frappe.db.exists(doctype, name):
			return False
		return bool(frappe.has_permission(doctype, "read", doc=name))
	except Exception:
		return False


def _can_create_doctype(doctype: str, company: str | None = None) -> bool:
	try:
		if frappe.session.user == "Administrator":
			return True
		probe = frappe.new_doc(doctype)
		if company and hasattr(probe, "meta") and probe.meta.has_field("company"):
			probe.company = company
		return bool(frappe.has_permission(doctype, "create", doc=probe))
	except Exception:
		return False


def _can_post_cutting_stock(job) -> bool:
	try:
		return bool(has_stock_movement_authority(job, CUTTING_FLOW))
	except Exception:
		return False


def _parse_whole_count(value: Any, label: str, *, allow_blank: bool = False) -> float | None:
	if is_missing_qty(value):
		if allow_blank:
			return None
		frappe.throw(_("{0}: whole non-negative integer is required.").format(label))
	if isinstance(value, bool):
		frappe.throw(_("{0}: invalid boolean quantity value.").format(label))
	try:
		dec = Decimal(str(value).strip())
	except (InvalidOperation, ValueError, TypeError):
		frappe.throw(_("{0}: '{1}' is not a valid whole number.").format(label, value))
	if not dec.is_finite():
		frappe.throw(_("{0}: quantity must be finite.").format(label))
	if dec < 0:
		frappe.throw(_("{0}: quantity cannot be negative ({1}).").format(label, value))
	if dec != dec.to_integral_value():
		frappe.throw(_("{0}: quantity must be a whole integer ({1}).").format(label, value))
	return float(dec)


def _parse_dim_mm(value: Any, label: str, *, allow_zero: bool = True) -> float:
	if is_missing_qty(value):
		return 0.0
	if isinstance(value, bool):
		frappe.throw(_("{0}: invalid dimension value.").format(label))
	try:
		dec = Decimal(str(value).strip())
	except (InvalidOperation, ValueError, TypeError):
		frappe.throw(_("{0}: '{1}' is not a valid millimetre dimension.").format(label, value))
	if not dec.is_finite():
		frappe.throw(_("{0}: dimension must be finite.").format(label))
	if dec < 0 or (not allow_zero and dec == 0):
		frappe.throw(_("{0}: dimension must be positive ({1} mm).").format(label, value))
	if not is_whole_mm(float(dec)):
		frappe.throw(_("{0}: dimension must be a whole integer in mm ({1}).").format(label, value))
	return float(dec)


def _job_to_overlay_dict(job: Any) -> dict[str, Any]:
	"""Create an isolated plain-dict copy of a Cutting Job for zero-write preview calculations."""
	if isinstance(job, dict):
		return copy.deepcopy(job)
	if hasattr(job, "as_dict"):
		return copy.deepcopy(job.as_dict())
	raise TypeError("Unsupported Cutting Job object for overlay")


def _sheet_lookup_from_job(job_dict: Mapping[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
	blueprint = extract_plan_execution_blueprint(job_dict)
	by_uid: dict[str, dict[str, Any]] = {}
	by_ref: dict[str, list[dict[str, Any]]] = defaultdict(list)
	for s in blueprint.get("sheets") or []:
		uid = str(s.get("sheet_instance_uid") or "")
		ref = str(s.get("sheet_ref") or "")
		if uid:
			by_uid[uid] = s
		if ref:
			by_ref[ref].append(s)
	return by_uid, by_ref


def _validate_and_apply_overlay(
	base_dict: dict[str, Any],
	draft_state: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], list[str]]:
	"""Apply allowlisted, row-keyed editable fields onto an in-memory dict copy.

	Returns ``(overlay_dict, validation_errors)``. Never mutates the original doc.
	Rejects foreign or duplicate child row names cleanly.
	"""
	if not draft_state:
		return base_dict, []

	errors: list[str] = []
	overlay = copy.deepcopy(base_dict)

	# 1. Pieces (strictly keyed by persisted row name)
	piece_updates = draft_state.get("pieces")
	if piece_updates is not None:
		if not isinstance(piece_updates, list):
			errors.append(_("Invalid pieces payload: expected a list."))
		else:
			by_name: dict[str, dict[str, Any]] = {}
			for row in overlay.get("pieces") or []:
				rname = str(row.get("name") or "").strip()
				if rname:
					by_name[rname] = row
			seen_names: set[str] = set()
			for idx, upd in enumerate(piece_updates, start=1):
				if not isinstance(upd, Mapping):
					errors.append(_("Piece update #{0}: invalid object.").format(idx))
					continue
				rname = str(upd.get("name") or "").strip()
				if not rname:
					errors.append(_("Piece update #{0}: persisted row name is required.").format(idx))
					continue
				if rname in seen_names:
					errors.append(_("Duplicate piece row reference '{0}'.").format(rname))
					continue
				seen_names.add(rname)
				target = by_name.get(rname)
				if target is None:
					errors.append(_("Piece row '{0}' does not belong to this Cutting Job.").format(rname))
					continue
				planned = flt(target.get("qty_planned"))
				if planned <= 0:
					raw_a = target.get("qty_assigned")
					planned = flt(target.get("qty_required")) if is_missing_qty(raw_a) else flt(raw_a)
				if "qty_cut" in upd:
					try:
						val = _parse_whole_count(
							upd.get("qty_cut"),
							f"Piece {rname} Good Pieces",
							allow_blank=True,
						)
						target["qty_cut"] = val
						if planned > 0 and val is not None and val > planned + 1e-6:
							errors.append(
								_("Piece {0}: Good Pieces ({1:g}) cannot exceed Planned ({2:g}).").format(
									rname, val, planned
								)
							)
					except Exception as exc:
						errors.append(str(exc))
				if "qty_broken" in upd:
					try:
						val = _parse_whole_count(
							upd.get("qty_broken"),
							f"Piece {rname} Broken Pieces",
							allow_blank=True,
						)
						target["qty_broken"] = val
						if planned > 0 and val is not None and val > planned + 1e-6:
							errors.append(
								_("Piece {0}: Broken Pieces ({1:g}) cannot exceed Planned ({2:g}).").format(
									rname, val, planned
								)
							)
					except Exception as exc:
						errors.append(str(exc))
				if "broken_reason" in upd and upd.get("broken_reason") is not None:
					target["broken_reason"] = str(upd.get("broken_reason"))
				if "execution_notes" in upd and upd.get("execution_notes") is not None:
					target["execution_notes"] = str(upd.get("execution_notes"))

	# 2. Actual Remnants (persisted rows matched by name; new Additional Recovery by client_row_key)
	rem_updates = draft_state.get("actual_remnants")
	if rem_updates is not None:
		if not isinstance(rem_updates, list):
			errors.append(_("Invalid actual_remnants payload: expected a list."))
		else:
			by_uid, by_ref = _sheet_lookup_from_job(overlay)
			existing_rows = list(overlay.get("actual_remnants") or [])
			by_name = {
				str(r.get("name") or "").strip(): r
				for r in existing_rows
				if str(r.get("name") or "").strip()
			}
			seen_names: set[str] = set()
			seen_client_keys: set[str] = set()
			deleted_names: set[str] = set()
			additions: list[dict[str, Any]] = []

			for idx, upd in enumerate(rem_updates, start=1):
				if not isinstance(upd, Mapping):
					errors.append(_("Off-cut update #{0}: invalid object.").format(idx))
					continue
				rname = str(upd.get("name") or "").strip()
				if rname:
					if rname in seen_names:
						errors.append(_("Duplicate off-cut row reference '{0}'.").format(rname))
						continue
					seen_names.add(rname)
					target = by_name.get(rname)
					if target is None:
						errors.append(_("Off-cut row '{0}' does not belong to this Cutting Job.").format(rname))
						continue
					if cint(upd.get("deleted")):
						if str(target.get("planned_remnant_ref") or "").strip():
							errors.append(_("Planned off-cut row '{0}' cannot be deleted; mark it Damaged / Lost instead.").format(rname))
							continue
						deleted_names.add(rname)
						continue
					status = str(upd.get("recovery_status") if "recovery_status" in upd else target.get("recovery_status") or REMNANT_STATUS_PENDING).strip()
					if status not in VALID_REMNANT_STATUSES:
						errors.append(_("Off-cut row '{0}': invalid recovery status '{1}'.").format(rname, status))
						continue
					target["recovery_status"] = status
					if "length_mm" in upd:
						try:
							target["length_mm"] = _parse_dim_mm(upd.get("length_mm"), f"Off-cut {rname} Length")
						except Exception as exc:
							errors.append(str(exc))
					if "width_mm" in upd:
						try:
							target["width_mm"] = _parse_dim_mm(upd.get("width_mm"), f"Off-cut {rname} Width")
						except Exception as exc:
							errors.append(str(exc))
					if "qty" in upd:
						try:
							target["qty"] = _parse_whole_count(upd.get("qty"), f"Off-cut {rname} Qty")
						except Exception as exc:
							errors.append(str(exc))
					if "rack_location" in upd and upd.get("rack_location") is not None:
						target["rack_location"] = str(upd.get("rack_location"))
					if "variance_reason" in upd and upd.get("variance_reason") is not None:
						target["variance_reason"] = str(upd.get("variance_reason"))
					if "notes" in upd and upd.get("notes") is not None:
						target["notes"] = str(upd.get("notes"))
					if status == REMNANT_STATUS_DAMAGED_LOST:
						target["length_mm"] = 0.0
						target["width_mm"] = 0.0
						target["qty"] = 0.0
					elif status == REMNANT_STATUS_RECOVERED and str(target.get("planned_remnant_ref") or "").strip():
						if is_missing_qty(upd.get("length_mm")) and flt(target.get("length_mm")) <= 0:
							target["length_mm"] = flt(target.get("planned_length_mm"))
						if is_missing_qty(upd.get("width_mm")) and flt(target.get("width_mm")) <= 0:
							target["width_mm"] = flt(target.get("planned_width_mm"))
						if is_missing_qty(upd.get("qty")) and flt(target.get("qty")) <= 0:
							target["qty"] = flt(target.get("planned_qty") or 1.0)
				else:
					# New unsaved Additional Recovery row
					if cint(upd.get("deleted")):
						continue
					ckey = str(upd.get("client_row_key") or "").strip()
					if not ckey:
						errors.append(_("New off-cut update #{0}: client_row_key is required.").format(idx))
						continue
					if ckey in seen_client_keys:
						errors.append(_("Duplicate new off-cut client_row_key '{0}'.").format(ckey))
						continue
					seen_client_keys.add(ckey)
					status = str(upd.get("recovery_status") or REMNANT_STATUS_ADDITIONAL).strip()
					if status != REMNANT_STATUS_ADDITIONAL:
						errors.append(_("New off-cut '{0}': only 'Additional Recovery' rows may be added.").format(ckey))
						continue
					if str(upd.get("planned_remnant_ref") or "").strip():
						errors.append(_("New Additional Recovery off-cut '{0}' cannot reference a planned remnant.").format(ckey))
						continue
					s_uid = str(upd.get("source_sheet_instance_uid") or "").strip()
					s_ref = str(upd.get("source_sheet_ref") or "").strip()
					sheet = by_uid.get(s_uid) if s_uid else None
					if sheet is None and s_ref:
						cands = by_ref.get(s_ref) or []
						if len(cands) == 1:
							sheet = cands[0]
					if sheet is None:
						errors.append(
							_("New Additional Recovery off-cut '{0}': invalid source sheet reference ({1} / {2}).").format(
								ckey, s_ref or "—", s_uid or "—"
							)
						)
						continue
					try:
						a_len = _parse_dim_mm(upd.get("length_mm"), f"Additional off-cut {ckey} Length", allow_zero=False)
						a_wid = _parse_dim_mm(upd.get("width_mm"), f"Additional off-cut {ckey} Width", allow_zero=False)
						a_qty = _parse_whole_count(upd.get("qty", 1), f"Additional off-cut {ckey} Qty")
					except Exception as exc:
						errors.append(str(exc))
						continue
					additions.append(
						{
							"client_row_key": ckey,
							"source_sheet_ref": sheet.get("sheet_ref") or s_ref,
							"source_sheet_idx": cint(sheet.get("sheet_idx")),
							"source_sheet_row_name": sheet.get("row_name") or "",
							"source_sheet_instance_uid": sheet.get("sheet_instance_uid") or s_uid,
							"source_item_code": sheet.get("item_code") or "",
							"planned_remnant_ref": "",
							"recovery_status": REMNANT_STATUS_ADDITIONAL,
							"planned_length_mm": 0.0,
							"planned_width_mm": 0.0,
							"planned_qty": 0.0,
							"planned_area_m2": 0.0,
							"length_mm": a_len,
							"width_mm": a_wid,
							"qty": a_qty if a_qty is not None else 1.0,
							"rack_location": str(upd.get("rack_location") or ""),
							"variance_reason": str(upd.get("variance_reason") or ""),
							"notes": str(upd.get("notes") or ""),
						}
					)

			if deleted_names:
				existing_rows = [r for r in existing_rows if str(r.get("name") or "").strip() not in deleted_names]
			existing_rows.extend(additions)
			overlay["actual_remnants"] = existing_rows

	# 3. Per-sheet piece execution allocations (strictly keyed by persisted row name)
	alloc_updates = draft_state.get("piece_sheet_allocations")
	if alloc_updates is not None:
		if not isinstance(alloc_updates, list):
			errors.append(_("Invalid piece_sheet_allocations payload: expected a list."))
		else:
			by_name = {
				str(a.get("name") or "").strip(): a
				for a in (overlay.get("piece_sheet_allocations") or [])
				if str(a.get("name") or "").strip()
			}
			seen_names = set()
			for idx, upd in enumerate(alloc_updates, start=1):
				if not isinstance(upd, Mapping):
					errors.append(_("Per-sheet allocation update #{0}: invalid object.").format(idx))
					continue
				rname = str(upd.get("name") or "").strip()
				if not rname:
					errors.append(_("Per-sheet allocation update #{0}: persisted row name is required.").format(idx))
					continue
				if rname in seen_names:
					errors.append(_("Duplicate per-sheet allocation reference '{0}'.").format(rname))
					continue
				seen_names.add(rname)
				target = by_name.get(rname)
				if target is None:
					errors.append(_("Per-sheet allocation '{0}' does not belong to this Cutting Job.").format(rname))
					continue
				if "qty_cut" in upd:
					try:
						target["qty_cut"] = _parse_whole_count(
							upd.get("qty_cut"),
							f"Allocation {rname} Good",
							allow_blank=True,
						)
					except Exception as exc:
						errors.append(str(exc))
				if "qty_broken" in upd:
					try:
						target["qty_broken"] = _parse_whole_count(
							upd.get("qty_broken"),
							f"Allocation {rname} Broken",
							allow_blank=True,
						)
					except Exception as exc:
						errors.append(str(exc))
				if "broken_reason" in upd and upd.get("broken_reason") is not None:
					target["broken_reason"] = str(upd.get("broken_reason"))

	if "execution_remarks" in draft_state and draft_state.get("execution_remarks") is not None:
		overlay["execution_remarks"] = str(draft_state.get("execution_remarks"))

	return overlay, errors


def _build_order_line_demand(
	job_dict: Mapping[str, Any],
	*,
	overlay_dict: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
	"""Compute deduplicated per-Sales-Order-Item remaining demand (never summed across jobs)."""
	so_items = sorted(
		{
			str(p.get("sales_order_item") or "").strip()
			for p in (job_dict.get("pieces") or [])
			if str(p.get("sales_order_item") or "").strip()
		}
	)
	if not so_items:
		return []

	saved_summary = get_sales_order_item_demand_summary(so_items)
	other_summary = (
		get_sales_order_item_demand_summary(so_items, exclude_cutting_job=str(job_dict.get("name") or ""))
		if overlay_dict is not None
		else saved_summary
	)

	overlay_accepted_by_soi: dict[str, float] = defaultdict(float)
	if overlay_dict is not None:
		for p in overlay_dict.get("pieces") or []:
			soi = str(p.get("sales_order_item") or "").strip()
			if soi:
				overlay_accepted_by_soi[soi] += 0.0 if is_missing_qty(p.get("qty_cut")) else flt(p.get("qty_cut"))

	out: list[dict[str, Any]] = []
	for soi in so_items:
		saved = saved_summary.get(soi) or {}
		ordered = flt(saved.get("ordered_qty"))
		saved_remaining = flt(saved.get("remaining_qty"))
		other_consumed = flt((other_summary.get(soi) or {}).get("consumed_qty"))
		projected_remaining = (
			max(0.0, flt(ordered - (other_consumed + flt(overlay_accepted_by_soi.get(soi, 0.0))), 6))
			if overlay_dict is not None
			else saved_remaining
		)
		out.append(
			{
				"sales_order_item": soi,
				"ordered_qty": ordered,
				"consumed_qty": flt(saved.get("consumed_qty")),
				"remaining_qty": saved_remaining,
				"projected_remaining_qty": projected_remaining,
				"active_cutting_jobs": list(saved.get("active_cutting_jobs") or []),
			}
		)
	return out


def _external_cut_wip_outward_qty_by_soi(
	cutting_job_name: str,
	source_se_names: Sequence[str],
	exclude_repack2_names: Sequence[str],
) -> dict[str, float]:
	"""Detect outward consumption of Cut WIP batches received by Repack #1 outside this job's Repack #2s."""
	if not source_se_names:
		return {}
	from glass_factory.glass_factory.manufacturing_cancellation import (
		find_batch_outgoing_vouchers,
		received_batches_for_stock_entry,
	)

	exclude_set = set(source_se_names) | set(exclude_repack2_names)
	external_by_soi: dict[str, float] = defaultdict(float)

	for se_name in source_se_names:
		if not frappe.db.exists("Stock Entry", se_name):
			continue
		se_doc = frappe.get_doc("Stock Entry", se_name)
		if cint(se_doc.docstatus) != 1:
			continue
		received = received_batches_for_stock_entry(se_doc, roles=(CUTTING_OUTPUT_ROLE,))
		for entry in received:
			batch_no = entry.get("batch_no") or ""
			soi = entry.get("sales_order_item") or ""
			if not batch_no or not soi:
				continue
			out_vouchers = find_batch_outgoing_vouchers(
				entry.get("item_code") or "",
				entry.get("warehouse") or "",
				batch_no,
				exclude_voucher=se_name,
			)
			for _vtype, vno in out_vouchers:
				if vno in exclude_set:
					continue
				# Sum exact outward qty from SABB or legacy SLE
				sabb_qty = frappe.db.sql(
					"""
					SELECT COALESCE(SUM(ABS(sbe.qty)), 0)
					FROM `tabSerial and Batch Entry` sbe
					INNER JOIN `tabSerial and Batch Bundle` sabb ON sabb.name = sbe.parent
					WHERE sabb.voucher_no = %s
					  AND sbe.batch_no = %s
					  AND sbe.qty < 0
					  AND sabb.docstatus = 1
					  AND sabb.is_cancelled = 0
					  AND sabb.type_of_transaction = 'Outward'
					""",
					(vno, batch_no),
				)
				qty = flt(sabb_qty[0][0]) if sabb_qty else 0.0
				if qty <= 0:
					sle_qty = frappe.db.sql(
						"""
						SELECT COALESCE(SUM(ABS(actual_qty)), 0)
						FROM `tabStock Ledger Entry`
						WHERE voucher_no = %s
						  AND batch_no = %s
						  AND actual_qty < 0
						  AND is_cancelled = 0
						""",
						(vno, batch_no),
					)
					qty = flt(sle_qty[0][0]) if sle_qty else 0.0
				if qty > 0:
					external_by_soi[soi] = flt(external_by_soi[soi] + qty, 6)
	return dict(external_by_soi)


def _format_linked_processing_jobs(pj_names: Sequence[str]) -> tuple[list[dict[str, Any]], int]:
	"""Return readable Processing Job entries without leaking names of unreadable records."""
	readable: list[dict[str, Any]] = []
	restricted_count = 0
	for pj_name in sorted({str(n) for n in pj_names if n}):
		if _safe_can_read("Glass Processing Job", pj_name):
			meta = frappe.db.get_value(
				"Glass Processing Job",
				pj_name,
				["name", "status", "docstatus"],
				as_dict=True,
			) or {}
			readable.append(
				{
					"name": pj_name,
					"status": str(meta.get("status") or ""),
					"docstatus": cint(meta.get("docstatus")),
					"readable": True,
				}
			)
		else:
			restricted_count += 1
	return readable, restricted_count


def classify_processing_eligibility(
	*,
	cj_docstatus: int,
	cj_status: str,
	movement_docstatus: int | None,
	has_submitted_repack: bool,
	posted_cut_wip_qty: float,
	posted_remnant_qty: float,
	ready_to_process_qty: float,
	processed_qty: float,
	delivered_qty: float,
	ordered_qty_for_job_lines: float,
	remaining_order_demand_qty: float,
	active_processing_jobs_count: int,
	can_start_permission: bool,
) -> dict[str, Any]:
	"""Pure deterministic classification rule for Start Processing eligibility (Defect 2B)."""
	if cint(cj_docstatus) == 2 or str(cj_status or "") == "Cancelled":
		return {
			"can_start_now": False,
			"state": "cutting_job_cancelled",
			"ui_action": "view_history",
			"blocking_reason": _("Cutting Job is cancelled."),
			"guidance": _("View cancelled history. Processing cannot start from a cancelled job."),
		}

	if cint(cj_docstatus) != 1:
		return {
			"can_start_now": False,
			"state": "cutting_job_draft",
			"ui_action": "none",
			"blocking_reason": _("Cutting Job must be submitted before starting processing."),
			"guidance": _("Finish recording results, confirm, and submit the Cutting Job first."),
		}

	if movement_docstatus == 2 and not has_submitted_repack:
		return {
			"can_start_now": False,
			"state": "movement_cancelled",
			"ui_action": "recover_cancelled_movement",
			"blocking_reason": _("Cutting stock movement is cancelled."),
			"guidance": _("Recover the cancelled movement and submit a replacement before starting processing."),
		}

	if movement_docstatus == 0 and not has_submitted_repack:
		return {
			"can_start_now": False,
			"state": "movement_draft",
			"ui_action": "review_draft_movement",
			"blocking_reason": _("Cutting stock movement is still a draft."),
			"guidance": _("Review and explicitly submit the cutting stock movement before starting processing."),
		}

	if not has_submitted_repack:
		return {
			"can_start_now": False,
			"state": "awaiting_movement",
			"ui_action": "review_cutting_output",
			"blocking_reason": _("No submitted cutting stock movement exists yet."),
			"guidance": _("Review cutting output, create a draft stock movement, and submit it first."),
		}

	posted_wip = flt(posted_cut_wip_qty, 6)
	posted_rem = flt(posted_remnant_qty, 6)
	ready = flt(ready_to_process_qty, 6)
	processed = flt(processed_qty, 6)
	delivered = flt(delivered_qty, 6)
	rem_demand = flt(remaining_order_demand_qty, 6)

	if posted_wip <= 1e-6:
		if posted_rem > 0:
			return {
				"can_start_now": False,
				"state": "remnants_only",
				"ui_action": "explain_zero_wip",
				"blocking_reason": _(
					"This cutting movement posted 0 cut pieces ready for processing ({0:g} reusable off-cut(s) recovered). {1:g} piece(s) are still needed on the order."
				).format(posted_rem, rem_demand),
				"guidance": _(
					"No Cut WIP stock is available to process from this job. Plan a replacement cutting job for the {0:g} remaining piece(s) if authorized."
				).format(rem_demand)
				if rem_demand > 0
				else _("No Cut WIP stock is available to process from this job."),
			}
		return {
			"can_start_now": False,
			"state": "no_cut_wip",
			"ui_action": "explain_zero_wip",
			"blocking_reason": _(
				"This cutting movement posted 0 cut pieces ready for processing. {0:g} piece(s) are still needed on the order."
			).format(rem_demand),
			"guidance": _("No Cut WIP stock exists from this movement to send to processing."),
		}

	if ready <= 1e-6:
		# Check delivered vs processed vs in-progress
		all_delivered = (
			delivered > 0
			and processed > 0
			and (
				delivered >= processed - 1e-6
				and (
					ordered_qty_for_job_lines <= 0
					or delivered >= min(processed, ordered_qty_for_job_lines) - 1e-6
				)
			)
		)
		if all_delivered and (str(cj_status or "") == "Completed" or delivered >= posted_wip - 1e-6):
			return {
				"can_start_now": False,
				"state": "delivered",
				"ui_action": "view_history",
				"blocking_reason": _(
					"All {0:g} cut piece(s) from this job have already been processed and delivered (0 ready to process now)."
				).format(posted_wip),
				"guidance": _("No further processing is needed. View existing work and delivery history."),
			}
		if processed >= posted_wip - 1e-6:
			return {
				"can_start_now": False,
				"state": "processed",
				"ui_action": "view_existing_work",
				"blocking_reason": _(
					"All {0:g} cut piece(s) from this job are already processed (0 ready to process now)."
				).format(posted_wip),
				"guidance": _("Open the existing Glass Processing Job to review completed work."),
			}
		if active_processing_jobs_count > 0:
			return {
				"can_start_now": False,
				"state": "processing_in_progress",
				"ui_action": "view_existing_work",
				"blocking_reason": _(
					"All {0:g} cut piece(s) from this job are already assigned to active processing work (0 ready to process now)."
				).format(posted_wip),
				"guidance": _("Open the linked Glass Processing Job to continue processing."),
			}
		return {
			"can_start_now": False,
			"state": "wip_consumed",
			"ui_action": "view_history",
			"blocking_reason": _(
				"Posted Cut WIP ({0:g} piece(s)) has already been consumed by stock movements (0 ready to process now)."
			).format(posted_wip),
			"guidance": _("Check linked stock movements for consumption or reversal details."),
		}

	if not can_start_permission:
		return {
			"can_start_now": False,
			"state": "permission_blocked",
			"ui_action": "handoff_explanation",
			"blocking_reason": _(
				"{0:g} piece(s) are ready for processing, but you do not have permission to start a Glass Processing Job."
			).format(ready),
			"guidance": _("Hand off to a user with Cutting Job write and Glass Processing Job create permissions."),
		}

	return {
		"can_start_now": True,
		"state": "ready_for_processing",
		"ui_action": "start_processing",
		"blocking_reason": "",
		"guidance": _("{0:g} piece(s) are ready to send to processing now.").format(ready),
	}


def evaluate_processing_start_eligibility(
	cutting_job: Any,
	*,
	stock_entry_name: str | None = None,
) -> dict[str, Any]:
	"""Authoritative server-side rule deciding whether processing can start RIGHT NOW."""
	cj_name = str(cutting_job.name or "")
	cj_docstatus = cint(cutting_job.docstatus)
	cj_status = str(cutting_job.status or "")

	# Stock outcomes for this Cutting Job (and specific SE when provided)
	outcomes_map = get_cutting_job_stock_outcomes([cj_name])
	co = outcomes_map.get(cj_name) or {}

	specific_se_docstatus: int | None = None
	target_se_names: list[str] = []
	if stock_entry_name:
		se_ds = frappe.db.get_value("Stock Entry", stock_entry_name, "docstatus")
		specific_se_docstatus = None if se_ds is None else cint(se_ds)
		if specific_se_docstatus == 1:
			target_se_names = [stock_entry_name]
		has_submitted_repack = specific_se_docstatus == 1
	else:
		linked = cutting_job.get("linked_stock_entry")
		if linked:
			se_ds = frappe.db.get_value("Stock Entry", linked, "docstatus")
			specific_se_docstatus = None if se_ds is None else cint(se_ds)
		target_se_names = list(co.get("submitted_cutting_stock_entries") or [])
		has_submitted_repack = bool(co.get("has_submitted_cutting_repack"))

	# Compute Cut WIP posted strictly from target_se_names
	posted_by_soi: dict[str, float] = defaultdict(float)
	posted_remnant_qty = 0.0
	if target_se_names:
		if stock_entry_name and len(target_se_names) == 1 and target_se_names != list(co.get("submitted_cutting_stock_entries") or []):
			scoped_out = get_cutting_job_stock_outcomes(
				[cj_name],
				se_headers_override=[
					{
						"name": stock_entry_name,
						"gf_cutting_job": cj_name,
						"docstatus": 1,
						"gf_glass_stock_flow": CUTTING_FLOW,
						"gf_created_by_glass_factory": 1,
					}
				],
			).get(cj_name) or {}
			for soi, qty in (scoped_out.get("posted_cut_wip_by_so_item") or {}).items():
				posted_by_soi[soi] = flt(qty, 6)
			posted_remnant_qty = flt(scoped_out.get("posted_remnant_qty"), 6)
		else:
			for soi, qty in (co.get("posted_cut_wip_by_so_item") or {}).items():
				posted_by_soi[soi] = flt(qty, 6)
			posted_remnant_qty = flt(co.get("posted_remnant_qty"), 6)

	# Accepted quantities per SO item from Cutting Job pieces
	accepted_by_soi: dict[str, float] = defaultdict(float)
	unique_so_items: list[str] = []
	for piece in cutting_job.get("pieces") or []:
		soi = str(piece.get("sales_order_item") or "").strip()
		if not soi:
			continue
		if soi not in unique_so_items:
			unique_so_items.append(soi)
		accepted_by_soi[soi] = flt(accepted_by_soi[soi] + eligible_processing_qty_for_piece(cutting_job, piece), 6)

	effective_posted_by_soi: dict[str, float] = {}
	for soi in unique_so_items:
		effective_posted_by_soi[soi] = min(flt(accepted_by_soi.get(soi, 0.0)), flt(posted_by_soi.get(soi, 0.0)))

	# Processing outcomes & active PJs (excluding cancelled and empty legacy drafts)
	po = get_processing_outcomes_by_cutting_job([cj_name]).get(cj_name) or {}
	from glass_factory.glass_factory.manufacturing_cancellation import classify_linked_processing_jobs

	active_pjs, _empty_drafts = classify_linked_processing_jobs(cj_name)
	allocated_by_soi = dict(po.get("consumed_wip_by_so_item") or {})
	processed_by_soi = dict(po.get("processed_qty_by_so_item") or {})
	external_out_by_soi = _external_cut_wip_outward_qty_by_soi(
		cj_name,
		target_se_names,
		list(po.get("processing_stock_entries") or []),
	)

	ready_by_soi: dict[str, float] = {}
	for soi in unique_so_items:
		eff_wip = flt(effective_posted_by_soi.get(soi, 0.0))
		alloc = flt(allocated_by_soi.get(soi, 0.0))
		ext_out = flt(external_out_by_soi.get(soi, 0.0))
		ready_by_soi[soi] = max(0.0, flt(eff_wip - alloc - ext_out, 6))

	posted_cut_wip_qty = flt(sum(effective_posted_by_soi.values()), 6)
	ready_to_process_qty = flt(sum(ready_by_soi.values()), 6)
	processed_qty = flt(sum(flt(processed_by_soi.get(soi, 0.0)) for soi in unique_so_items), 6)

	# Delivered qty & deduplicated remaining order demand (SEPARATE concepts!)
	delivered_qty = 0.0
	ordered_qty_for_job_lines = 0.0
	remaining_order_demand_qty = 0.0
	demand_summary = get_sales_order_item_demand_summary(unique_so_items) if unique_so_items else {}
	from glass_factory.glass_factory.selling_uom import delivered_pieces

	for soi in unique_so_items:
		ds = demand_summary.get(soi) or {}
		ordered_qty_for_job_lines = flt(ordered_qty_for_job_lines + flt(ds.get("ordered_qty")), 6)
		remaining_order_demand_qty = flt(remaining_order_demand_qty + flt(ds.get("remaining_qty")), 6)
		try:
			delivered_qty = flt(delivered_qty + flt(delivered_pieces(soi)), 6)
		except Exception:
			pass

	can_write_cj = bool(frappe.has_permission("Cutting Job", "write", doc=cutting_job))
	can_create_pj = _can_create_doctype("Glass Processing Job", company=cutting_job.get("company"))
	can_start_perm = can_write_cj and can_create_pj

	decision = classify_processing_eligibility(
		cj_docstatus=cj_docstatus,
		cj_status=cj_status,
		movement_docstatus=specific_se_docstatus,
		has_submitted_repack=has_submitted_repack,
		posted_cut_wip_qty=posted_cut_wip_qty,
		posted_remnant_qty=posted_remnant_qty,
		ready_to_process_qty=ready_to_process_qty,
		processed_qty=processed_qty,
		delivered_qty=delivered_qty,
		ordered_qty_for_job_lines=ordered_qty_for_job_lines,
		remaining_order_demand_qty=remaining_order_demand_qty,
		active_processing_jobs_count=len(active_pjs),
		can_start_permission=can_start_perm,
	)

	readable_pjs, restricted_pj_count = _format_linked_processing_jobs(active_pjs)
	can_create_cj = _can_create_doctype("Cutting Job", company=cutting_job.get("company"))

	return omit_cost_fields(
		{
			"applicable": True,
			"cutting_job": cj_name,
			"stock_entry": stock_entry_name or cutting_job.get("linked_stock_entry") or "",
			"movement_docstatus": specific_se_docstatus,
			"posted_cut_wip_qty": posted_cut_wip_qty,
			"posted_remnant_qty": posted_remnant_qty,
			"allocated_to_processing_qty": flt(sum(flt(allocated_by_soi.get(soi, 0.0)) for soi in unique_so_items), 6),
			"external_consumed_wip_qty": flt(sum(flt(external_out_by_soi.get(soi, 0.0)) for soi in unique_so_items), 6),
			"processed_qty": processed_qty,
			"delivered_qty": delivered_qty,
			"ready_to_process_qty": ready_to_process_qty,
			"remaining_order_demand_qty": remaining_order_demand_qty,
			"active_processing_jobs": readable_pjs,
			"restricted_processing_jobs_count": restricted_pj_count,
			"can_create_replacement_cutting_job": bool(can_create_cj and remaining_order_demand_qty > 0),
			"ready_by_so_item": {k: flt(v, 6) for k, v in ready_by_soi.items()},
			**decision,
		}
	)


@frappe.whitelist()
def get_processing_start_eligibility(
	cutting_job_name: str | None = None,
	stock_entry_name: str | None = None,
) -> dict[str, Any]:
	"""Shared whitelisted eligibility check for Cutting Job and verified Glass Cutting Repack SE."""
	if not cutting_job_name and not stock_entry_name:
		frappe.throw(_("Provide either cutting_job_name or stock_entry_name."))

	target_cj_name = cutting_job_name
	if stock_entry_name:
		se = frappe.get_doc("Stock Entry", stock_entry_name)
		require_doc_permission(se, "read")
		if (
			cint(se.get("gf_created_by_glass_factory")) != 1
			or str(se.get("gf_glass_stock_flow") or "") != CUTTING_FLOW
			or not se.get("gf_cutting_job")
		):
			return {
				"applicable": False,
				"can_start_now": False,
				"state": "not_applicable",
				"ui_action": "none",
				"blocking_reason": "",
				"guidance": "",
			}
		target_cj_name = str(se.get("gf_cutting_job"))

	if not target_cj_name or not frappe.db.exists("Cutting Job", target_cj_name):
		return {
			"applicable": True,
			"can_start_now": False,
			"state": "missing_cutting_job",
			"ui_action": "handoff_explanation",
			"blocking_reason": _("Linked Cutting Job was not found."),
			"guidance": _("Check the linked Cutting Job reference before starting processing."),
		}

	job = frappe.get_doc("Cutting Job", target_cj_name)
	if not frappe.has_permission("Cutting Job", "read", doc=job):
		return {
			"applicable": True,
			"can_start_now": False,
			"state": "permission_blocked",
			"ui_action": "handoff_explanation",
			"blocking_reason": _("You do not have permission to read the linked Cutting Job."),
			"guidance": _("Hand off to an authorized Cutting or Production user."),
		}

	return evaluate_processing_start_eligibility(job, stock_entry_name=stock_entry_name)


def resolve_cutting_job_primary_action(ctx: Mapping[str, Any]) -> dict[str, Any]:
	"""Deterministic Section 3 guided action map & precedence resolver (pure function)."""
	docstatus = cint(ctx.get("docstatus"))
	status = str(ctx.get("status") or "Draft")
	exec_status = str(ctx.get("execution_status") or EXECUTION_STATUS_NOT_STARTED)
	plan_status = str(ctx.get("cutting_plan_status") or "None")
	run_status = str(ctx.get("run_status") or "")
	has_pieces = bool(ctx.get("has_pieces"))
	has_sources = bool(ctx.get("has_sources"))
	has_so = bool(ctx.get("has_sales_orders"))
	is_total_loss = bool(ctx.get("is_total_material_loss"))
	payment_blocked = bool(ctx.get("payment_blocked"))
	linked_se = str(ctx.get("linked_stock_entry") or "")
	movement_ds = ctx.get("movement_docstatus")
	can_record = bool(ctx.get("can_record_execution"))
	can_manage_opt = bool(ctx.get("can_manage_optimization"))
	can_submit_job = bool(ctx.get("can_submit_cutting_job"))
	can_post_stock = bool(ctx.get("can_post_cutting_stock"))
	can_create_cj = bool(ctx.get("can_create_cutting_job"))
	builtin_opt = bool(ctx.get("enable_builtin_optimization"))
	exec_summary_ok = bool(ctx.get("execution_summary_ok"))
	active_plan_ready = bool(ctx.get("active_plan_shop_floor_ready"))
	elig = ctx.get("processing_eligibility") or {}
	remaining_demand = flt(ctx.get("remaining_order_demand_qty"))
	remnants_only = bool(ctx.get("is_remnants_only"))

	# 1. Cancellation precedence
	if docstatus == 2 or status == "Cancelled":
		return {
			"key": "view_cancelled_history",
			"situation": "cancelled",
			"label": _("View History"),
			"description": _("This Cutting Job is cancelled and read-only."),
			"indicator": "red",
			"enabled": False,
			"handoff_message": "",
		}

	# 2. Total material loss (Scenario B) precedence — Awaiting Finance, blocks stock posting
	if is_total_loss:
		return {
			"key": "awaiting_finance",
			"situation": "total_material_loss",
			"label": _("Awaiting Finance"),
			"description": _(
				"Total material loss recorded: 0 good pieces and 0 reusable off-cuts. Standard stock posting is blocked pending Finance write-off guidance."
			),
			"indicator": "red",
			"enabled": False,
			"handoff_message": _("Finance approval is required for irreversible total sheet loss."),
		}

	# 3. Stale / failed / infeasible plan precedence (draft only)
	if docstatus == 0 and plan_status == "Stale":
		return {
			"key": "resolve_stale_plan" if can_manage_opt else "handoff_planner",
			"situation": "stale_plan",
			"label": _("Re-optimize Cutting") if can_manage_opt else _("Planner Review Required"),
			"description": _("The cutting plan is stale because job demand or sources changed."),
			"indicator": "orange",
			"enabled": bool(can_manage_opt and builtin_opt),
			"handoff_message": "" if can_manage_opt else _("Ask a Production Planner to re-optimize and re-apply the plan."),
		}
	if docstatus == 0 and run_status in ("Failed", "Infeasible", "Timeout No Solution", "Provider Unavailable"):
		return {
			"key": "retry_optimization" if (can_manage_opt and builtin_opt) else "record_results" if (can_record and has_sources and has_pieces) else "handoff_planner",
			"situation": "optimization_failed",
			"label": _("Review & Re-run Optimization") if (can_manage_opt and builtin_opt) else _("Record Cutting Results") if (can_record and has_sources and has_pieces) else _("Planner Review Required"),
			"description": _("The last optimization run did not produce a valid layout ({0}).").format(run_status),
			"indicator": "orange",
			"enabled": bool((can_manage_opt and builtin_opt) or (can_record and has_sources and has_pieces)),
			"handoff_message": "" if (can_manage_opt or can_record) else _("Ask a Production Planner to review optimization settings or select sheets manually."),
		}

	# 4. Payment hold precedence (when payment controls block production)
	if payment_blocked and (
		(docstatus == 0 and exec_status == EXECUTION_STATUS_CONFIRMED)
		or (docstatus == 1 and not linked_se)
		or (docstatus == 1 and linked_se and movement_ds == 0)
	):
		return {
			"key": "payment_hold",
			"situation": "payment_hold",
			"label": _("Payment Hold"),
			"description": _("Advance payment requirements are not met for production. Review Payment Controls or request an authorized override."),
			"indicator": "orange",
			"enabled": False,
			"handoff_message": _("Finance / Manager override or customer payment is required before proceeding."),
		}

	# 5. Draft lifecycle
	if docstatus == 0:
		if not has_so or not has_pieces:
			return {
				"key": "fetch_pieces",
				"situation": "no_demand",
				"label": _("Fetch Glass Pieces"),
				"description": _("Select a submitted Sales Order and fetch glass pieces to plan cutting."),
				"indicator": "gray",
				"enabled": bool(has_so and (can_manage_opt or can_record)),
				"handoff_message": "" if has_so else _("Add a submitted Sales Order first."),
			}

		if run_status in ("Queued", "Running"):
			return {
				"key": "view_optimization_progress",
				"situation": "optimization_running",
				"label": _("Optimization Running…"),
				"description": _("An optimization run is currently in progress. Duplicate runs are disabled."),
				"indicator": "blue",
				"enabled": False,
				"handoff_message": "",
			}

		if plan_status == "Candidate" and active_plan_ready and exec_status == EXECUTION_STATUS_NOT_STARTED:
			return {
				"key": "review_candidate_plan" if can_manage_opt else "handoff_planner",
				"situation": "candidate_plan",
				"label": _("Review & Approve Layout") if can_manage_opt else _("Awaiting Plan Approval"),
				"description": _("A valid layout candidate is ready for planner review and approval."),
				"indicator": "blue",
				"enabled": bool(can_manage_opt),
				"handoff_message": "" if can_manage_opt else _("Hand off to a Production Planner to approve the candidate layout."),
			}

		if plan_status == "Approved" and exec_status == EXECUTION_STATUS_NOT_STARTED:
			return {
				"key": "apply_approved_plan" if can_manage_opt else "handoff_planner",
				"situation": "approved_plan",
				"label": _("Apply Approved Layout") if can_manage_opt else _("Awaiting Layout Apply"),
				"description": _("Review source-sheet reconciliation and explicitly apply the approved layout."),
				"indicator": "blue",
				"enabled": bool(can_manage_opt),
				"handoff_message": "" if can_manage_opt else _("Hand off to a Production Planner to apply the approved layout."),
			}

		if not has_sources:
			return {
				"key": "optimize_cutting" if (can_manage_opt and builtin_opt) else "handoff_planner",
				"situation": "no_sources",
				"label": _("Select Sources & Optimize") if (can_manage_opt and builtin_opt) else _("Select Glass Sheets"),
				"description": _("Select eligible physical sheets or remnants before recording cutting results."),
				"indicator": "orange",
				"enabled": bool(can_manage_opt and builtin_opt),
				"handoff_message": "" if (can_manage_opt and builtin_opt) else _("Add eligible source sheets in the Source Sheets section or ask a Production Planner."),
			}

		if exec_status == EXECUTION_STATUS_CONFIRMED:
			return {
				"key": "submit_cutting_job" if can_submit_job else "handoff_submit",
				"situation": "confirmed_draft",
				"label": _("Submit Cutting Job") if can_submit_job else _("Ready to Submit"),
				"description": _("Execution results are confirmed and locked. Explicitly submit the Cutting Job to authorize stock movement."),
				"indicator": "green",
				"enabled": bool(can_submit_job),
				"handoff_message": "" if can_submit_job else _("Hand off to a Manager to submit this Cutting Job."),
			}

		if exec_status == EXECUTION_STATUS_IN_PROGRESS:
			if exec_summary_ok and can_record:
				return {
					"key": "review_and_confirm",
					"situation": "complete_saved_results",
					"label": _("Review & Confirm"),
					"description": _("All pieces are accounted for and saved. Review the final balance and confirm execution."),
					"indicator": "green",
					"enabled": True,
					"handoff_message": "",
				}
			return {
				"key": "record_results",
				"situation": "incomplete_results",
				"label": _("Continue Cutting Results") if can_record else _("View Cutting Results"),
				"description": _("Record or complete good/broken piece counts, reasons, and reusable off-cuts."),
				"indicator": "orange",
				"enabled": bool(can_record),
				"handoff_message": "" if can_record else _("Hand off to a Cutting Operator to record cutting results."),
			}

		# Source ready, no active plan yet, execution not started
		if builtin_opt and plan_status in ("None", "") and can_manage_opt:
			return {
				"key": "optimize_cutting",
				"situation": "source_ready",
				"label": _("Optimize Cutting"),
				"description": _("Run cutting optimization, or open Record Cutting Results directly for manual cutting."),
				"indicator": "blue",
				"enabled": True,
				"handoff_message": "",
			}

		return {
			"key": "record_results",
			"situation": "applied_or_manual_ready",
			"label": _("Record Cutting Results") if can_record else _("Awaiting Cutting Operator"),
			"description": _("Open the guided cutting results dialog to record good pieces, breakage, and reusable off-cuts."),
			"indicator": "blue",
			"enabled": bool(can_record),
			"handoff_message": "" if can_record else _("Hand off to a Cutting Operator to record actual results."),
		}

	# 6. Submitted lifecycle
	if linked_se and movement_ds == 2:
		return {
			"key": "recover_cancelled_movement" if can_post_stock else "handoff_stock",
			"situation": "movement_cancelled",
			"label": _("Recover Cancelled Movement") if can_post_stock else _("Movement Cancelled"),
			"description": _("Linked cutting stock movement {0} is cancelled. Unlink it explicitly before creating a replacement.").format(linked_se),
			"indicator": "orange",
			"enabled": bool(can_post_stock),
			"handoff_message": "" if can_post_stock else _("Hand off to Stock User / Cutting Operator to recover the cancelled movement."),
		}

	if not linked_se:
		return {
			"key": "review_cutting_output",
			"situation": "submitted_no_movement",
			"label": _("Review Cutting Output"),
			"description": _("Review sheets, good pieces, off-cuts, and scrap before creating a draft stock movement."),
			"indicator": "blue",
			"enabled": True,
			"handoff_message": "" if can_post_stock else _("Read-only review. Hand off to a Stock User or Cutting Operator to create and submit the movement."),
		}

	if movement_ds == 0:
		return {
			"key": "review_draft_movement",
			"situation": "draft_movement_exists",
			"label": _("Review Draft Movement"),
			"description": _("Draft cutting stock movement {0} exists. Review exact quantities and explicitly submit it to post inventory.").format(linked_se),
			"indicator": "orange",
			"enabled": True,
			"handoff_message": "" if can_post_stock else _("Read-only review. Hand off to a Stock User or Cutting Operator to submit the draft."),
		}

	# Submitted movement exists — defer to server-resolved processing eligibility
	elig_state = str(elig.get("state") or "")
	if elig.get("can_start_now"):
		return {
			"key": "start_processing",
			"situation": "ready_for_processing",
			"label": _("Start Processing"),
			"description": str(elig.get("guidance") or _("Cut pieces are ready to send to processing.")),
			"indicator": "green",
			"enabled": True,
			"handoff_message": "",
		}
	if remnants_only or elig_state in ("remnants_only", "no_cut_wip"):
		return {
			"key": "plan_replacement" if (can_create_cj and remaining_demand > 0) else "explain_zero_wip",
			"situation": "remnants_only",
			"label": _("Plan Replacement Cutting Job") if (can_create_cj and remaining_demand > 0) else _("Zero Cut WIP Posted"),
			"description": str(elig.get("blocking_reason") or _("Zero Cut WIP pieces are available for processing.")),
			"indicator": "orange",
			"enabled": bool(can_create_cj and remaining_demand > 0),
			"handoff_message": "" if (can_create_cj and remaining_demand > 0) else str(elig.get("guidance") or ""),
		}
	if elig_state == "delivered":
		return {
			"key": "view_history",
			"situation": "delivered",
			"label": _("View History"),
			"description": str(elig.get("blocking_reason") or _("Output has already been processed and delivered.")),
			"indicator": "green",
			"enabled": True,
			"handoff_message": "",
		}
	if elig_state in ("processed", "processing_in_progress"):
		return {
			"key": "view_existing_work",
			"situation": elig_state,
			"label": _("View Existing Work"),
			"description": str(elig.get("blocking_reason") or _("Output is already assigned to processing.")),
			"indicator": "blue",
			"enabled": True,
			"handoff_message": "",
		}
	return {
		"key": "review_cutting_output",
		"situation": elig_state or "handoff",
		"label": _("Review Output & Handoff"),
		"description": str(elig.get("blocking_reason") or _("Review cutting output and hand off to the next authorized role.")),
		"indicator": "gray",
		"enabled": True,
		"handoff_message": str(elig.get("guidance") or ""),
	}


@frappe.whitelist()
def preview_cutting_execution(
	cutting_job_name: str,
	draft_state: str | dict[str, Any] | None = None,
) -> dict[str, Any]:
	"""Read-only server preview of exact 6-decimal areas, balance, and projected vs posted scrap.

	Performs ZERO database writes and never modifies persisted Cutting Job fields.
	"""
	job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_doc_permission(job, "read")

	parsed_state = _parse_json_arg(draft_state, None)
	if parsed_state is not None and not isinstance(parsed_state, Mapping):
		frappe.throw(_("Invalid draft_state payload: expected a JSON object."))

	base_dict = _job_to_overlay_dict(job)
	overlay_dict, overlay_errors = _validate_and_apply_overlay(base_dict, parsed_state)

	rec_draft = reconcile_cutting_execution(overlay_dict, strict_for_confirm=False)
	rec_confirm = reconcile_cutting_execution(overlay_dict, strict_for_confirm=True)
	area_bal = compute_cutting_job_area_balance(overlay_dict)

	stock_outcome = get_cutting_job_stock_outcomes([job.name]).get(job.name) or {}
	is_posted = bool(stock_outcome.get("has_submitted_cutting_repack"))
	posted_scrap = flt(stock_outcome.get("posted_scrap_area"), 6) if is_posted else 0.0
	posted_diff = (
		flt(rec_draft["total_irrecoverable_waste_m2"] - posted_scrap, 6)
		if is_posted
		else None
	)

	draft_errors = list(dict.fromkeys(list(overlay_errors) + list(rec_draft.get("blocking_errors") or [])))
	confirm_errors = list(dict.fromkeys(list(overlay_errors) + list(rec_confirm.get("blocking_errors") or [])))

	order_demand = _build_order_line_demand(
		base_dict,
		overlay_dict=overlay_dict if parsed_state is not None else None,
	)

	# Keep persisted row name attached to piece/remnant results so UI never relies on index
	pieces_in = list(overlay_dict.get("pieces") or [])
	piece_rows_out = []
	for p_res in rec_draft.get("pieces") or []:
		idx = cint(p_res.get("piece_idx")) - 1
		p_src = pieces_in[idx] if 0 <= idx < len(pieces_in) else {}
		row_copy = dict(p_res)
		row_copy["name"] = str(p_src.get("name") or "")
		row_copy["sales_order"] = str(p_src.get("sales_order") or "")
		row_copy["glass_specification"] = str(p_src.get("glass_specification") or "")
		row_copy["raw_sheet_item"] = str(p_src.get("raw_sheet_item") or "")
		row_copy["execution_notes"] = str(p_src.get("execution_notes") or "")
		row_copy["has_explicit_qty_cut"] = not is_missing_qty(p_src.get("qty_cut"))
		row_copy["has_explicit_qty_broken"] = not is_missing_qty(p_src.get("qty_broken"))
		piece_rows_out.append(row_copy)

	remnants_in = list(overlay_dict.get("actual_remnants") or [])
	rem_rows_out = []
	for r_res in rec_draft.get("remnants") or []:
		idx = cint(r_res.get("row_idx")) - 1
		r_src = remnants_in[idx] if 0 <= idx < len(remnants_in) else {}
		row_copy = dict(r_res)
		row_copy["name"] = str(r_src.get("name") or "")
		row_copy["client_row_key"] = str(r_src.get("client_row_key") or r_src.get("name") or "")
		row_copy["source_item_code"] = str(r_src.get("source_item_code") or "")
		row_copy["rack_location"] = str(r_src.get("rack_location") or "")
		row_copy["notes"] = str(r_src.get("notes") or "")
		rem_rows_out.append(row_copy)

	return omit_cost_fields(
		{
			"ok": len(draft_errors) == 0,
			"confirm_ready": len(confirm_errors) == 0,
			"preview_supported": True,
			"is_unsaved_preview": parsed_state is not None,
			"authoritative_revision": str(job.modified or ""),
			"cutting_job": job.name,
			"docstatus": cint(job.docstatus),
			"execution_status": str(job.get("execution_status") or EXECUTION_STATUS_NOT_STARTED),
			"requires_initialization": str(job.get("execution_status") or EXECUTION_STATUS_NOT_STARTED) == EXECUTION_STATUS_NOT_STARTED,
			"draft_errors": draft_errors,
			"confirm_blocking_errors": confirm_errors,
			"warnings": list(rec_confirm.get("warnings") or []),
			"requires_per_sheet_breakdown": bool(rec_draft.get("requires_per_sheet_breakdown")),
			"total_planned_qty": flt(rec_draft.get("total_planned_qty"), 6),
			"total_actual_cut_qty": flt(rec_draft.get("total_actual_cut_qty"), 6),
			"total_broken_qty": flt(rec_draft.get("total_broken_qty"), 6),
			"total_remaining_qty": flt(rec_draft.get("total_remaining_qty"), 6),
			"total_unaccounted_qty": flt(rec_draft.get("total_unaccounted_qty"), 6),
			"total_raw_area_m2": flt(rec_draft.get("total_raw_area_m2"), 6),
			"total_actual_cut_area_m2": flt(rec_draft.get("total_actual_cut_area_m2"), 6),
			"total_broken_area_m2": flt(rec_draft.get("total_broken_area_m2"), 6),
			"total_actual_remnant_area_m2": flt(rec_draft.get("total_actual_remnant_area_m2"), 6),
			"total_kerf_trim_waste_m2": flt(rec_draft.get("total_kerf_trim_waste_m2"), 6),
			"total_lost_remnant_area_m2": flt(rec_draft.get("total_lost_remnant_area_m2"), 6),
			"total_other_scrap_area_m2": flt(rec_draft.get("total_other_scrap_area_m2"), 6),
			"total_irrecoverable_waste_m2": flt(rec_draft.get("total_irrecoverable_waste_m2"), 6),
			"expected_posted_scrap_m2": flt(rec_draft.get("expected_posted_scrap_m2"), 3),
			"expected_rounding_diff_m2": flt(rec_draft.get("expected_rounding_diff_m2"), 6),
			"scrap_precision": cint(rec_draft.get("scrap_precision") or 3),
			"is_posted": is_posted,
			"posted_scrap_area_m2": posted_scrap,
			"posted_reconciliation_diff_m2": posted_diff,
			"area_balance_status": str(area_bal.get("area_balance_status") or ""),
			"equation_balanced": bool(rec_draft.get("equation_balanced")),
			"total_loss_scenario": str(rec_draft.get("total_loss_scenario") or "none"),
			"pieces": piece_rows_out,
			"remnants": rem_rows_out,
			"per_sheet": list(rec_draft.get("per_sheet") or []),
			"order_line_demand": order_demand,
		}
	)


@frappe.whitelist()
def save_cutting_execution_results(
	cutting_job_name: str,
	expected_modified: str | None = None,
	pieces: str | list[dict[str, Any]] | None = None,
	actual_remnants: str | list[dict[str, Any]] | None = None,
	piece_sheet_allocations: str | list[dict[str, Any]] | None = None,
	execution_remarks: str | None = None,
) -> dict[str, Any]:
	"""Transactional save helper for Record Cutting Results dialog.

	Enforces role/doc/company permissions, job-state checks, optimistic concurrency
	(`expected_modified`), strict row-identity matching, and editable-field allowlisting.
	Runs inside the single Frappe request transaction (zero manual commits).
	"""
	from glass_factory.glass_factory.optimization.lifecycle import (
		check_expected_modified,
		raise_for_opt_error,
	)

	job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_execution_access(job, ptype="write")
	locked = lock_job("Cutting Job", cutting_job_name)
	try:
		check_expected_modified(locked.modified, expected_modified)
	except Exception as exc:
		raise_for_opt_error(exc)
		raise

	if cint(locked.docstatus) != 0:
		frappe.throw(_("Cutting execution results can only be edited on a draft Cutting Job."))
	if locked.get("linked_stock_entry"):
		frappe.throw(_("Cannot edit cutting execution results after a stock movement is linked."))
	exec_status = str(locked.get("execution_status") or EXECUTION_STATUS_NOT_STARTED)
	if exec_status != EXECUTION_STATUS_IN_PROGRESS:
		frappe.throw(
			_("Initialize cutting execution before saving results (current status: {0}).").format(exec_status)
		)

	draft_state: dict[str, Any] = {}
	parsed_pieces = _parse_json_arg(pieces, None)
	parsed_remnants = _parse_json_arg(actual_remnants, None)
	parsed_allocs = _parse_json_arg(piece_sheet_allocations, None)
	if parsed_pieces is not None:
		draft_state["pieces"] = parsed_pieces
	if parsed_remnants is not None:
		draft_state["actual_remnants"] = parsed_remnants
	if parsed_allocs is not None:
		draft_state["piece_sheet_allocations"] = parsed_allocs
	if execution_remarks is not None:
		draft_state["execution_remarks"] = execution_remarks

	# Validate strictly against in-memory overlay before mutating locked document
	base_dict = _job_to_overlay_dict(locked)
	overlay_dict, overlay_errors = _validate_and_apply_overlay(base_dict, draft_state)
	if overlay_errors:
		frappe.throw(" | ".join(overlay_errors))

	# Track new Additional Recovery rows by client_row_key for post-save reconciliation
	added_keys_in_order: list[str] = []
	for rem in overlay_dict.get("actual_remnants") or []:
		if not str(rem.get("name") or "").strip() and str(rem.get("client_row_key") or "").strip():
			added_keys_in_order.append(str(rem["client_row_key"]))

	# Apply ONLY allowlisted editable fields to the real locked Document
	if parsed_pieces is not None:
		overlay_pieces_by_name = {
			str(p.get("name") or "").strip(): p
			for p in (overlay_dict.get("pieces") or [])
			if str(p.get("name") or "").strip()
		}
		for row in locked.get("pieces") or []:
			ov = overlay_pieces_by_name.get(str(row.name))
			if ov is None:
				continue
			for fn in EDITABLE_PIECE_FIELDS:
				row.set(fn, ov.get(fn))

	if parsed_remnants is not None:
		overlay_rem_by_name = {
			str(r.get("name") or "").strip(): r
			for r in (overlay_dict.get("actual_remnants") or [])
			if str(r.get("name") or "").strip()
		}
		kept_rows = []
		for row in list(locked.get("actual_remnants") or []):
			ov = overlay_rem_by_name.get(str(row.name))
			if ov is None:
				continue
			for fn in EDITABLE_REMNANT_FIELDS:
				row.set(fn, ov.get(fn))
			kept_rows.append(row)
		locked.set("actual_remnants", kept_rows)
		for ov in overlay_dict.get("actual_remnants") or []:
			if str(ov.get("name") or "").strip():
				continue
			ckey = str(ov.get("client_row_key") or "").strip()
			if not ckey:
				continue
			new_row = locked.append(
				"actual_remnants",
				{
					"source_sheet_ref": ov.get("source_sheet_ref"),
					"source_sheet_idx": ov.get("source_sheet_idx"),
					"source_sheet_row_name": ov.get("source_sheet_row_name"),
					"source_sheet_instance_uid": ov.get("source_sheet_instance_uid"),
					"source_item_code": ov.get("source_item_code"),
					"planned_remnant_ref": "",
					"recovery_status": REMNANT_STATUS_ADDITIONAL,
					"planned_length_mm": 0.0,
					"planned_width_mm": 0.0,
					"planned_qty": 0.0,
					"planned_area_m2": 0.0,
					"length_mm": ov.get("length_mm"),
					"width_mm": ov.get("width_mm"),
					"qty": ov.get("qty"),
					"rack_location": ov.get("rack_location") or "",
					"variance_reason": ov.get("variance_reason") or "",
					"notes": ov.get("notes") or "",
				},
			)
			# Stamp transient marker only on Python object so post-save lookup is deterministic
			new_row._gf_client_row_key = ckey

	if parsed_allocs is not None:
		overlay_allocs_by_name = {
			str(a.get("name") or "").strip(): a
			for a in (overlay_dict.get("piece_sheet_allocations") or [])
			if str(a.get("name") or "").strip()
		}
		for row in locked.get("piece_sheet_allocations") or []:
			ov = overlay_allocs_by_name.get(str(row.name))
			if ov is None:
				continue
			for fn in EDITABLE_ALLOC_FIELDS:
				row.set(fn, ov.get(fn))

	if execution_remarks is not None:
		locked.execution_remarks = str(execution_remarks)

	rec = reconcile_cutting_execution(locked, strict_for_confirm=False)
	if not rec["ok"]:
		frappe.throw(" | ".join(rec["blocking_errors"]))

	locked.save(ignore_permissions=True)

	remnant_key_map: dict[str, str] = {}
	for row in locked.get("actual_remnants") or []:
		ckey = getattr(row, "_gf_client_row_key", None)
		if ckey and row.name:
			remnant_key_map[str(ckey)] = str(row.name)

	locked.reload()
	summary = omit_cost_fields(build_execution_summary_payload(locked))
	preview = preview_cutting_execution(locked.name)

	return omit_cost_fields(
		{
			"ok": True,
			"modified": str(locked.modified or ""),
			"execution_status": str(locked.execution_status or EXECUTION_STATUS_IN_PROGRESS),
			"remnant_key_map": remnant_key_map,
			"summary": summary,
			"preview": preview,
			"message": _("Cutting execution progress saved."),
		}
	)


@frappe.whitelist()
def get_cancellation_blockers(doctype: str, name: str) -> dict[str, Any]:
	"""Read-only cancellation blocker discovery returning readable links only.

	Applies strictly to Cutting Job, Glass Processing Job, and verified Glass Factory
	repack Stock Entries. Ordinary Stock Entries return ``applicable: False`` so
	standard ERPNext cancellation behavior remains unchanged.
	"""
	from glass_factory.glass_factory.manufacturing_cancellation import (
		_find_submitted_deliveries_for_so_item,
		classify_linked_processing_jobs,
		find_batch_outgoing_vouchers,
		find_finished_goods_downstream_dependencies,
		find_remnant_downstream_dependencies,
		received_batches_for_stock_entry,
	)
	from glass_factory.glass_factory.stock_movements import (
		output_qty_for_sales_order_items,
		sales_order_items_for_job,
		submitted_movements,
	)

	if doctype not in ("Cutting Job", "Glass Processing Job", "Stock Entry"):
		return {"applicable": False, "blocked": False, "blockers": [], "reversal_order": []}

	doc = frappe.get_doc(doctype, name)
	require_doc_permission(doc, "read")

	if doctype == "Stock Entry":
		flow_check = str(doc.get("gf_glass_stock_flow") or "")
		if cint(doc.get("gf_created_by_glass_factory")) != 1 or flow_check not in (CUTTING_FLOW, PROCESSING_FLOW):
			return {"applicable": False, "blocked": False, "blockers": [], "reversal_order": ""}

	blockers: list[dict[str, Any]] = []
	reversal_order = "Delivery Note → Repack #2 → Processing Job → Repack #1 → Cutting Job"
	seen_blocker_keys: set[tuple[str, str, str]] = set()

	def _add_doc_blocker(b_dt: str, b_name: str, reason: str) -> None:
		key = (b_dt, b_name, reason)
		if key in seen_blocker_keys:
			return
		seen_blocker_keys.add(key)
		readable = _safe_can_read(b_dt, b_name)
		blockers.append(
			{
				"doctype": b_dt,
				"name": b_name if readable else None,
				"label": f"{b_dt} {b_name}" if readable else _("Restricted {0}").format(b_dt),
				"readable": readable,
				"reason": reason,
			}
		)

	if doctype == "Cutting Job" and cint(doc.docstatus) == 1:
		for se1 in submitted_movements(flow=CUTTING_FLOW, cutting_job=doc.name):
			_add_doc_blocker("Stock Entry", se1, _("Cancel submitted cutting stock movement first."))
		for draft_se in frappe.get_all(
			"Stock Entry",
			filters={
				"docstatus": 0,
				"gf_created_by_glass_factory": 1,
				"gf_glass_stock_flow": CUTTING_FLOW,
				"gf_cutting_job": doc.name,
			},
			pluck="name",
		):
			_add_doc_blocker("Stock Entry", draft_se, _("Delete draft cutting stock movement first."))
		for se2 in submitted_movements(flow=PROCESSING_FLOW, cutting_job=doc.name):
			_add_doc_blocker("Stock Entry", se2, _("Cancel submitted processing stock movement first."))
		active_pjs, _empty = classify_linked_processing_jobs(doc.name)
		for pj in active_pjs:
			_add_doc_blocker("Glass Processing Job", pj, _("Cancel or delete active Processing Job first."))
		dn_rows = frappe.db.sql(
			"""
			SELECT DISTINCT dn.name
			FROM `tabDelivery Note Item` dni
			INNER JOIN `tabDelivery Note` dn ON dn.name = dni.parent
			WHERE dni.gf_cutting_job = %s AND dn.docstatus = 1
			""",
			(doc.name,),
			as_dict=True,
		)
		for r in dn_rows:
			_add_doc_blocker("Delivery Note", str(r["name"]), _("Cancel submitted Delivery Note first."))
	elif doctype == "Glass Processing Job" and cint(doc.docstatus) == 1:
		active_se2 = submitted_movements(flow=PROCESSING_FLOW, processing_job=doc.name)
		for se2 in active_se2:
			_add_doc_blocker("Stock Entry", se2, _("Cancel submitted finished goods movement (Repack #2) first."))
		for draft_se in frappe.get_all(
			"Stock Entry",
			filters={
				"docstatus": 0,
				"gf_created_by_glass_factory": 1,
				"gf_glass_stock_flow": PROCESSING_FLOW,
				"gf_processing_job": doc.name,
			},
			pluck="name",
		):
			_add_doc_blocker("Stock Entry", draft_se, _("Delete draft finished goods movement first."))
		dn_rows = frappe.db.sql(
			"""
			SELECT DISTINCT dn.name
			FROM `tabDelivery Note Item` dni
			INNER JOIN `tabDelivery Note` dn ON dn.name = dni.parent
			WHERE dni.gf_processing_job = %s AND dn.docstatus = 1
			""",
			(doc.name,),
			as_dict=True,
		)
		for r in dn_rows:
			_add_doc_blocker("Delivery Note", str(r["name"]), _("Cancel submitted Delivery Note first."))
		if active_se2:
			from glass_factory.glass_factory.selling_uom import delivered_pieces

			for soi in sales_order_items_for_job(doc):
				delivered = flt(delivered_pieces(soi))
				rem_proc = flt(
					output_qty_for_sales_order_items(
						PROCESSING_FLOW,
						[soi],
						exclude_stock_entry=active_se2[0],
					).get(soi, 0.0)
				)
				if delivered > 0 and delivered > rem_proc + 1e-6:
					for v_dt, v_name in _find_submitted_deliveries_for_so_item(soi):
						_add_doc_blocker(
							v_dt,
							v_name,
							_("Cancel submitted delivery before cancelling the Processing Job."),
						)
	elif doctype == "Stock Entry" and cint(doc.docstatus) == 1:
		flow = str(doc.get("gf_glass_stock_flow") or "")
		if flow == CUTTING_FLOW and doc.get("gf_cutting_job"):
			active_pjs, _empty = classify_linked_processing_jobs(doc.gf_cutting_job)
			for pj in active_pjs:
				_add_doc_blocker("Glass Processing Job", pj, _("Cancel or delete active Processing Job first."))
			for se2 in submitted_movements(flow=PROCESSING_FLOW, cutting_job=doc.gf_cutting_job):
				_add_doc_blocker("Stock Entry", se2, _("Cancel submitted processing stock movement first."))
			for msg in find_remnant_downstream_dependencies(doc.gf_cutting_job, doc):
				blockers.append({"doctype": "", "name": None, "label": _("Downstream Dependency"), "readable": False, "reason": msg})
		elif flow == PROCESSING_FLOW:
			pj_doc = (
				frappe.get_doc("Glass Processing Job", doc.gf_processing_job)
				if doc.get("gf_processing_job") and frappe.db.exists("Glass Processing Job", doc.gf_processing_job)
				else None
			)
			for entry in received_batches_for_stock_entry(doc, roles=("Final",)):
				for v_dt, v_name in find_batch_outgoing_vouchers(
					entry["item_code"],
					entry["warehouse"],
					entry["batch_no"],
					exclude_voucher=doc.name,
				):
					_add_doc_blocker(
						v_dt,
						v_name,
						_("Finished goods batch has been delivered or consumed by this voucher. Cancel it first."),
					)
			for msg in find_finished_goods_downstream_dependencies(doc, processing_job=pj_doc):
				# Skip duplicate generic messages if concrete doc blockers were already recorded
				if not any(b.get("doctype") in ("Delivery Note", "Sales Invoice", "Stock Entry") for b in blockers):
					blockers.append({"doctype": "", "name": None, "label": _("Downstream Dependency"), "readable": False, "reason": msg})

	return omit_cost_fields(
		{
			"applicable": True,
			"blocked": len(blockers) > 0,
			"blockers": blockers,
			"reversal_order": reversal_order,
		}
	)


@frappe.whitelist()
def get_cutting_job_workspace_context(cutting_job_name: str) -> dict[str, Any]:
	"""Strictly read-only workspace snapshot for the guided Cutting Job view (cost-free)."""
	job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_doc_permission(job, "read")

	doc_dict = _job_to_overlay_dict(job)
	stock_outcome = get_cutting_job_stock_outcomes([job.name]).get(job.name) or {}
	linked_se = str(job.get("linked_stock_entry") or "")
	movement_ds: int | None = None
	if linked_se and frappe.db.exists("Stock Entry", linked_se):
		val = frappe.db.get_value("Stock Entry", linked_se, "docstatus")
		movement_ds = None if val is None else cint(val)

	# Sales Orders & Customers (respect read permissions)
	orders: list[dict[str, Any]] = []
	seen_so: set[str] = set()
	for link in job.get("sales_orders") or []:
		so_name = str(link.sales_order or "").strip()
		if not so_name or so_name in seen_so:
			continue
		seen_so.add(so_name)
		readable = _safe_can_read("Sales Order", so_name)
		cust = str(link.customer or "")
		cust_readable = _safe_can_read("Customer", cust) if cust else False
		orders.append(
			{
				"sales_order": so_name if readable else None,
				"sales_order_label": so_name if readable else _("Restricted Sales Order"),
				"sales_order_readable": readable,
				"customer": cust if cust_readable else None,
				"customer_label": cust if cust_readable else (_("Restricted Customer") if cust else "—"),
				"customer_readable": cust_readable,
				"delivery_date": str(link.delivery_date or ""),
			}
		)

	# Pieces & dimensions summary
	pieces_summary = []
	total_commercial_area_m2 = 0.0
	for idx, p in enumerate(job.get("pieces") or [], start=1):
		unit_area = calculate_sheet_area_m2(p.length_mm, p.width_mm) or flt(p.area_m2)
		planned_q = flt(p.qty_planned) if not is_missing_qty(p.qty_planned) and flt(p.qty_planned) > 0 else flt(p.qty_assigned if not is_missing_qty(p.qty_assigned) else p.qty_required)
		line_area = flt(unit_area * planned_q, 6)
		total_commercial_area_m2 = flt(total_commercial_area_m2 + line_area, 6)
		spec_name = str(p.glass_specification or "")
		spec_readable = _safe_can_read("Glass Product Specification", spec_name) if spec_name else False
		pieces_summary.append(
			{
				"name": str(p.name or ""),
				"idx": idx,
				"sales_order": str(p.sales_order or ""),
				"sales_order_item": str(p.sales_order_item or ""),
				"glass_specification": spec_name if spec_readable else None,
				"glass_specification_label": spec_name if spec_readable else (_("Restricted Spec") if spec_name else ""),
				"glass_type": str(p.glass_type or ""),
				"thickness_mm": flt(p.thickness_mm),
				"length_mm": flt(p.length_mm),
				"width_mm": flt(p.width_mm),
				"qty_required": flt(p.qty_required),
				"qty_assigned": flt(p.qty_assigned if not is_missing_qty(p.qty_assigned) else p.qty_required),
				"qty_planned": planned_q,
				"qty_cut": 0.0 if is_missing_qty(p.qty_cut) else flt(p.qty_cut),
				"qty_broken": 0.0 if is_missing_qty(p.qty_broken) else flt(p.qty_broken),
				"area_m2": line_area,
			}
		)

	sources_summary = [
		{
			"name": str(s.name or ""),
			"item_code": str(s.item_code or ""),
			"source_role": str(s.source_role or ""),
			"warehouse": str(s.warehouse or ""),
			"batch_no": str(s.batch_no or ""),
			"length_mm": flt(s.length_mm),
			"width_mm": flt(s.width_mm),
			"qty_consumed": flt(s.qty_consumed),
			"area_m2": flt(calculate_sheet_area_m2(s.length_mm, s.width_mm) * flt(s.qty_consumed or 0), 6),
		}
		for s in (job.get("source_sheets") or [])
		if s.item_code
	]

	order_line_demand = _build_order_line_demand(doc_dict)
	remaining_order_demand_qty = flt(sum(flt(d["remaining_qty"]) for d in order_line_demand), 6)

	# Optimization / plan snapshot
	run_status = ""
	if job.get("current_optimization_run") and frappe.db.exists("Glass Cutting Optimization Run", job.current_optimization_run):
		run_status = str(frappe.db.get_value("Glass Cutting Optimization Run", job.current_optimization_run, "run_status") or "")
	active_plan_ready = False
	if job.get("active_cutting_plan") and frappe.db.exists("Glass Cutting Plan", job.active_cutting_plan):
		active_plan_ready = bool(cint(frappe.db.get_value("Glass Cutting Plan", job.active_cutting_plan, "shop_floor_ready")))
	builtin_opt = bool(
		frappe.db.exists("DocType", "Glass Factory Settings")
		and cint(frappe.db.get_single_value("Glass Factory Settings", "enable_builtin_optimization"))
	)

	# Payment hold check (no amounts leaked!)
	payment_blocked = False
	payment_note = ""
	try:
		if frappe.db.exists("DocType", "Glass Factory Settings") and cint(
			frappe.db.get_single_value("Glass Factory Settings", "enable_payment_controls")
		):
			from glass_factory.glass_factory.payment_controls import get_document_payment_status

			pay = get_document_payment_status("Cutting Job", job.name)
			if pay.get("enabled") and pay.get("applicable"):
				blocked_orders = [
					o for o in (pay.get("orders") or []) if o.get("payment_controls_applicable") and not o.get("production_allowed")
				]
				if blocked_orders:
					payment_blocked = True
					payment_note = _("Production payment hold is active on {0} order(s).").format(len(blocked_orders))
	except Exception:
		pass

	exec_status = str(job.get("execution_status") or EXECUTION_STATUS_NOT_STARTED)
	exec_rec = (
		reconcile_cutting_execution(doc_dict, strict_for_confirm=True)
		if exec_status in (EXECUTION_STATUS_IN_PROGRESS, EXECUTION_STATUS_CONFIRMED)
		else {"ok": False, "blocking_errors": [], "total_loss_scenario": "none"}
	)
	total_loss = is_total_material_loss_job(
		execution_status=exec_status,
		total_planned_qty=flt(job.get("total_planned_qty")),
		total_actual_cut_qty=flt(job.get("total_actual_cut_qty")),
		total_actual_remnant_area_m2=flt(job.get("total_actual_remnant_area_m2")),
		has_submitted_cutting_repack=bool(stock_outcome.get("has_submitted_cutting_repack")),
		cj_docstatus=cint(job.docstatus),
	)
	is_remnants_only = bool(
		stock_outcome.get("has_submitted_cutting_repack")
		and flt(stock_outcome.get("posted_cut_wip_qty")) <= 1e-6
		and flt(stock_outcome.get("posted_remnant_qty")) > 0
	)

	elig = evaluate_processing_start_eligibility(job, stock_entry_name=linked_se if movement_ds == 1 else None)
	cancel_blockers = (
		get_cancellation_blockers("Cutting Job", job.name)
		if cint(job.docstatus) == 1
		else {"applicable": False, "blocked": False, "blockers": []}
	)

	can_write = bool(frappe.has_permission("Cutting Job", "write", doc=job))
	can_submit = bool(frappe.has_permission("Cutting Job", "submit", doc=job))
	can_cancel = bool(frappe.has_permission("Cutting Job", "cancel", doc=job))
	can_post = _can_post_cutting_stock(job)
	can_create_cj = _can_create_doctype("Cutting Job", company=job.company)

	# Stock state badge
	if total_loss:
		stock_state = "Awaiting Finance"
	elif stock_outcome.get("has_submitted_cutting_repack"):
		stock_state = "Remnants Only" if is_remnants_only else "Posted"
	elif movement_ds == 0:
		stock_state = "Draft Movement"
	elif movement_ds == 2:
		stock_state = "Movement Cancelled"
	elif cint(job.docstatus) == 1:
		stock_state = "Awaiting Movement"
	else:
		stock_state = "Not Posted"

	doc_state = "Cancelled" if cint(job.docstatus) == 2 else ("Submitted" if cint(job.docstatus) == 1 else "Draft")
	plan_status = str(job.get("cutting_plan_status") or "None")

	primary_action = resolve_cutting_job_primary_action(
		{
			"docstatus": cint(job.docstatus),
			"status": str(job.status or "Draft"),
			"execution_status": exec_status,
			"cutting_plan_status": plan_status,
			"run_status": run_status,
			"has_pieces": len(pieces_summary) > 0,
			"has_sources": len(sources_summary) > 0,
			"has_sales_orders": len(orders) > 0,
			"is_total_material_loss": total_loss,
			"payment_blocked": payment_blocked,
			"linked_stock_entry": linked_se,
			"movement_docstatus": movement_ds,
			"can_record_execution": bool(can_record_execution() and can_write),
			"can_manage_optimization": bool(can_manage_optimization() and can_write),
			"can_submit_cutting_job": can_submit,
			"can_post_cutting_stock": can_post,
			"can_create_cutting_job": can_create_cj,
			"enable_builtin_optimization": builtin_opt,
			"execution_summary_ok": bool(exec_rec.get("ok")),
			"active_plan_shop_floor_ready": active_plan_ready,
			"processing_eligibility": elig,
			"remaining_order_demand_qty": remaining_order_demand_qty,
			"is_remnants_only": is_remnants_only,
		}
	)

	preview = preview_cutting_execution(job.name)

	return omit_cost_fields(
		{
			"cutting_job": job.name,
			"modified": str(job.modified or ""),
			"company": str(job.company or ""),
			"states": {
				"document": doc_state,
				"plan": plan_status,
				"execution": exec_status,
				"stock": stock_state,
			},
			"orders": orders,
			"pieces": pieces_summary,
			"sources": sources_summary,
			"total_commercial_area_m2": total_commercial_area_m2,
			"order_line_demand": order_line_demand,
			"remaining_order_demand_qty": remaining_order_demand_qty,
			"plan": {
				"active_plan": str(job.get("active_cutting_plan") or ""),
				"applied_plan": str(job.get("applied_cutting_plan") or ""),
				"applied_revision": cint(job.get("applied_plan_revision")),
				"status": plan_status,
				"run_status": run_status,
				"yield_pct": flt(job.get("cutting_plan_yield_pct"), 2),
				"utilization_pct": flt(job.get("cutting_plan_utilization_pct"), 2),
				"shop_floor_ready": active_plan_ready,
			},
			"linked_stock_entry": linked_se if _safe_can_read("Stock Entry", linked_se) else None,
			"linked_stock_entry_label": linked_se if _safe_can_read("Stock Entry", linked_se) else (_("Restricted Stock Entry") if linked_se else ""),
			"linked_stock_entry_readable": _safe_can_read("Stock Entry", linked_se) if linked_se else False,
			"movement_docstatus": movement_ds,
			"linked_processing_job": str(job.get("linked_processing_job") or "") if _safe_can_read("Glass Processing Job", job.get("linked_processing_job")) else None,
			"is_total_material_loss": total_loss,
			"is_remnants_only": is_remnants_only,
			"payment_blocked": payment_blocked,
			"payment_note": payment_note,
			"capabilities": {
				"can_write": can_write,
				"can_submit": can_submit,
				"can_cancel": can_cancel,
				"can_record_execution": bool(can_record_execution() and can_write),
				"can_reopen_execution": bool(can_reopen_execution() and can_write),
				"can_manage_optimization": bool(can_manage_optimization() and can_write),
				"can_post_cutting_stock": can_post,
				"can_create_cutting_job": can_create_cj,
				"can_view_costs": can_view_costs(),
			},
			"processing_eligibility": elig,
			"cancellation_blockers": cancel_blockers,
			"area_preview": preview,
			"primary_action": primary_action,
		}
	)


def _resolve_read_only_source_valuation(se_company: str, item_code: str, warehouse: str, batch_no: str) -> dict[str, Any]:
	"""Strictly read-only provisional source valuation lookup for authorized cost viewers."""
	from erpnext.stock.utils import get_incoming_rate
	from frappe.utils import nowdate, nowtime

	currency = frappe.get_cached_value("Company", se_company, "default_currency") or ""
	try:
		rate = flt(
			get_incoming_rate(
				frappe._dict(
					{
						"item_code": item_code,
						"warehouse": warehouse,
						"posting_date": nowdate(),
						"posting_time": nowtime(),
						"qty": -1.0,
						"company": se_company,
						"batch_no": batch_no,
					}
				),
				raise_error_if_no_rate=False,
			)
		)
		if rate > 0:
			return {
				"rate": rate,
				"currency": currency,
				"basis": _("Provisional — Batch Incoming Rate"),
				"is_provisional": True,
			}
	except Exception:
		pass

	bin_rate = flt(
		frappe.db.get_value(
			"Bin",
			{"item_code": item_code, "warehouse": warehouse},
			"valuation_rate",
		)
	)
	if bin_rate > 0:
		return {
			"rate": bin_rate,
			"currency": currency,
			"basis": _("Provisional — Warehouse Average Estimate"),
			"is_provisional": True,
		}

	return {
		"rate": None,
		"currency": currency,
		"basis": _("Unavailable"),
		"is_provisional": True,
	}


@frappe.whitelist()
def get_cutting_output_review(cutting_job_name: str) -> dict[str, Any]:
	"""Read-only cutting output review prior to draft creation or explicit Stock Entry submit.

	ZERO manufacturing writes: never creates drafts, allocations, batches, items, or ledger rows.
	Strictly omits all cost/rate/amount/valuation/currency keys when `not can_view_costs()`.
	"""
	job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_doc_permission(job, "read")

	allow_costs = bool(can_view_costs())
	can_post = _can_post_cutting_stock(job)
	settings = (
		frappe.db.get_value(
			"Glass Factory Settings",
			"Glass Factory Settings",
			["raw_warehouse", "cut_wip_warehouse", "remnants_warehouse", "scrap_warehouse", "scrap_item"],
			as_dict=True,
		)
		or {}
		if frappe.db.exists("DocType", "Glass Factory Settings")
		else {}
	)

	doc_dict = _job_to_overlay_dict(job)
	rec = reconcile_cutting_execution(doc_dict, strict_for_confirm=True)
	stock_outcome = get_cutting_job_stock_outcomes([job.name]).get(job.name) or {}
	is_posted = bool(stock_outcome.get("has_submitted_cutting_repack"))
	total_loss = is_total_material_loss_job(
		execution_status=str(job.get("execution_status") or ""),
		total_planned_qty=flt(job.get("total_planned_qty")),
		total_actual_cut_qty=flt(job.get("total_actual_cut_qty")),
		total_actual_remnant_area_m2=flt(job.get("total_actual_remnant_area_m2")),
		has_submitted_cutting_repack=is_posted,
		cj_docstatus=cint(job.docstatus),
	)

	linked_se = str(job.get("linked_stock_entry") or "")
	movement_docstatus: int | None = None
	movement_modified = ""
	movement_readable = False
	se_doc = None
	if linked_se and frappe.db.exists("Stock Entry", linked_se):
		movement_docstatus = cint(frappe.db.get_value("Stock Entry", linked_se, "docstatus"))
		movement_modified = str(frappe.db.get_value("Stock Entry", linked_se, "modified") or "")
		movement_readable = _safe_can_read("Stock Entry", linked_se)
		if movement_readable:
			se_doc = frappe.get_doc("Stock Entry", linked_se)

	# Consumed sheets
	consumed_sheets: list[dict[str, Any]] = []
	total_provisional_input_value = 0.0
	has_all_input_values = True
	for src in job.get("source_sheets") or []:
		if not src.item_code:
			continue
		qty = flt(src.qty_consumed or 1)
		area = flt(calculate_sheet_area_m2(src.length_mm, src.width_mm) * qty, 6)
		wh = str(src.warehouse or settings.get("raw_warehouse") or "")
		entry: dict[str, Any] = {
			"item_code": str(src.item_code),
			"source_role": str(src.source_role or "Raw Sheet"),
			"warehouse": wh,
			"batch_no": str(src.batch_no or ""),
			"length_mm": flt(src.length_mm),
			"width_mm": flt(src.width_mm),
			"qty": qty,
			"area_m2": area,
		}
		if allow_costs:
			val_info = None
			if se_doc is not None:
				se_match = next(
					(r for r in se_doc.items if r.s_warehouse and r.item_code == src.item_code and (not src.batch_no or r.batch_no == src.batch_no)),
					None,
				)
				if se_match and flt(se_match.basic_rate) > 0:
					val_info = {
						"rate": flt(se_match.basic_rate),
						"amount": flt(se_match.basic_amount),
						"currency": frappe.get_cached_value("Company", job.company, "default_currency") or "",
						"basis": _("Posted Voucher") if movement_docstatus == 1 else _("Draft Voucher (Authoritative Preview)"),
						"is_provisional": movement_docstatus != 1,
					}
			if val_info is None:
				ro = _resolve_read_only_source_valuation(job.company, src.item_code, wh, str(src.batch_no or ""))
				amt = flt(ro["rate"] * qty, 2) if ro["rate"] is not None else None
				val_info = {**ro, "amount": amt}
			entry["valuation"] = val_info
			if val_info.get("amount") is not None:
				total_provisional_input_value = flt(total_provisional_input_value + flt(val_info["amount"]), 2)
			else:
				has_all_input_values = False
		consumed_sheets.append(entry)

	# Good pieces
	good_pieces = []
	for p in job.get("pieces") or []:
		qty_good = 0.0 if is_missing_qty(p.qty_cut) else flt(p.qty_cut)
		if qty_good <= 0:
			continue
		good_pieces.append(
			{
				"sales_order": str(p.sales_order or ""),
				"sales_order_item": str(p.sales_order_item or ""),
				"cut_wip_item": str(p.cut_wip_item or ""),
				"warehouse": str(p.target_warehouse or settings.get("cut_wip_warehouse") or ""),
				"length_mm": flt(p.length_mm),
				"width_mm": flt(p.width_mm),
				"qty": qty_good,
				"area_m2": flt(calculate_sheet_area_m2(p.length_mm, p.width_mm) * qty_good, 6),
			}
		)

	# Recovered & damaged/lost off-cuts
	recovered_offcuts = []
	lost_offcuts = []
	for r in rec.get("remnants") or []:
		item = {
			"source_sheet_ref": str(r.get("source_sheet_ref") or ""),
			"recovery_status": str(r.get("recovery_status") or ""),
			"planned_length_mm": flt(r.get("planned_length_mm")),
			"planned_width_mm": flt(r.get("planned_width_mm")),
			"length_mm": flt(r.get("length_mm")),
			"width_mm": flt(r.get("width_mm")),
			"qty": flt(r.get("qty")),
			"area_m2": flt(r.get("area_m2"), 6),
			"warehouse": str(settings.get("remnants_warehouse") or ""),
			"variance_reason": str(r.get("variance_reason") or ""),
		}
		if r.get("recovery_status") in INVENTORY_PRODUCING_REMNANT_STATUSES and flt(r.get("qty")) > 0:
			recovered_offcuts.append(item)
		elif r.get("recovery_status") == REMNANT_STATUS_DAMAGED_LOST:
			lost_offcuts.append(item)

	order_demand = _build_order_line_demand(doc_dict)
	remaining_order_demand_qty = flt(sum(flt(d["remaining_qty"]) for d in order_demand), 6)

	posted_scrap = flt(stock_outcome.get("posted_scrap_area"), 6) if is_posted else 0.0
	measured_waste = flt(rec.get("total_irrecoverable_waste_m2"), 6)
	projected_scrap = flt(rec.get("expected_posted_scrap_m2"), 3)
	projected_diff = flt(measured_waste - projected_scrap, 6)

	can_create_draft = bool(
		cint(job.docstatus) == 1
		and not linked_se
		and not total_loss
		and can_post
		and str(job.get("execution_status") or "") in (EXECUTION_STATUS_CONFIRMED, EXECUTION_STATUS_LEGACY)
	)
	can_submit_draft = bool(
		cint(job.docstatus) == 1
		and linked_se
		and movement_docstatus == 0
		and not total_loss
		and can_post
	)
	can_recover = bool(cint(job.docstatus) == 1 and linked_se and movement_docstatus == 2 and can_post)

	handoff_message = ""
	if total_loss:
		handoff_message = _("Total material loss is awaiting Finance write-off approval. Stock posting is blocked.")
	elif not can_post and cint(job.docstatus) == 1 and not is_posted:
		handoff_message = _(
			"You can review this cutting output, but you do not have stock-posting authority. Hand off to a Glass Stock User or Glass Cutting Operator."
		)

	payload: dict[str, Any] = {
		"cutting_job": job.name,
		"job_modified": str(job.modified or ""),
		"docstatus": cint(job.docstatus),
		"execution_status": str(job.get("execution_status") or EXECUTION_STATUS_NOT_STARTED),
		"is_total_material_loss": total_loss,
		"is_posted": is_posted,
		"consumed_sheets": consumed_sheets,
		"good_pieces": good_pieces,
		"recovered_offcuts": recovered_offcuts,
		"lost_offcuts": lost_offcuts,
		"scrap_item": str(settings.get("scrap_item") or "Glass Scrap"),
		"scrap_warehouse": str(settings.get("scrap_warehouse") or ""),
		"measured_waste_area_m2": measured_waste,
		"projected_stock_scrap_m2": projected_scrap,
		"projected_rounding_diff_m2": projected_diff,
		"posted_scrap_area_m2": posted_scrap,
		"posted_rounding_diff_m2": flt(measured_waste - posted_scrap, 6) if is_posted else None,
		"scrap_precision": cint(rec.get("scrap_precision") or 3),
		"order_line_demand": order_demand,
		"remaining_order_demand_qty": remaining_order_demand_qty,
		"linked_stock_entry": linked_se if movement_readable else None,
		"linked_stock_entry_label": linked_se if movement_readable else (_("Restricted Stock Entry") if linked_se else ""),
		"movement_docstatus": movement_docstatus,
		"movement_modified": movement_modified if movement_readable else "",
		"movement_readable": movement_readable,
		"can_view_costs": allow_costs,
		"can_create_draft_movement": can_create_draft,
		"can_submit_movement": can_submit_draft,
		"can_open_stock_entry": bool(linked_se and movement_readable),
		"can_recover_cancelled_movement": can_recover,
		"handoff_message": handoff_message,
	}

	if allow_costs:
		payload["valuation_summary"] = {
			"total_input_value": total_provisional_input_value if has_all_input_values else None,
			"currency": frappe.get_cached_value("Company", job.company, "default_currency") or "",
			"basis": _("Posted Voucher") if movement_docstatus == 1 else (_("Draft Voucher") if movement_docstatus == 0 else _("Provisional Estimate")),
			"is_provisional": movement_docstatus != 1,
		}
		return payload

	return omit_cost_fields(payload)


_CONFIRMED_TRUE_STRINGS = frozenset({"1", "true", "yes"})


def _assert_strict_confirmed(confirmed: Any) -> None:
	"""Strictly require explicit acknowledgement of inventory and GL impact."""
	if confirmed is True:
		return
	if isinstance(confirmed, bool):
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


@frappe.whitelist()
def submit_reviewed_cutting_stock_movement(
	cutting_job_name: str,
	stock_entry_name: str,
	expected_job_modified: str,
	expected_stock_entry_modified: str,
	confirmed: Any = None,
) -> dict[str, Any]:
	"""Explicitly submit an already-created, reviewed draft cutting Stock Entry.

	``confirmed`` is strictly required (matching Repack #2) with zero server-side bypass:
	only explicit truthy values (``True``, ``1``, ``"1"``, ``"true"``, ``"yes"``) are accepted.
	Never auto-creates a draft, never adds flags to legacy endpoints, and rejects
	stale reviews when either the Cutting Job or the draft Stock Entry changed.
	Submits directly under the already-held FOR UPDATE row locks inside a named
	savepoint so we never re-enter lock_job() with allow_snapshot_reset=True.
	"""
	from glass_factory.glass_factory.optimization.lifecycle import (
		assert_cutting_job_handoff_valid,
		check_expected_modified,
		raise_for_opt_error,
	)

	_assert_strict_confirmed(confirmed)

	if not stock_entry_name:
		frappe.throw(_("Create and review a draft cutting stock movement before submitting."))
	if not str(expected_stock_entry_modified or "").strip():
		frappe.throw(_("Refresh and review the draft Stock Entry before submitting."))

	job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_doc_permission(job, "read")
	require_stock_movement_authority(job, CUTTING_FLOW)
	locked = lock_job("Cutting Job", cutting_job_name)
	require_stock_movement_authority(locked, CUTTING_FLOW)

	if cint(locked.docstatus) != 1:
		frappe.throw(_("Submit the Cutting Job before posting a stock movement."))
	if str(locked.get("linked_stock_entry") or "") != stock_entry_name:
		frappe.throw(
			_("Linked stock movement changed since your review. Refresh and review the current movement before submitting.")
		)

	try:
		check_expected_modified(locked.modified, expected_job_modified)
	except Exception as exc:
		raise_for_opt_error(exc)
		raise
	guard_linked_movement(locked, flow=CUTTING_FLOW)
	assert_cutting_job_handoff_valid(locked)
	assert_execution_confirmed_for_posting(locked)

	se = frappe.get_doc("Stock Entry", stock_entry_name, for_update=True)
	if str(se.company or "") != str(locked.company or ""):
		frappe.throw(
			_("Stock Entry company ({0}) does not match Cutting Job company ({1}).").format(
				se.company, locked.company
			)
		)
	assert_movement_belongs(se, flow=CUTTING_FLOW, cutting_job=locked.name)
	if cint(se.docstatus) == 2:
		frappe.throw(_("Stock Entry {0} is cancelled and cannot be submitted.").format(se.name))
	# Check reviewed Stock Entry revision BEFORE the idempotent already_submitted branch so
	# concurrent losers carrying pre-submit timestamps fail closed instead of returning ok.
	try:
		check_expected_modified(se.modified, expected_stock_entry_modified)
	except Exception as exc:
		raise_for_opt_error(exc)
		raise
	if cint(se.docstatus) == 1:
		return {
			"ok": True,
			"already_submitted": True,
			"stock_entry": se.name,
			"message": _("Cutting stock movement {0} is already submitted.").format(se.name),
		}
	if cint(se.docstatus) != 0:
		frappe.throw(_("Stock Entry {0} is not a draft movement.").format(se.name))

	other_submitted = [
		n for n in submitted_movements(flow=CUTTING_FLOW, cutting_job=locked.name) if n != se.name
	]
	if other_submitted:
		frappe.throw(
			_("Submitted cutting stock movement {0} already exists for Cutting Job {1}.").format(
				", ".join(other_submitted), locked.name
			)
		)

	# Submit directly under the already-held row locks inside a named savepoint.
	# Stock Entry cost fields are permlevel=0, so Glass Cutting Operator intentionally
	# lacks Stock Entry DocPerms; apply ignore_permissions strictly on `se` ONLY after
	# require_stock_movement_authority + belonging + company checks passed. Never bypass
	# Serial and Batch Bundle or Batch permissions.
	sp_name = f"gf_cut_r1_{frappe.generate_hash(length=8)}"
	frappe.db.savepoint(sp_name)
	try:
		if not frappe.has_permission("Stock Entry", "submit", doc=se):
			se.flags.ignore_permissions = True
		se.submit()
		se.reload()
		if cint(se.docstatus) != 1:
			frappe.throw(
				_("Stock Entry {0} is not submitted, so the Cutting Job was not marked as posted.").format(se.name)
			)
		for piece in locked.get("pieces") or []:
			if piece.sales_order_item:
				locked._update_so_item(piece.sales_order_item, {"gf_cutting_job": locked.name})
		mark_posted_after_submit(locked, se.name)
	except Exception:
		frappe.db.rollback(save_point=sp_name)
		raise
	locked.reload()
	return omit_cost_fields(
		{
			"ok": True,
			"stock_entry": se.name,
			"message": _("Cutting stock movement submitted."),
		}
	)

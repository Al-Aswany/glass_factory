"""Shared authoritative manufacturing-outcome engine for Glass Factory reports.

Separates independent manufacturing concepts so reports never infer Cut WIP
from Stock Entry Type, Cutting Job status, generated item codes, or configured
warehouses:

1. Planned cutting demand
2. Confirmed physical acceptance
3. Physical breakage
4. Remaining customer demand
5. Submitted cutting stock movement existence (vs. draft / cancelled)
6. Actual posted Cut WIP quantity
7. Actual posted reusable remnant quantity
8. Actual posted scrap area
9. Current processing availability
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

import frappe
from frappe.utils import cint, flt

from glass_factory.glass_factory.cutting_area import stock_row_effective_qty
from glass_factory.glass_factory.stock_movements import (
	CUTTING_FLOW,
	CUTTING_OUTPUT_ROLE,
	PROCESSING_FLOW,
	PROCESSING_OUTPUT_ROLE,
)

REMNANT_OUTPUT_ROLE = "Remnant"
SCRAP_OUTPUT_ROLE = "Scrap"


def _default_scrap_item() -> str:
	if hasattr(frappe, "db") and frappe.db.exists("DocType", "Glass Factory Settings"):
		return str(frappe.db.get_single_value("Glass Factory Settings", "scrap_item") or "Glass Scrap")
	return "Glass Scrap"


def _empty_cutting_job_outcome(cutting_job: str = "") -> dict[str, Any]:
	return {
		"cutting_job": cutting_job,
		"has_submitted_cutting_repack": False,
		"has_draft_cutting_repack": False,
		"has_cancelled_cutting_repack": False,
		"submitted_cutting_stock_entries": [],
		"draft_cutting_stock_entries": [],
		"cancelled_cutting_stock_entries": [],
		"cutting_stock_entry": "",
		"draft_cutting_stock_entry": "",
		"raw_source_items": [],
		"raw_source_warehouses": [],
		"posted_cut_wip_qty": 0.0,
		"posted_cut_wip_items": [],
		"posted_cut_wip_warehouses": [],
		"posted_cut_wip_by_so_item": {},
		"posted_remnant_qty": 0.0,
		"posted_remnant_items": [],
		"posted_remnant_warehouses": [],
		"posted_scrap_area": 0.0,
		"raw_issued_area": 0.0,
		"raw_issued_value": 0.0,
		"se_details": [],
	}


def _resolve_legacy_se_so_item_map(
	job_doctype: str,
	child_doctype: str,
	item_field: str,
	job_names: Sequence[str],
) -> dict[str, dict[str, set[str]]]:
	"""Map job -> item_code -> {sales_order_item} strictly for legacy SE rows missing gf_sales_order_item."""
	clean = sorted({str(n) for n in job_names if n})
	if not clean:
		return {}
	rows = frappe.get_all(
		child_doctype,
		filters={"parent": ["in", clean], "parenttype": job_doctype},
		fields=["parent", item_field, "sales_order_item"],
	)
	out: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
	for r in rows:
		parent = str(r.get("parent") or "")
		ic = str(r.get(item_field) or "")
		soi = str(r.get("sales_order_item") or "")
		if parent and ic and soi:
			out[parent][ic].add(soi)
	return out


def get_cutting_job_stock_outcomes(
	cutting_job_names: Sequence[str],
	*,
	se_headers_override: Sequence[Mapping[str, Any]] | None = None,
	se_details_override: Sequence[Mapping[str, Any]] | None = None,
	scrap_item: str | None = None,
) -> dict[str, dict[str, Any]]:
	"""Compute authoritative cutting Repack #1 outcomes per Cutting Job.

	Uses at most 2 bounded batched queries (Stock Entry headers, then Stock Entry
	Detail rows strictly for submitted entries). Draft and Cancelled vouchers are
	recorded separately and NEVER contribute to posted WIP, remnant, or scrap totals.
	"""
	clean = sorted({str(n) for n in cutting_job_names if n})
	out: dict[str, dict[str, Any]] = {name: _empty_cutting_job_outcome(name) for name in clean}
	if not clean:
		return out
	clean_set = set(clean)

	scrap_code = scrap_item if scrap_item is not None else _default_scrap_item()

	# 1. Fetch ALL Glass Factory cutting Stock Entries (Draft/Submitted/Cancelled)
	if se_headers_override is not None:
		se_headers = [
			dict(h)
			for h in se_headers_override
			if str(h.get("gf_cutting_job") or "") in clean_set
			and str(h.get("gf_glass_stock_flow") or CUTTING_FLOW) == CUTTING_FLOW
			and cint(h.get("gf_created_by_glass_factory", 1)) == 1
		]
	else:
		se_headers = frappe.get_all(
			"Stock Entry",
			filters={
				"gf_cutting_job": ["in", clean],
				"gf_created_by_glass_factory": 1,
				"gf_glass_stock_flow": CUTTING_FLOW,
			},
			fields=["name", "gf_cutting_job", "docstatus", "posting_date", "creation"],
			order_by="posting_date asc, creation asc, name asc",
		)

	submitted_se_to_job: dict[str, str] = {}
	for h in se_headers:
		se_name = str(h.get("name") or "")
		cj_name = str(h.get("gf_cutting_job") or "")
		if not se_name or cj_name not in out:
			continue
		ds = cint(h.get("docstatus"))
		bucket = out[cj_name]
		if ds == 1:
			if se_name not in bucket["submitted_cutting_stock_entries"]:
				bucket["submitted_cutting_stock_entries"].append(se_name)
			bucket["has_submitted_cutting_repack"] = True
			bucket["cutting_stock_entry"] = se_name
			submitted_se_to_job[se_name] = cj_name
		elif ds == 0:
			if se_name not in bucket["draft_cutting_stock_entries"]:
				bucket["draft_cutting_stock_entries"].append(se_name)
			bucket["has_draft_cutting_repack"] = True
			bucket["draft_cutting_stock_entry"] = se_name
		elif ds == 2:
			if se_name not in bucket["cancelled_cutting_stock_entries"]:
				bucket["cancelled_cutting_stock_entries"].append(se_name)
			bucket["has_cancelled_cutting_repack"] = True

	if not submitted_se_to_job:
		return out

	# 2. Fetch Stock Entry Detail rows strictly for submitted Repack #1 vouchers
	submitted_names = sorted(submitted_se_to_job.keys())
	if se_details_override is not None:
		details = [
			dict(d)
			for d in se_details_override
			if str(d.get("parent") or "") in submitted_se_to_job
		]
	else:
		details = frappe.get_all(
			"Stock Entry Detail",
			filters={"parent": ["in", submitted_names], "parenttype": "Stock Entry"},
			fields=[
				"parent",
				"item_code",
				"qty",
				"transfer_qty",
				"basic_amount",
				"s_warehouse",
				"t_warehouse",
				"gf_source_item_role",
				"gf_sales_order_item",
			],
		)

	# Prepare legacy fallback strictly for submitted Cut WIP rows missing gf_sales_order_item
	legacy_cj_names = sorted(
		{
			submitted_se_to_job[str(r.get("parent") or "")]
			for r in details
			if str(r.get("gf_source_item_role") or "") == CUTTING_OUTPUT_ROLE
			and r.get("t_warehouse")
			and not r.get("gf_sales_order_item")
		}
	)
	legacy_cj_map = (
		_resolve_legacy_se_so_item_map("Cutting Job", "Cutting Job Piece", "cut_wip_item", legacy_cj_names)
		if legacy_cj_names and se_details_override is None
		else {}
	)

	raw_items_by_cj: dict[str, list[str]] = defaultdict(list)
	raw_whs_by_cj: dict[str, list[str]] = defaultdict(list)
	wip_items_by_cj: dict[str, list[str]] = defaultdict(list)
	wip_whs_by_cj: dict[str, list[str]] = defaultdict(list)
	rem_items_by_cj: dict[str, list[str]] = defaultdict(list)
	rem_whs_by_cj: dict[str, list[str]] = defaultdict(list)
	wip_by_soi_by_cj: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))

	def _append_unique(lst: list[str], val: str) -> None:
		if val and val not in lst:
			lst.append(val)

	for row in details:
		parent = str(row.get("parent") or "")
		cj_name = submitted_se_to_job.get(parent)
		if not cj_name:
			continue
		bucket = out[cj_name]
		bucket["se_details"].append(row)

		item_code = str(row.get("item_code") or "")
		s_wh = str(row.get("s_warehouse") or "")
		t_wh = str(row.get("t_warehouse") or "")
		role = str(row.get("gf_source_item_role") or "")
		qty = flt(row.get("qty"))

		# Consumed raw sheet / remnant source row
		if s_wh and not t_wh:
			_append_unique(raw_items_by_cj[cj_name], item_code)
			_append_unique(raw_whs_by_cj[cj_name], s_wh)
			bucket["raw_issued_value"] = flt(bucket["raw_issued_value"] + flt(row.get("basic_amount")), 6)
			continue

		if not t_wh:
			continue

		# Actual posted Cut WIP output
		if role == CUTTING_OUTPUT_ROLE and qty > 0:
			bucket["posted_cut_wip_qty"] = flt(bucket["posted_cut_wip_qty"] + qty, 6)
			_append_unique(wip_items_by_cj[cj_name], item_code)
			_append_unique(wip_whs_by_cj[cj_name], t_wh)
			soi = str(row.get("gf_sales_order_item") or "")
			if not soi:
				matches = legacy_cj_map.get(cj_name, {}).get(item_code, set())
				if len(matches) == 1:
					soi = next(iter(matches))
			if soi:
				wip_by_soi_by_cj[cj_name][soi] = flt(wip_by_soi_by_cj[cj_name][soi] + qty, 6)
		# Actual posted reusable remnant output
		elif role == REMNANT_OUTPUT_ROLE and qty > 0:
			bucket["posted_remnant_qty"] = flt(bucket["posted_remnant_qty"] + qty, 6)
			_append_unique(rem_items_by_cj[cj_name], item_code)
			_append_unique(rem_whs_by_cj[cj_name], t_wh)
		# Actual posted scrap output (3-decimal transfer_qty preferred)
		elif role == SCRAP_OUTPUT_ROLE or (scrap_code and item_code == scrap_code):
			eff_qty = stock_row_effective_qty(row)
			if eff_qty > 0:
				bucket["posted_scrap_area"] = flt(bucket["posted_scrap_area"] + eff_qty, 6)

	for cj_name, bucket in out.items():
		bucket["raw_source_items"] = raw_items_by_cj.get(cj_name, [])
		bucket["raw_source_warehouses"] = raw_whs_by_cj.get(cj_name, [])
		bucket["posted_cut_wip_items"] = wip_items_by_cj.get(cj_name, [])
		bucket["posted_cut_wip_warehouses"] = wip_whs_by_cj.get(cj_name, [])
		bucket["posted_remnant_items"] = rem_items_by_cj.get(cj_name, [])
		bucket["posted_remnant_warehouses"] = rem_whs_by_cj.get(cj_name, [])
		bucket["posted_cut_wip_by_so_item"] = dict(wip_by_soi_by_cj.get(cj_name, {}))

	return out


def is_total_material_loss_job(
	*,
	execution_status: str = "",
	total_planned_qty: float = 0.0,
	total_actual_cut_qty: float = 0.0,
	total_actual_remnant_area_m2: float = 0.0,
	has_submitted_cutting_repack: bool = False,
	cj_docstatus: int = 0,
) -> bool:
	"""True ONLY for a confirmed non-cancelled job with zero accepted pieces and zero remnants."""
	if cint(cj_docstatus) == 2 or has_submitted_cutting_repack:
		return False
	if str(execution_status or "").strip() != "Confirmed":
		return False
	return (
		flt(total_planned_qty) > 0
		and flt(total_actual_cut_qty) <= 1e-6
		and flt(total_actual_remnant_area_m2) <= 1e-6
	)


def classify_cutting_job_outcome(
	*,
	cj_docstatus: int = 0,
	cj_status: str = "",
	execution_status: str = "",
	total_planned_qty: float = 0.0,
	total_actual_cut_qty: float = 0.0,
	total_actual_remnant_area_m2: float = 0.0,
	has_submitted_cutting_repack: bool = False,
	has_draft_cutting_repack: bool = False,
	has_cancelled_cutting_repack: bool = False,
	posted_cut_wip_qty: float = 0.0,
	posted_remnant_qty: float = 0.0,
	processing_job_status: str = "",
	has_processing_job: bool = False,
	processed_qty: float = 0.0,
	delivered_qty: float = 0.0,
	ordered_qty: float = 0.0,
) -> dict[str, Any]:
	"""Authoritative outcome classification for a single Cutting Job event."""
	ds = cint(cj_docstatus)
	status_str = str(cj_status or "")
	exec_str = str(execution_status or "")
	posted_wip = flt(posted_cut_wip_qty)
	posted_rem = flt(posted_remnant_qty)
	processed = flt(processed_qty)
	delivered = flt(delivered_qty)
	ordered = flt(ordered_qty)

	is_cancelled = ds == 2 or status_str == "Cancelled"
	if is_cancelled:
		return {
			"outcome_code": "cancelled_cutting_job",
			"stage_label": "Cutting Job Cancelled",
			"processing_eligible": False,
			"is_remnants_only": False,
			"is_total_material_loss": False,
		}

	total_loss = is_total_material_loss_job(
		execution_status=exec_str,
		total_planned_qty=total_planned_qty,
		total_actual_cut_qty=total_actual_cut_qty,
		total_actual_remnant_area_m2=total_actual_remnant_area_m2,
		has_submitted_cutting_repack=has_submitted_cutting_repack,
		cj_docstatus=ds,
	)

	if has_submitted_cutting_repack and posted_wip > 0:
		if ordered > 0 and delivered >= ordered:
			stage = "Delivered"
			code = "delivered"
		elif processed > 0:
			if ordered > 0 and processed >= ordered:
				stage = "Processed"
				code = "processed"
			else:
				stage = "Partially Processed"
				code = "partially_processed"
		elif has_processing_job and str(processing_job_status or "") not in ("", "Draft", "Cancelled"):
			stage = "Processing Pending"
			code = "processing_pending"
		else:
			stage = "Cut WIP"
			code = "cut_wip"
		return {
			"outcome_code": code,
			"stage_label": stage,
			"processing_eligible": True,
			"is_remnants_only": False,
			"is_total_material_loss": False,
		}

	if has_submitted_cutting_repack and posted_rem > 0:
		return {
			"outcome_code": "remnants_only",
			"stage_label": "Cutting Posted — Remnants Only",
			"processing_eligible": False,
			"is_remnants_only": True,
			"is_total_material_loss": False,
		}

	if has_submitted_cutting_repack:
		return {
			"outcome_code": "no_usable_output",
			"stage_label": "Cutting Posted — No Usable Output",
			"processing_eligible": False,
			"is_remnants_only": False,
			"is_total_material_loss": False,
		}

	if has_draft_cutting_repack:
		return {
			"outcome_code": "cutting_repack_draft",
			"stage_label": "Cutting Repack Draft",
			"processing_eligible": False,
			"is_remnants_only": False,
			"is_total_material_loss": total_loss,
		}

	if has_cancelled_cutting_repack and ds == 1:
		return {
			"outcome_code": "cutting_repack_cancelled",
			"stage_label": "Cutting Repack Cancelled",
			"processing_eligible": False,
			"is_remnants_only": False,
			"is_total_material_loss": total_loss,
		}

	if total_loss:
		return {
			"outcome_code": "total_material_loss",
			"stage_label": "Total Material Loss — Awaiting Finance",
			"processing_eligible": False,
			"is_remnants_only": False,
			"is_total_material_loss": True,
		}

	if ds == 1:
		return {
			"outcome_code": "cutting_submitted_awaiting_repack",
			"stage_label": "Cutting Submitted — Awaiting Repack",
			"processing_eligible": False,
			"is_remnants_only": False,
			"is_total_material_loss": False,
		}

	if exec_str == "Confirmed":
		return {
			"outcome_code": "execution_confirmed_awaiting_repack",
			"stage_label": "Execution Confirmed — Awaiting Repack",
			"processing_eligible": False,
			"is_remnants_only": False,
			"is_total_material_loss": False,
		}

	if exec_str == "In Progress":
		return {
			"outcome_code": "execution_in_progress",
			"stage_label": "Execution In Progress",
			"processing_eligible": False,
			"is_remnants_only": False,
			"is_total_material_loss": False,
		}

	return {
		"outcome_code": "planned",
		"stage_label": "Planned",
		"processing_eligible": False,
		"is_remnants_only": False,
		"is_total_material_loss": False,
	}


def get_processing_outcomes_by_cutting_job(
	cutting_job_names: Sequence[str],
) -> dict[str, dict[str, Any]]:
	"""Batch-fetch active Processing Jobs and submitted Repack #2 outputs keyed by Cutting Job."""
	clean = sorted({str(n) for n in cutting_job_names if n})
	out: dict[str, dict[str, Any]] = {
		cj: {
			"processing_jobs": [],
			"processing_job": "",
			"processing_job_status": "",
			"has_processing_job": False,
			"processing_stock_entries": [],
			"processing_stock_entry": "",
			"processed_qty_by_so_item": {},
			"consumed_wip_by_so_item": {},
			"finished_items_by_so_item": {},
			"finished_whs_by_so_item": {},
		}
		for cj in clean
	}
	if not clean:
		return out

	pj_rows = frappe.get_all(
		"Glass Processing Job",
		filters={"cutting_job": ["in", clean], "docstatus": ["<", 2]},
		fields=["name", "cutting_job", "status", "docstatus", "linked_stock_entry", "creation"],
		order_by="creation asc, name asc",
	)
	active_pj_to_cj: dict[str, str] = {}
	for pj in pj_rows:
		if str(pj.get("status") or "") == "Cancelled":
			continue
		cj = str(pj.get("cutting_job") or "")
		if cj not in out:
			continue
		pj_name = str(pj["name"])
		out[cj]["processing_jobs"].append(pj_name)
		out[cj]["processing_job"] = pj_name
		out[cj]["processing_job_status"] = str(pj.get("status") or "")
		out[cj]["has_processing_job"] = True
		active_pj_to_cj[pj_name] = cj

	if not active_pj_to_cj:
		return out

	pj_names = sorted(active_pj_to_cj.keys())
	pji_rows = frappe.get_all(
		"Glass Processing Job Input",
		filters={"parent": ["in", pj_names], "parenttype": "Glass Processing Job"},
		fields=["parent", "sales_order_item", "qty"],
	)
	pji_by_cj_soi_pj: dict[tuple[str, str, str], float] = defaultdict(float)
	for r in pji_rows:
		pj_name = str(r.get("parent") or "")
		cj = active_pj_to_cj.get(pj_name)
		soi = str(r.get("sales_order_item") or "")
		if cj and soi:
			pji_by_cj_soi_pj[(cj, soi, pj_name)] += flt(r.get("qty"))

	se2_rows = frappe.get_all(
		"Stock Entry",
		filters={
			"docstatus": 1,
			"gf_created_by_glass_factory": 1,
			"gf_glass_stock_flow": PROCESSING_FLOW,
			"gf_processing_job": ["in", pj_names],
		},
		fields=["name", "gf_processing_job", "posting_date", "creation"],
		order_by="posting_date asc, creation asc, name asc",
	)
	se2_to_pj = {str(s["name"]): str(s["gf_processing_job"]) for s in se2_rows}
	for s in se2_rows:
		cj = active_pj_to_cj.get(str(s["gf_processing_job"]))
		if cj:
			se2_name = str(s["name"])
			if se2_name not in out[cj]["processing_stock_entries"]:
				out[cj]["processing_stock_entries"].append(se2_name)
			out[cj]["processing_stock_entry"] = se2_name

	repack2_cons_by_cj_soi_pj: dict[tuple[str, str, str], float] = defaultdict(float)
	proc_qty_by_cj_soi: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
	fin_items_by_cj_soi: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
	fin_whs_by_cj_soi: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))

	if se2_to_pj:
		sed2_rows = frappe.get_all(
			"Stock Entry Detail",
			filters={"parent": ["in", sorted(se2_to_pj.keys())], "parenttype": "Stock Entry"},
			fields=[
				"parent",
				"item_code",
				"qty",
				"s_warehouse",
				"t_warehouse",
				"gf_source_item_role",
				"gf_sales_order_item",
			],
		)
		legacy_pj_names = sorted(
			{se2_to_pj[str(r["parent"])] for r in sed2_rows if not r.get("gf_sales_order_item")}
		)
		legacy_out_map = (
			_resolve_legacy_se_so_item_map("Glass Processing Job", "Glass Processing Job Output", "final_item", legacy_pj_names)
			if legacy_pj_names
			else {}
		)
		legacy_in_map = (
			_resolve_legacy_se_so_item_map("Glass Processing Job", "Glass Processing Job Input", "cut_wip_item", legacy_pj_names)
			if legacy_pj_names
			else {}
		)
		for r in sed2_rows:
			pj_name = se2_to_pj[str(r["parent"])]
			cj = active_pj_to_cj.get(pj_name)
			if not cj:
				continue
			role = str(r.get("gf_source_item_role") or "")
			item_code = str(r.get("item_code") or "")
			soi = str(r.get("gf_sales_order_item") or "")
			if not soi:
				lmap = legacy_out_map if role == PROCESSING_OUTPUT_ROLE else legacy_in_map
				matches = lmap.get(pj_name, {}).get(item_code, set())
				if len(matches) == 1:
					soi = next(iter(matches))
			if not soi:
				continue
			if role == PROCESSING_OUTPUT_ROLE and r.get("t_warehouse"):
				proc_qty_by_cj_soi[cj][soi] = flt(proc_qty_by_cj_soi[cj][soi] + flt(r.get("qty")), 6)
				if item_code and item_code not in fin_items_by_cj_soi[cj][soi]:
					fin_items_by_cj_soi[cj][soi].append(item_code)
				t_wh = str(r.get("t_warehouse") or "")
				if t_wh and t_wh not in fin_whs_by_cj_soi[cj][soi]:
					fin_whs_by_cj_soi[cj][soi].append(t_wh)
			elif role == CUTTING_OUTPUT_ROLE and r.get("s_warehouse"):
				repack2_cons_by_cj_soi_pj[(cj, soi, pj_name)] += flt(r.get("qty"))

	all_keys = set(pji_by_cj_soi_pj.keys()) | set(repack2_cons_by_cj_soi_pj.keys())
	cons_by_cj_soi: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
	for cj, soi, pj_name in all_keys:
		cons_by_cj_soi[cj][soi] = flt(
			cons_by_cj_soi[cj][soi]
			+ max(
				flt(pji_by_cj_soi_pj.get((cj, soi, pj_name), 0.0)),
				flt(repack2_cons_by_cj_soi_pj.get((cj, soi, pj_name), 0.0)),
			),
			6,
		)

	for cj in clean:
		out[cj]["processed_qty_by_so_item"] = dict(proc_qty_by_cj_soi.get(cj, {}))
		out[cj]["consumed_wip_by_so_item"] = dict(cons_by_cj_soi.get(cj, {}))
		out[cj]["finished_items_by_so_item"] = dict(fin_items_by_cj_soi.get(cj, {}))
		out[cj]["finished_whs_by_so_item"] = dict(fin_whs_by_cj_soi.get(cj, {}))

	return out

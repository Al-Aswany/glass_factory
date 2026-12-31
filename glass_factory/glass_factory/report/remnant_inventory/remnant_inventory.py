"""Remnant Inventory query report with physical Batch-level provenance.

Resolves active remnant stock per physical ``(item_code, warehouse, batch_no)``
through verified ERPNext v16 relationships (supporting both ``Serial and Batch Bundle``
and legacy direct ``Stock Ledger Entry.batch_no``). Never attributes active stock
to cancelled Cutting Jobs or cancelled Stock Entries, and preserves original
manufacturing provenance and receipt age across warehouse transfers.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, Dict, List, Optional, Tuple

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, nowdate

from glass_factory.glass_factory.authorization import can_view_costs
from glass_factory.glass_factory.item_resolver import _parse_raw_item_code
from glass_factory.glass_factory.report.report_utils import get_permitted_companies
from glass_factory.glass_factory.stock_movements import CUTTING_FLOW

_TRANSFER_PURPOSES = frozenset({"Material Transfer", "Material Transfer for Manufacture", "Send to Subcontractor"})


def execute(filters=None):
	filters = filters or {}
	show_costs = can_view_costs()
	columns = _columns(show_costs=show_costs)
	data = _data(filters, show_costs=show_costs)
	message = _message(data, filters, show_costs=show_costs)
	chart = _chart(data)
	report_summary = _summary(data, show_costs=show_costs)
	return columns, data, message, chart, report_summary


# ---------------------------------------------------------------------------
# Columns
# ---------------------------------------------------------------------------

def _columns(*, show_costs: bool = True) -> List[Dict]:
	cols: List[Dict] = [
		{"fieldname": "item_code", "label": _("Item Code"),
		 "fieldtype": "Link", "options": "Item", "width": 230},
		{"fieldname": "batch_no", "label": _("Batch"),
		 "fieldtype": "Link", "options": "Batch", "width": 220},
		{"fieldname": "parent_item", "label": _("Parent Item"),
		 "fieldtype": "Link", "options": "Item", "width": 150},
		{"fieldname": "size_label", "label": _("Size"),
		 "fieldtype": "Data", "width": 70},
		{"fieldname": "length_mm", "label": _("Length (mm)"),
		 "fieldtype": "Int", "width": 95},
		{"fieldname": "width_mm", "label": _("Width (mm)"),
		 "fieldtype": "Int", "width": 95},
		{"fieldname": "area_m2", "label": _("Area (m²)"),
		 "fieldtype": "Float", "precision": 3, "width": 95},
		{"fieldname": "qty_on_hand", "label": _("Qty on Hand"),
		 "fieldtype": "Float", "precision": 2, "width": 105},
		{"fieldname": "warehouse", "label": _("Warehouse"),
		 "fieldtype": "Link", "options": "Warehouse", "width": 160},
		{"fieldname": "company", "label": _("Company"),
		 "fieldtype": "Link", "options": "Company", "width": 130},
	]
	if show_costs:
		cols.extend([
			{"fieldname": "valuation_rate", "label": _("Valuation Rate"),
			 "fieldtype": "Currency", "width": 120},
			{"fieldname": "total_value", "label": _("Total Value"),
			 "fieldtype": "Currency", "width": 125},
			{"fieldname": "valuation_basis", "label": _("Valuation Basis"),
			 "fieldtype": "Data", "width": 135},
		])
	cols.extend([
		{"fieldname": "qty_committed", "label": _("Committed Qty"),
		 "fieldtype": "Float", "precision": 2, "width": 110},
		{"fieldname": "qty_available", "label": _("Available Qty"),
		 "fieldtype": "Float", "precision": 2, "width": 110},
		{"fieldname": "availability_status", "label": _("Availability"),
		 "fieldtype": "Data", "width": 135},
		{"fieldname": "cutting_job", "label": _("Source Cutting Job"),
		 "fieldtype": "Link", "options": "Cutting Job", "width": 160},
		{"fieldname": "source_voucher", "label": _("Source Receipt Voucher"),
		 "fieldtype": "Data", "width": 165},
		{"fieldname": "source_origin", "label": _("Source Origin"),
		 "fieldtype": "Data", "width": 175},
		{"fieldname": "receipt_date", "label": _("Origin Date"),
		 "fieldtype": "Date", "width": 110},
		{"fieldname": "age_days", "label": _("Age (days)"),
		 "fieldtype": "Int", "width": 95},
	])
	return cols


# ---------------------------------------------------------------------------
# Pure-Python provenance & valuation helpers (unit-testable without MariaDB)
# ---------------------------------------------------------------------------

def resolve_remnant_batch_provenance(
	batch_no: str,
	*,
	inward_movements: Sequence[Mapping[str, Any]],
	batch_meta: Mapping[str, Any] | None = None,
	cutting_job_meta: Mapping[str, Mapping[str, Any]] | None = None,
	has_cancelled_cutting_receipt: bool = False,
) -> dict[str, Any]:
	"""Resolve original manufacturing provenance & origin date for one physical Batch.

	Rules:
	1. Cancelled movements (``is_cancelled == 1``, ``se_docstatus == 2``, or
	   ``sabb_docstatus == 2``) are strictly ignored for active-stock attribution.
	2. Earliest valid Glass Factory ``Raw to Cut WIP`` receipt whose Cutting Job is
	   not cancelled always wins — preserving original origin and age across transfers.
	3. Earliest valid non-transfer inward receipt (Material Receipt, Stock Reconciliation,
	   Purchase Receipt, Manufacture, etc.) returns honest non-Cutting-Job provenance.
	4. Fallback to ``Batch.gf_cutting_job`` is permitted ONLY when that Cutting Job is
	   non-cancelled AND this Batch has zero cancelled cutting receipts.
	5. Otherwise returns ``Source Unavailable`` honestly (never invents a job).
	"""
	bm = dict(batch_meta or {})
	cj_lookup = cutting_job_meta or {}

	def _is_valid_cutting_job(cj_name: str) -> bool:
		if not cj_name:
			return False
		meta = cj_lookup.get(cj_name)
		if meta is None:
			return True
		return cint(meta.get("docstatus")) < 2 and str(meta.get("status") or "") != "Cancelled"

	valid_moves = [
		m for m in inward_movements
		if not cint(m.get("is_cancelled"))
		and cint(m.get("sabb_docstatus", 1)) == 1
		and (m.get("voucher_type") != "Stock Entry" or cint(m.get("se_docstatus", 1)) == 1)
		and flt(m.get("qty")) > 0
	]
	valid_moves.sort(
		key=lambda m: (
			str(m.get("posting_date") or ""),
			str(m.get("posting_time") or ""),
			str(m.get("creation") or ""),
			str(m.get("voucher_no") or ""),
		)
	)

	# 1. Earliest valid Glass Factory cutting Repack #1 receipt
	for m in valid_moves:
		if (
			m.get("voucher_type") == "Stock Entry"
			and str(m.get("gf_glass_stock_flow") or "") == CUTTING_FLOW
		):
			cj_name = str(m.get("gf_cutting_job") or "").strip()
			if cj_name and _is_valid_cutting_job(cj_name):
				return {
					"cutting_job": cj_name,
					"source_voucher": str(m.get("voucher_no") or ""),
					"source_origin": cj_name,
					"origin_type": "Cutting Job",
					"receipt_date": str(m.get("posting_date") or "")[:10],
				}

	# 2. Earliest valid non-transfer inward receipt (opening / imported / purchased / other)
	for m in valid_moves:
		vt = str(m.get("voucher_type") or "")
		purpose = str(m.get("se_purpose") or "")
		if vt == "Stock Entry" and purpose in _TRANSFER_PURPOSES:
			continue
		vno = str(m.get("voucher_no") or "")
		rdate = str(m.get("posting_date") or "")[:10]
		if vt == "Stock Reconciliation" or (vt == "Stock Entry" and purpose == "Material Receipt"):
			return {
				"cutting_job": "",
				"source_voucher": vno,
				"source_origin": "Opening / Imported",
				"origin_type": "Opening / Imported",
				"receipt_date": rdate,
			}
		if vt == "Purchase Receipt" or (vt == "Sales Invoice" and cint(m.get("is_return"))):
			return {
				"cutting_job": "",
				"source_voucher": vno,
				"source_origin": "Purchased / Imported" if vt == "Purchase Receipt" else "Customer Return",
				"origin_type": "Purchased / Imported" if vt == "Purchase Receipt" else "Return",
				"receipt_date": rdate,
			}
		if vt == "Stock Entry":
			# Non-cutting SE receipt with explicit active gf_cutting_job (rare legacy)
			cj_name = str(m.get("gf_cutting_job") or "").strip()
			if cj_name and _is_valid_cutting_job(cj_name):
				return {
					"cutting_job": cj_name,
					"source_voucher": vno,
					"source_origin": cj_name,
					"origin_type": "Cutting Job",
					"receipt_date": rdate,
				}
			return {
				"cutting_job": "",
				"source_voucher": vno,
				"source_origin": f"Stock Entry ({purpose})" if purpose else "Stock Entry",
				"origin_type": "Other Receipt",
				"receipt_date": rdate,
			}
		return {
			"cutting_job": "",
			"source_voucher": vno,
			"source_origin": vt or "Source Unavailable",
			"origin_type": "Other Receipt" if vt else "Source Unavailable",
			"receipt_date": rdate,
		}

	# 3. Safe fallback to Batch.gf_cutting_job ONLY if non-cancelled & no cancelled cutting receipt
	batch_cj = str(bm.get("gf_cutting_job") or "").strip()
	fallback_date = str(bm.get("manufacturing_date") or bm.get("creation") or "")[:10]
	if batch_cj and not has_cancelled_cutting_receipt and _is_valid_cutting_job(batch_cj):
		return {
			"cutting_job": batch_cj,
			"source_voucher": "",
			"source_origin": batch_cj,
			"origin_type": "Cutting Job",
			"receipt_date": fallback_date,
		}

	return {
		"cutting_job": "",
		"source_voucher": "",
		"source_origin": "Source Unavailable",
		"origin_type": "Source Unavailable",
		"receipt_date": fallback_date,
	}


def allocate_batch_valuations(
	batch_rows: Sequence[Mapping[str, Any]],
	*,
	bin_qty: float,
	bin_stock_value: float,
	bin_valuation_rate: float,
) -> list[dict[str, Any]]:
	"""Attach authoritative valuation totals to batch rows without duplicating Bin.stock_value.

	- Single batch matching Bin qty: exact ``Bin.stock_value`` (``Batch Ledger``).
	- Multiple batches with verified batchwise ledger values summing to ``Bin.stock_value``
	  within rounding tolerance (0.02): use each batch's exact ledger value (``Batch Ledger``).
	- Multiple batches under warehouse-average valuation (or unavailable batchwise ledger):
	  use ``Bin.valuation_rate`` and distribute ``Bin.stock_value`` proportionally so the
	  sum equals ``Bin.stock_value`` exactly (``Warehouse Average``).
	"""
	if not batch_rows:
		return []

	total_qty = sum(flt(r.get("qty")) for r in batch_rows)
	auth_value = flt(bin_stock_value, 2) if bin_stock_value else flt(bin_qty * bin_valuation_rate, 2)
	avg_rate = flt(bin_valuation_rate, 2) if bin_valuation_rate else (flt(auth_value / total_qty, 2) if total_qty > 0 else 0.0)

	# Single active batch covering the warehouse Bin balance
	if len(batch_rows) == 1 and abs(total_qty - flt(bin_qty)) <= 1e-4:
		qty = flt(batch_rows[0].get("qty"))
		rate = flt(auth_value / qty, 2) if qty > 0 else 0.0
		return [{"valuation_rate": rate, "total_value": auth_value, "valuation_basis": "Batch Ledger"}]

	# Multiple batches: check if verified batchwise ledger values exist and reconcile to Bin
	ledger_vals = [r.get("ledger_stock_value") for r in batch_rows]
	if (
		all(v is not None for v in ledger_vals)
		and abs(sum(flt(v) for v in ledger_vals) - auth_value) <= 0.05
	):
		out: list[dict[str, Any]] = []
		for r, lv in zip(batch_rows, ledger_vals, strict=True):
			qty = flt(r.get("qty"))
			val = flt(lv, 2)
			out.append({
				"valuation_rate": flt(val / qty, 2) if qty > 0 else 0.0,
				"total_value": val,
				"valuation_basis": "Batch Ledger",
			})
		return out

	# Warehouse-average proportional allocation (sum matches Bin.stock_value to the cent)
	out = []
	allocated_so_far = 0.0
	for idx, r in enumerate(batch_rows):
		qty = flt(r.get("qty"))
		if idx == len(batch_rows) - 1:
			val = flt(auth_value - allocated_so_far, 2)
		else:
			val = flt(auth_value * (qty / total_qty), 2) if total_qty > 0 else 0.0
			allocated_so_far += val
		out.append({
			"valuation_rate": avg_rate,
			"total_value": val,
			"valuation_basis": "Warehouse Average",
		})
	return out


# ---------------------------------------------------------------------------
# Data loading (bounded batched queries, zero N+1)
# ---------------------------------------------------------------------------

def _resolve_allowed_companies(requested_company: str | None) -> list[str] | None:
	permitted = get_permitted_companies()
	if requested_company:
		if permitted is not None and requested_company not in permitted:
			frappe.throw(
				_("You do not have permission to view Remnant Inventory for company {0}.").format(
					requested_company
				),
				frappe.PermissionError,
			)
		return [str(requested_company)]
	return permitted


def _fetch_active_batch_balances(
	item_codes: Sequence[str],
	*,
	allowed_companies: list[str] | None,
	warehouse_filter: str | None,
	batch_filter: str | None,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
	"""Return active positive physical batch balances keyed by ``(item_code, warehouse)``.

	Merges BOTH ERPNext v16 ``Serial and Batch Bundle`` ledger entries AND legacy direct
	``Stock Ledger Entry.batch_no`` rows (mutually exclusive via ``serial_and_batch_bundle``
	check so quantities are never double-counted).
	"""
	if not item_codes:
		return {}

	conditions_sabb = [
		"sle.item_code IN %(items)s",
		"sle.is_cancelled = 0",
		"sabb.docstatus = 1",
		"sabb.is_cancelled = 0",
		"IFNULL(sbe.batch_no, '') != ''",
	]
	conditions_legacy = [
		"sle.item_code IN %(items)s",
		"sle.is_cancelled = 0",
		"IFNULL(sle.serial_and_batch_bundle, '') = ''",
		"IFNULL(sle.batch_no, '') != ''",
	]
	params: dict[str, Any] = {"items": tuple(item_codes)}

	if allowed_companies is not None:
		if not allowed_companies:
			return {}
		conditions_sabb.append("w.company IN %(companies)s")
		conditions_legacy.append("w.company IN %(companies)s")
		params["companies"] = tuple(allowed_companies)
	if warehouse_filter:
		conditions_sabb.append("sbe.warehouse = %(warehouse)s")
		conditions_legacy.append("sle.warehouse = %(warehouse)s")
		params["warehouse"] = warehouse_filter
	if batch_filter:
		conditions_sabb.append("sbe.batch_no = %(batch_no)s")
		conditions_legacy.append("sle.batch_no = %(batch_no)s")
		params["batch_no"] = batch_filter

	sabb_rows = frappe.db.sql(
		f"""
		SELECT sle.item_code, sbe.warehouse, sbe.batch_no, w.company,
		       SUM(sbe.qty) AS qty,
		       SUM(IFNULL(sbe.stock_value_difference, 0)) AS ledger_stock_value
		FROM `tabStock Ledger Entry` sle
		INNER JOIN `tabSerial and Batch Bundle` sabb ON sabb.name = sle.serial_and_batch_bundle
		INNER JOIN `tabSerial and Batch Entry` sbe ON sbe.parent = sabb.name
		LEFT JOIN `tabWarehouse` w ON w.name = sbe.warehouse
		WHERE {' AND '.join(conditions_sabb)}
		GROUP BY sle.item_code, sbe.warehouse, sbe.batch_no, w.company
		""",
		params,
		as_dict=True,
	)

	legacy_rows = frappe.db.sql(
		f"""
		SELECT sle.item_code, sle.warehouse, sle.batch_no, w.company,
		       SUM(sle.actual_qty) AS qty,
		       SUM(IFNULL(sle.stock_value_difference, 0)) AS ledger_stock_value
		FROM `tabStock Ledger Entry` sle
		LEFT JOIN `tabWarehouse` w ON w.name = sle.warehouse
		WHERE {' AND '.join(conditions_legacy)}
		GROUP BY sle.item_code, sle.warehouse, sle.batch_no, w.company
		""",
		params,
		as_dict=True,
	)

	merged: dict[tuple[str, str, str], dict[str, Any]] = {}
	for row in list(sabb_rows) + list(legacy_rows):
		key = (str(row["item_code"]), str(row["warehouse"]), str(row["batch_no"]))
		if key not in merged:
			merged[key] = {
				"item_code": key[0],
				"warehouse": key[1],
				"batch_no": key[2],
				"company": str(row.get("company") or ""),
				"qty": 0.0,
				"ledger_stock_value": 0.0,
			}
		merged[key]["qty"] += flt(row.get("qty"))
		merged[key]["ledger_stock_value"] += flt(row.get("ledger_stock_value"))

	by_item_wh: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
	for entry in merged.values():
		if flt(entry["qty"], 6) > 1e-6:
			entry["qty"] = flt(entry["qty"], 6)
			entry["ledger_stock_value"] = flt(entry["ledger_stock_value"], 2)
			by_item_wh[(entry["item_code"], entry["warehouse"])].append(entry)

	for lst in by_item_wh.values():
		lst.sort(key=lambda r: r["batch_no"])
	return dict(by_item_wh)


def _fetch_inward_movements_for_batches(batch_nos: Sequence[str]) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
	"""Fetch all valid inward receipts and detect batches with cancelled cutting receipts."""
	clean = sorted({str(b) for b in batch_nos if b})
	if not clean:
		return {}, set()

	sabb_moves = frappe.db.sql(
		"""
		SELECT sbe.batch_no, sabb.voucher_type, sabb.voucher_no,
		       sabb.docstatus AS sabb_docstatus, sabb.is_cancelled,
		       sbe.qty, sbe.warehouse,
		       COALESCE(sle.posting_date, se.posting_date) AS posting_date,
		       COALESCE(sle.posting_time, se.posting_time) AS posting_time,
		       sabb.creation,
		       se.docstatus AS se_docstatus, se.purpose AS se_purpose,
		       se.gf_cutting_job, se.gf_glass_stock_flow,
		       0 AS is_return
		FROM `tabSerial and Batch Entry` sbe
		INNER JOIN `tabSerial and Batch Bundle` sabb ON sabb.name = sbe.parent
		LEFT JOIN `tabStock Ledger Entry` sle
		       ON sle.serial_and_batch_bundle = sabb.name AND sle.is_cancelled = 0
		LEFT JOIN `tabStock Entry` se
		       ON sabb.voucher_type = 'Stock Entry' AND se.name = sabb.voucher_no
		WHERE sbe.batch_no IN %(batches)s
		  AND sbe.qty > 0
		""",
		{"batches": tuple(clean)},
		as_dict=True,
	)

	legacy_moves = frappe.db.sql(
		"""
		SELECT sle.batch_no, sle.voucher_type, sle.voucher_no,
		       1 AS sabb_docstatus, sle.is_cancelled,
		       sle.actual_qty AS qty, sle.warehouse,
		       sle.posting_date, sle.posting_time, sle.creation,
		       se.docstatus AS se_docstatus, se.purpose AS se_purpose,
		       se.gf_cutting_job, se.gf_glass_stock_flow,
		       0 AS is_return
		FROM `tabStock Ledger Entry` sle
		LEFT JOIN `tabStock Entry` se
		       ON sle.voucher_type = 'Stock Entry' AND se.name = sle.voucher_no
		WHERE sle.batch_no IN %(batches)s
		  AND IFNULL(sle.serial_and_batch_bundle, '') = ''
		  AND sle.actual_qty > 0
		""",
		{"batches": tuple(clean)},
		as_dict=True,
	)

	by_batch: dict[str, list[dict[str, Any]]] = defaultdict(list)
	cancelled_cutting_batches: set[str] = set()
	for m in list(sabb_moves) + list(legacy_moves):
		bn = str(m.get("batch_no") or "")
		if not bn:
			continue
		is_canc = (
			cint(m.get("is_cancelled")) == 1
			or cint(m.get("sabb_docstatus", 1)) == 2
			or (m.get("voucher_type") == "Stock Entry" and cint(m.get("se_docstatus", 1)) == 2)
		)
		if is_canc:
			if m.get("voucher_type") == "Stock Entry" and str(m.get("gf_glass_stock_flow") or "") == CUTTING_FLOW:
				cancelled_cutting_batches.add(bn)
			continue
		by_batch[bn].append(dict(m))

	return dict(by_batch), cancelled_cutting_batches


def _data(filters: Dict, *, show_costs: bool = True) -> List[Dict]:
	allowed_companies = _resolve_allowed_companies(filters.get("company"))
	parent_filter = filters.get("parent_item")
	warehouse_filter = filters.get("warehouse")
	batch_filter = filters.get("batch_no")
	cutting_job_filter = str(filters.get("cutting_job") or "").strip()
	min_area = float(filters.get("min_area_m2") or 0)
	include_empty = bool(filters.get("include_zero_stock"))

	# Pull all remnant items in one query (e.g. GLS-CLEAR-8MM-1500X900-REM)
	item_filters: dict[str, Any] = {"gf_glass_item_role": "Remnant"}
	if parent_filter:
		item_filters["item_code"] = ["like", f"{parent_filter}%"]

	items = frappe.get_all(
		"Item",
		filters=item_filters,
		fields=["name", "item_name", "creation", "disabled", "gf_length_mm", "gf_width_mm"],
		order_by="name asc",
	)
	if not items:
		return []

	item_codes = [i["name"] for i in items]
	item_by_code = {i["name"]: i for i in items}

	# Authoritative Bin rows restricted by permitted companies
	bin_conditions = ["b.item_code IN %(items)s"]
	bin_params: dict[str, Any] = {"items": tuple(item_codes)}
	if allowed_companies is not None:
		if not allowed_companies:
			return []
		bin_conditions.append("w.company IN %(companies)s")
		bin_params["companies"] = tuple(allowed_companies)
	if warehouse_filter:
		bin_conditions.append("b.warehouse = %(warehouse)s")
		bin_params["warehouse"] = warehouse_filter

	bin_rows = frappe.db.sql(
		f"""
		SELECT b.item_code, b.warehouse, w.company, b.actual_qty, b.valuation_rate, b.stock_value
		FROM `tabBin` b
		LEFT JOIN `tabWarehouse` w ON w.name = b.warehouse
		WHERE {' AND '.join(bin_conditions)}
		""",
		bin_params,
		as_dict=True,
	)
	bin_by_item_wh: dict[tuple[str, str], dict[str, Any]] = {
		(str(b["item_code"]), str(b["warehouse"])): dict(b)
		for b in bin_rows
	}

	# Physical positive batch balances per (item_code, warehouse, batch_no)
	batches_by_item_wh = _fetch_active_batch_balances(
		item_codes,
		allowed_companies=allowed_companies,
		warehouse_filter=warehouse_filter,
		batch_filter=batch_filter,
	)
	all_active_batch_nos = sorted(
		{b["batch_no"] for lst in batches_by_item_wh.values() for b in lst}
	)

	# Batch metadata
	batch_meta_map: dict[str, dict[str, Any]] = {}
	if all_active_batch_nos:
		b_fields = ["name", "item", "creation", "manufacturing_date"]
		b_meta_obj = frappe.get_meta("Batch")
		for opt_f in ("gf_cutting_job", "gf_length_mm", "gf_width_mm"):
			if b_meta_obj.has_field(opt_f):
				b_fields.append(opt_f)
		for bm in frappe.get_all("Batch", filters={"name": ["in", all_active_batch_nos]}, fields=b_fields):
			batch_meta_map[str(bm["name"])] = dict(bm)

	# Batch-level inward receipts (both SABB & legacy SLE)
	inward_by_batch, cancelled_cutting_batches = _fetch_inward_movements_for_batches(all_active_batch_nos)

	# Validate all referenced Cutting Jobs in ONE query
	referenced_cjs = sorted(
		{
			str(m.get("gf_cutting_job"))
			for moves in inward_by_batch.values()
			for m in moves
			if m.get("gf_cutting_job")
		}
		| {
			str(bm.get("gf_cutting_job"))
			for bm in batch_meta_map.values()
			if bm.get("gf_cutting_job")
		}
	)
	cj_meta_map: dict[str, dict[str, Any]] = {}
	if referenced_cjs:
		for cj in frappe.get_all(
			"Cutting Job",
			filters={"name": ["in", referenced_cjs]},
			fields=["name", "docstatus", "status"],
		):
			cj_meta_map[str(cj["name"])] = dict(cj)

	# Bounded single commitment lookup across allowed companies (never one query per row).
	commitments_by_key: dict[tuple[str, str, str], float] | None = {}
	try:
		from glass_factory.glass_factory.optimization.stock_selector import FrappeStockBackend

		backend = FrappeStockBackend()
		if allowed_companies is None:
			raw_comms = backend.get_existing_commitments()
		else:
			raw_comms = []
			for comp_name in allowed_companies:
				raw_comms.extend(backend.get_existing_commitments(company=comp_name))
		for comm in raw_comms:
			if str(comm.get("conflict_level") or "") != "firm":
				continue
			k = (
				str(comm.get("item_code") or ""),
				str(comm.get("warehouse") or ""),
				str(comm.get("batch_no") or ""),
			)
			commitments_by_key[k] = flt(commitments_by_key.get(k, 0.0) + flt(comm.get("qty")), 6)
	except Exception:
		commitments_by_key = None

	def _availability_for(ic: str, wh_name: str, bn: str, on_hand: float) -> tuple[float | None, float | None, str]:
		if on_hand <= 0:
			return 0.0, 0.0, "Zero Stock"
		if not bn or commitments_by_key is None:
			return None, None, "Unknown"
		committed = flt(commitments_by_key.get((ic, wh_name, bn), 0.0), 6)
		available = max(0.0, flt(on_hand - committed, 6))
		if committed <= 1e-6:
			status = "Available"
		elif available <= 1e-6:
			status = "Reserved"
		else:
			status = "Partially Reserved"
		return committed, available, status

	# Permission checks for origin links (bounded per unique doc name)
	cj_read_cache: dict[str, bool] = {}

	def _can_read_cj(cj_name: str) -> bool:
		if not cj_name:
			return False
		if cj_name not in cj_read_cache:
			try:
				cj_read_cache[cj_name] = bool(frappe.has_permission("Cutting Job", "read", doc=cj_name))
			except Exception:
				cj_read_cache[cj_name] = False
		return cj_read_cache[cj_name]

	today_date = getdate(nowdate())
	rows: List[Dict] = []
	seen_item_wh: set[tuple[str, str]] = set()
	items_with_rows: set[str] = set()

	def _calc_age_days(date_str: str, fallback_dt) -> int:
		if date_str:
			try:
				return max(0, (today_date - getdate(date_str)).days)
			except Exception:
				pass
		if fallback_dt:
			try:
				return max(0, (today_date - getdate(fallback_dt)).days)
			except Exception:
				pass
		return 0

	# 1. Emit one row per active physical (item_code, warehouse, batch_no)
	for (item_code, wh), b_list in sorted(batches_by_item_wh.items()):
		item = item_by_code.get(item_code)
		if not item:
			continue
		seen_item_wh.add((item_code, wh))
		items_with_rows.add(item_code)
		bin_rec = bin_by_item_wh.get((item_code, wh)) or {}
		bin_qty = flt(bin_rec.get("actual_qty"))
		bin_val = flt(bin_rec.get("stock_value"))
		bin_rate = flt(bin_rec.get("valuation_rate"))
		val_allocs = allocate_batch_valuations(
			b_list,
			bin_qty=bin_qty,
			bin_stock_value=bin_val,
			bin_valuation_rate=bin_rate,
		)

		for b_entry, val_info in zip(b_list, val_allocs, strict=True):
			batch_no = b_entry["batch_no"]
			bm = batch_meta_map.get(batch_no) or {}
			length, width = _resolve_remnant_dims(item_code, item, bm)
			area_m2 = (length * width) / 1_000_000.0 if length and width else 0.0
			if area_m2 < min_area:
				continue

			prov = resolve_remnant_batch_provenance(
				batch_no,
				inward_movements=inward_by_batch.get(batch_no, []),
				batch_meta=bm,
				cutting_job_meta=cj_meta_map,
				has_cancelled_cutting_receipt=(batch_no in cancelled_cutting_batches),
			)
			if cutting_job_filter and prov["cutting_job"] != cutting_job_filter:
				continue

			on_hand = flt(b_entry["qty"])
			qty_comm, qty_avail, avail_status = _availability_for(item_code, wh, batch_no, on_hand)
			cj_name = str(prov.get("cutting_job") or "")
			cj_readable = _can_read_cj(cj_name) if cj_name else False
			row = _make_row(
				item,
				batch_no=batch_no,
				length=length,
				width=width,
				area_m2=area_m2,
				qty=on_hand,
				warehouse=wh,
				company=b_entry.get("company") or str(bin_rec.get("company") or ""),
				val_rate=val_info["valuation_rate"],
				total_value=val_info["total_value"],
				valuation_basis=val_info["valuation_basis"],
				prov=prov,
				age_days=_calc_age_days(prov["receipt_date"], bm.get("creation") or item.get("creation")),
				show_costs=show_costs,
				qty_committed=qty_comm,
				qty_available=qty_avail,
				availability_status=avail_status,
				cutting_job_readable=cj_readable,
			)
			rows.append(row)

	# 2. Non-batch-tracked legacy remnant Bins & optional zero-stock rows
	if not batch_filter:
		for (item_code, wh), bin_rec in sorted(bin_by_item_wh.items()):
			if (item_code, wh) in seen_item_wh:
				continue
			qty = flt(bin_rec.get("actual_qty"))
			if qty <= 0 and not include_empty:
				continue
			item = item_by_code.get(item_code)
			if not item:
				continue
			length, width = _resolve_remnant_dims(item_code, item, None)
			area_m2 = (length * width) / 1_000_000.0 if length and width else 0.0
			if area_m2 < min_area:
				continue
			if cutting_job_filter:
				continue
			items_with_rows.add(item_code)
			val_rate = flt(bin_rec.get("valuation_rate"))
			total_val = flt(bin_rec.get("stock_value")) if bin_rec.get("stock_value") else flt(qty * val_rate, 2)
			prov = {
				"cutting_job": "",
				"source_voucher": "",
				"source_origin": "Source Unavailable" if qty > 0 else "—",
				"receipt_date": str(item.get("creation") or "")[:10],
			}
			rows.append(
				_make_row(
					item,
					batch_no="",
					length=length,
					width=width,
					area_m2=area_m2,
					qty=qty,
					warehouse=wh,
					company=str(bin_rec.get("company") or ""),
					val_rate=val_rate,
					total_value=total_val,
					valuation_basis="Warehouse Average" if qty > 0 else "—",
					prov=prov,
					age_days=_calc_age_days(prov["receipt_date"], item.get("creation")),
					show_costs=show_costs,
				)
			)

	if include_empty and not batch_filter and not cutting_job_filter:
		for item in items:
			code = item["name"]
			if code in items_with_rows:
				continue
			length, width = _resolve_remnant_dims(code, item, None)
			area_m2 = (length * width) / 1_000_000.0 if length and width else 0.0
			if area_m2 < min_area:
				continue
			rows.append(
				_make_row(
					item,
					batch_no="",
					length=length,
					width=width,
					area_m2=area_m2,
					qty=0.0,
					warehouse="",
					company=str((allowed_companies or [""])[0]) if allowed_companies else "",
					val_rate=0.0,
					total_value=0.0,
					valuation_basis="—",
					prov={"cutting_job": "", "source_voucher": "", "source_origin": "—", "receipt_date": ""},
					age_days=_calc_age_days("", item.get("creation")),
					show_costs=show_costs,
				)
			)

	if show_costs:
		rows.sort(key=lambda r: (flt(r.get("total_value")), flt(r.get("area_m2")), str(r.get("item_code")), str(r.get("batch_no"))), reverse=True)
	else:
		rows.sort(key=lambda r: (flt(r.get("area_m2")), str(r.get("item_code")), str(r.get("batch_no"))), reverse=True)
	return rows


def _resolve_remnant_dims(item_code: str, item: Mapping[str, Any], batch_meta: Mapping[str, Any] | None) -> Tuple[int, int]:
	if batch_meta:
		bl = int(flt(batch_meta.get("gf_length_mm")))
		bw = int(flt(batch_meta.get("gf_width_mm")))
		if bl > 0 and bw > 0:
			return bl, bw
	il = int(flt(item.get("gf_length_mm")))
	iw = int(flt(item.get("gf_width_mm")))
	if il > 0 and iw > 0:
		return il, iw
	return _parse_dimensions(item_code)


def _make_row(
	item: Mapping[str, Any],
	*,
	batch_no: str,
	length: int,
	width: int,
	area_m2: float,
	qty: float,
	warehouse: str,
	company: str,
	val_rate: float,
	total_value: float,
	valuation_basis: str,
	prov: Mapping[str, Any],
	age_days: int,
	show_costs: bool,
	qty_committed: float | None = None,
	qty_available: float | None = None,
	availability_status: str = "Unknown",
	cutting_job_readable: bool = False,
) -> dict[str, Any]:
	raw_cj = str(prov.get("cutting_job") or "")
	raw_origin = str(prov.get("source_origin") or "Source Unavailable")
	cj_out = raw_cj if (raw_cj and cutting_job_readable) else ""
	origin_out = (
		("Restricted Cutting Job" if (raw_cj and not cutting_job_readable) else raw_origin)
	)
	row: dict[str, Any] = {
		"item_code": item["name"],
		"item_name": item.get("item_name") or item["name"],
		"batch_no": batch_no,
		"parent_item": _parent_code(item["name"]),
		"size_label": _size_bucket(area_m2),
		"length_mm": int(length),
		"width_mm": int(width),
		"area_m2": round(area_m2, 3),
		"exact_area_m2": round(area_m2, 6),
		"qty_on_hand": flt(qty, 6),
		"qty_committed": flt(qty_committed, 6) if qty_committed is not None else None,
		"qty_available": flt(qty_available, 6) if qty_available is not None else None,
		"availability_status": availability_status,
		"warehouse": warehouse,
		"company": company,
		"cutting_job": cj_out,
		"cutting_job_readable": bool(cutting_job_readable and raw_cj),
		"source_voucher": str(prov.get("source_voucher") or ""),
		"source_origin": origin_out,
		"receipt_date": str(prov.get("receipt_date") or ""),
		"age_days": int(age_days),
	}
	if show_costs:
		row["valuation_rate"] = flt(val_rate, 2)
		row["total_value"] = flt(total_value, 2)
		row["valuation_basis"] = valuation_basis
	return row


def _parse_dimensions(item_code: str) -> Tuple[int, int]:
	parsed = _parse_raw_item_code(item_code)
	if not parsed:
		return 0, 0
	return int(flt(parsed["length_mm"])), int(flt(parsed["width_mm"]))


def _parent_code(item_code: str) -> str:
	code = item_code or ""
	if code.upper().endswith("-REM"):
		return code[:-4]
	return code


def _size_bucket(area_m2: float) -> str:
	if area_m2 >= 2.0:
		return "XL"
	if area_m2 >= 1.0:
		return "L"
	if area_m2 >= 0.4:
		return "M"
	if area_m2 > 0:
		return "S"
	return "—"


# ---------------------------------------------------------------------------
# Summary cards
# ---------------------------------------------------------------------------

def _summary(rows: List[Dict], *, show_costs: bool = True) -> List[Dict]:
	if not rows:
		return []

	total_qty = sum(flt(r["qty_on_hand"]) for r in rows)
	total_area = sum(flt(r["area_m2"]) * flt(r["qty_on_hand"]) for r in rows)
	distinct_items = len({r["item_code"] for r in rows})
	distinct_batches = len({r["batch_no"] for r in rows if r.get("batch_no")})
	largest = max(rows, key=lambda r: flt(r["area_m2"]))

	cards = [
		{"label": _("Distinct Remnants"), "value": distinct_items,
		 "indicator": "Blue", "datatype": "Int"},
		{"label": _("Active Batches"), "value": distinct_batches,
		 "indicator": "Blue", "datatype": "Int"},
		{"label": _("Total Pieces"), "value": f"{total_qty:.0f}",
		 "indicator": "Green", "datatype": "Data"},
		{"label": _("Total Area"), "value": f"{total_area:.2f} m²",
		 "indicator": "Orange", "datatype": "Data"},
	]
	if show_costs:
		total_value = sum(flt(r.get("total_value")) for r in rows)
		currency = frappe.defaults.get_global_default("currency") or ""
		cards.append({
			"label": _("Total Value"),
			"value": f"{total_value:,.2f} {currency}".strip(),
			"indicator": "Purple",
			"datatype": "Data",
		})
	cards.append({
		"label": _("Largest Piece"),
		"value": f"{largest['length_mm']}×{largest['width_mm']} mm",
		"indicator": "Grey",
		"datatype": "Data",
	})
	return cards


# ---------------------------------------------------------------------------
# Chart
# ---------------------------------------------------------------------------

def _chart(rows: List[Dict]) -> Optional[Dict]:
	if not rows:
		return None
	by_parent: Dict[str, float] = defaultdict(float)
	for r in rows:
		by_parent[r["parent_item"] or "—"] += flt(r["area_m2"]) * flt(r["qty_on_hand"])

	labels = list(by_parent.keys())
	values = [round(v, 3) for v in by_parent.values()]
	return {
		"data": {
			"labels": labels,
			"datasets": [{"name": _("Stocked Area (m²)"), "values": values}],
		},
		"type": "bar",
		"colors": ["#5B8FF9"],
		"barOptions": {"spaceRatio": 0.4},
	}


# ---------------------------------------------------------------------------
# HTML message: visual remnant tiles with multi-source indicator
# ---------------------------------------------------------------------------

PALETTE = [
	"#5B8FF9", "#5AD8A6", "#F6BD16", "#E86452", "#6DC8EC",
	"#945FB9", "#FF9845", "#1E9493", "#FF99C3", "#7666F9",
]


def _message(rows: List[Dict], filters: Dict, *, show_costs: bool = True) -> str:
	if not rows:
		return _styles() + (
			'<div class="rm-empty">No remnants match the current filters. '
			'Try clearing filters or enable <i>Include Zero Stock</i>.</div>'
		)

	# Aggregate per item_code for visual tiles while tracking every distinct active batch origin
	by_item: Dict[str, Dict] = {}
	for r in rows:
		key = r["item_code"]
		if key not in by_item:
			by_item[key] = {
				**r,
				"qty_on_hand": 0.0,
				"total_value": 0.0,
				"warehouses": set(),
				"origins": set(),
				"cutting_jobs": set(),
				"batch_details": [],
			}
		entry = by_item[key]
		entry["qty_on_hand"] += flt(r["qty_on_hand"])
		if show_costs:
			entry["total_value"] += flt(r.get("total_value"))
		if r.get("warehouse"):
			entry["warehouses"].add(r["warehouse"])
		origin_label = str(r.get("source_origin") or "Source Unavailable")
		if origin_label and origin_label != "—":
			entry["origins"].add(origin_label)
		if r.get("cutting_job"):
			entry["cutting_jobs"].add(r["cutting_job"])
		if r.get("batch_no"):
			entry["batch_details"].append(f"{r['batch_no']}: {origin_label} ({r.get('warehouse') or '—'})")

	items = sorted(by_item.values(), key=lambda r: flt(r["area_m2"]) * flt(r["qty_on_hand"]), reverse=True)

	parents = []
	for it in items:
		if it["parent_item"] not in parents:
			parents.append(it["parent_item"])
	parent_color = {p: PALETTE[i % len(PALETTE)] for i, p in enumerate(parents)}

	max_len = max((it["length_mm"] for it in items), default=1) or 1
	max_wid = max((it["width_mm"] for it in items), default=1) or 1
	tile_box = 180.0

	tiles = []
	for it in items:
		length = it["length_mm"]
		width = it["width_mm"]
		scale = tile_box / max(max_len, max_wid)
		w_px = max(40, int(length * scale))
		h_px = max(28, int(width * scale))
		color = parent_color.get(it["parent_item"], "#888")
		warehouses = ", ".join(sorted(it["warehouses"])) or "—"
		origins = sorted(it["origins"])
		batch_title = frappe.utils.escape_html("; ".join(it["batch_details"])) if it["batch_details"] else ""

		if len(origins) > 1:
			job_html = (
				f'<span class="rm-multi" title="{batch_title}">'
				f'{frappe.utils.escape_html(f"Multiple Sources ({len(it["batch_details"])} batches)")}'
				f'</span>'
			)
		elif len(it["cutting_jobs"]) == 1:
			cj = next(iter(it["cutting_jobs"]))
			job_html = (
				f'<a href="/app/cutting-job/{frappe.utils.escape_html(cj)}" class="rm-link" title="{batch_title}">'
				f'{frappe.utils.escape_html(cj)}</a>'
			)
		elif origins:
			job_html = f'<span class="rm-muted" title="{batch_title}">{frappe.utils.escape_html(origins[0])}</span>'
		else:
			job_html = '<span class="rm-muted">—</span>'

		val_html = f'<span class="rm-value">{flt(it["total_value"]):,.2f}</span>' if show_costs else ""
		tiles.append(f"""
		<div class="rm-tile">
			<div class="rm-tile-visual" style="height:{tile_box + 20}px;">
				<div class="rm-shape" style="
					width:{w_px}px; height:{h_px}px;
					background:{color}; border-color:{color};">
					<span class="rm-shape-label">{length}×{width}</span>
				</div>
			</div>
			<div class="rm-tile-body">
				<div class="rm-tile-title">
					<a href="/app/item/{frappe.utils.escape_html(it["item_code"])}"
					   class="rm-link" title="{frappe.utils.escape_html(it["item_code"])}">
						{frappe.utils.escape_html(it["item_code"])}
					</a>
					<span class="rm-bucket rm-bucket-{it["size_label"]}">{it["size_label"]}</span>
				</div>
				<div class="rm-tile-meta">
					<span><b>{it["qty_on_hand"]:.0f}</b> pcs</span>
					<span>{it["area_m2"]:.2f} m²/pc</span>
					{val_html}
				</div>
				<div class="rm-tile-foot">
					<span title="Warehouse">📦 {frappe.utils.escape_html(warehouses)}</span>
					<span title="Source origin">🔧 {job_html}</span>
					<button type="button" class="rm-batch-btn" data-rm-view-batches="{frappe.utils.escape_html(it["item_code"])}">
						View Batches ({len(it["batch_details"]) or 1})
					</button>
				</div>
			</div>
		</div>
		""")

	parent_chips = "".join(
		f'<span class="rm-chip"><i style="background:{c}"></i>'
		f'{frappe.utils.escape_html(p)}</span>'
		for p, c in parent_color.items()
	)

	return f"""
	{_styles()}
	<div class="rm-header">
		<div>
			<div class="rm-title">Remnant Inventory</div>
			<div class="rm-sub">Physical batch-level overview of active off-cuts • origins resolved from valid receipts</div>
		</div>
		<div class="rm-legend">{parent_chips}</div>
	</div>
	<div class="rm-grid">{"".join(tiles)}</div>
	"""


# ---------------------------------------------------------------------------
# Styles
# ---------------------------------------------------------------------------

def _styles() -> str:
	return """
<style>
.rm-empty {
	padding: 28px; text-align: center; color: var(--text-muted);
	background: var(--bg-color); border: 1px dashed var(--border-color);
	border-radius: 8px; margin: 16px 0;
}
.rm-header {
	display: flex; justify-content: space-between; align-items: center;
	flex-wrap: wrap; gap: 14px;
	padding: 14px 18px; margin-bottom: 14px;
	background: linear-gradient(135deg, var(--bg-color) 0%, var(--fg-color) 100%);
	border: 1px solid var(--border-color); border-radius: 10px;
}
.rm-title { font-size: 18px; font-weight: 700; color: var(--text-color); }
.rm-sub { font-size: 12px; color: var(--text-muted); margin-top: 2px; }
.rm-legend { display: flex; flex-wrap: wrap; gap: 8px; }
.rm-chip {
	display: inline-flex; align-items: center; gap: 6px;
	padding: 4px 10px; font-size: 12px; color: var(--text-color);
	background: var(--bg-color); border: 1px solid var(--border-color);
	border-radius: 999px;
}
.rm-chip i { width: 10px; height: 10px; border-radius: 2px; display: inline-block; }

.rm-grid {
	display: grid;
	grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
	gap: 14px; margin-bottom: 18px;
}
.rm-tile {
	background: var(--fg-color);
	border: 1px solid var(--border-color);
	border-radius: 10px;
	overflow: hidden;
	transition: transform .15s ease, box-shadow .15s ease;
	display: flex; flex-direction: column;
}
.rm-tile:hover {
	transform: translateY(-2px);
	box-shadow: 0 6px 20px rgba(0,0,0,0.10);
}
.rm-tile-visual {
	display: flex; align-items: center; justify-content: center;
	background:
		repeating-linear-gradient(45deg, transparent, transparent 6px,
		rgba(127,127,127,0.07) 6px, rgba(127,127,127,0.07) 12px);
	padding: 8px;
}
.rm-shape {
	border: 2px solid; border-radius: 4px; opacity: 0.85;
	display: flex; align-items: center; justify-content: center;
	box-shadow: 0 2px 6px rgba(0,0,0,0.12);
	color: #1f2d3d;
	min-width: 40px; min-height: 28px;
}
.rm-shape-label {
	font: 600 11px/1 Inter, system-ui, sans-serif;
	background: rgba(255,255,255,0.85);
	padding: 2px 6px; border-radius: 3px;
	color: #1f2d3d;
}
.rm-tile-body { padding: 10px 12px 12px; flex: 1; }
.rm-tile-title {
	display: flex; align-items: center; justify-content: space-between;
	gap: 8px; margin-bottom: 6px;
}
.rm-tile-title a { font-weight: 600; font-size: 13px; color: var(--text-color);
	text-decoration: none; overflow: hidden; text-overflow: ellipsis;
	white-space: nowrap; flex: 1; }
.rm-tile-title a:hover { color: var(--primary); text-decoration: underline; }
.rm-bucket {
	font-size: 10px; font-weight: 700; padding: 2px 7px; border-radius: 4px;
	background: rgba(127,127,127,0.15); color: var(--text-muted);
}
.rm-bucket-S { background: rgba(149,165,166,0.20); color: #7f8c8d; }
.rm-bucket-M { background: rgba(52,152,219,0.18); color: #3498db; }
.rm-bucket-L { background: rgba(46,204,113,0.18); color: #27ae60; }
.rm-bucket-XL { background: rgba(231,76,60,0.18); color: #e74c3c; }

.rm-tile-meta {
	display: flex; gap: 10px; flex-wrap: wrap;
	font-size: 12px; color: var(--text-muted); margin-bottom: 6px;
}
.rm-tile-meta b { color: var(--text-color); }
.rm-tile-meta .rm-value { margin-left: auto; font-weight: 600;
	color: var(--green-600, #27ae60); }
.rm-tile-foot {
	display: flex; flex-direction: column; gap: 3px;
	font-size: 11px; color: var(--text-muted);
	padding-top: 6px; border-top: 1px solid var(--border-color);
}
.rm-link { color: var(--primary); text-decoration: none; }
.rm-link:hover { text-decoration: underline; }
.rm-multi { color: #d97706; font-weight: 600; }
.rm-muted { color: var(--text-muted); }
.rm-batch-btn {
	margin-top: 6px; min-height: 44px; min-width: 44px; width: 100%;
	padding: 8px 12px; border-radius: 7px; border: 1px solid #08665c;
	background: #ffffff; color: #08665c; font: 600 12px/1.2 system-ui, sans-serif;
	cursor: pointer;
}
.rm-batch-btn:hover { background: #eaf7f4; }
.rm-batch-btn:focus-visible { outline: 3px solid #3c87d0; outline-offset: 2px; }
</style>
"""

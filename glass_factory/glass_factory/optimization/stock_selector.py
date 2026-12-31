"""ERPNext v16 stock selector, soft-allocation conflict checker, and valuation resolver.

Pure-protocol design: ``StockBackend`` decouples ERPNext/Frappe DB queries from physical
eligibility, UOM/count validation, FIFO/expiry ordering, soft-allocation accounting, and
valuation vs. area cost-basis resolution so the entire module is deterministically testable
both with mocked backends and inside a live Frappe site.

Uses verified ERPNext v16 APIs:
- ``erpnext.stock.doctype.batch.batch.get_batch_qty``
- ``erpnext.stock.serial_batch_bundle.get_batch_nos`` (and ``get_auto_batch_nos``)
- ``erpnext.stock.utils.get_incoming_rate``
- ``erpnext.stock.utils.get_stock_balance``

Never creates ERPNext Stock Reservation Entries, Stock Entries, or accounting entries.
"""

from __future__ import annotations

import datetime
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from glass_factory.glass_factory.optimization.exceptions import (
	OptimizationInputError,
	OptimizationPermissionError,
	StockLookupError,
)
from glass_factory.glass_factory.optimization.input_builder import (
	allocate_group_time_budgets,
	build_optimization_inputs,
	compute_input_fingerprint,
	expand_piece_unit_ids,
	parse_glass_item_code,
)
from glass_factory.glass_factory.optimization.models import (
	AllocationConflict,
	CuttingConstraints,
	MaterialSpec,
	OptimizationInput,
	PieceInput,
	SheetInput,
	StockCandidate,
	StockSelectionResult,
	ValuationEvidence,
)

SOURCE_ROLES = ("Raw Sheet", "Remnant")


def _today_iso() -> str:
	return datetime.date.today().isoformat()


def _parse_date(val: Any) -> datetime.date | None:
	if not val:
		return None
	if isinstance(val, datetime.datetime):
		return val.date()
	if isinstance(val, datetime.date):
		return val
	text = str(val).strip()
	if not text:
		return None
	try:
		return datetime.date.fromisoformat(text[:10])
	except ValueError:
		return None


def _is_whole_positive(value: Any) -> tuple[bool, int]:
	if value is None or isinstance(value, bool):
		return False, 0
	try:
		dec = Decimal(str(value))
	except (InvalidOperation, ValueError, TypeError):
		return False, 0
	if not dec.is_finite() or dec <= 0:
		return False, 0
	if dec != dec.to_integral_value():
		return False, 0
	return True, int(dec)


def _to_float(value: Any, default: float = 0.0) -> float:
	if value is None or value == "" or isinstance(value, bool):
		return default
	try:
		return float(value)
	except (TypeError, ValueError):
		return default


def _get(obj: Any, key: str, default: Any = None) -> Any:
	if isinstance(obj, Mapping):
		return obj.get(key, default)
	if hasattr(obj, "get") and callable(obj.get):
		val = obj.get(key)
		return default if val is None else val
	return getattr(obj, key, default)


def _now_datetime_safe() -> datetime.datetime:
	try:
		from frappe.utils import now_datetime

		dt = now_datetime()
		if isinstance(dt, datetime.datetime):
			return dt
	except Exception:
		pass
	return datetime.datetime.now()


def _parse_time(val: Any) -> datetime.time | None:
	if val is None or val == "":
		return None
	if isinstance(val, datetime.time):
		return val
	if isinstance(val, datetime.datetime):
		return val.time()
	if isinstance(val, datetime.timedelta):
		return (datetime.datetime.min + val).time()
	text = str(val).strip()
	if not text:
		return None
	try:
		return datetime.time.fromisoformat(text)
	except ValueError:
		pass
	try:
		from frappe.utils import get_time

		t = get_time(text)
		if isinstance(t, datetime.time):
			return t
	except Exception:
		pass
	return None


def get_stock_snapshot_datetime(
	posting_date: Any = None,
	posting_time: Any = None,
) -> tuple[str, str, datetime.datetime]:
	"""Return a guaranteed ``(date_str, time_str, datetime)`` snapshot for ERPNext v16 stock APIs.

	ERPNext v16's whitelisted ``get_batch_qty()`` enforces runtime argument validation on
	``posting_time: str | datetime.timedelta | None`` — passing ``datetime.time`` raises
	``FrappeTypeError``, while passing ``posting_date`` with ``posting_time=None`` raises
	``TypeError`` inside ``get_combine_datetime()``.

	Whole-second ``HH:MM:SS`` string formatting is used deliberately because:
	- It satisfies Frappe's runtime typing validator for ``str | datetime.timedelta | None``.
	- It satisfies ``get_combine_datetime(p_date_str, p_time_str) == p_dt`` exactly.
	- Truncating microseconds avoids sub-second mismatch between ``posting_time`` and
	  ``posting_datetime`` across ``get_batch_qty``, ``get_stock_balance``, and
	  ``get_incoming_rate`` (which all filter ERPNext ledger rows by ``posting_datetime``).
	"""
	now_dt = _now_datetime_safe()
	p_date = _parse_date(posting_date)
	if p_date is None and posting_date not in (None, ""):
		try:
			from frappe.utils import getdate

			parsed = getdate(posting_date)
			if isinstance(parsed, datetime.date):
				p_date = parsed
		except Exception:
			pass
	if p_date is None:
		p_date = now_dt.date()

	p_time = _parse_time(posting_time)
	if p_time is None and isinstance(posting_date, datetime.datetime):
		p_time = posting_date.time()
	if p_time is None:
		p_time = now_dt.time()

	p_time = p_time.replace(microsecond=0)
	p_date_str = p_date.strftime("%Y-%m-%d")
	p_time_str = p_time.strftime("%H:%M:%S")
	return p_date_str, p_time_str, datetime.datetime.combine(p_date, p_time)


def _is_permission_error(exc: Exception) -> bool:
	if isinstance(exc, (OptimizationPermissionError, PermissionError)):
		return True
	try:
		import frappe

		return isinstance(exc, frappe.PermissionError)
	except Exception:
		return False


class StockBackend(Protocol):
	"""Abstraction over ERPNext v16 stock, batch, valuation, and permission queries."""

	def get_company_currency(self, company: str) -> str: ...
	def get_configured_warehouses(self) -> dict[str, str]: ...
	def get_warehouse_company(self, warehouse: str) -> str | None: ...
	def list_candidate_items(self, *, roles: Sequence[str]) -> list[dict[str, Any]]: ...
	def get_item_info(self, item_code: str) -> dict[str, Any] | None: ...
	def list_batches_in_warehouse(
		self,
		*,
		item_code: str,
		warehouse: str,
		posting_date: Any = None,
		posting_time: Any = None,
	) -> list[dict[str, Any]]: ...
	def get_batch_info(self, batch_no: str) -> dict[str, Any] | None: ...
	def get_batch_qty(
		self,
		*,
		item_code: str,
		warehouse: str,
		batch_no: str,
		posting_date: Any = None,
		posting_time: Any = None,
	) -> float: ...
	def get_stock_balance(
		self,
		*,
		item_code: str,
		warehouse: str,
		posting_date: Any = None,
		posting_time: Any = None,
	) -> float: ...
	def get_incoming_rate(
		self,
		*,
		item_code: str,
		warehouse: str,
		batch_no: str,
		company: str,
		posting_date: Any = None,
		posting_time: Any = None,
	) -> float | None: ...
	def get_bin_valuation_rate(self, *, item_code: str, warehouse: str) -> float | None: ...
	def get_existing_commitments(
		self,
		*,
		exclude_cutting_job: str | None = None,
		company: str | None = None,
	) -> list[dict[str, Any]]: ...
	def can_read_job(self, cutting_job: str) -> bool: ...
	def can_view_costs(self) -> bool: ...
	def has_warehouse_permission(self, warehouse: str) -> bool: ...
	def has_item_permission(self, item_code: str) -> bool: ...
	def today(self) -> str: ...


class FrappeStockBackend:
	"""Production ERPNext v16 backend using verified stock, batch, and valuation APIs."""

	def today(self) -> str:
		import frappe
		from frappe.utils import today

		_ = frappe
		return today()

	def get_company_currency(self, company: str) -> str:
		import frappe

		return frappe.get_cached_value("Company", company, "default_currency") or ""

	def get_configured_warehouses(self) -> dict[str, str]:
		import frappe

		if not frappe.db.exists("DocType", "Glass Factory Settings"):
			return {}
		settings = frappe.get_single("Glass Factory Settings")
		return {
			"Raw Sheet": str(settings.get("raw_warehouse") or ""),
			"Remnant": str(settings.get("remnants_warehouse") or ""),
		}

	def get_warehouse_company(self, warehouse: str) -> str | None:
		import frappe

		return frappe.db.get_value("Warehouse", warehouse, "company")

	def list_candidate_items(self, *, roles: Sequence[str]) -> list[dict[str, Any]]:
		import frappe

		return list(
			frappe.get_all(
				"Item",
				filters={
					"gf_glass_item_role": ["in", list(roles)],
					"is_stock_item": 1,
					"has_batch_no": 1,
					"disabled": 0,
				},
				fields=[
					"name",
					"item_code",
					"gf_glass_item_role",
					"gf_base_glass_type",
					"gf_thickness_mm",
					"gf_length_mm",
					"gf_width_mm",
					"stock_uom",
					"is_stock_item",
					"has_batch_no",
					"disabled",
				],
				order_by="item_code asc",
			)
		)

	def get_item_info(self, item_code: str) -> dict[str, Any] | None:
		import frappe

		row = frappe.db.get_value(
			"Item",
			item_code,
			[
				"name",
				"item_code",
				"gf_glass_item_role",
				"gf_base_glass_type",
				"gf_thickness_mm",
				"gf_length_mm",
				"gf_width_mm",
				"stock_uom",
				"is_stock_item",
				"has_batch_no",
				"disabled",
			],
			as_dict=True,
		)
		return dict(row) if row else None

	def list_batches_in_warehouse(
		self,
		*,
		item_code: str,
		warehouse: str,
		posting_date: Any = None,
		posting_time: Any = None,
	) -> list[dict[str, Any]]:
		import frappe
		from erpnext.stock.doctype.batch.batch import get_batch_qty

		p_date, p_time, p_dt = get_stock_snapshot_datetime(posting_date, posting_time)
		# Verified ERPNext v16 API: get_batch_qty(item_code=..., warehouse=...) returns list of batch dicts
		# with qty net of reserved stock (ignore_reserved_stock=False).
		try:
			rows = get_batch_qty(
				item_code=item_code,
				warehouse=warehouse,
				posting_date=p_date,
				posting_time=p_time,
				posting_datetime=p_dt,
				ignore_reserved_stock=False,
			)
		except Exception as exc:
			if _is_permission_error(exc):
				raise
			raise StockLookupError(
				f"Stock lookup failed while listing batches for {item_code} in {warehouse}: {exc}"
			) from exc
		if not rows:
			return []
		if isinstance(rows, (int, float)):
			return []
		batch_names = [r.get("batch_no") for r in rows if isinstance(r, Mapping) and r.get("batch_no")]
		meta_by_name: dict[str, dict[str, Any]] = {}
		if batch_names:
			fields = ["name", "item", "disabled", "expiry_date", "creation"]
			meta = frappe.get_meta("Batch")
			for f in ("gf_length_mm", "gf_width_mm", "gf_cutting_job"):
				if meta.has_field(f):
					fields.append(f)
			for b in frappe.get_all("Batch", filters={"name": ["in", batch_names]}, fields=fields):
				meta_by_name[b["name"]] = dict(b)
		result: list[dict[str, Any]] = []
		for r in rows:
			if not isinstance(r, Mapping):
				continue
			bname = r.get("batch_no")
			if not bname:
				continue
			info = dict(meta_by_name.get(bname) or {})
			info["batch_no"] = bname
			info["qty"] = _to_float(r.get("qty"))
			info["warehouse"] = warehouse
			info["item_code"] = item_code
			result.append(info)
		return result

	def get_batch_info(self, batch_no: str) -> dict[str, Any] | None:
		import frappe

		fields = ["name", "item", "disabled", "expiry_date", "creation"]
		meta = frappe.get_meta("Batch")
		for f in ("gf_length_mm", "gf_width_mm", "gf_cutting_job"):
			if meta.has_field(f):
				fields.append(f)
		row = frappe.db.get_value("Batch", batch_no, fields, as_dict=True)
		return dict(row) if row else None

	def get_batch_qty(
		self,
		*,
		item_code: str,
		warehouse: str,
		batch_no: str,
		posting_date: Any = None,
		posting_time: Any = None,
	) -> float:
		from erpnext.stock.doctype.batch.batch import get_batch_qty

		p_date, p_time, p_dt = get_stock_snapshot_datetime(posting_date, posting_time)
		try:
			return _to_float(
				get_batch_qty(
					batch_no=batch_no,
					warehouse=warehouse,
					item_code=item_code,
					posting_date=p_date,
					posting_time=p_time,
					posting_datetime=p_dt,
					ignore_reserved_stock=False,
				)
			)
		except Exception as exc:
			if _is_permission_error(exc):
				raise
			raise StockLookupError(
				f"Stock lookup failed for batch {batch_no} ({item_code} in {warehouse}): {exc}"
			) from exc

	def get_stock_balance(
		self,
		*,
		item_code: str,
		warehouse: str,
		posting_date: Any = None,
		posting_time: Any = None,
	) -> float:
		from erpnext.stock.utils import get_stock_balance

		p_date, p_time, _p_dt = get_stock_snapshot_datetime(posting_date, posting_time)
		try:
			return _to_float(
				get_stock_balance(
					item_code=item_code,
					warehouse=warehouse,
					posting_date=p_date,
					posting_time=p_time,
				)
			)
		except Exception as exc:
			if _is_permission_error(exc):
				raise
			raise StockLookupError(
				f"Stock balance lookup failed for {item_code} in {warehouse}: {exc}"
			) from exc

	def get_incoming_rate(
		self,
		*,
		item_code: str,
		warehouse: str,
		batch_no: str,
		company: str,
		posting_date: Any = None,
		posting_time: Any = None,
	) -> float | None:
		import frappe
		from erpnext.stock.utils import get_incoming_rate

		p_date, p_time, p_dt = get_stock_snapshot_datetime(posting_date, posting_time)
		args = frappe._dict(
			{
				"item_code": item_code,
				"warehouse": warehouse,
				"posting_date": p_date,
				"posting_time": p_time,
				"posting_datetime": p_dt,
				"qty": -1,
				"company": company,
				"batch_no": batch_no,
			}
		)
		try:
			rate = get_incoming_rate(args, raise_error_if_no_rate=False)
		except Exception as exc:
			if _is_permission_error(exc):
				raise
			raise StockLookupError(
				f"Valuation lookup failed for batch {batch_no} ({item_code} in {warehouse}): {exc}"
			) from exc
		rate_f = _to_float(rate, 0.0)
		return rate_f if rate_f > 0 else None

	def get_bin_valuation_rate(self, *, item_code: str, warehouse: str) -> float | None:
		import frappe

		rate = frappe.db.get_value(
			"Bin",
			{"item_code": item_code, "warehouse": warehouse},
			"valuation_rate",
		)
		rate_f = _to_float(rate, 0.0)
		return rate_f if rate_f > 0 else None

	def get_existing_commitments(
		self,
		*,
		exclude_cutting_job: str | None = None,
		company: str | None = None,
	) -> list[dict[str, Any]]:
		import frappe

		from glass_factory.glass_factory.optimization.lifecycle import (
			compute_outstanding_allocation_qty,
			get_submitted_cutting_consumption_by_job_source,
		)

		commitments: list[dict[str, Any]] = []
		jobs_with_active_plan: set[str] = set()

		# 1. Active soft allocations on Approved / Applied Glass Cutting Plans (firm).
		plan_rows_raw: list[dict[str, Any]] = []
		plan_map: dict[str, dict[str, Any]] = {}
		if frappe.db.exists("DocType", "Glass Cutting Plan") and frappe.db.exists(
			"DocType", "Glass Cutting Plan Allocation"
		):
			plan_filters: dict[str, Any] = {"plan_status": ["in", ["Approved", "Applied"]]}
			if company:
				plan_filters["company"] = company
			if exclude_cutting_job:
				plan_filters["cutting_job"] = ["!=", exclude_cutting_job]
			plans = frappe.get_all(
				"Glass Cutting Plan",
				filters=plan_filters,
				fields=["name", "cutting_job", "plan_status"],
			)
			plan_map = {p["name"]: dict(p) for p in plans}
			if plan_map:
				plan_rows_raw = list(
					frappe.get_all(
						"Glass Cutting Plan Allocation",
						filters={
							"parent": ["in", list(plan_map.keys())],
							"parenttype": "Glass Cutting Plan",
							"is_active": 1,
						},
						fields=["parent", "item_code", "warehouse", "batch_no", "qty_allocated"],
						order_by="parent asc, idx asc, name asc",
					)
				)

		# 2. Open Cutting Jobs (both plan-backed status checks and non-plan source_sheets).
		cj_filters: dict[str, Any] = {
			"docstatus": ["in", [0, 1]],
			"status": ["not in", ["Cancelled"]],
		}
		if company:
			cj_filters["company"] = company
		if exclude_cutting_job:
			cj_filters["name"] = ["!=", exclude_cutting_job]
		open_jobs = frappe.get_all(
			"Cutting Job",
			filters=cj_filters,
			fields=["name", "docstatus", "status", "linked_stock_entry"],
		)
		open_job_meta = {str(j["name"]): dict(j) for j in open_jobs}

		# Include any Cutting Job referenced by an active plan so we exclude cancelled jobs
		# and net out actual submitted Repack #1 consumption in ONE batched query.
		all_cj_names = sorted(
			set(open_job_meta.keys())
			| {str(p["cutting_job"]) for p in plan_map.values() if p.get("cutting_job")}
		)
		consumed_pool = get_submitted_cutting_consumption_by_job_source(all_cj_names)

		# Process Part 1: Approved/Applied plan allocations netted against submitted consumption
		for row in plan_rows_raw:
			plan = plan_map.get(row["parent"])
			if not plan:
				continue
			cj_name = str(plan.get("cutting_job") or "")
			if not cj_name:
				continue
			cj_meta = open_job_meta.get(cj_name)
			if not cj_meta or int(cj_meta.get("docstatus") or 0) == 2 or str(cj_meta.get("status") or "") == "Cancelled":
				# Stale allocation pointing at a cancelled Cutting Job — never double-deduct!
				continue
			jobs_with_active_plan.add(cj_name)
			qty_alloc = _to_float(row["qty_allocated"])
			key = (cj_name, str(row["item_code"]), str(row["warehouse"]), str(row["batch_no"]))
			avail_consumed = max(0.0, consumed_pool.get(key, 0.0))
			used_here = min(qty_alloc, avail_consumed)
			consumed_pool[key] = max(0.0, round(avail_consumed - used_here, 6))
			outstanding = compute_outstanding_allocation_qty(qty_alloc, used_here)
			if outstanding <= 1e-6:
				continue
			source = "applied_plan" if plan["plan_status"] == "Applied" else "approved_plan"
			commitments.append(
				{
					"cutting_job": cj_name,
					"plan_name": plan["name"],
					"item_code": row["item_code"],
					"warehouse": row["warehouse"],
					"batch_no": row["batch_no"],
					"qty": outstanding,
					"conflict_level": "firm",
					"conflict_source": source,
				}
			)

		# Process Part 2: Non-plan Cutting Jobs (including those with Draft Repack #1!)
		# netted against actual submitted Repack #1 consumption.
		open_non_plan_map = {
			name: j
			for name, j in open_job_meta.items()
			if name not in jobs_with_active_plan
			and str(j.get("status") or "") not in ("Completed", "Cancelled")
		}
		if open_non_plan_map:
			src_rows = frappe.get_all(
				"Cutting Job Source Sheet",
				filters={
					"parent": ["in", list(open_non_plan_map.keys())],
					"parenttype": "Cutting Job",
					"batch_no": ["is", "set"],
				},
				fields=["parent", "item_code", "warehouse", "batch_no", "qty_consumed"],
				order_by="parent asc, idx asc, name asc",
			)
			for row in src_rows:
				cj_name = str(row["parent"])
				job = open_non_plan_map.get(cj_name)
				if not job:
					continue
				qty_req = _to_float(row["qty_consumed"])
				key = (cj_name, str(row["item_code"]), str(row["warehouse"]), str(row["batch_no"]))
				avail_consumed = max(0.0, consumed_pool.get(key, 0.0))
				used_here = min(qty_req, avail_consumed)
				consumed_pool[key] = max(0.0, round(avail_consumed - used_here, 6))
				outstanding = compute_outstanding_allocation_qty(qty_req, used_here)
				if outstanding <= 1e-6:
					continue
				is_submitted = int(job["docstatus"] or 0) == 1
				commitments.append(
					{
						"cutting_job": cj_name,
						"plan_name": "",
						"item_code": row["item_code"],
						"warehouse": row["warehouse"],
						"batch_no": row["batch_no"],
						"qty": outstanding,
						"conflict_level": "firm" if is_submitted else "advisory",
						"conflict_source": "submitted_cutting_job" if is_submitted else "draft_cutting_job",
					}
				)
		return commitments

	def can_read_job(self, cutting_job: str) -> bool:
		import frappe

		return bool(frappe.has_permission("Cutting Job", "read", doc=cutting_job))

	def can_view_costs(self) -> bool:
		from glass_factory.glass_factory.authorization import can_view_costs

		return bool(can_view_costs())

	def has_warehouse_permission(self, warehouse: str) -> bool:
		import frappe

		return bool(frappe.has_permission("Warehouse", "select", doc=warehouse))

	def has_item_permission(self, item_code: str) -> bool:
		import frappe

		return bool(frappe.has_permission("Item", "select", doc=item_code))


def _resolve_sheet_dimensions(
	*,
	item_info: dict[str, Any],
	batch_info: dict[str, Any] | None,
	source_role: str,
) -> tuple[float, float, str, str]:
	"""Resolve authoritative sheet dimensions.

	Returns ``(length_mm, width_mm, dimension_source, error_message)``.
	Remnants require explicit batch dimensions (never infer from a different raw item size).
	"""
	b_len = _to_float(_get(batch_info, "gf_length_mm")) if batch_info else 0.0
	b_wid = _to_float(_get(batch_info, "gf_width_mm")) if batch_info else 0.0
	if b_len > 0 and b_wid > 0:
		return b_len, b_wid, "batch", ""
	if (b_len > 0) != (b_wid > 0):
		return 0.0, 0.0, "", "Batch has incomplete glass dimensions (only one side set)."

	if source_role == "Remnant":
		parsed = parse_glass_item_code(_get(item_info, "item_code") or _get(item_info, "name"))
		i_len = _to_float(_get(item_info, "gf_length_mm"))
		i_wid = _to_float(_get(item_info, "gf_width_mm"))
		if parsed and parsed.get("role") == "Remnant" and i_len > 0 and i_wid > 0:
			if abs(i_len - parsed["length_mm"]) > 1e-6 or abs(i_wid - parsed["width_mm"]) > 1e-6:
				return 0.0, 0.0, "", "Remnant Item dimensions conflict with its GLS-*-REM item code."
			return i_len, i_wid, "item", ""
		return 0.0, 0.0, "", "Remnant requires authoritative batch or GLS-*-REM dimensions."

	# Raw Sheet fallback to authoritative Item fields or parsed GLS-* code (verified consistent if both exist).
	i_len = _to_float(_get(item_info, "gf_length_mm"))
	i_wid = _to_float(_get(item_info, "gf_width_mm"))
	parsed = parse_glass_item_code(_get(item_info, "item_code") or _get(item_info, "name"))
	if i_len > 0 and i_wid > 0:
		if parsed and (
			abs(i_len - parsed["length_mm"]) > 1e-6 or abs(i_wid - parsed["width_mm"]) > 1e-6
		):
			return 0.0, 0.0, "", "Item dimensions conflict with its GLS-* item code."
		return i_len, i_wid, "item", ""
	if parsed and parsed.get("length_mm", 0) > 0 and parsed.get("width_mm", 0) > 0:
		return float(parsed["length_mm"]), float(parsed["width_mm"]), "item_code", ""
	return 0.0, 0.0, "", "Sheet has no authoritative length/width dimensions."


def _resolve_material_spec(item_info: dict[str, Any]) -> tuple[MaterialSpec | None, str]:
	item_code = str(_get(item_info, "item_code") or _get(item_info, "name") or "")
	parsed = parse_glass_item_code(item_code)
	glass_type = str(_get(item_info, "gf_base_glass_type") or parsed.get("base_glass_type") or "").strip().upper()
	thickness = _to_float(_get(item_info, "gf_thickness_mm") or parsed.get("thickness_mm"))
	color = str(_get(item_info, "gf_color_or_tint") or _get(item_info, "color_or_tint") or "").strip().upper()
	coating = str(_get(item_info, "gf_coating") or _get(item_info, "coating") or "").strip().upper()

	if parsed.get("base_glass_type") and _get(item_info, "gf_base_glass_type"):
		if str(_get(item_info, "gf_base_glass_type")).strip().upper() != parsed["base_glass_type"]:
			return None, f"Item {item_code} has conflicting glass type metadata."
	if parsed.get("thickness_mm") and _get(item_info, "gf_thickness_mm"):
		if abs(_to_float(_get(item_info, "gf_thickness_mm")) - float(parsed["thickness_mm"])) > 1e-6:
			return None, f"Item {item_code} has conflicting thickness metadata."
	if not glass_type:
		return None, f"Item {item_code} is missing glass type metadata."
	if thickness <= 0:
		return None, f"Item {item_code} is missing valid thickness_mm."
	return MaterialSpec(glass_type=glass_type, thickness_mm=thickness, color_or_tint=color, coating=coating), ""


def _resolve_valuation(
	*,
	backend: StockBackend,
	item_code: str,
	warehouse: str,
	batch_no: str,
	company: str,
	currency: str,
	stock_uom: str,
	posting_date: Any = None,
	posting_time: Any = None,
) -> ValuationEvidence:
	"""Resolve defensible ERPNext valuation rate without treating buying price lists as valuation."""
	batch_rate = backend.get_incoming_rate(
		item_code=item_code,
		warehouse=warehouse,
		batch_no=batch_no,
		company=company,
		posting_date=posting_date,
		posting_time=posting_time,
	)
	if batch_rate is not None and batch_rate > 0:
		return ValuationEvidence(
			rate_per_sheet=round(float(batch_rate), 6),
			currency=currency,
			source="batch_incoming_rate",
			uom=stock_uom,
			conversion_factor=1.0,
			is_estimate=False,
			notes="Batch-specific ERPNext incoming valuation rate.",
		)

	bin_rate = backend.get_bin_valuation_rate(item_code=item_code, warehouse=warehouse)
	if bin_rate is not None and bin_rate > 0:
		return ValuationEvidence(
			rate_per_sheet=round(float(bin_rate), 6),
			currency=currency,
			source="warehouse_bin_estimate",
			uom=stock_uom,
			conversion_factor=1.0,
			is_estimate=True,
			notes="Item/warehouse Bin valuation rate (estimate; not proven batch-specific).",
		)

	return ValuationEvidence(
		rate_per_sheet=None,
		currency=currency,
		source="missing",
		uom=stock_uom,
		conversion_factor=1.0,
		is_estimate=False,
		notes="No positive batch or warehouse valuation rate available.",
	)


def _group_conflicts(
	*,
	commitments: list[dict[str, Any]],
	backend: StockBackend,
) -> dict[tuple[str, str, str], tuple[float, float, list[AllocationConflict]]]:
	grouped: dict[tuple[str, str, str], list[AllocationConflict]] = {}
	firm_totals: dict[tuple[str, str, str], float] = {}
	adv_totals: dict[tuple[str, str, str], float] = {}
	for c in commitments:
		key = (str(c["item_code"]), str(c["warehouse"]), str(c["batch_no"]))
		qty = _to_float(c.get("qty"))
		if qty <= 0:
			continue
		level = str(c.get("conflict_level") or "advisory")
		cj_name = str(c.get("cutting_job") or "")
		readable = bool(cj_name and backend.can_read_job(cj_name))
		ref_label = cj_name if readable else "Restricted job"
		conflict = AllocationConflict(
			item_code=key[0],
			warehouse=key[1],
			batch_no=key[2],
			conflict_level=level,
			conflict_source=str(c.get("conflict_source") or ""),
			qty_committed=qty,
			reference_label=ref_label,
			is_restricted=not readable,
		)
		grouped.setdefault(key, []).append(conflict)
		if level == "firm":
			firm_totals[key] = round(firm_totals.get(key, 0.0) + qty, 6)
		else:
			adv_totals[key] = round(adv_totals.get(key, 0.0) + qty, 6)
	return {
		k: (firm_totals.get(k, 0.0), adv_totals.get(k, 0.0), grouped[k])
		for k in grouped
	}


def determine_group_cost_basis(candidates: Sequence[StockCandidate]) -> tuple[str, str]:
	"""Determine whether a material group can use real valuation or must use area objective.

	Never mixes currency and area units inside one material group.
	"""
	if not candidates:
		return "area", "No candidates selected."
	currencies: set[str] = set()
	has_estimate = False
	for c in candidates:
		val = c.valuation
		if val is None or val.rate_per_sheet is None or val.rate_per_sheet <= 0 or not val.currency:
			return (
				"area",
				f"Candidate {c.candidate_id} lacks comparable positive valuation; using area objective for entire group.",
			)
		currencies.add(val.currency.upper())
		if val.is_estimate:
			has_estimate = True
	if len(currencies) > 1:
		return (
			"area",
			f"Candidates have mixed currencies ({', '.join(sorted(currencies))}); using area objective for entire group.",
		)
	curr = next(iter(currencies))
	if has_estimate:
		return (
			"valuation",
			f"Using ERPNext valuation in {curr} (includes warehouse Bin estimate rates marked as estimates).",
		)
	return "valuation", f"Using batch-specific ERPNext valuation in {curr}."


def evaluate_source_piece_fit(
	length_mm: float,
	width_mm: float,
	material_key: str,
	required_pieces: Sequence[Mapping[str, Any]],
	*,
	edge_trim_mm: float = 0.0,
	allow_rotation: bool = True,
) -> dict[str, Any]:
	"""Evaluate whether a source sheet/remnant can physically fit at least one required piece.

	Distinguishes material compatibility from physical cutting suitability after edge trim
	and per-piece / grain / global rotation constraints.
	"""
	trim = max(0.0, _to_float(edge_trim_mm))
	usable_l = max(0.0, round(_to_float(length_mm) - 2.0 * trim, 3))
	usable_w = max(0.0, round(_to_float(width_mm) - 2.0 * trim, 3))
	matching = [p for p in required_pieces if str(p.get("material_key") or "") == material_key]
	if not matching:
		return {
			"material_compatible": False,
			"physically_suitable": False,
			"suitability_status": "no_matching_material",
			"suitability_note": "No required piece uses this material.",
			"usable_length_mm": usable_l,
			"usable_width_mm": usable_w,
		}

	if usable_l <= 0 or usable_w <= 0:
		return {
			"material_compatible": True,
			"physically_suitable": False,
			"suitability_status": "cannot_fit_any",
			"suitability_note": "Cannot fit any required piece.",
			"usable_length_mm": usable_l,
			"usable_width_mm": usable_w,
		}

	fitting_count = 0
	for p in matching:
		p_l = _to_float(p.get("length_mm"))
		p_w = _to_float(p.get("width_mm"))
		if p_l <= 0 or p_w <= 0:
			continue
		grain = str(p.get("grain_or_coating_direction") or "").strip()
		piece_rot = p.get("allow_rotation")
		if grain:
			can_rotate = False
		elif piece_rot in (None, ""):
			can_rotate = bool(allow_rotation)
		else:
			can_rotate = (
				bool(int(piece_rot))
				if str(piece_rot).isdigit()
				else str(piece_rot).strip().lower() in ("1", "true", "yes")
			)
		fits_direct = (p_l <= usable_l + 1e-6) and (p_w <= usable_w + 1e-6)
		fits_rotated = can_rotate and (p_w <= usable_l + 1e-6) and (p_l <= usable_w + 1e-6)
		if fits_direct or fits_rotated:
			fitting_count += 1

	if fitting_count == 0:
		return {
			"material_compatible": True,
			"physically_suitable": False,
			"suitability_status": "cannot_fit_any",
			"suitability_note": "Cannot fit any required piece.",
			"usable_length_mm": usable_l,
			"usable_width_mm": usable_w,
		}
	if fitting_count < len(matching):
		return {
			"material_compatible": True,
			"physically_suitable": True,
			"suitability_status": "fits_partial",
			"suitability_note": f"Fits {fitting_count}/{len(matching)} required piece line(s).",
			"usable_length_mm": usable_l,
			"usable_width_mm": usable_w,
		}
	return {
		"material_compatible": True,
		"physically_suitable": True,
		"suitability_status": "fits_all",
		"suitability_note": "Fits all required piece line(s).",
		"usable_length_mm": usable_l,
		"usable_width_mm": usable_w,
	}


def _extract_required_piece_specs(cutting_job: Any, backend: StockBackend) -> list[dict[str, Any]]:
	specs: list[dict[str, Any]] = []
	for row in _get(cutting_job, "pieces") or []:
		p_l = _to_float(_get(row, "length_mm"))
		p_w = _to_float(_get(row, "width_mm"))
		if p_l <= 0 or p_w <= 0:
			continue
		ref_item = str(_get(row, "raw_sheet_item") or _get(row, "final_item") or "").strip()
		base_info: dict[str, Any] = dict(backend.get_item_info(ref_item) or {}) if ref_item else {}
		if ref_item and not base_info.get("item_code"):
			base_info["item_code"] = ref_item
		if _get(row, "glass_type"):
			base_info["gf_base_glass_type"] = _get(row, "glass_type")
		if _to_float(_get(row, "thickness_mm")) > 0:
			base_info["gf_thickness_mm"] = _to_float(_get(row, "thickness_mm"))
		if _get(row, "color_or_tint"):
			base_info["gf_color_or_tint"] = _get(row, "color_or_tint")
		if _get(row, "coating"):
			base_info["gf_coating"] = _get(row, "coating")
		mat, mat_err = _resolve_material_spec(base_info)
		if mat_err or mat is None:
			continue
		specs.append(
			{
				"material_key": mat.material_key,
				"length_mm": p_l,
				"width_mm": p_w,
				"allow_rotation": _get(row, "allow_rotation"),
				"grain_or_coating_direction": _get(row, "grain_or_coating_direction") or "",
			}
		)
	return specs


def _sort_candidates_fifo_expiry(candidates: list[StockCandidate]) -> list[StockCandidate]:
	"""Deterministic ordering: physically suitable material matches first, then remnants, expiry, FIFO batch."""
	def _key(c: StockCandidate) -> tuple:
		exp = _parse_date(c.expiry_date) or datetime.date(9999, 12, 31)
		return (
			0 if (c.material_compatible and c.physically_suitable) else (1 if c.material_compatible else 2),
			0 if c.source_type == "Remnant" else 1,
			c.material.material_key,
			exp.isoformat(),
			c.batch_no,
			c.item_code,
			c.warehouse,
		)

	candidates.sort(key=_key)
	for rank, cand in enumerate(candidates, start=1):
		cand.fifo_rank = rank
	return candidates


def require_saved_draft_job(cutting_job: Any) -> tuple[str, str]:
	"""Enforce saved, unposted draft Cutting Job precondition."""
	name = str(_get(cutting_job, "name") or "").strip()
	if not name or bool(_get(cutting_job, "is_new", False)):
		raise OptimizationInputError("Save the Cutting Job draft before selecting stock or running optimization.")
	if int(_get(cutting_job, "docstatus") or 0) != 0:
		raise OptimizationInputError(f"Cutting Job {name} must be a draft (docstatus=0) for OPT-2 actions.")
	if _get(cutting_job, "linked_stock_entry"):
		raise OptimizationInputError(
			f"Cutting Job {name} already has a linked Stock Entry ({_get(cutting_job, 'linked_stock_entry')})."
		)
	company = str(_get(cutting_job, "company") or "").strip()
	if not company:
		raise OptimizationInputError(f"Cutting Job {name} must have a Company set.")
	return name, company


def suggest_available_sources(
	cutting_job: Any,
	*,
	backend: StockBackend,
	include_remnants: bool = True,
	material_filter: set[str] | None = None,
	posting_date: Any = None,
	posting_time: Any = None,
	include_costs: bool | None = None,
	edge_trim_mm: float = 0.0,
	allow_rotation: bool = True,
) -> StockSelectionResult:
	"""List eligible physical sheets and remnants in configured warehouses for confirmation.

	Never modifies the Cutting Job selection automatically.
	"""
	job_name, company = require_saved_draft_job(cutting_job)
	allow_costs = backend.can_view_costs() if include_costs is None else (include_costs and backend.can_view_costs())
	warehouses = backend.get_configured_warehouses()
	currency = backend.get_company_currency(company)
	p_date_iso, p_time_str, _p_dt = get_stock_snapshot_datetime(posting_date or backend.today(), posting_time)
	today_date = _parse_date(p_date_iso) or datetime.date.today()
	required_pieces = _extract_required_piece_specs(cutting_job, backend)

	warnings: list[str] = []
	errors: list[str] = []
	roles = ("Raw Sheet", "Remnant") if include_remnants else ("Raw Sheet",)

	active_warehouses: dict[str, str] = {}
	for role in roles:
		wh = str(warehouses.get(role) or "").strip()
		if not wh:
			if role == "Raw Sheet":
				errors.append("Raw warehouse is not configured in Glass Factory Settings.")
			continue
		wh_company = backend.get_warehouse_company(wh)
		if wh_company and wh_company != company:
			errors.append(
				f"Configured {role} warehouse {wh} belongs to company {wh_company}, not {company}."
			)
			continue
		if not backend.has_warehouse_permission(wh):
			warnings.append(f"Warehouse {wh} is not permitted for the current user.")
			continue
		active_warehouses[role] = wh

	if errors:
		return StockSelectionResult(
			cutting_job=job_name,
			company=company,
			warnings=warnings,
			errors=errors,
			include_remnants=include_remnants,
		)

	commitments = backend.get_existing_commitments(exclude_cutting_job=job_name, company=company)
	conflict_map = _group_conflicts(commitments=commitments, backend=backend)

	candidates: list[StockCandidate] = []
	items = backend.list_candidate_items(roles=roles)
	for item in items:
		item_code = str(item.get("item_code") or item.get("name") or "")
		role = str(item.get("gf_glass_item_role") or "")
		if role not in active_warehouses:
			continue
		if not backend.has_item_permission(item_code):
			continue
		wh = active_warehouses[role]
		mat, mat_err = _resolve_material_spec(item)
		if mat_err or mat is None:
			warnings.append(mat_err or f"Skipped ambiguous item {item_code}.")
			continue
		if material_filter and mat.material_key not in material_filter:
			continue

		stock_uom = str(item.get("stock_uom") or "Nos")
		batches = backend.list_batches_in_warehouse(
			item_code=item_code,
			warehouse=wh,
			posting_date=p_date_iso,
			posting_time=p_time_str,
		)
		for b in batches:
			batch_no = str(b.get("batch_no") or b.get("name") or "")
			if not batch_no or int(b.get("disabled") or 0):
				continue
			exp_raw = b.get("expiry_date")
			exp_date = _parse_date(exp_raw)
			if exp_date and exp_date < today_date:
				continue
			phys_qty = _to_float(b.get("qty"))
			if phys_qty <= 0:
				continue
			is_whole, _phys_int = _is_whole_positive(phys_qty)
			dim_len, dim_wid, dim_src, dim_err = _resolve_sheet_dimensions(
				item_info=item, batch_info=b, source_role=role
			)
			firm_qty, adv_qty, conflicts = conflict_map.get((item_code, wh, batch_no), (0.0, 0.0, []))
			avail_qty = max(0.0, round(phys_qty - firm_qty, 6))
			cand_warnings: list[str] = []
			eligible = True
			ineligible_reason = ""
			if not is_whole:
				eligible = False
				ineligible_reason = (
					f"Fractional physical sheet count ({phys_qty:g} {stock_uom}) is not allowed."
				)
			elif dim_err:
				eligible = False
				ineligible_reason = dim_err
			elif avail_qty <= 0:
				eligible = False
				ineligible_reason = "Fully committed to firm Cutting Job/Plan allocations."
			else:
				_, avail_int = _is_whole_positive(avail_qty)
				if avail_int <= 0:
					eligible = False
					ineligible_reason = f"Available count after firm allocations ({avail_qty:g}) is not a whole sheet."
			if adv_qty > 0:
				cand_warnings.append(
					f"Advisory draft conflict: {adv_qty:g} sheet(s) referenced in other draft Cutting Jobs."
				)
			valuation = _resolve_valuation(
				backend=backend,
				item_code=item_code,
				warehouse=wh,
				batch_no=batch_no,
				company=company,
				currency=currency,
				stock_uom=stock_uom,
				posting_date=p_date_iso,
				posting_time=p_time_str,
			)
			if valuation.is_estimate:
				cand_warnings.append("Valuation uses warehouse Bin average (estimate, not batch-specific).")
			elif valuation.source == "missing":
				cand_warnings.append("No positive valuation rate found; group will fall back to area objective.")

			if required_pieces:
				fit = evaluate_source_piece_fit(
					dim_len,
					dim_wid,
					mat.material_key,
					required_pieces,
					edge_trim_mm=edge_trim_mm,
					allow_rotation=allow_rotation,
				)
			else:
				fit = {
					"material_compatible": True,
					"physically_suitable": True,
					"suitability_status": "fits_all",
					"suitability_note": "",
					"usable_length_mm": max(0.0, dim_len - 2.0 * max(0.0, _to_float(edge_trim_mm))),
					"usable_width_mm": max(0.0, dim_wid - 2.0 * max(0.0, _to_float(edge_trim_mm))),
				}
			if fit["suitability_status"] == "cannot_fit_any":
				cand_warnings.append(fit["suitability_note"])

			candidates.append(
				StockCandidate(
					candidate_id=f"{item_code}::{wh}::{batch_no}",
					item_code=item_code,
					warehouse=wh,
					batch_no=batch_no,
					source_type=role,
					material=mat,
					length_mm=dim_len,
					width_mm=dim_wid,
					physical_qty=phys_qty,
					available_qty=avail_qty,
					committed_firm_qty=firm_qty,
					committed_advisory_qty=adv_qty,
					expiry_date=exp_date.isoformat() if exp_date else "",
					uom=stock_uom,
					stock_uom=stock_uom,
					conversion_factor=1.0,
					dimension_source=dim_src,
					conflicts=conflicts,
					valuation=valuation if allow_costs else None,
					selected=False,
					eligible=eligible,
					ineligible_reason=ineligible_reason,
					warnings=cand_warnings,
					material_compatible=bool(fit["material_compatible"]),
					physically_suitable=bool(fit["physically_suitable"]),
					suitability_status=str(fit["suitability_status"]),
					suitability_note=str(fit["suitability_note"]),
					usable_length_mm=float(fit["usable_length_mm"]),
					usable_width_mm=float(fit["usable_width_mm"]),
				)
			)

	_sort_candidates_fifo_expiry(candidates)

	by_mat: dict[str, list[StockCandidate]] = {}
	for cand in candidates:
		if cand.eligible:
			by_mat.setdefault(cand.material.material_key, []).append(cand)
	cost_basis_by_mat = {
		mkey: determine_group_cost_basis(group)[0]
		for mkey, group in by_mat.items()
	}

	return StockSelectionResult(
		cutting_job=job_name,
		company=company,
		candidates=candidates,
		warnings=warnings,
		errors=errors,
		cost_basis_by_material=cost_basis_by_mat,
		include_remnants=include_remnants,
	)


def validate_selected_sources(
	cutting_job: Any,
	selected_rows: Sequence[Mapping[str, Any]],
	*,
	backend: StockBackend,
	include_remnants: bool = True,
	posting_date: Any = None,
	posting_time: Any = None,
	exclude_plan_name: str | None = None,
) -> tuple[list[StockCandidate], list[str], list[str]]:
	"""Validate explicitly selected physical sheet/remnant rows against live ERPNext stock.

	Returns ``(validated_candidates, errors, warnings)``.
	"""
	job_name, company = require_saved_draft_job(cutting_job)
	_ = exclude_plan_name
	currency = backend.get_company_currency(company)
	p_date_iso, p_time_str, _p_dt = get_stock_snapshot_datetime(posting_date or backend.today(), posting_time)
	today_date = _parse_date(p_date_iso) or datetime.date.today()
	commitments = backend.get_existing_commitments(exclude_cutting_job=job_name, company=company)
	conflict_map = _group_conflicts(commitments=commitments, backend=backend)

	errors: list[str] = []
	warnings: list[str] = []
	validated: list[StockCandidate] = []
	seen_batches: set[tuple[str, str, str]] = set()

	for idx, row in enumerate(selected_rows, start=1):
		item_code = str(row.get("item_code") or "").strip()
		warehouse = str(row.get("warehouse") or "").strip()
		batch_no = str(row.get("batch_no") or "").strip()
		req_qty_raw = row.get("qty_consumed") if row.get("qty_consumed") not in (None, "") else row.get("qty", 1)
		if not item_code or not warehouse or not batch_no:
			errors.append(f"Source row {idx}: item_code, warehouse, and batch_no are all required.")
			continue
		dedup_key = (item_code, warehouse, batch_no)
		if dedup_key in seen_batches:
			errors.append(
				f"Source row {idx}: duplicate physical sheet selection ({item_code} / {warehouse} / {batch_no})."
			)
			continue
		seen_batches.add(dedup_key)

		wh_company = backend.get_warehouse_company(warehouse)
		if not wh_company:
			errors.append(f"Source row {idx}: warehouse {warehouse} does not exist.")
			continue
		if wh_company != company:
			errors.append(
				f"Source row {idx}: warehouse {warehouse} belongs to company {wh_company}, not {company}."
			)
			continue
		if not backend.has_warehouse_permission(warehouse):
			errors.append(f"Source row {idx}: permission denied for warehouse {warehouse}.")
			continue
		if not backend.has_item_permission(item_code):
			errors.append(f"Source row {idx}: permission denied for item {item_code}.")
			continue

		item_info = backend.get_item_info(item_code)
		if not item_info:
			errors.append(f"Source row {idx}: item {item_code} does not exist.")
			continue
		if int(item_info.get("disabled") or 0):
			errors.append(f"Source row {idx}: item {item_code} is disabled.")
			continue
		if not int(item_info.get("is_stock_item") or 0):
			errors.append(f"Source row {idx}: item {item_code} is not a stock item.")
			continue
		if not int(item_info.get("has_batch_no") or 0):
			errors.append(f"Source row {idx}: item {item_code} must have batch tracking enabled.")
			continue

		role = str(row.get("source_role") or item_info.get("gf_glass_item_role") or "").strip()
		item_role = str(item_info.get("gf_glass_item_role") or "").strip()
		if role not in SOURCE_ROLES or (item_role and role != item_role):
			errors.append(
				f"Source row {idx}: item {item_code} role {item_role!r} is incompatible with {role!r}."
			)
			continue
		if role == "Remnant" and not include_remnants:
			errors.append(
				f"Source row {idx}: Remnant {item_code} / {batch_no} cannot be used while Include Remnants is disabled."
			)
			continue

		batch_info = backend.get_batch_info(batch_no)
		if not batch_info:
			errors.append(f"Source row {idx}: batch {batch_no} does not exist.")
			continue
		if int(batch_info.get("disabled") or 0):
			errors.append(f"Source row {idx}: batch {batch_no} is disabled.")
			continue
		if str(batch_info.get("item") or "") != item_code:
			errors.append(
				f"Source row {idx}: batch {batch_no} belongs to item {batch_info.get('item')}, not {item_code}."
			)
			continue
		exp_date = _parse_date(batch_info.get("expiry_date"))
		if exp_date and exp_date < today_date:
			errors.append(f"Source row {idx}: batch {batch_no} expired on {exp_date.isoformat()}.")
			continue

		is_whole, req_qty = _is_whole_positive(req_qty_raw)
		if not is_whole:
			errors.append(
				f"Source row {idx}: requested sheet count ({req_qty_raw!r}) must be a positive whole number."
			)
			continue

		phys_qty = backend.get_batch_qty(
			item_code=item_code,
			warehouse=warehouse,
			batch_no=batch_no,
			posting_date=p_date_iso,
			posting_time=p_time_str,
		)
		if phys_qty <= 0:
			errors.append(
				f"Source row {idx}: batch {batch_no} has no physical stock in warehouse {warehouse}."
			)
			continue
		phys_whole, phys_int = _is_whole_positive(phys_qty)
		if not phys_whole:
			errors.append(
				f"Source row {idx}: batch {batch_no} has fractional physical stock ({phys_qty:g}); "
				"whole-sheet count required."
			)
			continue

		firm_qty, adv_qty, conflicts = conflict_map.get(dedup_key, (0.0, 0.0, []))
		avail_qty = max(0.0, round(phys_int - firm_qty, 6))
		if req_qty > avail_qty + 1e-6:
			conflict_desc = ", ".join(f"{c.reference_label} ({c.qty_committed:g})" for c in conflicts if c.conflict_level == "firm")
			suffix = f" Competing firm allocations: {conflict_desc}." if conflict_desc else ""
			errors.append(
				f"Source row {idx}: requested {req_qty} sheet(s) of {item_code}/{batch_no}, "
				f"but only {avail_qty:g} available ({phys_int} physical - {firm_qty:g} committed).{suffix}"
			)
			continue

		if adv_qty > 0:
			warnings.append(
				f"Source row {idx}: {item_code}/{batch_no} has advisory draft conflict ({adv_qty:g} sheet(s))."
			)

		dim_len, dim_wid, dim_src, dim_err = _resolve_sheet_dimensions(
			item_info=item_info, batch_info=batch_info, source_role=role
		)
		if dim_err:
			errors.append(f"Source row {idx}: {dim_err}")
			continue

		mat, mat_err = _resolve_material_spec(item_info)
		if mat_err or mat is None:
			errors.append(f"Source row {idx}: {mat_err}")
			continue

		stock_uom = str(item_info.get("stock_uom") or "Nos")
		valuation = _resolve_valuation(
			backend=backend,
			item_code=item_code,
			warehouse=warehouse,
			batch_no=batch_no,
			company=company,
			currency=currency,
			stock_uom=stock_uom,
			posting_date=p_date_iso,
			posting_time=p_time_str,
		)
		validated.append(
			StockCandidate(
				candidate_id=f"{item_code}::{warehouse}::{batch_no}",
				item_code=item_code,
				warehouse=warehouse,
				batch_no=batch_no,
				source_type=role,
				material=mat,
				length_mm=dim_len,
				width_mm=dim_wid,
				physical_qty=float(req_qty),
				available_qty=float(avail_qty),
				committed_firm_qty=firm_qty,
				committed_advisory_qty=adv_qty,
				expiry_date=exp_date.isoformat() if exp_date else "",
				uom=stock_uom,
				stock_uom=stock_uom,
				conversion_factor=1.0,
				dimension_source=dim_src,
				conflicts=conflicts,
				valuation=valuation,
				selected=True,
				eligible=True,
			)
		)

	_sort_candidates_fifo_expiry(validated)
	return validated, errors, warnings


def build_authoritative_inputs(
	cutting_job: Any,
	selected_rows: Sequence[Mapping[str, Any]],
	*,
	backend: StockBackend,
	constraints: CuttingConstraints,
	provider: str,
	request_id: str | None = None,
	total_time_budget_sec: float | None = None,
	posting_date: Any = None,
	posting_time: Any = None,
) -> tuple[list[OptimizationInput], list[str], list[str]]:
	"""Build authoritative material-grouped OptimizationInputs from persisted draft job + live stock.

	Enforces:
	- Saved unposted draft job
	- Verified physical sheets/remnants with unique ``sheet_instance_uid``
	- Deterministic piece unit IDs preserving customer, rotation, coating, operations
	- Consistent group cost basis (real comparable valuation OR area objective for entire group)
	- Single shared request time budget partitioned across independent material groups
	"""
	job_name, company = require_saved_draft_job(cutting_job)
	validated_sources, errors, warnings = validate_selected_sources(
		cutting_job,
		selected_rows,
		backend=backend,
		include_remnants=constraints.include_remnants,
		posting_date=posting_date,
		posting_time=posting_time,
	)
	if errors:
		return [], errors, warnings

	# Build PieceInputs strictly from persisted job.pieces (never client-submitted demand).
	pieces: list[PieceInput] = []
	for idx, row in enumerate(_get(cutting_job, "pieces") or [], start=1):
		raw_item = str(_get(row, "raw_sheet_item") or "").strip()
		final_item = str(_get(row, "final_item") or "").strip()
		cut_wip_item = str(_get(row, "cut_wip_item") or "").strip()
		length_mm = _to_float(_get(row, "length_mm"))
		width_mm = _to_float(_get(row, "width_mm"))
		qty_raw = _get(row, "qty_assigned")
		if qty_raw in (None, "", 0, 0.0):
			qty_raw = _get(row, "qty_required")
		is_whole, qty_int = _is_whole_positive(qty_raw)
		if not is_whole:
			errors.append(f"Piece row {idx}: quantity ({qty_raw!r}) must be a positive whole number.")
			continue
		if length_mm <= 0 or width_mm <= 0:
			errors.append(f"Piece row {idx}: length_mm and width_mm must be greater than zero.")
			continue

		ref_item = raw_item or final_item
		item_info = backend.get_item_info(ref_item) if ref_item else None
		base_info: dict[str, Any] = dict(item_info or {})
		if ref_item and not base_info.get("item_code"):
			base_info["item_code"] = ref_item
		if _get(row, "glass_type"):
			base_info["gf_base_glass_type"] = _get(row, "glass_type")
		if _to_float(_get(row, "thickness_mm")) > 0:
			base_info["gf_thickness_mm"] = _to_float(_get(row, "thickness_mm"))
		if _get(row, "color_or_tint"):
			base_info["gf_color_or_tint"] = _get(row, "color_or_tint")
		if _get(row, "coating"):
			base_info["gf_coating"] = _get(row, "coating")

		mat, mat_err = _resolve_material_spec(base_info)
		if mat_err or mat is None:
			errors.append(f"Piece row {idx}: {mat_err}")
			continue

		piece_id = f"P{idx}"
		row_ref = str(_get(row, "name") or f"PIECE-ROW-{idx:03d}")
		so = str(_get(row, "sales_order") or "")
		soi = str(_get(row, "sales_order_item") or "")
		spec = str(_get(row, "glass_specification") or "")
		grain = str(_get(row, "grain_or_coating_direction") or "").strip()
		allow_rot_raw = _get(row, "allow_rotation")
		if grain:
			allow_rot: bool | None = False
		elif allow_rot_raw in (None, ""):
			allow_rot = None
		else:
			allow_rot = bool(int(allow_rot_raw)) if str(allow_rot_raw).isdigit() else str(allow_rot_raw).lower() in ("true", "yes", "1")

		unit_ids = expand_piece_unit_ids(
			piece_id=piece_id,
			piece_row_ref=row_ref,
			sales_order=so,
			sales_order_item=soi,
			glass_specification=spec,
			qty=qty_int,
		)
		pieces.append(
			PieceInput(
				piece_id=piece_id,
				width_mm=length_mm,
				height_mm=width_mm,
				qty=qty_int,
				material=mat,
				allow_rotation=allow_rot,
				cutting_job_row_ref=row_ref,
				sales_order=so,
				sales_order_item=soi,
				glass_specification=spec,
				item_code=final_item or cut_wip_item,
				cut_wip_item=cut_wip_item,
				label=final_item or piece_id,
				processing_flags=str(_get(row, "processing_flags") or ""),
				customer=str(_get(row, "customer") or ""),
				customer_name=str(_get(row, "customer_name") or ""),
				grain_or_coating_direction=grain,
				technical_summary=str(_get(row, "technical_summary") or ""),
				operations_summary=str(_get(row, "operations_summary") or _get(row, "processing_flags") or ""),
				deterministic_unit_ids=unit_ids,
			)
		)

	if errors:
		return [], errors, warnings
	if not pieces:
		return [], ["Cutting Job has no eligible piece rows."], warnings

	# Group candidates by material_key to resolve consistent cost basis per group.
	cand_by_mat: dict[str, list[StockCandidate]] = {}
	for cand in validated_sources:
		cand_by_mat.setdefault(cand.material.material_key, []).append(cand)
	basis_by_mat: dict[str, tuple[str, str]] = {
		mkey: determine_group_cost_basis(group)
		for mkey, group in cand_by_mat.items()
	}

	# Build SheetInputs with deterministic unique sheet_id & physical sheet_instance_uid.
	sheets: list[SheetInput] = []
	for idx, cand in enumerate(validated_sources, start=1):
		basis, _ = basis_by_mat[cand.material.material_key]
		val = cand.valuation
		mat_cost = float(val.rate_per_sheet) if (basis == "valuation" and val and val.rate_per_sheet is not None) else None
		uid = f"{cand.item_code}|{cand.warehouse}|{cand.batch_no}|F{cand.fifo_rank:03d}"
		sheets.append(
			SheetInput(
				sheet_id=f"SHEET-{idx:03d}",
				item_code=cand.item_code,
				material=cand.material,
				width_mm=cand.length_mm,
				height_mm=cand.width_mm,
				available_qty=int(cand.physical_qty),
				source_type=cand.source_type,
				warehouse=cand.warehouse,
				batch_no=cand.batch_no,
				source_row_ref=cand.candidate_id,
				material_cost=mat_cost,
				sheet_instance_uid=uid,
				expiry_date=cand.expiry_date,
				fifo_rank=cand.fifo_rank,
				uom=cand.uom,
				stock_uom=cand.stock_uom,
				conversion_factor=cand.conversion_factor,
				valuation_rate=val.rate_per_sheet if val else None,
				valuation_currency=val.currency if val else "",
				valuation_source=val.source if val else "missing",
				valuation_is_estimate=bool(val.is_estimate) if val else False,
				cost_basis=basis,
			)
		)

	try:
		raw_groups = build_optimization_inputs(
			job_reference=job_name,
			company=company,
			provider=provider,
			sheets=sheets,
			pieces=pieces,
			constraints=constraints,
			request_id=request_id,
			metadata={"source": "OPT-2 stock_selector", "axis_mapping": "length_mm->width_mm(X), width_mm->height_mm(Y)"},
		)
	except OptimizationInputError as exc:
		return [], [str(exc)], warnings

	# Apply shared request time budget + explicit cost basis / remnant preference metadata per group.
	budget = float(total_time_budget_sec if total_time_budget_sec is not None else constraints.time_limit_sec)
	group_budgets = allocate_group_time_budgets(raw_groups, budget)
	final_groups: list[OptimizationInput] = []
	for grp, g_budget in zip(raw_groups, group_budgets, strict=True):
		mkey = grp.material.material_key
		basis, basis_notes = basis_by_mat.get(mkey, ("area", "No compatible sheets selected for material group."))
		if constraints.prefer_existing_remnants:
			rem_mode = "valuation_tie_break" if basis == "valuation" else "area_tie_break"
			rem_weight = 0.0001 if basis == "valuation" else 0.9999
		else:
			rem_mode = "none"
			rem_weight = None
		g_constraints = CuttingConstraints(
			kerf_mm=grp.constraints.kerf_mm,
			edge_trim_mm=grp.constraints.edge_trim_mm,
			guillotine_stages=grp.constraints.guillotine_stages,
			allow_rotation=grp.constraints.allow_rotation,
			min_remnant_width_mm=grp.constraints.min_remnant_width_mm,
			min_remnant_height_mm=grp.constraints.min_remnant_height_mm,
			min_remnant_area_m2=grp.constraints.min_remnant_area_m2,
			time_limit_sec=g_budget,
			prefer_existing_remnants=grp.constraints.prefer_existing_remnants,
			first_cut_orientation=grp.constraints.first_cut_orientation,
			cut_type=grp.constraints.cut_type,
			include_remnants=grp.constraints.include_remnants,
		)
		fp = compute_input_fingerprint(
			job_reference=grp.job_reference,
			company=grp.company,
			material=grp.material,
			sheets=grp.sheets,
			pieces=grp.pieces,
			constraints=g_constraints,
		)
		final_groups.append(
			OptimizationInput(
				request_id=grp.request_id,
				job_reference=grp.job_reference,
				company=grp.company,
				provider=grp.provider,
				material=grp.material,
				sheets=grp.sheets,
				pieces=grp.pieces,
				constraints=g_constraints,
				input_fingerprint=fp,
				group_index=grp.group_index,
				metadata={**grp.metadata, "total_request_time_budget_sec": budget},
				cost_basis=basis,
				cost_basis_notes=basis_notes,
				remnant_preference_mode=rem_mode,
				remnant_preference_weight=rem_weight,
			)
		)

	return final_groups, errors, warnings

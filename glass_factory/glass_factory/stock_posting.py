"""Manual Stock Entry builders for Phase 0 glass processing."""

from __future__ import annotations

import frappe
from erpnext.stock.utils import get_incoming_rate
from frappe.utils import cint, flt, nowdate, nowtime

from glass_factory.glass_factory.batch_utils import (
	batch_row_fields,
	ensure_output_batch,
	ensure_remnant_batch,
)
from glass_factory.glass_factory.cutting_area import (
	compute_cutting_job_area_balance,
	is_missing_qty,
	round_stock_area_m2,
	stock_row_effective_qty,
)
from glass_factory.glass_factory.cutting_execution import (
	INVENTORY_PRODUCING_REMNANT_STATUSES,
	assert_execution_confirmed_for_posting,
	is_whole_mm,
)
from glass_factory.glass_factory.glass_stock_entry_types import (
	GLASS_CUTTING_REPACK_STOCK_ENTRY_TYPE,
	GLASS_PROCESSING_REPACK_STOCK_ENTRY_TYPE,
)
from glass_factory.glass_factory.item_resolver import (
	ensure_remnant_item,
	get_scrap_item,
	item_role,
)
from glass_factory.glass_factory.processing_cost import (
	compute_processing_job_line_costs,
	missing_operation_cost_rates,
	validate_processing_cost_expense_account,
)
from glass_factory.glass_factory.settings_validation import (
	assert_operating_company,
	get_operating_company,
	get_validated_stock_settings,
)
from glass_factory.glass_factory.spec_production import stock_entry_trace_fields
from glass_factory.glass_factory.stock_valuation import (
	PROCESSING_COST_FIELD,
	allocate_cutting_rates,
	finished_rows,
	item_area_m2,
	split_value,
)


def build_cutting_repack(cutting_job):
	"""Build Repack #1: Raw Sheet/Remnant -> Cut WIP + Remnant + Scrap.

	When an imported GlassOptimizer result is present, the consumed sheet
	quantities, remnant outputs and scrap are driven by that result instead of
	the manually-entered source sheet fields.
	"""
	_validate_cutting_job(cutting_job)
	exec_gate = assert_execution_confirmed_for_posting(cutting_job)
	exec_mode = exec_gate["mode"]
	exec_reconciled = exec_gate["reconciled"]
	settings = _settings()
	company = _company_from_job(cutting_job)

	use_optimization = _optimization_active(cutting_job)
	used_qty_by_sheet_id: dict[str, float] = {}
	if use_optimization:
		used_qty_by_sheet_id = {
			row.sheet_id: flt(row.used_qty)
			for row in cutting_job.get("optimization_used_sheets") or []
		}
		_validate_optimization_sheets(cutting_job, used_qty_by_sheet_id)

	se = frappe.new_doc("Stock Entry")
	se.stock_entry_type = GLASS_CUTTING_REPACK_STOCK_ENTRY_TYPE
	se.purpose = "Repack"
	se.company = company
	se.posting_date = nowdate()
	se.posting_time = nowtime()
	se.gf_cutting_job = cutting_job.name
	se.gf_glass_stock_flow = "Raw to Cut WIP"
	se.gf_created_by_glass_factory = 1

	for idx, source in enumerate(cutting_job.get("source_sheets") or [], start=1):
		qty = flt(source.get("qty_consumed") or source.get("qty") or 1)
		if use_optimization:
			qty = used_qty_by_sheet_id.get(_sheet_id(idx), qty)
		if qty <= 0:
			continue
		role = source.get("source_role") or item_role(source.item_code)
		if role not in ("Raw Sheet", "Remnant"):
			frappe.throw(f"Source sheet row {source.idx}: Item must be Raw Sheet or Remnant.")
		row_data = {
			"item_code": source.item_code,
			"gf_cutting_job": cutting_job.name,
			"s_warehouse": source.warehouse or settings.raw_warehouse,
			"qty": qty,
			"transfer_qty": qty,
			"uom": _stock_uom(source.item_code),
			"stock_uom": _stock_uom(source.item_code),
			"conversion_factor": 1,
			"gf_source_item_role": role,
		}
		row_data.update(batch_row_fields(source.item_code, source.get("batch_no")))
		se.append("items", row_data)

	for piece in cutting_job.get("pieces") or []:
		raw_cut = piece.get("qty_cut")
		if exec_mode == "confirmed":
			# OPT-2.5: NEVER fall back to planned/assigned/required for confirmed actual output.
			qty = 0.0 if is_missing_qty(raw_cut) else flt(raw_cut)
		elif not is_missing_qty(raw_cut):
			# Preserve explicit zero even on legacy rows.
			qty = flt(raw_cut)
		else:
			qty = flt(piece.get("qty_required") or piece.get("qty") or 0)
		if qty <= 0:
			continue
		if not piece.get("cut_wip_item"):
			frappe.throw(f"Piece row {piece.idx}: Cut WIP Item is required.")
		if item_role(piece.cut_wip_item) != "Cut WIP":
			frappe.throw(f"Piece row {piece.idx}: Output item must be Cut WIP.")
		batch_no = ensure_output_batch(
			piece.cut_wip_item,
			cutting_job.name,
			"Cut WIP",
			piece.get("length_mm"),
			piece.get("width_mm"),
			row_key=_cut_wip_batch_key(piece),
			cutting_job=cutting_job.name,
		)
		row_data = {
			"item_code": piece.cut_wip_item,
			"gf_cutting_job": cutting_job.name,
			"t_warehouse": piece.get("target_warehouse") or settings.cut_wip_warehouse,
			"qty": qty,
			"transfer_qty": qty,
			"uom": _stock_uom(piece.cut_wip_item),
			"stock_uom": _stock_uom(piece.cut_wip_item),
			"conversion_factor": 1,
			"is_finished_item": 1,
			"gf_source_item_role": "Cut WIP",
		}
		row_data.update(stock_entry_trace_fields(piece))
		row_data.update(batch_row_fields(piece.cut_wip_item, batch_no))
		se.append("items", row_data)

	if exec_mode == "confirmed":
		_append_confirmed_execution_outputs(se, cutting_job, settings, exec_reconciled)
	elif use_optimization:
		_append_optimization_outputs(se, cutting_job, settings)
	else:
		for source in cutting_job.get("source_sheets") or []:
			if flt(source.get("remnant_qty")) > 0:
				remnant_item = source.get("remnant_item") or ensure_remnant_item(source.item_code, source.remnant_length_mm, source.remnant_width_mm)
				_append_remnant_row(
					se,
					cutting_job.name,
					remnant_item,
					settings.remnants_warehouse,
					flt(source.remnant_qty),
					flt(source.remnant_length_mm),
					flt(source.remnant_width_mm),
					row_key=f"SRC{source.idx}",
				)
			if flt(source.get("scrap_qty")) > 0:
				scrap_item = get_scrap_item()
				scrap_precision = cint(frappe.get_precision("Stock Entry Detail", "qty")) or 3
				rounded_scrap_qty = round_stock_area_m2(flt(source.scrap_qty), scrap_precision)
				if rounded_scrap_qty > 0:
					se.append("items", {
						"item_code": scrap_item,
						"gf_cutting_job": cutting_job.name,
						"t_warehouse": settings.scrap_warehouse,
						"qty": rounded_scrap_qty,
						"transfer_qty": rounded_scrap_qty,
						"uom": _stock_uom(scrap_item),
						"stock_uom": _stock_uom(scrap_item),
						"conversion_factor": 1,
						"is_finished_item": 1,
						"gf_source_item_role": "Scrap",
					})

	if not se.items:
		frappe.throw("Cutting stock movement has no rows to post.")

	scrap_item_code = get_scrap_item()
	non_scrap_finished = [
		r
		for r in se.items
		if r.get("t_warehouse")
		and not r.get("s_warehouse")
		and r.get("gf_source_item_role") != "Scrap"
		and r.get("item_code") != scrap_item_code
	]
	if exec_mode == "confirmed" and not non_scrap_finished:
		frappe.throw(
			"Total material loss (Scenario B): zero accepted pieces and zero usable remnants exist. "
			"Zero-valued Glass Scrap cannot absorb raw sheet valuation. The confirmed physical loss "
			"is preserved on the Cutting Job; post this loss only through a finance-approved "
			"total-loss accounting workflow."
		)

	# Persist authoritative 6-decimal scrap reconciliation on the Cutting Job.
	posted_scrap_total = flt(
		sum(
			stock_row_effective_qty(r)
			for r in se.items
			if r.t_warehouse and (r.get("gf_source_item_role") == "Scrap" or r.item_code == scrap_item_code)
		),
		6,
	)
	cj_meta = getattr(cutting_job, "meta", None)
	if cutting_job.get("name") and cj_meta and cj_meta.has_field("posted_scrap_area_m2"):
		bal = compute_cutting_job_area_balance(cutting_job, posted_scrap_area_m2=posted_scrap_total)
		updates = {
			"posted_scrap_area_m2": posted_scrap_total,
			"area_reconciliation_diff_m2": bal["area_reconciliation_diff_m2"],
		}
		if exec_mode != "confirmed":
			updates.update(
				{
					"total_raw_area_m2": bal["total_raw_area_m2"],
					"total_produced_area_m2": bal["total_produced_area_m2"],
					"total_remnant_area_m2": bal["total_remnant_area_m2"],
					"calculated_waste_area_m2": bal["calculated_waste_area_m2"],
				}
			)
		cutting_job.db_set(updates, update_modified=False)

	se.set("additional_costs", [])
	_allocate_cutting_repack_rates(se, cutting_job)
	return se


def _append_remnant_row(
	se,
	cutting_job_name: str,
	remnant_item: str,
	warehouse: str,
	qty: float,
	length_mm: float,
	width_mm: float,
	*,
	row_key: str,
) -> None:
	batch_no = ensure_remnant_batch(
		remnant_item,
		cutting_job_name,
		length_mm,
		width_mm,
		row_key=row_key,
	)
	row_data = {
		"item_code": remnant_item,
		"gf_cutting_job": cutting_job_name,
		"t_warehouse": warehouse,
		"qty": qty,
		"transfer_qty": qty,
		"uom": _stock_uom(remnant_item),
		"stock_uom": _stock_uom(remnant_item),
		"conversion_factor": 1,
		"is_finished_item": 1,
		"gf_source_item_role": "Remnant",
	}
	row_data.update(batch_row_fields(remnant_item, batch_no))
	se.append("items", row_data)


def _sheet_id(idx: int) -> str:
	"""Build the SHEET-00n identifier used by the GlassOptimizer export."""
	return f"SHEET-{idx:03d}"


def _optimization_active(cutting_job) -> bool:
	"""True when an imported optimization result should drive Repack #1."""
	return bool(
		cutting_job.get("optimization_status") == "Imported"
		and cutting_job.get("optimization_used_sheets")
	)


def _validate_optimization_sheets(cutting_job, used_qty_by_sheet_id: dict[str, float]) -> None:
	source_count = len(cutting_job.get("source_sheets") or [])
	expected_ids = {_sheet_id(i) for i in range(1, source_count + 1)}
	unknown = set(used_qty_by_sheet_id) - expected_ids
	if unknown:
		frappe.throw(
			f"Optimization result references sheet IDs {sorted(unknown)} that do not match the "
			f"current {source_count} source sheet row(s). Re-export and re-import the optimization."
		)


def _append_confirmed_execution_outputs(se, cutting_job, settings, reconciled: dict) -> None:
	"""Emit remnant and scrap rows exclusively from confirmed actual execution results.

	Never falls back to ``optimization_remnants`` or ``source_sheets.remnant_qty``.
	"""
	sheet_item_by_ref: dict[str, str] = {}
	for idx, source in enumerate(cutting_job.get("source_sheets") or [], start=1):
		sheet_item_by_ref[_sheet_id(idx)] = source.item_code

	seen_batch_keys: set[str] = set()
	for idx, remnant in enumerate(cutting_job.get("actual_remnants") or [], start=1):
		status = str(remnant.get("recovery_status") or "").strip()
		if status not in INVENTORY_PRODUCING_REMNANT_STATUSES:
			continue
		raw_qty = remnant.get("qty")
		qty = 0.0 if is_missing_qty(raw_qty) else flt(raw_qty)
		if qty <= 0:
			continue
		length_mm = flt(remnant.get("length_mm"))
		width_mm = flt(remnant.get("width_mm"))
		if length_mm <= 0 or width_mm <= 0 or not is_whole_mm(length_mm) or not is_whole_mm(width_mm):
			frappe.throw(
				f"Actual remnant row {idx}: integer positive dimensions (mm) are required for inventory creation."
			)
		s_ref = str(remnant.get("source_sheet_ref") or "").strip()
		base_item = remnant.get("source_item_code") or sheet_item_by_ref.get(s_ref)
		if not base_item:
			frappe.throw(f"Actual remnant row {idx}: unknown source sheet reference {s_ref!r}.")

		row_key = (
			remnant.get("name")
			or remnant.get("planned_remnant_ref")
			or f"{s_ref}-{int(length_mm)}x{int(width_mm)}-{idx}"
		)
		row_key_str = str(row_key).replace(":", "-")
		if row_key_str in seen_batch_keys:
			frappe.throw(f"Actual remnant row {idx}: duplicate physical remnant key {row_key_str!r}.")
		seen_batch_keys.add(row_key_str)

		remnant_item = ensure_remnant_item(base_item, length_mm, width_mm)
		_append_remnant_row(
			se,
			cutting_job.name,
			remnant_item,
			settings.remnants_warehouse,
			qty,
			length_mm,
			width_mm,
			row_key=row_key_str,
		)

	total_waste_m2 = flt(reconciled.get("total_irrecoverable_waste_m2"))
	if total_waste_m2 > 0:
		scrap_item = get_scrap_item()
		scrap_precision = cint(frappe.get_precision("Stock Entry Detail", "qty")) or 3
		rounded_scrap_qty = round_stock_area_m2(total_waste_m2, scrap_precision)
		if rounded_scrap_qty > 0:
			se.append("items", {
				"item_code": scrap_item,
				"gf_cutting_job": cutting_job.name,
				"t_warehouse": settings.scrap_warehouse,
				"qty": rounded_scrap_qty,
				"transfer_qty": rounded_scrap_qty,
				"uom": _stock_uom(scrap_item),
				"stock_uom": _stock_uom(scrap_item),
				"conversion_factor": 1,
				"is_finished_item": 1,
				"gf_source_item_role": "Scrap",
			})


def _append_optimization_outputs(se, cutting_job, settings) -> None:
	"""Append remnant and scrap rows from the imported optimization result."""
	sheet_item_by_id: dict[str, str] = {}
	for idx, source in enumerate(cutting_job.get("source_sheets") or [], start=1):
		sheet_item_by_id[_sheet_id(idx)] = source.item_code

	for remnant in cutting_job.get("optimization_remnants") or []:
		qty = flt(remnant.get("qty"))
		if qty <= 0:
			continue
		base_item = sheet_item_by_id.get(remnant.get("source_sheet_id"))
		if not base_item:
			frappe.throw(
				f"Optimization remnant references unknown sheet {remnant.get('source_sheet_id')!r}."
			)
		remnant_item = ensure_remnant_item(
			base_item, flt(remnant.get("length_mm")), flt(remnant.get("width_mm"))
		)
		_append_remnant_row(
			se,
			cutting_job.name,
			remnant_item,
			settings.remnants_warehouse,
			qty,
			flt(remnant.get("length_mm")),
			flt(remnant.get("width_mm")),
			row_key=remnant.get("name") or f"{remnant.get('source_sheet_id')}-{int(remnant.get('length_mm') or 0)}x{int(remnant.get('width_mm') or 0)}",
		)

	waste_area_m2 = flt(cutting_job.get("optimization_waste_area_m2"))
	if waste_area_m2 > 0:
		scrap_item = get_scrap_item()
		scrap_precision = cint(frappe.get_precision("Stock Entry Detail", "qty")) or 3
		rounded_scrap_qty = round_stock_area_m2(waste_area_m2, scrap_precision)
		if rounded_scrap_qty > 0:
			se.append("items", {
				"item_code": scrap_item,
				"gf_cutting_job": cutting_job.name,
				"t_warehouse": settings.scrap_warehouse,
				"qty": rounded_scrap_qty,
				"transfer_qty": rounded_scrap_qty,
				"uom": _stock_uom(scrap_item),
				"stock_uom": _stock_uom(scrap_item),
				"conversion_factor": 1,
				"is_finished_item": 1,
				"gf_source_item_role": "Scrap",
			})


def build_processing_repack(processing_job):
	"""Build Repack #2: Cut WIP -> exact final Sales Order Item."""
	_validate_processing_job(processing_job)
	settings = _settings()
	company = _company_from_processing_job(processing_job)

	se = frappe.new_doc("Stock Entry")
	se.stock_entry_type = GLASS_PROCESSING_REPACK_STOCK_ENTRY_TYPE
	se.purpose = "Repack"
	se.company = company
	se.posting_date = nowdate()
	se.posting_time = nowtime()
	se.gf_processing_job = processing_job.name
	se.gf_cutting_job = processing_job.get("cutting_job")
	se.gf_glass_stock_flow = "Cut WIP to Final"
	se.gf_created_by_glass_factory = 1

	for row in processing_job.get("inputs") or []:
		qty = flt(row.get("qty") or 0)
		if qty <= 0:
			continue
		if item_role(row.cut_wip_item) != "Cut WIP":
			frappe.throw(f"Input row {row.idx}: source must be Cut WIP.")
		batch_no = ensure_output_batch(
			row.cut_wip_item,
			_cutting_job_batch_namespace(processing_job),
			"Cut WIP",
			row.get("length_mm"),
			row.get("width_mm"),
			row_key=_cut_wip_batch_key(row),
			cutting_job=processing_job.get("cutting_job"),
		)
		row_data = {
			"item_code": row.cut_wip_item,
			"gf_cutting_job": processing_job.get("cutting_job"),
			"s_warehouse": row.get("warehouse") or settings.cut_wip_warehouse,
			"qty": qty,
			"transfer_qty": qty,
			"uom": _stock_uom(row.cut_wip_item),
			"stock_uom": _stock_uom(row.cut_wip_item),
			"conversion_factor": 1,
			"gf_source_item_role": "Cut WIP",
		}
		row_data.update(
			stock_entry_trace_fields(
				frappe._dict(
					sales_order=row.sales_order,
					sales_order_item=row.sales_order_item,
					glass_specification=row.get("glass_specification"),
					from_glass_specification=row.get("from_glass_specification"),
					technical_summary=row.get("technical_summary"),
				)
			)
		)
		row_data.update(batch_row_fields(row.cut_wip_item, batch_no))
		se.append("items", row_data)

	for row in processing_job.get("outputs") or []:
		qty = flt(row.get("qty") or 0)
		if qty <= 0:
			continue
		if item_role(row.final_item) != "Final":
			frappe.throw(f"Output row {row.idx}: target must be Final.")
		_so_item = frappe.db.get_value("Sales Order Item", row.sales_order_item, ["item_code", "gf_final_item"], as_dict=True)
		if _so_item and row.final_item != (_so_item.gf_final_item or _so_item.item_code):
			frappe.throw(f"Output row {row.idx}: final Item must match the Sales Order Item.")
		batch_no = ensure_output_batch(
			row.final_item,
			_final_batch_namespace(processing_job),
			"Final",
			row.get("length_mm"),
			row.get("width_mm"),
			row_key=_final_batch_key(row),
			cutting_job=processing_job.get("cutting_job"),
		)
		row_data = {
			"item_code": row.final_item,
			"gf_cutting_job": processing_job.get("cutting_job"),
			"t_warehouse": row.get("warehouse") or settings.final_goods_warehouse,
			"qty": qty,
			"transfer_qty": qty,
			"uom": _stock_uom(row.final_item),
			"stock_uom": _stock_uom(row.final_item),
			"conversion_factor": 1,
			"is_finished_item": 1,
			"gf_source_item_role": "Final",
		}
		row_data.update(
			stock_entry_trace_fields(
				frappe._dict(
					sales_order=row.sales_order,
					sales_order_item=row.sales_order_item,
					glass_specification=row.get("glass_specification"),
					from_glass_specification=row.get("from_glass_specification"),
					technical_summary=row.get("technical_summary"),
				)
			)
		)
		row_data.update(batch_row_fields(row.final_item, batch_no))
		override_rate = flt(row.get("basic_rate"))
		if override_rate > 0:
			row_data["set_basic_rate_manually"] = 1
			row_data["basic_rate"] = override_rate
		se.append("items", row_data)

	if not se.items:
		frappe.throw("Final stock movement has no rows to post.")

	_apply_processing_cost_capitalization(se, processing_job)
	return se


def _validate_cutting_job(cutting_job):
	if not cutting_job.get("source_sheets"):
		frappe.throw("Add at least one source sheet before creating the cutting stock movement.")
	if not cutting_job.get("pieces"):
		frappe.throw("Add at least one cutting piece before creating the cutting stock movement.")
	for source in cutting_job.get("source_sheets") or []:
		if source.get("item_code") and not source.get("batch_no"):
			frappe.throw(f"Source sheet row {source.idx}: Batch is required.")


def _validate_processing_job(processing_job):
	if not processing_job.get("inputs"):
		frappe.throw("Add at least one Cut WIP input before creating the final stock movement.")
	if not processing_job.get("outputs"):
		frappe.throw("Add at least one Final output before creating the final stock movement.")
	for operation in processing_job.get("operations") or []:
		if operation.get("status") != "Completed":
			frappe.throw("Complete all processing operations before creating the final stock movement.")


def _cut_wip_batch_key(row) -> str:
	return row.get("sales_order_item") or row.get("name") or f"ROW{row.get('idx') or 0}"


def _final_batch_key(row) -> str:
	return row.get("sales_order_item") or row.get("name") or f"ROW{row.get('idx') or 0}"


def _cutting_job_batch_namespace(processing_job) -> str:
	return processing_job.get("cutting_job") or processing_job.get("name") or "CUT-WIP"


def _final_batch_namespace(processing_job) -> str:
	return processing_job.get("name") or processing_job.get("cutting_job") or "FINAL"


def _settings():
	return get_validated_stock_settings()


def _company_from_job(cutting_job):
	so_companies: set[str] = set()
	for row in cutting_job.get("sales_orders") or []:
		if row.sales_order:
			company = frappe.db.get_value("Sales Order", row.sales_order, "company")
			if company:
				so_companies.add(company)
	if len(so_companies) > 1:
		frappe.throw(
			"Cutting Job links Sales Orders from multiple companies: " + ", ".join(sorted(so_companies)) + "."
		)
	job_company = cutting_job.get("company")
	if so_companies:
		so_company = next(iter(so_companies))
		if job_company and job_company != so_company:
			frappe.throw(
				f"Cutting Job company {job_company} does not match Sales Order company {so_company}."
			)
		return assert_operating_company(so_company, context=f"Cutting Job {cutting_job.name}")
	if job_company:
		return assert_operating_company(job_company, context=f"Cutting Job {cutting_job.name}")
	return _operating_company_or_throw()


def _company_from_processing_job(processing_job):
	so_companies: set[str] = set()
	for row in processing_job.get("outputs") or []:
		if row.sales_order:
			company = frappe.db.get_value("Sales Order", row.sales_order, "company")
			if company:
				so_companies.add(company)
	if len(so_companies) > 1:
		frappe.throw(
			"Glass Processing Job links Sales Orders from multiple companies: "
			+ ", ".join(sorted(so_companies))
			+ "."
		)
	job_company = processing_job.get("company")
	if so_companies:
		so_company = next(iter(so_companies))
		if job_company and job_company != so_company:
			frappe.throw(
				f"Glass Processing Job company {job_company} does not match Sales Order company {so_company}."
			)
		return assert_operating_company(so_company, context=f"Glass Processing Job {processing_job.name}")
	if job_company:
		return assert_operating_company(job_company, context=f"Glass Processing Job {processing_job.name}")
	return _operating_company_or_throw()


def _operating_company_or_throw() -> str:
	company = get_operating_company()
	if not company:
		frappe.throw("Glass Factory has no Operating Company. Set it in Glass Factory Settings.")
	return company


def _stock_uom(item_code):
	return frappe.db.get_value("Item", item_code, "stock_uom") or "Nos"


def _item_area_m2(item_code: str) -> float:
	return item_area_m2(item_code)


def _source_row_rate(se, row) -> float:
	args = frappe._dict(
		{
			"item_code": row.item_code,
			"warehouse": row.s_warehouse,
			"posting_date": se.posting_date,
			"posting_time": se.posting_time,
			"qty": -flt(row.transfer_qty),
			"voucher_type": se.doctype,
			"voucher_no": se.name,
			"company": se.company,
			"batch_no": row.get("batch_no"),
		}
	)
	rate = flt(get_incoming_rate(args, raise_error_if_no_rate=False))
	if rate > 0:
		return rate

	return flt(
		frappe.db.get_value(
			"Bin",
			{"item_code": row.item_code, "warehouse": row.s_warehouse},
			"valuation_rate",
		)
	)


def _sync_manual_row_amounts(se) -> None:
	"""ERPNext skips amount calculation for rows with set_basic_rate_manually."""
	for row in se.items:
		if not row.set_basic_rate_manually:
			continue
		row.basic_amount = flt(flt(row.transfer_qty) * flt(row.basic_rate), row.precision("basic_amount"))
		row.valuation_rate = flt(row.basic_rate)


def _total_source_cost(se) -> float:
	total_source_cost = 0.0
	for row in se.items:
		if not row.s_warehouse:
			continue
		rate = _source_row_rate(se, row)
		if rate <= 0:
			frappe.throw(
				f"Stock Entry row {row.idx}: valuation rate is missing for Item {row.item_code} "
				f"in warehouse {row.s_warehouse}. Receive stock or set valuation before posting this glass stock movement."
			)
		total_source_cost += flt(row.transfer_qty) * rate
	return total_source_cost


def _allocate_cutting_repack_rates(se, cutting_job) -> None:
	"""Give a newly built Repack #1 its first rates from the source stock ledger.

	``GlassStockEntryMixin`` repeats this from the consumed rows whenever ERPNext recalculates
	the entry, so the rates also follow a later Landed Cost Voucher on the source receipt.
	"""
	overrides = {
		piece.cut_wip_item: flt(piece.get("basic_rate"))
		for piece in cutting_job.get("pieces") or []
		if piece.cut_wip_item and flt(piece.get("basic_rate")) > 0
	}
	allocate_cutting_rates(se, _total_source_cost(se), overrides)
	_sync_manual_row_amounts(se)


def _glass_factory_settings():
	return frappe.get_single("Glass Factory Settings")


def _apply_processing_cost_capitalization(se, processing_job) -> None:
	"""Add Repack #2 additional costs when internal processing cost capitalization is enabled.

	The cost of the operations on a Sales Order row is recorded on that row's finished rows, so
	ERPNext adds it to those rows only instead of sharing one pool in proportion to material value.
	"""
	settings = _glass_factory_settings()
	se.set("additional_costs", [])

	if not cint(settings.get("capitalize_processing_costs")):
		return

	# A seeded cost rate of 0 must not be posted as a real zero. Say which operations are missing
	# before the stock entry exists, including when every missing rate would have added nothing.
	missing = missing_operation_cost_rates(processing_job, se.company)
	if missing:
		frappe.throw(
			"Processing cost capitalization is on, but these operations have no confirmed cost rate: "
			+ ", ".join(missing)
			+ ". A cost rate of 0 with Cost Rate Set unticked is the seeded default, not an intentional zero. "
			"Open Glass Factory Settings, enter the cost rate, and tick Cost Rate Set "
			"(tick it with 0 only when the operation really costs nothing). "
			"The stock movement was not posted.",
			title="Missing Operation Cost Rate",
		)

	line_costs = compute_processing_job_line_costs(processing_job, se.company)
	processing_cost = flt(sum(line_costs.values()), 2)
	if processing_cost <= 0:
		return

	expense_account = validate_processing_cost_expense_account(settings, processing_cost, company=se.company)
	company_currency = frappe.get_cached_value("Company", se.company, "default_currency") or "USD"

	rows_by_line: dict[str, list] = {}
	for row in finished_rows(se):
		rows_by_line.setdefault(row.get("gf_sales_order_item") or "", []).append(row)
	for line, cost in line_costs.items():
		rows = rows_by_line.get(line) or []
		if not rows:
			frappe.throw(
				f"Processing cost of {flt(cost, 2)} is recorded for Sales Order row {line}, "
				"but the final stock movement has no finished row for it."
			)
		shares = split_value(flt(cost, 2), rows, [flt(row.transfer_qty) for row in rows])
		for row, share in zip(rows, shares, strict=True):
			row.set(PROCESSING_COST_FIELD, share)

	se.append(
		"additional_costs",
		{
			"description": "Glass Factory processing cost",
			"expense_account": expense_account,
			"amount": processing_cost,
			"base_amount": processing_cost,
			"account_currency": company_currency,
			"exchange_rate": 1,
		},
	)


# Explicit stage names for the production costing model.
create_cutting_repack_stock_entry = build_cutting_repack
create_finished_goods_repack_stock_entry = build_processing_repack

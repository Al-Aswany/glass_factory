"""Real Frappe + MariaDB integration tests for OPT-2.5.2 dependency-ordered cancellation.

Runs ONLY against glass-factory-validation.local (never preprod/production).
Every test executes inside a savepoint and rolls back completely in tearDown.
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import frappe
from frappe.desk.form.save import savedocs
from frappe.utils import add_days, cint, flt, today

from glass_factory.glass_factory import manufacturing_cancellation as mc
from glass_factory.glass_factory.cutting_execution import (
	confirm_cutting_execution,
	get_sales_order_item_demand_summary,
	initialize_actual_execution,
)
from glass_factory.glass_factory.report.glass_production_progress_report.glass_production_progress_report import (
	build_progress_row,
	get_sales_order_item_stock_progress,
)


def _gl_snapshot_for_vouchers(voucher_nos: list[str]) -> dict[str, float]:
	"""Return net (debit - credit) per account across active GL Entries for the given vouchers."""
	if not voucher_nos:
		return {}
	rows = frappe.db.sql(
		"""
		SELECT account, SUM(debit - credit) AS net
		FROM `tabGL Entry`
		WHERE voucher_no IN %s AND is_cancelled = 0
		GROUP BY account
		""",
		(tuple(voucher_nos),),
		as_dict=True,
	)
	return {r["account"]: flt(r["net"], 2) for r in rows if abs(flt(r["net"], 2)) > 0.0}


def _sle_net_qty_for_vouchers(voucher_nos: list[str]) -> dict[tuple[str, str], float]:
	"""Return net actual_qty per (item_code, warehouse) across active SLE rows for the given vouchers."""
	if not voucher_nos:
		return {}
	rows = frappe.db.sql(
		"""
		SELECT item_code, warehouse, SUM(actual_qty) AS net_qty
		FROM `tabStock Ledger Entry`
		WHERE voucher_no IN %s AND is_cancelled = 0
		GROUP BY item_code, warehouse
		""",
		(tuple(voucher_nos),),
		as_dict=True,
	)
	return {(r["item_code"], r["warehouse"]): flt(r["net_qty"], 6) for r in rows if abs(flt(r["net_qty"], 6)) > 1e-6}


def _bin_snapshot(item_wh_pairs: list[tuple[str, str]]) -> dict[tuple[str, str], tuple[float, float]]:
	"""Return {(item_code, warehouse): (actual_qty, stock_value)} for the given pairs."""
	snap: dict[tuple[str, str], tuple[float, float]] = {}
	for item_code, wh in item_wh_pairs:
		if not item_code or not wh:
			continue
		row = frappe.db.get_value(
			"Bin",
			{"item_code": item_code, "warehouse": wh},
			["actual_qty", "stock_value"],
			as_dict=True,
		)
		snap[(item_code, wh)] = (
			flt(row["actual_qty"], 6) if row else 0.0,
			flt(row["stock_value"], 2) if row else 0.0,
		)
	return snap


def _sle_value_rows_for_voucher(voucher_no: str) -> list[dict]:
	return frappe.db.sql(
		"""
		SELECT item_code, warehouse, actual_qty, stock_value_difference
		FROM `tabStock Ledger Entry`
		WHERE voucher_no = %s AND is_cancelled = 0
		""",
		(voucher_no,),
		as_dict=True,
	)


def _assert_gl_balanced(test_case: unittest.TestCase, voucher_no: str) -> tuple[float, float]:
	row = frappe.db.sql(
		"""
		SELECT COALESCE(SUM(debit), 0) AS dr, COALESCE(SUM(credit), 0) AS cr
		FROM `tabGL Entry`
		WHERE voucher_no = %s AND is_cancelled = 0
		""",
		(voucher_no,),
		as_dict=True,
	)[0]
	dr = flt(row["dr"], 2)
	cr = flt(row["cr"], 2)
	test_case.assertAlmostEqual(dr, cr, places=2, msg=f"Unbalanced GL on {voucher_no}: DR={dr}, CR={cr}")
	return dr, cr


def _run_pending_reposts_if_any(voucher_nos: list[str]) -> None:
	if not voucher_nos:
		return
	rivs = frappe.get_all(
		"Repost Item Valuation",
		filters={"voucher_no": ["in", voucher_nos], "docstatus": 1, "status": ["in", ["Queued", "In Progress"]]},
		pluck="name",
	)
	if rivs:
		from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import repost

		for riv in rivs:
			repost(frappe.get_doc("Repost Item Valuation", riv))


class TestOPT25StagedCancellation(unittest.TestCase):
	"""Real Frappe/MariaDB tests for OPT251-LIVE-004 dependency-ordered cancellation."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if frappe.local.site == "preprod-eagel-glass.stratos-solutions.tech":
			raise RuntimeError("Refusing to run integration tests against active pre-production site.")
		if not frappe.conf.get("allow_tests"):
			raise RuntimeError("Site does not have allow_tests enabled.")
		frappe.flags.mute_emails = True
		frappe.set_user("Administrator")

	def setUp(self):
		self._sp = f"opt252_cancel_{frappe.generate_hash(length=8)}"
		frappe.db.savepoint(self._sp)
		frappe.set_user("Administrator")
		if frappe.db.exists("DocType", "Glass Factory Settings"):
			frappe.db.set_single_value("Glass Factory Settings", "enable_payment_controls", 0)
			frappe.db.set_single_value("Glass Factory Settings", "capitalize_processing_costs", 1)
		self.company = frappe.db.get_single_value("Glass Factory Settings", "company") or frappe.db.get_value("Company", {}, "name")
		self.currency = frappe.db.get_value("Company", self.company, "default_currency")
		self.raw_wh = frappe.db.get_single_value("Glass Factory Settings", "raw_warehouse")
		self.wip_wh = frappe.db.get_single_value("Glass Factory Settings", "cut_wip_warehouse")
		self.final_wh = frappe.db.get_single_value("Glass Factory Settings", "final_goods_warehouse")
		self.rem_wh = frappe.db.get_single_value("Glass Factory Settings", "remnants_warehouse")
		self.scrap_wh = frappe.db.get_single_value("Glass Factory Settings", "scrap_warehouse")
		self.settings_doc = frappe.get_doc("Glass Factory Settings")
		self._ensure_op_cost_rates()

	def tearDown(self):
		frappe.db.rollback(save_point=self._sp)
		frappe.set_user("Administrator")
		frappe.clear_cache(doctype="Sales Order Item")
		frappe.clear_cache(doctype="Sales Order")

	def _ensure_op_cost_rates(self):
		"""Ensure deterministic processing cost rates inside the savepoint for capitalization checks."""
		changed = False
		existing = {(r.operation, r.currency) for r in (self.settings_doc.get("operation_rates") or [])}
		for op, basis, cost_rate in (
			("Polish", "Per Edge Meter", 200.0),
			("Hole", "Per Unit", 500.0),
			("Special Hole", "Per Unit", 600.0),
			("Slot", "Per Unit", 400.0),
			("Special Slot", "Per Unit", 500.0),
			("Temper", "Per Square Meter", 1000.0),
			("Bevel", "Per Edge Meter", 250.0),
			("Sandblast", "Per Square Meter", 300.0),
			("Laminate", "Per Square Meter", 800.0),
		):
			if (op, self.currency) in existing:
				for row in self.settings_doc.get("operation_rates") or []:
					if row.operation == op and row.currency == self.currency:
						if flt(row.cost_rate) <= 0:
							row.cost_rate = cost_rate
							row.cost_rate_set = 1
							changed = True
						if not cint(row.get("enabled")):
							row.enabled = 1
							changed = True
			else:
				self.settings_doc.append(
					"operation_rates",
					{
						"operation": op,
						"currency": self.currency,
						"pricing_basis": basis,
						"selling_rate": cost_rate * 1.5,
						"cost_rate": cost_rate,
						"cost_rate_set": 1,
						"enabled": 1,
					},
				)
				changed = True
		if changed:
			self.settings_doc.save(ignore_permissions=True)

	def _ensure_raw_sheet_item(self, item_code: str, length_mm: float = 3201.0, width_mm: float = 2601.0) -> str:
		if not frappe.db.exists("Item", item_code):
			item = frappe.new_doc("Item")
			item.item_code = item_code
			item.item_name = item_code
			item.item_group = frappe.db.get_single_value("Glass Factory Settings", "raw_item_group")
			item.stock_uom = "Nos"
			item.is_stock_item = 1
			item.has_batch_no = 1
			item.gf_glass_item_role = "Raw Sheet"
			item.gf_glass_type = "Clear"
			item.gf_thickness_mm = 8.0
			item.gf_length_mm = length_mm
			item.gf_width_mm = width_mm
			item.insert(ignore_permissions=True)
		return item_code

	def _create_so(
		self,
		*,
		qty_pieces: float = 4.0,
		prefer_simple_spec: bool = True,
		require_1200x800: bool = False,
		clone_so: str | None = None,
	):
		if clone_so:
			orig = frappe.get_doc("Sales Order", clone_so)
		else:
			dims_sql = "AND soi.gf_length_mm = 1200 AND soi.gf_width_mm = 800" if require_1200x800 else ""
			filter_sql = "AND soi.gf_final_item LIKE '%%-POL'" if prefer_simple_spec else ""
			sample_soi = frappe.db.sql(
				f"""
				SELECT soi.parent
				FROM `tabSales Order Item` soi
				INNER JOIN `tabSales Order` so ON so.name = soi.parent
				WHERE so.docstatus = 1 AND soi.gf_is_glass_item = 1 AND soi.gf_raw_sheet_item IS NOT NULL
				  AND soi.gf_raw_sheet_item != '' AND soi.gf_cut_wip_item IS NOT NULL
				  AND so.company = %s {dims_sql} {filter_sql}
				ORDER BY so.creation DESC
				LIMIT 1
				""",
				(self.company,),
				as_dict=True,
			)
			if not sample_soi:
				sample_soi = frappe.db.sql(
					f"""
					SELECT soi.parent
					FROM `tabSales Order Item` soi
					INNER JOIN `tabSales Order` so ON so.name = soi.parent
					WHERE so.docstatus = 1 AND soi.gf_is_glass_item = 1 AND soi.gf_raw_sheet_item IS NOT NULL
					  AND soi.gf_raw_sheet_item != '' AND soi.gf_cut_wip_item IS NOT NULL
					  AND so.company = %s {dims_sql}
					ORDER BY so.creation DESC
					LIMIT 1
					""",
					(self.company,),
					as_dict=True,
				)
			self.assertTrue(sample_soi, "Expected at least one submitted glass Sales Order fixture in validation DB")
			orig = frappe.get_doc("Sales Order", sample_soi[0]["parent"])

		so = frappe.copy_doc(orig, ignore_no_copy=True)
		so.docstatus = 0
		so.delivery_date = add_days(today(), 7)
		item_row = so.items[0]
		so.items = [item_row]
		item_row.docstatus = 0
		item_row.delivery_date = add_days(today(), 7)
		cf = float(item_row.conversion_factor or 1.0)
		item_row.qty = round(qty_pieces / cf, 6) if cf else qty_pieces
		item_row.stock_qty = qty_pieces
		item_row.rate = float(item_row.rate or 10000.0)
		item_row.gf_cutting_job = None
		item_row.gf_processing_job = None
		item_row.gf_cut_qty = 0.0
		item_row.gf_processed_qty = 0.0
		item_row.gf_delivered_qty = 0.0
		item_row.prevdoc_docname = None
		item_row.quotation_item = None
		so.insert(ignore_permissions=True)
		so.submit()
		return so, so.items[0]

	def _receive_raw_batch(self, raw_item: str, qty: float = 2.0, rate: float = 83258.01) -> str:
		batch = frappe.new_doc("Batch")
		batch.item = raw_item
		batch.batch_id = f"GF-OPT252-{frappe.generate_hash(length=8)}"
		batch.insert(ignore_permissions=True)

		se = frappe.new_doc("Stock Entry")
		se.company = self.company
		se.stock_entry_type = "Material Receipt"
		se.purpose = "Material Receipt"
		se.append(
			"items",
			{
				"item_code": raw_item,
				"t_warehouse": self.raw_wh,
				"qty": qty,
				"basic_rate": rate,
				"batch_no": batch.name,
				"use_serial_batch_fields": 1,
			},
		)
		se.insert(ignore_permissions=True)
		se.submit()
		return batch.name

	def _make_full_opt2_plan(self, cj, *, raw_item: str, batch_no: str, remnants: list[tuple[float, float]]):
		"""Attach a deterministic OPT-2 plan matching the exact 3201x2601 layout."""
		rem_list = []
		rem_area_total = 0.0
		for i, (rl, rw) in enumerate(remnants, start=1):
			ra = round((rl * rw) / 1_000_000.0, 6)
			rem_area_total += ra
			rem_list.append(
				{
					"rect_id": f"REM-{i}",
					"sheet_instance_id": "S1",
					"source_sheet_id": "SHEET-001",
					"width_mm": rl,
					"height_mm": rw,
					"area_m2": ra,
					"classification": "reusable_remnant",
					"reusable": True,
				}
			)
		piece = cj.pieces[0]
		piece_qty = int(flt(piece.qty_assigned))
		piece_area = round(((flt(piece.length_mm) * flt(piece.width_mm)) / 1_000_000.0) * piece_qty, 6)
		raw_area = round((3201.0 * 2601.0) / 1_000_000.0, 6)
		kerf_area = round(raw_area - piece_area - rem_area_total, 6)
		payload = {
			"groups": [
				{
					"input": {
						"sheets": [
							{
								"sheet_id": "SHEET-001",
								"item_code": raw_item,
								"width_mm": 3201.0,
								"height_mm": 2601.0,
								"available_qty": 1,
								"source_type": "Raw Sheet",
								"warehouse": self.raw_wh,
								"batch_no": batch_no,
							}
						],
						"constraints": {"min_remnant_width_mm": 100, "min_remnant_height_mm": 100, "min_remnant_area_m2": 0.1},
					},
					"result": {
						"status": "valid_complete",
						"used_sheets": [
							{
								"sheet_instance_id": "S1",
								"sheet_instance_uid": "SHEET-001#1",
								"source_sheet_id": "SHEET-001",
								"item_code": raw_item,
								"warehouse": self.raw_wh,
								"batch_no": batch_no,
								"original_width_mm": 3201.0,
								"original_height_mm": 2601.0,
								"original_area_m2": raw_area,
								"used_piece_area_m2": piece_area,
								"reusable_remnant_area_m2": round(rem_area_total, 6),
								"kerf_loss_area_m2": max(0.0, kerf_area),
								"trim_loss_area_m2": 0.0,
								"other_unusable_area_m2": 0.0,
								"scrap_area_m2": 0.0,
							}
						],
						"placements": [
							{
								"placement_id": f"PL-{idx}",
								"piece_id": f"P-{idx}",
								"unit_index": idx,
								"cutting_job_row_ref": piece.name,
								"sales_order_item": piece.sales_order_item,
								"sheet_instance_id": "S1",
								"source_sheet_id": "SHEET-001",
							}
							for idx in range(1, piece_qty + 1)
						],
						"remaining_rectangles": rem_list,
					},
				}
			]
		}
		plan = frappe.new_doc("Glass Cutting Plan")
		plan.cutting_job = cj.name
		plan.company = self.company
		plan.revision_number = 1
		plan.plan_status = "Applied"
		plan.provider = "PackingSolver"
		plan.is_valid = 1
		plan.is_complete = 1
		plan.shop_floor_ready = 1
		from glass_factory.glass_factory.optimization.lifecycle import (
			compute_job_demand_fingerprint,
			deserialize_plan_groups,
		)

		inputs, _results = deserialize_plan_groups(payload)
		sources = [
			{
				"item_code": s.item_code,
				"warehouse": s.warehouse,
				"batch_no": s.batch_no,
				"source_role": s.source_type,
				"qty_consumed": s.available_qty,
			}
			for inp in inputs
			for s in inp.sheets
		]
		real_fp = compute_job_demand_fingerprint(
			cj,
			selected_sources=sources,
			provider=str(cj.get("optimization_provider") or ""),
			constraints=inputs[0].constraints if inputs else None,
		)
		plan.plan_payload_json = json.dumps(payload)
		plan.plan_digest = f"d-{frappe.generate_hash(length=8)}"
		plan.input_fingerprint = real_fp
		plan.append(
			"allocations",
			{
				"item_code": raw_item,
				"warehouse": self.raw_wh,
				"batch_no": batch_no,
				"qty": 1.0,
				"is_active": 1,
			},
		)
		plan.flags.gf_opt2_server_write = True
		plan.insert(ignore_permissions=True)

		cj.db_set(
			{
				"applied_cutting_plan": plan.name,
				"active_cutting_plan": plan.name,
				"cutting_plan_status": "Applied",
				"optimization_status": "Imported",
				"optimization_waste_area_m2": max(0.0, kerf_area),
			},
			update_modified=False,
		)
		return plan

	def _build_full_chain(
		self,
		*,
		qty_ordered: float = 4.0,
		qty_process: float = 2.0,
		use_opt2_remnants: list[tuple[float, float]] | None = None,
		clone_so: str | None = None,
	):
		so, so_item = self._create_so(
			qty_pieces=qty_ordered,
			require_1200x800=(use_opt2_remnants is not None),
			clone_so=clone_so,
		)
		raw_item = so_item.gf_raw_sheet_item
		length_mm, width_mm = 3201.0, 2601.0
		if use_opt2_remnants is not None:
			raw_item = self._ensure_raw_sheet_item("GLS-CLEAR-8MM-3201X2601", 3201.0, 2601.0)
		else:
			meta = frappe.db.get_value("Item", raw_item, ["gf_length_mm", "gf_width_mm"], as_dict=True) or {}
			length_mm = flt(meta.get("gf_length_mm")) or 3000.0
			width_mm = flt(meta.get("gf_width_mm")) or 2000.0
		batch_no = self._receive_raw_batch(raw_item, qty=2.0, rate=83258.01)

		cj = frappe.new_doc("Cutting Job")
		cj.company = self.company
		cj.status = "Planned"
		cj.append("sales_orders", {"sales_order": so.name, "customer": so.customer, "delivery_date": so.delivery_date})
		cj.append(
			"pieces",
			{
				"sales_order": so.name,
				"sales_order_item": so_item.name,
				"glass_specification": so_item.gf_glass_specification,
				"raw_sheet_item": raw_item,
				"cut_wip_item": so_item.gf_cut_wip_item,
				"final_item": so_item.gf_final_item or so_item.item_code,
				"length_mm": 1200.0 if use_opt2_remnants is not None else (so_item.gf_length_mm or 1200.0),
				"width_mm": 800.0 if use_opt2_remnants is not None else (so_item.gf_width_mm or 800.0),
				"qty_required": qty_ordered,
				"qty_assigned": qty_ordered,
				"qty_planned": qty_ordered,
			},
		)
		cj.append(
			"source_sheets",
			{
				"item_code": raw_item,
				"source_role": "Raw Sheet",
				"warehouse": self.raw_wh,
				"batch_no": batch_no,
				"length_mm": length_mm,
				"width_mm": width_mm,
				"qty_consumed": 1.0,
			},
		)
		cj.insert(ignore_permissions=True)

		plan = None
		if use_opt2_remnants is not None:
			plan = self._make_full_opt2_plan(cj, raw_item=raw_item, batch_no=batch_no, remnants=use_opt2_remnants)

		initialize_actual_execution(cj.name, use_planned_as_actual=1)
		confirm_cutting_execution(cj.name)
		cj = frappe.get_doc("Cutting Job", cj.name)
		savedocs(frappe.as_json(cj.as_dict()), "Submit")
		cj = frappe.get_doc("Cutting Job", cj.name)
		res1 = cj.create_repack_stock_entry()
		se1_draft = frappe.get_doc("Stock Entry", res1["stock_entry"])
		baseline_pairs = [
			(r.item_code, r.s_warehouse or r.t_warehouse)
			for r in se1_draft.items
			if r.item_code and (r.s_warehouse or r.t_warehouse)
		]
		baseline_pairs.append((so_item.gf_final_item or so_item.item_code, self.final_wh))
		baseline_bins = _bin_snapshot(list(dict.fromkeys(baseline_pairs)))
		cj.submit_repack_stock_entry()
		se1 = frappe.get_doc("Stock Entry", res1["stock_entry"])
		cj.reload()

		pj = None
		se2 = None
		if qty_process > 0:
			pj = self._create_processing_job(cj, so, so_item, qty=qty_process)
			pj.submit()
			for op in pj.operations:
				pj.run_action(f"start_operation::{op.name}")
				pj.run_action(f"complete_operation::{op.name}")
			pj.reload()
			res2 = pj.create_repack_stock_entry()
			pj.submit_repack_stock_entry()
			se2 = frappe.get_doc("Stock Entry", res2["stock_entry"])
			pj.reload()
			cj.reload()

		return {
			"so": so,
			"so_item": so_item,
			"raw_item": raw_item,
			"batch_no": batch_no,
			"cj": cj,
			"plan": plan,
			"se1": se1,
			"pj": pj,
			"se2": se2,
			"baseline_bins": baseline_bins,
		}

	def _create_processing_job(self, cj, so, so_item, *, qty: float):
		piece_length = flt(cj.pieces[0].length_mm) if cj.get("pieces") else (flt(so_item.gf_length_mm) or 1200.0)
		piece_width = flt(cj.pieces[0].width_mm) if cj.get("pieces") else (flt(so_item.gf_width_mm) or 800.0)
		pj = frappe.new_doc("Glass Processing Job")
		pj.company = self.company
		pj.cutting_job = cj.name
		pj.status = "Ready for Processing"
		pj.append(
			"inputs",
			{
				"sales_order": so.name,
				"sales_order_item": so_item.name,
				"cut_wip_item": so_item.gf_cut_wip_item,
				"warehouse": self.wip_wh,
				"length_mm": piece_length,
				"width_mm": piece_width,
				"qty": qty,
			},
		)
		pj.append(
			"outputs",
			{
				"sales_order": so.name,
				"sales_order_item": so_item.name,
				"final_item": so_item.gf_final_item or so_item.item_code,
				"warehouse": self.final_wh,
				"qty": qty,
			},
		)
		pj.append(
			"operations",
			{
				"operation": "POL",
				"operation_label": "Polishing",
				"sales_order": so.name,
				"sales_order_item": so_item.name,
				"qty": qty,
				"operation_count": 1,
				"status": "Pending",
			},
		)
		pj.insert(ignore_permissions=True)
		return pj

	def _progress_snapshot(self, so_item):
		spec_name = so_item.gf_glass_specification
		spec = frappe.db.get_value("Glass Product Specification", spec_name, ["name", "customer", "company"], as_dict=True)
		so_row = frappe.db.sql(
			"""
			SELECT soi.name, soi.parent AS sales_order, soi.qty, soi.stock_qty,
			       soi.gf_cut_qty, soi.gf_processed_qty, soi.gf_delivered_qty,
			       soi.gf_cutting_job, soi.gf_processing_job, so.customer, so.company
			FROM `tabSales Order Item` soi
			INNER JOIN `tabSales Order` so ON so.name = soi.parent
			WHERE soi.name = %s
			""",
			(so_item.name,),
			as_dict=True,
		)[0]
		ds = get_sales_order_item_demand_summary([so_item.name])[so_item.name]
		ss = get_sales_order_item_stock_progress([so_item.name])[so_item.name]
		return build_progress_row(spec, so_row, {}, demand_summary=ds, stock_summary=ss), ds, ss

	# ------------------------------------------------------------------
	# 6.1 Link discovery tests
	# ------------------------------------------------------------------

	def test_link_discovery_excludes_upstream_and_preserves_ordinary_stock_entries(self):
		chain = self._build_full_chain(qty_ordered=4.0, qty_process=2.0, use_opt2_remnants=[(1575, 2403), (3181, 175)])
		so, cj, se1, pj, se2 = chain["so"], chain["cj"], chain["se1"], chain["pj"], chain["se2"]

		# Confirm hooks override is active
		overrides = frappe.get_hooks("override_whitelisted_methods")
		self.assertIn("frappe.desk.form.linked_with.get_submitted_linked_docs", overrides)
		self.assertIn("frappe.desk.form.linked_with.cancel_all_linked_docs", overrides)

		# Repack #2: zero upstream docs discovered for Desk Cancel
		res_se2 = mc.get_submitted_linked_docs("Stock Entry", se2.name, ["Serial and Batch Bundle"])
		self.assertEqual(res_se2["docs"], [], f"Expected no cancel-all blockers on Repack #2, got {res_se2['docs']}")

		# Processing Job, Repack #1, Cutting Job exclude Sales Order and upstream docs
		res_pj = mc.get_submitted_linked_docs("Glass Processing Job", pj.name)
		self.assertEqual(res_pj["docs"], [])
		res_se1 = mc.get_submitted_linked_docs("Stock Entry", se1.name, ["Serial and Batch Bundle"])
		self.assertEqual(res_se1["docs"], [])
		res_cj = mc.get_submitted_linked_docs("Cutting Job", cj.name)
		self.assertEqual(res_cj["docs"], [])

		# Unsafe bulk cancel naming Sales Order or upstream doc MUST be rejected
		with self.assertRaisesRegex(frappe.ValidationError, "Bulk cancellation"):
			mc.cancel_all_linked_docs(
				docs=[{"doctype": "Sales Order", "name": so.name, "docstatus": 1}],
				root_doctype="Stock Entry",
				root_name=se2.name,
			)
		with self.assertRaisesRegex(frappe.ValidationError, "Bulk cancellation"):
			mc.cancel_all_linked_docs(
				docs=[{"doctype": "Stock Entry", "name": se1.name, "docstatus": 1}],
				root_doctype="Stock Entry",
				root_name=se2.name,
			)

		# Ordinary unrelated ERPNext Stock Entry keeps standard linked-document discovery
		transit_wh = frappe.db.get_value(
			"Warehouse",
			{"company": self.company, "warehouse_type": "Transit"},
			"name",
		)
		self.assertTrue(transit_wh, f"Expected a Transit warehouse for {self.company}")
		plain_batch = self._receive_raw_batch(chain["raw_item"], qty=1.0, rate=10000.0)
		plain_se1 = frappe.new_doc("Stock Entry")
		plain_se1.company = self.company
		plain_se1.stock_entry_type = "Material Transfer"
		plain_se1.purpose = "Material Transfer"
		plain_se1.add_to_transit = 1
		plain_se1.append(
			"items",
			{
				"item_code": chain["raw_item"],
				"s_warehouse": self.raw_wh,
				"t_warehouse": transit_wh,
				"qty": 1.0,
				"batch_no": plain_batch,
				"use_serial_batch_fields": 1,
			},
		)
		plain_se1.insert(ignore_permissions=True)
		plain_se1.submit()
		plain_se2 = frappe.new_doc("Stock Entry")
		plain_se2.company = self.company
		plain_se2.stock_entry_type = "Material Transfer"
		plain_se2.purpose = "Material Transfer"
		plain_se2.outgoing_stock_entry = plain_se1.name
		plain_se2.append(
			"items",
			{
				"item_code": chain["raw_item"],
				"s_warehouse": transit_wh,
				"t_warehouse": self.raw_wh,
				"qty": 1.0,
				"batch_no": plain_batch,
				"use_serial_batch_fields": 1,
			},
		)
		plain_se2.insert(ignore_permissions=True)
		plain_se2.submit()
		self.assertIsNone(mc.glass_manufacturing_cancel_ignore_doctypes("Stock Entry", plain_se1.name))
		plain_links = mc.get_submitted_linked_docs("Stock Entry", plain_se1.name, ["Serial and Batch Bundle"])
		self.assertTrue(
			any(d["doctype"] == "Stock Entry" and d["name"] == plain_se2.name for d in plain_links["docs"]),
			f"Expected ordinary Stock Entry downstream link preserved, got {plain_links}",
		)

	# ------------------------------------------------------------------
	# 6.2 & 7 Full golden-path reversal + full SLE/GL reconciliation
	# ------------------------------------------------------------------

	def test_full_golden_path_staged_reversal_and_ledger_reconciliation(self):
		chain = self._build_full_chain(qty_ordered=4.0, qty_process=2.0, use_opt2_remnants=[(1575, 2403), (3181, 175)])
		so, so_item, cj, plan, se1, pj, se2 = (
			chain["so"], chain["so_item"], chain["cj"], chain["plan"], chain["se1"], chain["pj"], chain["se2"]
		)
		vouchers = [se1.name, se2.name]
		baseline_bins = chain["baseline_bins"]
		_assert_gl_balanced(self, se1.name)
		_assert_gl_balanced(self, se2.name)

		# Verify SLE value reconciliation for Repack #1 (net = 0.00, scrap value = 0.00) and Repack #2
		se1_sles = _sle_value_rows_for_voucher(se1.name)
		self.assertAlmostEqual(sum(flt(r["stock_value_difference"]) for r in se1_sles), 0.0, places=2)
		scrap_item = frappe.db.get_single_value("Glass Factory Settings", "scrap_item")
		for r in se1_sles:
			if r["item_code"] == scrap_item and r["warehouse"] == self.scrap_wh:
				self.assertAlmostEqual(flt(r["stock_value_difference"]), 0.0, places=2)
		raw_sle_val = sum(flt(r["stock_value_difference"]) for r in se1_sles if r["item_code"] == chain["raw_item"])
		wip_sle_val = sum(flt(r["stock_value_difference"]) for r in se1_sles if r["warehouse"] == self.wip_wh)
		rem_sle_val = sum(flt(r["stock_value_difference"]) for r in se1_sles if r["warehouse"] == self.rem_wh)
		self.assertLess(raw_sle_val, 0.0)
		self.assertGreater(wip_sle_val, 0.0)
		self.assertGreater(rem_sle_val, 0.0)
		self.assertAlmostEqual(raw_sle_val + wip_sle_val + rem_sle_val, 0.0, places=2)

		se2_sles = _sle_value_rows_for_voucher(se2.name)
		se2_wip_val = sum(flt(r["stock_value_difference"]) for r in se2_sles if r["warehouse"] == self.wip_wh)
		se2_fin_val = sum(flt(r["stock_value_difference"]) for r in se2_sles if r["warehouse"] == self.final_wh)
		self.assertLess(se2_wip_val, 0.0)
		self.assertGreater(se2_fin_val, 0.0)
		self.assertAlmostEqual(
			se2_wip_val + se2_fin_val,
			flt(se2.total_additional_costs, 2),
			places=2,
		)
		self.assertGreater(flt(se2.total_additional_costs), 0.0)
		se1_gl_before = _gl_snapshot_for_vouchers([se1.name])

		# Verify initial posted state
		r, ds, ss = self._progress_snapshot(so_item)
		self.assertEqual(r["qty_accepted"], 4.0)
		self.assertEqual(r["qty_posted_cut_wip"], 4.0)
		self.assertEqual(r["qty_processed"], 2.0)
		self.assertEqual(r["qty_ready_for_processing"], 2.0)
		self.assertEqual(r["current_stage"], "Partially Processed")
		self.assertEqual(flt(cj.posted_scrap_area_m2, 6), 0.144)
		self.assertEqual(flt(cj.area_reconciliation_diff_m2, 6), 0.000401)

		# Step 1: Cancel Repack #2 independently
		res = mc.cancel_glass_manufacturing_document("Stock Entry", se2.name, reason="UAT reversal step 1")
		self.assertTrue(res["ok"])
		_run_pending_reposts_if_any(vouchers)
		se2.reload(); pj.reload(); se1.reload(); cj.reload(); so.reload()
		self.assertEqual((se2.docstatus, pj.docstatus, se1.docstatus, cj.docstatus, so.docstatus), (2, 1, 1, 1, 1))
		self.assertEqual(pj.status, "Processing In Progress")
		self.assertEqual(flt(frappe.db.get_value("Sales Order Item", so_item.name, "gf_processed_qty")), 0.0)
		r, _ds, ss = self._progress_snapshot(so_item)
		self.assertEqual(r["qty_posted_cut_wip"], 4.0)
		self.assertEqual(r["qty_processed"], 0.0)
		self.assertEqual(r["qty_ready_for_processing"], 2.0)
		self.assertEqual(r["current_stage"], "Processing Pending")
		self.assertTrue(
			frappe.db.count("Comment", {"reference_doctype": "Stock Entry", "reference_name": se2.name, "content": ["like", "%UAT reversal step 1%"]}) >= 1
		)
		# Repack #2 SLE & GL fully reversed; Repack #1 SLE & GL remain intact and balanced
		self.assertEqual(_sle_net_qty_for_vouchers([se2.name]), {})
		self.assertEqual(_gl_snapshot_for_vouchers([se2.name]), {})
		_assert_gl_balanced(self, se1.name)
		self.assertEqual(_gl_snapshot_for_vouchers([se1.name]), se1_gl_before)
		self.assertAlmostEqual(
			sum(flt(row["stock_value_difference"]) for row in _sle_value_rows_for_voucher(se1.name)),
			0.0,
			places=2,
		)

		# Step 2: Cancel Processing Job independently
		mc.cancel_glass_manufacturing_document("Glass Processing Job", pj.name, reason="UAT reversal step 2")
		pj.reload(); se1.reload(); cj.reload(); so.reload()
		self.assertEqual((pj.docstatus, pj.status, se1.docstatus, cj.docstatus, so.docstatus), (2, "Cancelled", 1, 1, 1))
		self.assertIsNone(cj.linked_processing_job)
		self.assertEqual(cj.status, "Cut Stock Posted")
		self.assertIsNone(frappe.db.get_value("Stock Entry", se1.name, "gf_processing_job"))
		r, _ds, _ss = self._progress_snapshot(so_item)
		self.assertEqual((r["qty_posted_cut_wip"], r["qty_ready_for_processing"], r["current_stage"]), (4.0, 4.0, "Cut WIP"))

		# Step 3: Cancel Repack #1 independently
		mc.cancel_glass_manufacturing_document("Stock Entry", se1.name, reason="UAT reversal step 3")
		_run_pending_reposts_if_any(vouchers)
		se1.reload(); cj.reload(); so.reload()
		self.assertEqual((se1.docstatus, cj.docstatus, so.docstatus), (2, 1, 1))
		self.assertEqual(cj.status, "Ready for Cutting")
		self.assertEqual(flt(cj.posted_scrap_area_m2, 6), 0.0)
		self.assertEqual(flt(cj.area_reconciliation_diff_m2, 6), 0.0)
		self.assertEqual(flt(cj.calculated_waste_area_m2, 6), 0.144401)
		self.assertEqual(flt(frappe.db.get_value("Sales Order Item", so_item.name, "gf_cut_qty")), 0.0)
		r, _ds, _ss = self._progress_snapshot(so_item)
		self.assertEqual((r["qty_accepted"], r["qty_awaiting_repack"], r["qty_posted_cut_wip"], r["qty_ready_for_processing"]), (4.0, 4.0, 0.0, 0.0))
		self.assertEqual(r["current_stage"], "Cutting Submitted — Awaiting Repack")

		# Step 4: Cancel Cutting Job independently
		mc.cancel_glass_manufacturing_document("Cutting Job", cj.name, reason="UAT reversal step 4")
		cj.reload(); so.reload()
		self.assertEqual((cj.docstatus, cj.status, so.docstatus), (2, "Cancelled", 1))
		self.assertIsNone(frappe.db.get_value("Sales Order Item", so_item.name, "gf_cutting_job"))
		# OPT-2 plan allocations deactivated
		active_allocs = frappe.db.count("Glass Cutting Plan Allocation", {"parent": plan.name, "is_active": 1})
		self.assertEqual(active_allocs, 0)
		r, ds, _ss = self._progress_snapshot(so_item)
		self.assertEqual((ds["ordered_qty"], ds["total_accepted_qty"], ds["remaining_qty"]), (4.0, 0.0, 4.0))
		self.assertEqual((r["qty_posted_cut_wip"], r["qty_ready_for_processing"]), (0.0, 0.0))

		# Net SLE and GL effects of the entire manufacturing cycle MUST return to exact zero
		self.assertEqual(_sle_net_qty_for_vouchers(vouchers), {})
		self.assertEqual(_gl_snapshot_for_vouchers(vouchers), {})
		# Actual warehouse Bin qty & stock_value return to pre-Repack-#1 baseline
		after_bins = _bin_snapshot(list(baseline_bins.keys()))
		for key, (exp_qty, exp_val) in baseline_bins.items():
			got_qty, got_val = after_bins[key]
			self.assertAlmostEqual(got_qty, exp_qty, places=6, msg=f"Bin qty mismatch for {key}")
			self.assertAlmostEqual(got_val, exp_val, places=2, msg=f"Bin stock_value mismatch for {key}")

	# ------------------------------------------------------------------
	# 6.3 Wrong-order, empty draft, authorization, duplicate, rollback
	# ------------------------------------------------------------------

	def test_wrong_order_rejections_and_empty_legacy_draft_does_not_deadlock(self):
		chain = self._build_full_chain(qty_ordered=4.0, qty_process=2.0)
		cj, se1, pj, se2 = chain["cj"], chain["se1"], chain["pj"], chain["se2"]

		# Wrong order while full chain active
		with self.assertRaisesRegex(frappe.ValidationError, "Glass Processing Job|processing movement"):
			se1.reload(); se1.cancel()
		with self.assertRaisesRegex(frappe.ValidationError, "processing movement"):
			pj.reload(); pj.cancel()
		with self.assertRaisesRegex(frappe.ValidationError, "cutting movement"):
			cj.reload(); cj.cancel()

		# After cancelling Repack #2, Repack #1 is STILL blocked by submitted PJ
		se2.reload(); se2.cancel()
		with self.assertRaisesRegex(frappe.ValidationError, "Glass Processing Job"):
			se1.reload(); se1.cancel()
		with self.assertRaisesRegex(frappe.ValidationError, "cutting movement"):
			cj.reload(); cj.cancel()

		# Insert an empty legacy draft PJ directly in DB (bypassing new validation)
		empty_draft = frappe.new_doc("Glass Processing Job")
		empty_draft.company = self.company
		empty_draft.cutting_job = cj.name
		empty_draft.db_insert()
		self.assertTrue(mc.is_empty_legacy_processing_draft(empty_draft.name))

		# Cancel active PJ -> empty legacy draft MUST NOT deadlock cancelling Repack #1 or Cutting Job!
		pj.reload(); pj.cancel()
		se1.reload(); se1.cancel()
		cj.reload(); cj.cancel()
		self.assertEqual((se1.docstatus, cj.docstatus), (2, 2))
		# Empty legacy draft stays untouched (never auto-deleted)
		self.assertTrue(frappe.db.exists("Glass Processing Job", empty_draft.name))

	def test_unauthorized_duplicate_and_rollback_safety(self):
		chain = self._build_full_chain(qty_ordered=2.0, qty_process=1.0)
		se2 = chain["se2"]

		# Unauthorized user rejected cleanly
		frappe.set_user("gf-reader@validation.local")
		with self.assertRaises(frappe.PermissionError):
			mc.cancel_glass_manufacturing_document("Stock Entry", se2.name, reason="Unauthorized attempt")
		frappe.set_user("Administrator")
		se2.reload()
		self.assertEqual(se2.docstatus, 1)

		# Simulated mid-cancel sync failure rolls back cleanly leaving zero partial writes
		sp_inner = f"rollback_{frappe.generate_hash(length=6)}"
		frappe.db.savepoint(sp_inner)
		try:
			with patch("glass_factory.glass_factory.manufacturing_cancellation.record_cancellation_audit", side_effect=RuntimeError("boom")):
				with self.assertRaisesRegex(RuntimeError, "boom"):
					mc.cancel_glass_manufacturing_document("Stock Entry", se2.name, reason="Should roll back")
		finally:
			frappe.db.rollback(save_point=sp_inner)
		se2.reload()
		self.assertEqual(se2.docstatus, 1)
		self.assertEqual(frappe.db.get_value("Glass Processing Job", chain["pj"].name, "status"), "Final Stock Posted")

		# Duplicate cancellation rejected cleanly (stale second doc instance)
		stale_copy = frappe.get_doc("Stock Entry", se2.name)
		mc.cancel_glass_manufacturing_document("Stock Entry", se2.name, reason="First cancel")
		with self.assertRaisesRegex(frappe.ValidationError, "already cancelled"):
			mc.cancel_glass_manufacturing_document("Stock Entry", se2.name, reason="Duplicate cancel")
		with self.assertRaises(frappe.ValidationError):
			stale_copy.cancel()

	def test_downstream_delivery_and_consumed_remnant_block_cancellation(self):
		chain = self._build_full_chain(qty_ordered=2.0, qty_process=2.0, use_opt2_remnants=[(2403, 900)])
		so, so_item, cj, se1, pj, se2 = chain["so"], chain["so_item"], chain["cj"], chain["se1"], chain["pj"], chain["se2"]

		# 1. Downstream Delivery Note blocks Repack #2 cancel
		final_row = next(r for r in se2.items if r.t_warehouse and r.gf_source_item_role == "Final")
		final_batch = mc.received_batches_for_stock_entry(se2, roles=("Final",))[0]["batch_no"]
		dn = frappe.new_doc("Delivery Note")
		dn.company = self.company
		dn.customer = so.customer
		dn.currency = so.currency
		dn.conversion_rate = flt(so.conversion_rate) or 1.0
		dn.selling_price_list = so.selling_price_list
		dn.price_list_currency = so.price_list_currency or so.currency
		dn.plc_conversion_rate = flt(so.plc_conversion_rate) or 1.0
		cf = flt(so_item.conversion_factor or 1.0)
		dn.append(
			"items",
			{
				"item_code": final_row.item_code,
				"against_sales_order": so.name,
				"so_detail": so_item.name,
				"warehouse": self.final_wh,
				"qty": round(1.0 / cf, 6) if cf else 1.0,
				"stock_qty": 1.0,
				"conversion_factor": cf,
				"uom": so_item.uom,
				"stock_uom": so_item.stock_uom,
				"rate": flt(so_item.rate or 10000.0),
				"batch_no": final_batch,
				"use_serial_batch_fields": 1,
				"gf_cutting_job": cj.name,
				"gf_processing_job": pj.name,
			},
		)
		dn.insert(ignore_permissions=True)
		dn.submit()
		with self.assertRaisesRegex(frappe.ValidationError, "delivered|consumed|Cancel that"):
			se2.reload(); se2.cancel()
		dn.cancel()
		se2.reload(); se2.cancel()
		pj.reload(); pj.cancel()

		# 2. Consumed recovered remnant blocks Repack #1 cancel
		rem_info = mc.received_batches_for_stock_entry(se1, roles=("Remnant",))[0]
		se_rem_use = frappe.new_doc("Stock Entry")
		se_rem_use.company = self.company
		se_rem_use.stock_entry_type = "Material Issue"
		se_rem_use.purpose = "Material Issue"
		se_rem_use.append(
			"items",
			{
				"item_code": rem_info["item_code"],
				"s_warehouse": rem_info["warehouse"],
				"qty": 1.0,
				"batch_no": rem_info["batch_no"],
				"use_serial_batch_fields": 1,
			},
		)
		se_rem_use.insert(ignore_permissions=True)
		se_rem_use.submit()
		with self.assertRaisesRegex(frappe.ValidationError, "Remnant batch .* consumed"):
			se1.reload(); se1.cancel()
		se_rem_use.cancel()
		se1.reload(); se1.cancel()
		cj.reload(); cj.cancel()
		self.assertEqual((se1.docstatus, cj.docstatus, so.docstatus), (2, 2, 1))

	def test_multiple_processing_jobs_multiple_cutting_jobs_and_recreate_after_cancel(self):
		chain = self._build_full_chain(qty_ordered=4.0, qty_process=2.0)
		so, so_item, cj1, se1, pj1, se2_1 = chain["so"], chain["so_item"], chain["cj"], chain["se1"], chain["pj"], chain["se2"]

		# Second Processing Job consuming remaining 2 pieces on same Cutting Job
		pj2 = self._create_processing_job(cj1, so, so_item, qty=2.0)
		pj2.submit()
		for op in pj2.operations:
			pj2.run_action(f"start_operation::{op.name}")
			pj2.run_action(f"complete_operation::{op.name}")
		pj2.reload()
		res2_2 = pj2.create_repack_stock_entry()
		pj2.submit_repack_stock_entry()
		se2_2 = frappe.get_doc("Stock Entry", res2_2["stock_entry"])

		# Cancel PJ2 chain -> PJ1 remains intact, Repack #1 still blocked by PJ1
		se2_2.cancel()
		pj2.reload(); pj2.cancel()
		cj1.reload(); so.reload()
		# cj1 was built via manual helper (not start_processing), so linked_processing_job stays None when not set
		# Verify PJ1 is still submitted and its processed_qty=2 remains intact while Repack #1 stays blocked
		self.assertEqual(frappe.db.get_value("Glass Processing Job", pj1.name, "docstatus"), 1)
		self.assertEqual(flt(frappe.db.get_value("Sales Order Item", so_item.name, "gf_processed_qty")), 2.0)
		with self.assertRaisesRegex(frappe.ValidationError, pj1.name):
			se1.reload(); se1.cancel()

		# Also verify re-pointing when cj1.linked_processing_job WAS pointing at PJ2:
		cj1.db_set("linked_processing_job", pj2.name, update_modified=False)
		mc.release_processing_job_references_on_cancel(pj2)
		cj1.reload()
		self.assertEqual(cj1.linked_processing_job, pj1.name)

		# Cancel and recreate Repack #2 on PJ1 cleanly without duplicate movements
		se2_1.reload(); se2_1.cancel()
		pj1.reload()
		pj1.recover_cancelled_stock_movement()
		pj1.reload()
		self.assertIsNone(pj1.linked_stock_entry)
		res_new = pj1.create_repack_stock_entry()
		self.assertNotEqual(res_new["stock_entry"], se2_1.name)
		pj1.submit_repack_stock_entry()
		self.assertEqual(flt(frappe.db.get_value("Sales Order Item", so_item.name, "gf_processed_qty")), 2.0)

		# Shared specification across distinct Sales Order lines remains isolated
		so2, so2_item = self._create_so(qty_pieces=2.0, clone_so=so.name)
		self.assertEqual(so2_item.gf_glass_specification, so_item.gf_glass_specification)
		self.assertEqual(flt(so2_item.gf_processed_qty), 0.0)
		self.assertEqual(flt(frappe.db.get_value("Sales Order Item", so_item.name, "gf_processed_qty")), 2.0)

	def test_multiple_cutting_jobs_supporting_one_sales_order(self):
		so, so_item = self._create_so(qty_pieces=4.0, require_1200x800=True)
		raw_item = self._ensure_raw_sheet_item("GLS-CLEAR-8MM-3201X2601", 3201.0, 2601.0)
		batch_no = self._receive_raw_batch(raw_item, qty=2.0, rate=83258.01)

		def _make_cj(qty: float):
			cj = frappe.new_doc("Cutting Job")
			cj.company = self.company
			cj.status = "Planned"
			cj.append("sales_orders", {"sales_order": so.name, "customer": so.customer, "delivery_date": so.delivery_date})
			cj.append(
				"pieces",
				{
					"sales_order": so.name,
					"sales_order_item": so_item.name,
					"glass_specification": so_item.gf_glass_specification,
					"raw_sheet_item": raw_item,
					"cut_wip_item": so_item.gf_cut_wip_item,
					"final_item": so_item.gf_final_item or so_item.item_code,
					"length_mm": 1200.0,
					"width_mm": 800.0,
					"qty_required": qty,
					"qty_assigned": qty,
					"qty_planned": qty,
				},
			)
			cj.append(
				"source_sheets",
				{
					"item_code": raw_item,
					"source_role": "Raw Sheet",
					"warehouse": self.raw_wh,
					"batch_no": batch_no,
					"length_mm": 3201.0,
					"width_mm": 2601.0,
					"qty_consumed": 1.0,
				},
			)
			cj.insert(ignore_permissions=True)
			self._make_full_opt2_plan(cj, raw_item=raw_item, batch_no=batch_no, remnants=[(2403, 900)])
			initialize_actual_execution(cj.name, use_planned_as_actual=1)
			confirm_cutting_execution(cj.name)
			cj = frappe.get_doc("Cutting Job", cj.name)
			savedocs(frappe.as_json(cj.as_dict()), "Submit")
			cj = frappe.get_doc("Cutting Job", cj.name)
			res = cj.create_repack_stock_entry()
			cj.submit_repack_stock_entry()
			cj.reload()
			return cj, frappe.get_doc("Stock Entry", res["stock_entry"])

		cj1, se1 = _make_cj(2.0)
		cj2, se2 = _make_cj(2.0)

		self.assertEqual(flt(frappe.db.get_value("Sales Order Item", so_item.name, "gf_cut_qty")), 4.0)
		ds_full = get_sales_order_item_demand_summary([so_item.name])[so_item.name]
		self.assertEqual((ds_full["total_accepted_qty"], ds_full["remaining_qty"]), (4.0, 0.0))

		# Cancel CJ2's Repack #1 and then CJ2 -> CJ1 remains intact and SO Item re-points to CJ1
		mc.cancel_glass_manufacturing_document("Stock Entry", se2.name, reason="Cancel second CJ repack")
		mc.cancel_glass_manufacturing_document("Cutting Job", cj2.name, reason="Cancel second CJ")
		cj1.reload(); se1.reload(); cj2.reload(); se2.reload(); so.reload()
		self.assertEqual((cj1.docstatus, se1.docstatus, cj2.docstatus, se2.docstatus, so.docstatus), (1, 1, 2, 2, 1))
		self.assertEqual(flt(frappe.db.get_value("Sales Order Item", so_item.name, "gf_cut_qty")), 2.0)
		self.assertEqual(frappe.db.get_value("Sales Order Item", so_item.name, "gf_cutting_job"), cj1.name)
		ds_after = get_sales_order_item_demand_summary([so_item.name])[so_item.name]
		self.assertEqual((ds_after["total_accepted_qty"], ds_after["remaining_qty"]), (2.0, 2.0))

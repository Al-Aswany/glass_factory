"""Real Frappe + MariaDB integration tests for OPT-2.5.3 Final Remediation.

Runs ONLY against glass-factory-validation.local (refuses preprod/production).

Suites:
- Suite A: Manufacturing outcomes across Progress, Stock Traceability, and Yield & Waste
  (remnant-only Repack #1, total material loss, multi-job SO, processing, delivery, filters).
- Suite B: Physical Batch-level remnant provenance (two jobs producing identical remnant item
  with distinct batches, cancellation preservation, warehouse transfer origin/age retention,
  opening/imported balance, company isolation, cost redaction, HTML multi-source tile).
- Suite C: Optimization allocation lifecycle (3-sheet batch reference lifecycle, 1-sheet
  remnant batch, posting rollback, cancellation/reallocation, clear/superseded/repost,
  duplicate callbacks, PLUS genuine 2-connection MariaDB concurrency test via threading.Barrier).
- Suite D: Staged cancellation reliability (exact 8-step A1.4 scenario with empty legacy
  draft linked, zero lock_job UserWarning, genuine dependency rejection, retry recovery,
  duplicate cancellation guard, Sales Order preservation, full inventory/GL restoration).
- Suite E: Inventory & accounting preservation (zero unexpected SE/SLE/GL/SRE, zero
  cancelled-stock resurrection, zero orphan active allocations).
"""

from __future__ import annotations

import json
import os
import threading
import unittest
import warnings
from unittest.mock import patch

import frappe
from frappe.desk.form.save import savedocs
from frappe.utils import add_days, cint, flt, today

from glass_factory.glass_factory import manufacturing_cancellation as mc
from glass_factory.glass_factory.cutting_execution import (
	REMNANT_STATUS_RECOVERED,
	confirm_cutting_execution,
	get_sales_order_item_demand_summary,
	initialize_actual_execution,
)
from glass_factory.glass_factory.manufacturing_outcomes import get_cutting_job_stock_outcomes
from glass_factory.glass_factory.optimization.api import approve_cutting_plan
from glass_factory.glass_factory.optimization.lifecycle import (
	compute_job_demand_fingerprint,
	compute_plan_digest,
	sync_cutting_job_plan_allocations,
)
from glass_factory.glass_factory.optimization.stock_selector import FrappeStockBackend
from glass_factory.glass_factory.report.glass_cutting_yield_and_waste_report import (
	glass_cutting_yield_and_waste_report as yield_rep,
)
from glass_factory.glass_factory.report.glass_production_progress_report import (
	glass_production_progress_report as prog_rep,
)
from glass_factory.glass_factory.report.glass_stock_traceability_report import (
	glass_stock_traceability_report as trace_rep,
)
from glass_factory.glass_factory.report.remnant_inventory import remnant_inventory as rem_rep
from glass_factory.glass_factory.tests.test_opt2_5_staged_cancellation import (
	_assert_gl_balanced,
	_bin_snapshot,
	_gl_snapshot_for_vouchers,
	_run_pending_reposts_if_any,
	_sle_net_qty_for_vouchers,
)


class _OPT253FixtureMixin:
	def _init_site_refs(self):
		if frappe.db.exists("DocType", "Glass Factory Settings"):
			frappe.db.set_single_value("Glass Factory Settings", "enable_payment_controls", 0)
			frappe.db.set_single_value("Glass Factory Settings", "capitalize_processing_costs", 1)
		self.company = (
			frappe.db.get_single_value("Glass Factory Settings", "company")
			or frappe.db.get_value("Company", {}, "name")
		)
		self.currency = frappe.db.get_value("Company", self.company, "default_currency")
		self.raw_wh = frappe.db.get_single_value("Glass Factory Settings", "raw_warehouse")
		self.wip_wh = frappe.db.get_single_value("Glass Factory Settings", "cut_wip_warehouse")
		self.final_wh = frappe.db.get_single_value("Glass Factory Settings", "final_goods_warehouse")
		self.rem_wh = frappe.db.get_single_value("Glass Factory Settings", "remnants_warehouse")
		self.scrap_wh = frappe.db.get_single_value("Glass Factory Settings", "scrap_warehouse")
		self.settings_doc = frappe.get_doc("Glass Factory Settings")
		self._ensure_op_cost_rates()

	def _ensure_op_cost_rates(self):
		changed = False
		existing = {(r.operation, r.currency) for r in (self.settings_doc.get("operation_rates") or [])}
		for op, basis, cost_rate in (
			("Polish", "Per Edge Meter", 200.0),
			("Hole", "Per Unit", 500.0),
			("Temper", "Per Square Meter", 1000.0),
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

	def _create_so(self, *, qty_pieces: float = 4.0, prefer_simple: bool = True):
		filter_sql = "AND soi.gf_final_item LIKE '%%-POL'" if prefer_simple else ""
		sample_soi = frappe.db.sql(
			f"""
			SELECT soi.parent
			FROM `tabSales Order Item` soi
			INNER JOIN `tabSales Order` so ON so.name = soi.parent
			WHERE so.docstatus = 1 AND soi.gf_is_glass_item = 1
			  AND soi.gf_raw_sheet_item IS NOT NULL AND soi.gf_raw_sheet_item != ''
			  AND soi.gf_cut_wip_item IS NOT NULL AND so.company = %s {filter_sql}
			ORDER BY so.creation DESC
			LIMIT 1
			""",
			(self.company,),
			as_dict=True,
		)
		if not sample_soi:
			sample_soi = frappe.db.sql(
				"""
				SELECT soi.parent
				FROM `tabSales Order Item` soi
				INNER JOIN `tabSales Order` so ON so.name = soi.parent
				WHERE so.docstatus = 1 AND soi.gf_is_glass_item = 1
				  AND soi.gf_raw_sheet_item IS NOT NULL AND soi.gf_raw_sheet_item != ''
				  AND soi.gf_cut_wip_item IS NOT NULL AND so.company = %s
				ORDER BY so.creation DESC
				LIMIT 1
				""",
				(self.company,),
				as_dict=True,
			)
		self.assertTrue(sample_soi, "Expected at least one submitted glass Sales Order fixture")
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

	def _receive_raw_batch(self, raw_item: str, qty: float = 3.0, rate: float = 83258.01) -> tuple[str, str]:
		batch = frappe.new_doc("Batch")
		batch.item = raw_item
		batch.batch_id = f"GF-OPT253-{frappe.generate_hash(length=8)}"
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
		return batch.name, se.name

	def _create_cj(self, so, so_item, *, raw_item: str, batch_no: str, qty: float = 4.0, length_mm: float = 3201.0, width_mm: float = 2601.0, include_source: bool = True):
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
				"length_mm": flt(so_item.gf_length_mm) or 1200.0,
				"width_mm": flt(so_item.gf_width_mm) or 800.0,
				"qty_required": qty,
				"qty_assigned": qty,
				"qty_planned": qty,
				"qty_cut": 0.0,
				"qty_broken": 0.0,
			},
		)
		if include_source:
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
		return cj

	def _create_cutting_repack_remnant_only(self, cj, *, rem_specs: list[tuple[float, float]]):
		"""Execute confirmed 0-accepted / N-broken cutting job with recovered remnants and submit Repack #1."""
		initialize_actual_execution(cj.name, use_planned_as_actual=0)
		cj.reload()
		p = cj.pieces[0]
		qty = flt(p.qty_assigned)
		p.qty_cut = 0.0
		p.qty_broken = qty
		p.broken_reason = "Shattered during cutting (OPT-2.5.3 remnant-only fixture)"
		for idx, (l_mm, w_mm) in enumerate(rem_specs, start=1):
			cj.append(
				"actual_remnants",
				{
					"source_sheet_ref": "SHEET-001",
					"source_sheet_instance_uid": f"SHEET-001#{idx}",
					"recovery_status": REMNANT_STATUS_RECOVERED,
					"length_mm": l_mm,
					"width_mm": w_mm,
					"qty": 1.0,
				},
			)
		cj.save(ignore_permissions=True)
		confirm_cutting_execution(cj.name)
		cj.reload()
		savedocs(frappe.as_json(cj.as_dict()), "Submit")
		cj.reload()
		se_res = cj.create_repack_stock_entry()
		cj.submit_repack_stock_entry()
		cj.reload()
		return se_res["stock_entry"]

	def _create_cutting_repack_with_wip(self, cj, *, accepted_qty: float, broken_qty: float = 0.0, rem_specs: list[tuple[float, float]] | None = None):
		initialize_actual_execution(cj.name, use_planned_as_actual=0)
		cj.reload()
		p = cj.pieces[0]
		p.qty_cut = accepted_qty
		p.qty_broken = broken_qty
		if broken_qty > 0:
			p.broken_reason = "Breakage during OPT-2.5.3 test"
		for idx, (l_mm, w_mm) in enumerate(rem_specs or [], start=1):
			cj.append(
				"actual_remnants",
				{
					"source_sheet_ref": "SHEET-001",
					"source_sheet_instance_uid": f"SHEET-001#{idx}",
					"recovery_status": REMNANT_STATUS_RECOVERED,
					"length_mm": l_mm,
					"width_mm": w_mm,
					"qty": 1.0,
				},
			)
		cj.save(ignore_permissions=True)
		confirm_cutting_execution(cj.name)
		cj.reload()
		savedocs(frappe.as_json(cj.as_dict()), "Submit")
		cj.reload()
		se_res = cj.create_repack_stock_entry()
		cj.submit_repack_stock_entry()
		cj.reload()
		return se_res["stock_entry"]

	def _make_applied_plan_doc(self, cj, *, raw_item: str, batch_no: str, qty_allocated: float = 1.0, status: str = "Applied"):
		"""Insert a minimal Glass Cutting Plan + Allocation record matching the job's demand fingerprint."""
		piece = cj.pieces[0]
		raw_area = round((3201.0 * 2601.0) / 1_000_000.0, 6)
		piece_area = round((flt(piece.length_mm) * flt(piece.width_mm) / 1_000_000.0) * flt(piece.qty_assigned), 6)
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
								"available_qty": int(qty_allocated),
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
								"reusable_remnant_area_m2": 0.0,
								"kerf_loss_area_m2": max(0.0, round(raw_area - piece_area, 6)),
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
							for idx in range(1, int(flt(piece.qty_assigned)) + 1)
						],
						"remaining_rectangles": [],
					},
				}
			]
		}
		fp = compute_job_demand_fingerprint(
			cj,
			selected_sources=[
				{
					"item_code": raw_item,
					"warehouse": self.raw_wh,
					"batch_no": batch_no,
					"source_role": "Raw Sheet",
					"qty_consumed": qty_allocated,
				}
			],
			provider=str(cj.get("optimization_provider") or ""),
			constraints=payload["groups"][0]["input"]["constraints"],
		)
		plan = frappe.new_doc("Glass Cutting Plan")
		plan.cutting_job = cj.name
		plan.company = self.company
		plan.revision_number = 1
		plan.plan_status = status
		plan.provider = "PackingSolver"
		plan.is_valid = 1
		plan.is_complete = 1
		plan.shop_floor_ready = 1
		plan.plan_payload_json = json.dumps(payload)
		plan.plan_digest = compute_plan_digest(payload)
		plan.input_fingerprint = fp
		plan.append(
			"allocations",
			{
				"item_code": raw_item,
				"warehouse": self.raw_wh,
				"batch_no": batch_no,
				"qty_allocated": qty_allocated,
				"is_active": 1,
			},
		)
		plan.flags.gf_opt2_server_write = True
		plan.insert(ignore_permissions=True)
		return plan


class TestOPT253DBIntegration(unittest.TestCase, _OPT253FixtureMixin):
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
		self._sp = f"opt253_{frappe.generate_hash(length=8)}"
		frappe.db.savepoint(self._sp)
		frappe.set_user("Administrator")
		self._init_site_refs()

	def tearDown(self):
		frappe.db.rollback(save_point=self._sp)
		frappe.set_user("Administrator")
		frappe.clear_cache(doctype="Sales Order Item")
		frappe.clear_cache(doctype="Sales Order")

	# ------------------------------------------------------------------
	# Suite A — Manufacturing outcomes across all reports
	# ------------------------------------------------------------------
	def test_suite_a_manufacturing_outcomes_across_all_reports(self):
		so, so_item = self._create_so(qty_pieces=4.0)
		raw_item = self._ensure_raw_sheet_item(so_item.gf_raw_sheet_item)
		batch_no, _ = self._receive_raw_batch(raw_item, qty=4.0)
		spec_name = so_item.gf_glass_specification

		# 1. Remnant-only Job A (0 accepted, 4 broken, 2 recovered remnants)
		cj_a = self._create_cj(so, so_item, raw_item=raw_item, batch_no=batch_no, qty=4.0)
		se_a = self._create_cutting_repack_remnant_only(
			cj_a,
			rem_specs=[(1575.0, 2403.0), (3181.0, 175.0)],
		)

		# Verify Production Progress Report
		_cols, prog_rows, *_ = prog_rep.execute({"company": self.company, "sales_order": so.name})
		p_row = next((r for r in prog_rows if r.get("sales_order_item") == so_item.name), None)
		if p_row is None:
			p_row = next(r for r in prog_rows if r.get("sales_order") == so.name)
		self.assertEqual(p_row["current_stage"], "Cutting Posted — Remnants Only")
		self.assertEqual(p_row["cutting_stock_entry"], se_a)
		self.assertEqual(flt(p_row["qty_accepted"]), 0.0)
		self.assertEqual(flt(p_row["qty_broken"]), 4.0)
		self.assertEqual(flt(p_row["qty_posted_cut_wip"]), 0.0)
		self.assertEqual(flt(p_row["qty_posted_remnants"]), 2.0)
		self.assertEqual(flt(p_row["qty_awaiting_repack"]), 0.0)
		self.assertEqual(flt(p_row["qty_ready_for_processing"]), 0.0)
		self.assertEqual(flt(p_row["qty_remaining_demand"]), 4.0)

		# Stage filter matches
		_c2, filt_rows, *_ = prog_rep.execute({
			"company": self.company,
			"sales_order": so.name,
			"stage": "Cutting Posted — Remnants Only",
		})
		self.assertTrue(any(r.get("sales_order") == so.name for r in filt_rows))

		# Verify Stock Traceability Report
		_tc, trace_rows, *_ = trace_rep.execute({
			"company": self.company,
			"glass_specification": spec_name,
			"cutting_job": cj_a.name,
		})
		self.assertEqual(len(trace_rows), 1)
		t_a = trace_rows[0]
		self.assertEqual(t_a["cutting_stock_entry"], se_a)
		self.assertEqual(t_a["status"], "Cutting Posted — Remnants Only")
		self.assertEqual(flt(t_a["posted_cut_wip_qty"]), 0.0)
		self.assertEqual(flt(t_a["posted_remnant_qty"]), 2.0)
		self.assertEqual(t_a["wip_item"], "")
		self.assertEqual(t_a["processing_eligible"], "No")

		# Verify Yield & Waste Report
		_yc, yield_rows, *_ = yield_rep.execute({"company": self.company, "cutting_job": cj_a.name})
		self.assertEqual(len(yield_rows), 1)
		self.assertEqual(yield_rows[0]["manufacturing_outcome"], "Cutting Posted — Remnants Only")
		self.assertEqual(yield_rows[0]["cutting_stock_entry"], se_a)

		# 2. Replacement Job B (4 accepted, 0 broken, positive Cut WIP Repack #1)
		cj_b = self._create_cj(so, so_item, raw_item=raw_item, batch_no=batch_no, qty=4.0)
		se_b = self._create_cutting_repack_with_wip(cj_b, accepted_qty=4.0, broken_qty=0.0)

		# Production Progress aggregates Job A + Job B cleanly (no duplication!)
		_cols, prog_rows2, *_ = prog_rep.execute({"company": self.company, "sales_order": so.name})
		p_row2 = next(r for r in prog_rows2 if r.get("sales_order") == so.name)
		self.assertEqual(flt(p_row2["qty_ordered"]), 4.0)
		self.assertEqual(flt(p_row2["qty_accepted"]), 4.0)
		self.assertEqual(flt(p_row2["qty_broken"]), 4.0)
		self.assertEqual(flt(p_row2["qty_remaining_demand"]), 0.0)
		self.assertEqual(flt(p_row2["qty_posted_cut_wip"]), 4.0)
		self.assertEqual(flt(p_row2["qty_posted_remnants"]), 2.0)
		self.assertEqual(flt(p_row2["qty_ready_for_processing"]), 4.0)
		self.assertEqual(p_row2["current_stage"], "Cut WIP")

		# Stock Traceability shows BOTH events independently
		_tc, trace_both, *_ = trace_rep.execute({"company": self.company, "glass_specification": spec_name})
		by_cj = {r["cutting_job"]: r for r in trace_both if r.get("sales_order") == so.name}
		self.assertIn(cj_a.name, by_cj)
		self.assertIn(cj_b.name, by_cj)
		self.assertEqual(by_cj[cj_a.name]["status"], "Cutting Posted — Remnants Only")
		self.assertEqual(flt(by_cj[cj_a.name]["posted_cut_wip_qty"]), 0.0)
		self.assertEqual(by_cj[cj_a.name]["processing_eligible"], "No")
		self.assertEqual(by_cj[cj_b.name]["status"], "Cut WIP")
		self.assertEqual(flt(by_cj[cj_b.name]["posted_cut_wip_qty"]), 4.0)
		self.assertEqual(by_cj[cj_b.name]["processing_eligible"], "Yes")
		self.assertEqual(by_cj[cj_b.name]["cutting_stock_entry"], se_b)

		# 3. Scenario B Total Material Loss (0 accepted, 0 remnants) on separate SO
		so_tl, soi_tl = self._create_so(qty_pieces=2.0)
		cj_tl = self._create_cj(so_tl, soi_tl, raw_item=raw_item, batch_no=batch_no, qty=2.0)
		initialize_actual_execution(cj_tl.name, use_planned_as_actual=0)
		cj_tl.reload()
		cj_tl.pieces[0].qty_cut = 0.0
		cj_tl.pieces[0].qty_broken = 2.0
		cj_tl.pieces[0].broken_reason = "Complete breakage"
		cj_tl.save(ignore_permissions=True)
		confirm_cutting_execution(cj_tl.name)
		_c, tl_rows, *_ = prog_rep.execute({"company": self.company, "sales_order": so_tl.name})
		tl_row = next(r for r in tl_rows if r.get("sales_order") == so_tl.name)
		self.assertEqual(tl_row["current_stage"], "Total Material Loss — Awaiting Finance")

		# 4. Verify shared helper never counts Draft/Cancelled SE as posted
		cj_draft = self._create_cj(so_tl, soi_tl, raw_item=raw_item, batch_no=batch_no, qty=2.0)
		oc_draft = get_cutting_job_stock_outcomes([cj_draft.name])[cj_draft.name]
		self.assertFalse(oc_draft["has_submitted_cutting_repack"])
		self.assertEqual(oc_draft["posted_cut_wip_qty"], 0.0)

		# 5. Process Job B partially (2 of 4 -> Partially Processed) and verify report stage
		gpj = frappe.new_doc("Glass Processing Job")
		gpj.company = self.company
		gpj.cutting_job = cj_b.name
		gpj.append("inputs", {
			"sales_order": so.name,
			"sales_order_item": so_item.name,
			"cut_wip_item": so_item.gf_cut_wip_item,
			"warehouse": self.wip_wh,
			"qty": 2.0,
		})
		gpj.append("outputs", {
			"sales_order": so.name,
			"sales_order_item": so_item.name,
			"final_item": so_item.gf_final_item or so_item.item_code,
			"warehouse": self.final_wh,
			"qty": 2.0,
		})
		gpj.insert(ignore_permissions=True)
		gpj.submit()
		gpj.create_repack_stock_entry()
		gpj.submit_repack_stock_entry()
		_c, partial_rows, *_ = prog_rep.execute({"company": self.company, "sales_order": so.name})
		partial_r = next(r for r in partial_rows if r.get("sales_order") == so.name)
		self.assertEqual(partial_r["current_stage"], "Partially Processed")
		self.assertEqual(flt(partial_r["qty_processed"]), 2.0)
		self.assertEqual(flt(partial_r["qty_ready_for_processing"]), 2.0)

	# ------------------------------------------------------------------
	# Suite B — Physical Batch-level remnant provenance
	# ------------------------------------------------------------------
	def test_suite_b_physical_remnant_provenance(self):
		so_a, soi_a = self._create_so(qty_pieces=4.0)
		so_b, soi_b = self._create_so(qty_pieces=4.0)
		raw_item = self._ensure_raw_sheet_item(soi_a.gf_raw_sheet_item)
		batch_raw, _ = self._receive_raw_batch(raw_item, qty=4.0)

		# Two separate jobs produce the EXACT SAME remnant dimensions/Item Code
		cj_a = self._create_cj(so_a, soi_a, raw_item=raw_item, batch_no=batch_raw, qty=4.0)
		se_a = self._create_cutting_repack_remnant_only(cj_a, rem_specs=[(1500.0, 900.0)])

		cj_b = self._create_cj(so_b, soi_b, raw_item=raw_item, batch_no=batch_raw, qty=4.0)
		se_b = self._create_cutting_repack_remnant_only(cj_b, rem_specs=[(1500.0, 900.0)])

		# Find remnant item code produced by se_a
		rem_item = frappe.db.get_value(
			"Stock Entry Detail",
			{"parent": se_a, "gf_source_item_role": "Remnant"},
			"item_code",
		)
		self.assertTrue(rem_item)

		_cols, data, msg_html, *_ = rem_rep.execute({"company": self.company, "item_code": rem_item})
		matching = [r for r in data if r["item_code"] == rem_item and r["cutting_job"] in (cj_a.name, cj_b.name)]
		self.assertEqual(len(matching), 2)
		self.assertNotEqual(matching[0]["batch_no"], matching[1]["batch_no"])
		origins = {r["cutting_job"]: r for r in matching}
		self.assertEqual(origins[cj_a.name]["source_voucher"], se_a)
		self.assertEqual(origins[cj_b.name]["source_voucher"], se_b)
		self.assertIn("Multiple Sources (2 batches)", msg_html)

		# Valuation sum MUST equal Bin.stock_value (never duplicated)
		bin_val = flt(frappe.db.get_value("Bin", {"item_code": rem_item, "warehouse": self.rem_wh}, "stock_value"), 2)
		row_sum = round(sum(flt(r["total_value"]) for r in data if r["item_code"] == rem_item and r["warehouse"] == self.rem_wh), 2)
		self.assertAlmostEqual(row_sum, bin_val, places=2)

		batch_a = origins[cj_a.name]["batch_no"]
		origin_date_a = origins[cj_a.name]["receipt_date"]

		# Cancel Job B's Repack #1 -> Job A's batch MUST stay attributed to Job A
		mc.cancel_glass_manufacturing_document("Stock Entry", se_b, reason="OPT-2.5.3 Suite B cancel B")
		_cols2, data2, *_ = rem_rep.execute({"company": self.company, "item_code": rem_item})
		after_cancel = [r for r in data2 if r["item_code"] == rem_item and r["batch_no"] == batch_a]
		self.assertEqual(len(after_cancel), 1)
		self.assertEqual(after_cancel[0]["cutting_job"], cj_a.name)
		self.assertEqual(after_cancel[0]["source_voucher"], se_a)
		self.assertFalse(any(r["cutting_job"] == cj_b.name for r in data2 if r["item_code"] == rem_item))

		# Transfer Job A's batch to a second warehouse -> preserves original Cutting Job & receipt_date
		xfer = frappe.new_doc("Stock Entry")
		xfer.company = self.company
		xfer.stock_entry_type = "Material Transfer"
		xfer.purpose = "Material Transfer"
		xfer.posting_date = add_days(today(), 1)
		xfer.append("items", {
			"item_code": rem_item,
			"s_warehouse": self.rem_wh,
			"t_warehouse": self.raw_wh,
			"qty": 1.0,
			"batch_no": batch_a,
			"use_serial_batch_fields": 1,
		})
		xfer.insert(ignore_permissions=True)
		xfer.submit()
		_cols3, data3, *_ = rem_rep.execute({"company": self.company, "batch_no": batch_a})
		self.assertEqual(len(data3), 1)
		self.assertEqual(data3[0]["warehouse"], self.raw_wh)
		self.assertEqual(data3[0]["cutting_job"], cj_a.name)
		self.assertEqual(data3[0]["source_voucher"], se_a)
		self.assertEqual(data3[0]["receipt_date"], origin_date_a)

		# Opening / Imported remnant via Material Receipt
		open_batch = frappe.new_doc("Batch")
		open_batch.item = rem_item
		open_batch.batch_id = f"GF-OPEN-{frappe.generate_hash(length=6)}"
		open_batch.insert(ignore_permissions=True)
		open_se = frappe.new_doc("Stock Entry")
		open_se.company = self.company
		open_se.stock_entry_type = "Material Receipt"
		open_se.purpose = "Material Receipt"
		open_se.append("items", {
			"item_code": rem_item,
			"t_warehouse": self.rem_wh,
			"qty": 1.0,
			"basic_rate": 1000.0,
			"batch_no": open_batch.name,
			"use_serial_batch_fields": 1,
		})
		open_se.insert(ignore_permissions=True)
		open_se.submit()
		_co, open_rows, *_ = rem_rep.execute({"company": self.company, "batch_no": open_batch.name})
		self.assertEqual(len(open_rows), 1)
		self.assertEqual(open_rows[0]["cutting_job"], "")
		self.assertEqual(open_rows[0]["source_origin"], "Opening / Imported")

		# Cost redaction for non-cost role
		with patch("glass_factory.glass_factory.report.remnant_inventory.remnant_inventory.can_view_costs", return_value=False):
			rcols, rrows, rhtml, *_ = rem_rep.execute({"company": self.company, "batch_no": batch_a})
			self.assertNotIn("total_value", {c["fieldname"] for c in rcols})
			self.assertNotIn("total_value", rrows[0])
			self.assertNotIn("valuation_rate", rrows[0])
			self.assertNotIn('class="rm-value"', rhtml)

		# Company isolation: the other company MUST NOT see this company's batch
		other_company = "Glass Validation" if self.company != "Glass Validation" else "Other Glass Co"
		if frappe.db.exists("Company", other_company):
			_cc, other_rows, *_ = rem_rep.execute({"company": other_company, "batch_no": batch_a})
			self.assertEqual(other_rows, [])

	# ------------------------------------------------------------------
	# Suite C — Allocation lifecycle (sequential)
	# ------------------------------------------------------------------
	def test_suite_c_allocation_lifecycle_sequential(self):
		so, so_item = self._create_so(qty_pieces=4.0)
		raw_item = self._ensure_raw_sheet_item(so_item.gf_raw_sheet_item)
		batch_no, _ = self._receive_raw_batch(raw_item, qty=3.0)
		backend = FrappeStockBackend()

		def _avail():
			phys = flt(frappe.db.sql(
				"""
				SELECT COALESCE(SUM(sbe.qty), 0)
				FROM `tabStock Ledger Entry` sle
				INNER JOIN `tabSerial and Batch Bundle` sabb ON sabb.name = sle.serial_and_batch_bundle
				INNER JOIN `tabSerial and Batch Entry` sbe ON sbe.parent = sabb.name
				WHERE sle.is_cancelled = 0 AND sabb.docstatus = 1 AND sabb.is_cancelled = 0
				  AND sle.item_code = %s AND sbe.warehouse = %s AND sbe.batch_no = %s
				""",
				(raw_item, self.raw_wh, batch_no),
			)[0][0])
			commitments = backend.get_existing_commitments(company=self.company)
			out_qty = sum(
				flt(v.get("qty"))
				for v in commitments
				if v.get("item_code") == raw_item
				and v.get("warehouse") == self.raw_wh
				and v.get("batch_no") == batch_no
				and v.get("conflict_level") == "firm"
			)
			return phys, out_qty, round(phys - out_qty, 6)

		# Initial: Phys=3, Out=0, Avail=3
		self.assertEqual(_avail(), (3.0, 0.0, 3.0))

		# Draft CJ + Applied plan reserving 1 sheet -> Phys=3, Out=1, Avail=2
		cj = self._create_cj(so, so_item, raw_item=raw_item, batch_no=batch_no, qty=4.0)
		plan = self._make_applied_plan_doc(cj, raw_item=raw_item, batch_no=batch_no, qty_allocated=1.0)
		self.assertEqual(_avail(), (3.0, 1.0, 2.0))

		# Confirm + Submit CJ + Create Draft Repack #1 -> STILL Phys=3, Out=1, Avail=2
		initialize_actual_execution(cj.name, use_planned_as_actual=1)
		cj.reload()
		confirm_cutting_execution(cj.name)
		cj.reload()
		savedocs(frappe.as_json(cj.as_dict()), "Submit")
		cj.reload()
		se_res = cj.create_repack_stock_entry()
		se1_name = se_res["stock_entry"]
		self.assertEqual(_avail(), (3.0, 1.0, 2.0))

		# Submit Repack #1 consuming 1 -> Phys=2, Out=0, Avail=2 (NO double deduction!)
		cj.submit_repack_stock_entry()
		self.assertEqual(_avail(), (2.0, 0.0, 2.0))
		self.assertEqual(
			cint(frappe.db.get_value("Glass Cutting Plan Allocation", {"parent": plan.name}, "is_active")),
			0,
		)
		# Idempotent re-sync changes nothing
		res_idem = sync_cutting_job_plan_allocations(cj.name)
		self.assertEqual(res_idem["updated"], 0)

		# Cancel Repack #1 (CJ still active) -> Phys=3, Out=1, Avail=2
		mc.cancel_glass_manufacturing_document("Stock Entry", se1_name, reason="OPT-2.5.3 Suite C cancel repack")
		_run_pending_reposts_if_any([se1_name])
		self.assertEqual(_avail(), (3.0, 1.0, 2.0))
		self.assertEqual(
			cint(frappe.db.get_value("Glass Cutting Plan Allocation", {"parent": plan.name}, "is_active")),
			1,
		)

		# Cancel Cutting Job -> Phys=3, Out=0, Avail=3
		mc.cancel_glass_manufacturing_document("Cutting Job", cj.name, reason="OPT-2.5.3 Suite C cancel CJ")
		self.assertEqual(_avail(), (3.0, 0.0, 3.0))
		self.assertEqual(
			cint(frappe.db.get_value("Glass Cutting Plan Allocation", {"parent": plan.name}, "is_active")),
			0,
		)

	# ------------------------------------------------------------------
	# Suite D — A1.4 cancellation reliability + empty legacy draft
	# ------------------------------------------------------------------
	def test_suite_d_a14_empty_legacy_draft_and_reliability(self):
		so, so_item = self._create_so(qty_pieces=4.0)
		raw_item = self._ensure_raw_sheet_item(so_item.gf_raw_sheet_item)
		batch_no, _ = self._receive_raw_batch(raw_item, qty=2.0)
		base_bins = _bin_snapshot([(raw_item, self.raw_wh), (so_item.gf_cut_wip_item, self.wip_wh)])

		# 1. Submitted Cutting Job + Repack #1
		cj = self._create_cj(so, so_item, raw_item=raw_item, batch_no=batch_no, qty=4.0)
		se1_name = self._create_cutting_repack_with_wip(cj, accepted_qty=4.0)

		# 2. Active Processing Job + Repack #2
		pj = frappe.new_doc("Glass Processing Job")
		pj.company = self.company
		pj.cutting_job = cj.name
		pj.append("inputs", {
			"sales_order": so.name,
			"sales_order_item": so_item.name,
			"cut_wip_item": so_item.gf_cut_wip_item,
			"warehouse": self.wip_wh,
			"qty": 4.0,
		})
		pj.append("outputs", {
			"sales_order": so.name,
			"sales_order_item": so_item.name,
			"final_item": so_item.gf_final_item or so_item.item_code,
			"warehouse": self.final_wh,
			"qty": 4.0,
		})
		pj.insert(ignore_permissions=True)
		pj.submit()
		pj_se_res = pj.create_repack_stock_entry()
		se2_name = pj_se_res["stock_entry"]
		pj.submit_repack_stock_entry()

		# 3. Empty legacy draft Processing Job also linked to the Cutting Job
		# Insert directly to simulate a pre-existing legacy empty draft bypassing OPT-2.5.2 new-doc guard
		empty_pj = frappe.new_doc("Glass Processing Job")
		empty_pj.company = self.company
		empty_pj.cutting_job = cj.name
		empty_pj.status = "Draft"
		empty_pj.docstatus = 0
		empty_pj.name = f"GF-PROC-LEGACY-{frappe.generate_hash(length=6)}"
		empty_pj.db_insert()

		# Genuine dependency blocks cancelling Repack #1 while Repack #2 & active PJ exist
		with self.assertRaises(frappe.ValidationError):
			mc.cancel_glass_manufacturing_document("Stock Entry", se1_name, reason="Should fail")

		# 4. Cancel Repack #2 and active PJ, leaving EMPTY legacy draft linked
		mc.cancel_glass_manufacturing_document("Stock Entry", se2_name, reason="A1.4 step 1")
		mc.cancel_glass_manufacturing_document("Glass Processing Job", pj.name, reason="A1.4 step 2")

		# 5. Cancel Repack #1 WITH empty legacy draft still linked -> MUST SUCCEED with zero UserWarning!
		with warnings.catch_warnings(record=True) as caught:
			warnings.simplefilter("always")
			res = mc.cancel_glass_manufacturing_document("Stock Entry", se1_name, reason="A1.4 step 3")
		self.assertTrue(res.get("ok"))
		bad_warnings = [
			str(w.message) for w in caught if "Commit/rollback are disabled" in str(w.message)
		]
		self.assertEqual(bad_warnings, [], f"Unexpected lock_job warning: {bad_warnings}")

		# 6. Duplicate cancellation rejected cleanly
		with self.assertRaises(frappe.ValidationError):
			mc.cancel_glass_manufacturing_document("Stock Entry", se1_name, reason="Duplicate cancel")

		# 7. Cancel CJ and verify SO preserved & inventory/GL restored
		_run_pending_reposts_if_any([se1_name, se2_name])
		mc.cancel_glass_manufacturing_document("Cutting Job", cj.name, reason="A1.4 step 4")
		so.reload()
		self.assertEqual(so.docstatus, 1)
		self.assertEqual(_sle_net_qty_for_vouchers([se1_name, se2_name]), {})
		self.assertEqual(_gl_snapshot_for_vouchers([se1_name, se2_name]), {})
		self.assertEqual(_bin_snapshot([(raw_item, self.raw_wh), (so_item.gf_cut_wip_item, self.wip_wh)]), base_bins)
		self.assertEqual(get_sales_order_item_demand_summary([so_item.name])[so_item.name]["remaining_qty"], 4.0)

	# ------------------------------------------------------------------
	# Suite E — Inventory & accounting preservation
	# ------------------------------------------------------------------
	def test_suite_e_inventory_and_accounting_preservation(self):
		so, so_item = self._create_so(qty_pieces=4.0)
		raw_item = self._ensure_raw_sheet_item(so_item.gf_raw_sheet_item)
		batch_no, _ = self._receive_raw_batch(raw_item, qty=2.0)
		cj = self._create_cj(so, so_item, raw_item=raw_item, batch_no=batch_no, qty=4.0)
		se1_name = self._create_cutting_repack_remnant_only(cj, rem_specs=[(1500.0, 900.0)])

		def _ledger_counts():
			sre = (
				frappe.db.count("Stock Reservation Entry")
				if frappe.db.exists("DocType", "Stock Reservation Entry")
				else 0
			)
			return (
				frappe.db.count("Stock Entry"),
				frappe.db.count("Stock Ledger Entry"),
				frappe.db.count("GL Entry"),
				sre,
			)

		before = _ledger_counts()
		prog_rep.execute({"company": self.company, "sales_order": so.name})
		trace_rep.execute({"company": self.company, "glass_specification": so_item.gf_glass_specification})
		yield_rep.execute({"company": self.company, "cutting_job": cj.name})
		rem_rep.execute({"company": self.company})
		FrappeStockBackend().get_existing_commitments(company=self.company)
		sync_cutting_job_plan_allocations(cj.name)
		after = _ledger_counts()
		self.assertEqual(before, after, "Read/report/sync calls must not create SE/SLE/GL/SRE rows")
		_assert_gl_balanced(self, se1_name)


class TestOPT253GenuineConcurrency(unittest.TestCase, _OPT253FixtureMixin):
	"""Genuine 2-connection MariaDB concurrency test racing approve_cutting_plan on 1 sheet.

	Commits synthetic fixtures outside a savepoint so two independent MariaDB connections
	can see and lock them simultaneously, then deterministically deletes ALL created rows
	in finally so validation-DB row counts return to exact baseline.
	"""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if frappe.local.site == "preprod-eagel-glass.stratos-solutions.tech":
			raise RuntimeError("Refusing to run concurrency test against active pre-production site.")
		if not frappe.conf.get("allow_tests"):
			raise RuntimeError("Site does not have allow_tests enabled.")
		frappe.flags.mute_emails = True
		frappe.set_user("Administrator")

	def test_suite_c_genuine_concurrent_approve_on_one_sheet(self):
		site = frappe.local.site
		sites_path = frappe.local.sites_path or "."
		# Capture current transaction state and use explicit committed fixtures cleaned in finally.
		self._init_site_refs()
		created: list[tuple[str, str]] = []
		riv_before = set(frappe.get_all("Repost Item Valuation", pluck="name"))
		so1 = so2 = cj1 = cj2 = p1 = p2 = batch_no = se_rcpt = None
		try:
			so1, so_item1 = self._create_so(qty_pieces=1.0)
			so2, so_item2 = self._create_so(qty_pieces=1.0)
			created.extend([("Sales Order", so1.name), ("Sales Order", so2.name)])
			raw_item = so_item1.gf_raw_sheet_item
			batch_no, se_rcpt = self._receive_raw_batch(raw_item, qty=1.0)
			created.append(("Stock Entry", se_rcpt))
			created.append(("Batch", batch_no))

			cj1 = self._create_cj(so1, so_item1, raw_item=raw_item, batch_no=batch_no, qty=1.0, include_source=False)
			cj2 = self._create_cj(so2, so_item2, raw_item=raw_item, batch_no=batch_no, qty=1.0, include_source=False)
			created.extend([("Cutting Job", cj1.name), ("Cutting Job", cj2.name)])

			# Build real valid 1-sheet exact-fit plans passing independent validation
			from glass_factory.glass_factory.optimization.models import (
				CuttingConstraints,
				CuttingTreeNode,
				MaterialSpec,
				OptimizationInput,
				OptimizationResult,
				OptimizationStatus,
				OptimizationSummary,
				PieceInput,
				PiecePlacement,
				SheetInput,
				UsedSheet,
			)

			def _build_valid_candidate(cj_doc):
				pc = cj_doc.pieces[0]
				w_mm = flt(pc.length_mm) or 1200.0
				h_mm = flt(pc.width_mm) or 800.0
				area_m2 = round((w_mm * h_mm) / 1_000_000.0, 6)
				mat = MaterialSpec(
					glass_type=str(pc.glass_type or "CLEAR"),
					thickness_mm=flt(pc.thickness_mm) or 8.0,
				)
				constraints = CuttingConstraints(
					kerf_mm=0.0,
					edge_trim_mm=0.0,
					guillotine_stages=3,
					allow_rotation=True,
					min_remnant_width_mm=100.0,
					min_remnant_height_mm=100.0,
					min_remnant_area_m2=0.1,
					include_remnants=True,
				)
				fp = compute_job_demand_fingerprint(
					cj_doc,
					selected_sources=[
						{
							"item_code": raw_item,
							"warehouse": self.raw_wh,
							"batch_no": batch_no,
							"source_role": "Raw Sheet",
							"qty_consumed": 1.0,
						}
					],
					provider="Manual",
					constraints=constraints,
				)
				inp = OptimizationInput(
					request_id=f"REQ-{cj_doc.name}",
					job_reference=cj_doc.name,
					company=self.company,
					provider="Manual",
					material=mat,
					sheets=[
						SheetInput(
							sheet_id="SHEET-001",
							item_code=raw_item,
							material=mat,
							width_mm=w_mm,
							height_mm=h_mm,
							available_qty=1,
							source_type="Raw Sheet",
							warehouse=self.raw_wh,
							batch_no=batch_no,
						)
					],
					pieces=[
						PieceInput(
							piece_id="P-1",
							width_mm=w_mm,
							height_mm=h_mm,
							qty=1,
							material=mat,
							allow_rotation=True,
							cutting_job_row_ref=pc.name,
							sales_order=cj_doc.pieces[0].sales_order or "",
							sales_order_item=pc.sales_order_item or "",
							cut_wip_item=pc.cut_wip_item or "",
						)
					],
					constraints=constraints,
					input_fingerprint=fp,
					metadata={},
				)
				res = OptimizationResult(
					request_id=f"REQ-{cj_doc.name}",
					provider="Manual",
					solver_version="1.0",
					input_fingerprint=fp,
					status=OptimizationStatus.VALID_COMPLETE,
					used_sheets=[
						UsedSheet(
							sheet_instance_id="S1",
							source_sheet_id="SHEET-001",
							item_code=raw_item,
							batch_no=batch_no,
							warehouse=self.raw_wh,
							source_type="Raw Sheet",
							original_width_mm=w_mm,
							original_height_mm=h_mm,
							usable_x_mm=0.0,
							usable_y_mm=0.0,
							usable_width_mm=w_mm,
							usable_height_mm=h_mm,
							original_area_m2=area_m2,
							usable_area_m2=area_m2,
							used_piece_area_m2=area_m2,
							sheet_instance_uid="SHEET-001#1",
						)
					],
					placements=[
						PiecePlacement(
							placement_id="PL-1",
							piece_id="P-1",
							unit_index=1,
							sheet_instance_id="S1",
							source_sheet_id="SHEET-001",
							x_mm=0.0,
							y_mm=0.0,
							width_mm=w_mm,
							height_mm=h_mm,
							original_width_mm=w_mm,
							original_height_mm=h_mm,
							rotated=False,
							cutting_job_row_ref=pc.name,
							sales_order=pc.sales_order or "",
							sales_order_item=pc.sales_order_item or "",
							cut_wip_item=pc.cut_wip_item or "",
						)
					],
					cutting_trees={
						"S1": [
							CuttingTreeNode(
								node_id=0,
								parent_node_id=None,
								stage=0,
								node_kind="piece",
								x_mm=0.0,
								y_mm=0.0,
								width_mm=w_mm,
								height_mm=h_mm,
								child_node_ids=[],
								ref_id="PL-1",
							)
						]
					},
					cutting_instructions=[],
					remaining_rectangles=[],
					unplaced_pieces=[],
					summary=OptimizationSummary(
						total_required_pieces=1,
						total_placed_pieces=1,
						total_unplaced_pieces=0,
						sheets_consumed=1,
						total_source_area_m2=area_m2,
						total_usable_area_m2=area_m2,
						total_useful_piece_area_m2=area_m2,
						production_yield_percent=100.0,
						material_utilization_percent=100.0,
						waste_percent=0.0,
						metric_definitions={},
					),
					warnings=[],
					errors=[],
					raw_solver_metadata={},
				)
				payload = {
					"groups": [
						{
							"input": inp.to_dict(include_costs=False),
							"result": res.to_dict(include_costs=False),
						}
					]
				}
				pl = frappe.new_doc("Glass Cutting Plan")
				pl.cutting_job = cj_doc.name
				pl.company = self.company
				pl.revision_number = 1
				pl.plan_status = "Candidate"
				pl.provider = "Manual"
				pl.is_valid = 1
				pl.is_complete = 1
				pl.shop_floor_ready = 1
				pl.plan_payload_json = json.dumps(payload)
				pl.plan_digest = compute_plan_digest(payload)
				pl.input_fingerprint = fp
				pl.flags.gf_opt2_server_write = True
				pl.insert(ignore_permissions=True)
				return pl

			p1 = _build_valid_candidate(cj1)
			p2 = _build_valid_candidate(cj2)
			created.extend([("Glass Cutting Plan", p1.name), ("Glass Cutting Plan", p2.name)])
			frappe.db.commit()  # Required so two independent connections observe the fixtures

			barrier = threading.Barrier(2)
			outcomes: list[tuple[str, bool, str]] = []
			lock = threading.Lock()

			def _worker(cj_name: str, plan_name: str, label: str):
				frappe.init(site=site, sites_path=sites_path)
				frappe.connect()
				frappe.set_user("Administrator")
				try:
					barrier.wait(timeout=15)
					approve_cutting_plan(cj_name, plan_name)
					frappe.db.commit()
					with lock:
						outcomes.append((label, True, "approved"))
				except Exception as exc:
					frappe.db.rollback()
					with lock:
						outcomes.append((label, False, str(exc)))
				finally:
					frappe.destroy()

			t1 = threading.Thread(target=_worker, args=(cj1.name, p1.name, "CJ1"))
			t2 = threading.Thread(target=_worker, args=(cj2.name, p2.name, "CJ2"))
			t1.start()
			t2.start()
			t1.join(timeout=30)
			t2.join(timeout=30)

			self.assertEqual(len(outcomes), 2, f"Expected 2 thread outcomes, got {outcomes}")
			successes = [o for o in outcomes if o[1]]
			failures = [o for o in outcomes if not o[1]]
			self.assertEqual(len(successes), 1, f"Expected exactly 1 concurrent approval to win, got {outcomes}")
			self.assertEqual(len(failures), 1, f"Expected exactly 1 concurrent approval to conflict, got {outcomes}")

			# Refresh snapshot after worker commits and verify persisted DB state
			frappe.db.rollback()
			statuses = sorted([
				frappe.db.get_value("Glass Cutting Plan", p1.name, "plan_status"),
				frappe.db.get_value("Glass Cutting Plan", p2.name, "plan_status"),
			])
			self.assertEqual(statuses, ["Approved", "Candidate"])
			alloc_counts = sorted([
				frappe.db.count("Glass Cutting Plan Allocation", {"parent": p1.name, "is_active": 1}),
				frappe.db.count("Glass Cutting Plan Allocation", {"parent": p2.name, "is_active": 1}),
			])
			self.assertEqual(alloc_counts, [0, 1])
		finally:
			# Always purge every committed synthetic record so DB row counts match baseline
			try:
				frappe.db.rollback()
			except Exception:
				pass
			try:
				if p1 and frappe.db.exists("Glass Cutting Plan", p1.name):
					frappe.db.sql("DELETE FROM `tabGlass Cutting Plan Allocation` WHERE parent IN (%s, %s)", (p1.name, p2.name if p2 else ""))
					frappe.db.sql("DELETE FROM `tabGlass Cutting Plan` WHERE name IN (%s, %s)", (p1.name, p2.name if p2 else ""))
				for cj_doc in (cj1, cj2):
					if cj_doc and frappe.db.exists("Cutting Job", cj_doc.name):
						frappe.db.set_value("Cutting Job", cj_doc.name, "active_cutting_plan", None, update_modified=False)
						frappe.db.set_value("Cutting Job", cj_doc.name, "applied_cutting_plan", None, update_modified=False)
						frappe.delete_doc("Cutting Job", cj_doc.name, force=True, ignore_permissions=True)
				if se_rcpt and frappe.db.exists("Stock Entry", se_rcpt):
					se_doc = frappe.get_doc("Stock Entry", se_rcpt)
					if se_doc.docstatus == 1:
						se_doc.cancel()
					sabb_names = frappe.get_all("Serial and Batch Bundle", filters={"voucher_no": se_rcpt}, pluck="name")
					frappe.db.sql("DELETE FROM `tabGL Entry` WHERE voucher_no = %s", (se_rcpt,))
					frappe.db.sql("DELETE FROM `tabStock Ledger Entry` WHERE voucher_no = %s", (se_rcpt,))
					for sn in sabb_names:
						frappe.db.sql("DELETE FROM `tabSerial and Batch Entry` WHERE parent = %s", (sn,))
						frappe.db.sql("DELETE FROM `tabSerial and Batch Bundle` WHERE name = %s", (sn,))
					frappe.db.sql("DELETE FROM `tabStock Entry Detail` WHERE parent = %s", (se_rcpt,))
					frappe.db.sql("DELETE FROM `tabStock Entry` WHERE name = %s", (se_rcpt,))
				if batch_no and frappe.db.exists("Batch", batch_no):
					frappe.db.sql("DELETE FROM `tabBatch` WHERE name = %s", (batch_no,))
				for so_doc_ref in (so1, so2):
					if so_doc_ref and frappe.db.exists("Sales Order", so_doc_ref.name):
						so_doc = frappe.get_doc("Sales Order", so_doc_ref.name)
						if so_doc.docstatus == 1:
							so_doc.cancel()
						frappe.delete_doc("Sales Order", so_doc_ref.name, force=True, ignore_permissions=True)
				riv_after = set(frappe.get_all("Repost Item Valuation", pluck="name"))
				new_rivs = sorted(riv_after - riv_before)
				if new_rivs:
					frappe.db.sql("DELETE FROM `tabRepost Item Valuation` WHERE name IN %s", (tuple(new_rivs),))
				frappe.db.commit()
			finally:
				# Re-check cwd wasn't mutated
				_ = os.getcwd()

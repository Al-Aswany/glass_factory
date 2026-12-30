"""Real Frappe + MariaDB integration tests for OPT-2.5.2 breakage/replacement, scrap accuracy & processing eligibility.

Runs ONLY against glass-factory-validation.local (never preprod/production).
Every test runs inside a savepoint and rolls back completely in tearDown.
"""

from __future__ import annotations

import json
import unittest

import frappe
from frappe.desk.form.save import savedocs
from frappe.utils import add_days, flt, today

from glass_factory.glass_factory.cutting_execution import (
	REMNANT_STATUS_DAMAGED_LOST,
	REMNANT_STATUS_MODIFIED,
	confirm_cutting_execution,
	get_sales_order_item_demand_summary,
	initialize_actual_execution,
)
from glass_factory.glass_factory.doctype.glass_processing_job.glass_processing_job import (
	resolve_empty_legacy_processing_draft,
)
from glass_factory.glass_factory.report.glass_cutting_yield_and_waste_report.glass_cutting_yield_and_waste_report import (
	execute as run_yield_waste,
)
from glass_factory.glass_factory.tests.test_opt2_5_staged_cancellation import _assert_gl_balanced


class TestOPT252RemediationIntegration(unittest.TestCase):
	"""Real Frappe/MariaDB verification for Sections 4, 8, and 9."""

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
		self._sp = f"opt252_rem_{frappe.generate_hash(length=8)}"
		frappe.db.savepoint(self._sp)
		frappe.set_user("Administrator")
		if frappe.db.exists("DocType", "Glass Factory Settings"):
			frappe.db.set_single_value("Glass Factory Settings", "enable_payment_controls", 0)
		self.company = frappe.db.get_single_value("Glass Factory Settings", "company") or frappe.db.get_value("Company", {}, "name")
		self.raw_wh = frappe.db.get_single_value("Glass Factory Settings", "raw_warehouse")
		self.wip_wh = frappe.db.get_single_value("Glass Factory Settings", "cut_wip_warehouse")
		self.final_wh = frappe.db.get_single_value("Glass Factory Settings", "final_goods_warehouse")
		self.rem_wh = frappe.db.get_single_value("Glass Factory Settings", "remnants_warehouse")
		self.scrap_wh = frappe.db.get_single_value("Glass Factory Settings", "scrap_warehouse")

	def tearDown(self):
		frappe.db.rollback(save_point=self._sp)
		frappe.set_user("Administrator")
		frappe.clear_cache(doctype="Sales Order Item")
		frappe.clear_cache(doctype="Sales Order")

	def _ensure_raw_sheet_3201x2601(self) -> str:
		code = "GLS-CLEAR-8MM-3201X2601"
		if not frappe.db.exists("Item", code):
			item = frappe.new_doc("Item")
			item.item_code = code
			item.item_name = code
			item.item_group = frappe.db.get_single_value("Glass Factory Settings", "raw_item_group")
			item.stock_uom = "Nos"
			item.is_stock_item = 1
			item.has_batch_no = 1
			item.gf_glass_item_role = "Raw Sheet"
			item.gf_glass_type = "Clear"
			item.gf_thickness_mm = 8.0
			item.gf_length_mm = 3201.0
			item.gf_width_mm = 2601.0
			item.insert(ignore_permissions=True)
		return code

	def _create_so(self, *, qty_pieces: float = 4.0):
		sample_soi = frappe.db.sql(
			"""
			SELECT soi.parent
			FROM `tabSales Order Item` soi
			INNER JOIN `tabSales Order` so ON so.name = soi.parent
			WHERE so.docstatus = 1 AND soi.gf_is_glass_item = 1 AND soi.gf_raw_sheet_item IS NOT NULL
			  AND soi.gf_raw_sheet_item != '' AND soi.gf_cut_wip_item IS NOT NULL
			  AND so.company = %s AND soi.gf_length_mm = 1200 AND soi.gf_width_mm = 800
			ORDER BY so.creation DESC
			LIMIT 1
			""",
			(self.company,),
			as_dict=True,
		)
		self.assertTrue(sample_soi, "Expected a 1200x800 glass Sales Order fixture in validation DB")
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

	def _receive_raw_batch(self, raw_item: str, qty: float = 3.0, rate: float = 83258.01) -> str:
		batch = frappe.new_doc("Batch")
		batch.item = raw_item
		batch.batch_id = f"GF-252R-{frappe.generate_hash(length=8)}"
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

	def _make_cj_with_plan(self, so, so_item, *, raw_item: str, batch_no: str, qty: float, planned_remnants: list[tuple[float, float]]):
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

		rem_list = []
		rem_total = 0.0
		for idx, (rl, rw) in enumerate(planned_remnants, start=1):
			ra = round((rl * rw) / 1_000_000.0, 6)
			rem_total += ra
			rem_list.append(
				{
					"rect_id": f"REM-{idx}",
					"sheet_instance_id": "S1",
					"source_sheet_id": "SHEET-001",
					"width_mm": rl,
					"height_mm": rw,
					"area_m2": ra,
					"classification": "reusable_remnant",
					"reusable": True,
				}
			)
		raw_area = 8.325801
		piece_area = round(0.96 * qty, 6)
		kerf = round(raw_area - piece_area - rem_total, 6)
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
								"reusable_remnant_area_m2": round(rem_total, 6),
								"kerf_loss_area_m2": max(0.0, kerf),
								"trim_loss_area_m2": 0.0,
								"other_unusable_area_m2": 0.0,
								"scrap_area_m2": 0.0,
							}
						],
						"placements": [
							{
								"placement_id": f"PL-{i}",
								"piece_id": f"P-{i}",
								"unit_index": i,
								"cutting_job_row_ref": cj.pieces[0].name,
								"sales_order_item": so_item.name,
								"sheet_instance_id": "S1",
								"source_sheet_id": "SHEET-001",
							}
							for i in range(1, int(qty) + 1)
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
		plan.flags.gf_opt2_server_write = True
		plan.insert(ignore_permissions=True)

		cj.db_set(
			{
				"applied_cutting_plan": plan.name,
				"active_cutting_plan": plan.name,
				"cutting_plan_status": "Applied",
				"optimization_status": "Imported",
				"optimization_waste_area_m2": max(0.0, kerf),
			},
			update_modified=False,
		)
		return frappe.get_doc("Cutting Job", cj.name), plan

	def _run_breakage_and_replacement_scenario(
		self,
		*,
		planned_remnants: list[tuple[float, float]],
		modify_first_remnant_to: tuple[float, float] | None,
		expected_recovered: float,
		expected_lost_remnant: float,
		expected_kerf: float,
		expected_waste: float,
		expected_posted_scrap: float,
		expected_diff: float,
	):
		raw_item = self._ensure_raw_sheet_3201x2601()
		so, so_item = self._create_so(qty_pieces=4.0)
		batch_no = self._receive_raw_batch(raw_item, qty=2.0, rate=83258.01)

		cj1, _plan1 = self._make_cj_with_plan(so, so_item, raw_item=raw_item, batch_no=batch_no, qty=4.0, planned_remnants=planned_remnants)
		initialize_actual_execution(cj1.name, use_planned_as_actual=0)
		cj1.reload()
		cj1.pieces[0].qty_cut = 3.0
		cj1.pieces[0].qty_broken = 1.0
		cj1.pieces[0].broken_reason = "Corner chipped during break-out"
		cj1.pieces[0].execution_notes = "Piece 4 discarded to scrap bin"

		if modify_first_remnant_to:
			ml, mw = modify_first_remnant_to
			rem0 = cj1.actual_remnants[0]
			if flt(rem0.planned_length_mm) >= flt(rem0.planned_width_mm):
				rem0.length_mm = max(ml, mw)
				rem0.width_mm = min(ml, mw)
			else:
				rem0.length_mm = ml
				rem0.width_mm = mw
			rem0.recovery_status = REMNANT_STATUS_MODIFIED
			rem0.qty = 1.0
			rem0.variance_reason = "Trimmed damaged edge"
		else:
			cj1.actual_remnants[0].recovery_status = "Recovered"
			cj1.actual_remnants[0].length_mm = planned_remnants[0][0]
			cj1.actual_remnants[0].width_mm = planned_remnants[0][1]
			cj1.actual_remnants[0].qty = 1.0

		cj1.actual_remnants[1].recovery_status = REMNANT_STATUS_DAMAGED_LOST
		cj1.actual_remnants[1].variance_reason = "Shattered on table"
		cj1.save(ignore_permissions=True)

		# 1-3: Reasons survive save & reload
		cj1.reload()
		self.assertEqual(cj1.pieces[0].broken_reason, "Corner chipped during break-out")
		self.assertEqual(cj1.pieces[0].execution_notes, "Piece 4 discarded to scrap bin")
		self.assertEqual(cj1.actual_remnants[1].variance_reason, "Shattered on table")
		if modify_first_remnant_to:
			self.assertEqual(cj1.actual_remnants[0].variance_reason, "Trimmed damaged edge")

		# 4-5: Confirm & Submit via savedocs
		confirm_cutting_execution(cj1.name)
		cj1 = frappe.get_doc("Cutting Job", cj1.name)
		self.assertAlmostEqual(flt(cj1.total_actual_cut_area_m2, 6), 2.880000, places=6)
		self.assertAlmostEqual(flt(cj1.total_actual_remnant_area_m2, 6), expected_recovered, places=6)
		self.assertAlmostEqual(flt(cj1.total_broken_area_m2, 6), 0.960000, places=6)
		self.assertAlmostEqual(flt(cj1.total_lost_remnant_area_m2, 6), expected_lost_remnant, places=6)
		self.assertAlmostEqual(flt(cj1.total_kerf_trim_waste_m2, 6), expected_kerf, places=6)
		self.assertAlmostEqual(flt(cj1.total_irrecoverable_waste_m2, 6), expected_waste, places=6)
		self.assertEqual(flt(cj1.posted_scrap_area_m2, 6), 0.0)
		savedocs(frappe.as_json(cj1.as_dict()), "Submit")
		cj1 = frappe.get_doc("Cutting Job", cj1.name)
		self.assertEqual(cj1.docstatus, 1)

		# 6-11: Draft Repack #1 stays unposted; Submitted Repack #1 posts exact qtys, scrap, balanced SLE/GL
		res1 = cj1.create_repack_stock_entry()
		cj1.reload()
		self.assertEqual(flt(cj1.posted_scrap_area_m2, 6), 0.0)
		self.assertEqual(flt(cj1.area_reconciliation_diff_m2, 6), 0.0)
		cj1.submit_repack_stock_entry()
		cj1.reload()
		se1 = frappe.get_doc("Stock Entry", res1["stock_entry"])
		wip_rows = [r for r in se1.items if r.t_warehouse and r.gf_source_item_role == "Cut WIP"]
		rem_rows = [r for r in se1.items if r.t_warehouse and r.gf_source_item_role == "Remnant"]
		scrap_rows = [r for r in se1.items if r.t_warehouse and r.gf_source_item_role == "Scrap"]
		self.assertEqual(sum(flt(r.qty) for r in wip_rows), 3.0)
		self.assertEqual(len(rem_rows), 1)
		self.assertEqual(sum(flt(r.qty) for r in scrap_rows), expected_posted_scrap)
		self.assertEqual(flt(cj1.posted_scrap_area_m2, 6), expected_posted_scrap)
		self.assertAlmostEqual(flt(cj1.area_reconciliation_diff_m2, 6), expected_diff, places=6)
		# 10-11: SLE value reconciliation (net = 0.00, 1 recovered remnant, 0 lost remnant, scrap value = 0.00) & balanced GL
		sles = frappe.db.sql(
			"""
			SELECT item_code, warehouse, actual_qty, stock_value_difference
			FROM `tabStock Ledger Entry`
			WHERE voucher_no = %s AND is_cancelled = 0
			""",
			(se1.name,),
			as_dict=True,
		)
		self.assertAlmostEqual(sum(flt(r["stock_value_difference"]) for r in sles), 0.0, places=2)
		rem_sles = [r for r in sles if r["warehouse"] == self.rem_wh]
		self.assertEqual(len(rem_sles), 1)
		self.assertEqual(flt(rem_sles[0]["actual_qty"]), 1.0)
		scrap_sles = [r for r in sles if r["warehouse"] == self.scrap_wh]
		self.assertEqual(len(scrap_sles), 1)
		self.assertAlmostEqual(flt(scrap_sles[0]["actual_qty"], 3), expected_posted_scrap, places=3)
		self.assertAlmostEqual(flt(scrap_sles[0]["stock_value_difference"]), 0.0, places=2)
		_assert_gl_balanced(self, se1.name)

		# 18: Processing 4 pieces before replacement MUST be rejected
		pj_too_many = frappe.new_doc("Glass Processing Job")
		pj_too_many.company = self.company
		pj_too_many.cutting_job = cj1.name
		pj_too_many.append("inputs", {"sales_order": so.name, "sales_order_item": so_item.name, "cut_wip_item": so_item.gf_cut_wip_item, "warehouse": self.wip_wh, "qty": 4.0})
		pj_too_many.append("outputs", {"sales_order": so.name, "sales_order_item": so_item.name, "final_item": so_item.gf_final_item or so_item.item_code, "warehouse": self.final_wh, "qty": 4.0})
		with self.assertRaisesRegex(frappe.ValidationError, "exceeds"):
			pj_too_many.insert(ignore_permissions=True)

		# 12-17: Remaining SO demand = 1; replacement CJ creates 1 piece; total accepted = 4; remaining = 0
		ds_mid = get_sales_order_item_demand_summary([so_item.name])[so_item.name]
		self.assertEqual(ds_mid["ordered_qty"], 4.0)
		self.assertEqual(ds_mid["remaining_qty"], 1.0)

		cj2, _plan2 = self._make_cj_with_plan(so, so_item, raw_item=raw_item, batch_no=batch_no, qty=1.0, planned_remnants=[(2403, 1800)])
		initialize_actual_execution(cj2.name, use_planned_as_actual=1)
		confirm_cutting_execution(cj2.name)
		cj2 = frappe.get_doc("Cutting Job", cj2.name)
		savedocs(frappe.as_json(cj2.as_dict()), "Submit")
		cj2 = frappe.get_doc("Cutting Job", cj2.name)
		cj2.create_repack_stock_entry()
		cj2.submit_repack_stock_entry()
		ds_end = get_sales_order_item_demand_summary([so_item.name])[so_item.name]
		self.assertEqual(flt(frappe.db.get_value("Sales Order Item", so_item.name, "stock_qty")), 4.0)
		self.assertEqual(ds_end["ordered_qty"], 4.0)
		self.assertEqual(ds_end["total_accepted_qty"], 4.0)
		self.assertEqual(ds_end["remaining_qty"], 0.0)

		# 19-20: Processing 5 pieces after replacement (and 2 on replacement job) rejected; PJs attributed to source jobs
		pj_five = frappe.new_doc("Glass Processing Job")
		pj_five.company = self.company
		pj_five.cutting_job = cj1.name
		pj_five.append("inputs", {"sales_order": so.name, "sales_order_item": so_item.name, "cut_wip_item": so_item.gf_cut_wip_item, "warehouse": self.wip_wh, "qty": 5.0})
		pj_five.append("outputs", {"sales_order": so.name, "sales_order_item": so_item.name, "final_item": so_item.gf_final_item or so_item.item_code, "warehouse": self.final_wh, "qty": 5.0})
		with self.assertRaisesRegex(frappe.ValidationError, "exceeds"):
			pj_five.insert(ignore_permissions=True)

		pj_two_on_cj2 = frappe.new_doc("Glass Processing Job")
		pj_two_on_cj2.company = self.company
		pj_two_on_cj2.cutting_job = cj2.name
		pj_two_on_cj2.append("inputs", {"sales_order": so.name, "sales_order_item": so_item.name, "cut_wip_item": so_item.gf_cut_wip_item, "warehouse": self.wip_wh, "qty": 2.0})
		pj_two_on_cj2.append("outputs", {"sales_order": so.name, "sales_order_item": so_item.name, "final_item": so_item.gf_final_item or so_item.item_code, "warehouse": self.final_wh, "qty": 2.0})
		with self.assertRaisesRegex(frappe.ValidationError, "exceeds"):
			pj_two_on_cj2.insert(ignore_permissions=True)

		pj_src1 = cj1.make_processing_job()["processing_job"]
		pj_src2 = cj2.make_processing_job()["processing_job"]
		self.assertEqual(frappe.db.get_value("Glass Processing Job", pj_src1, "cutting_job"), cj1.name)
		self.assertEqual(frappe.db.get_value("Glass Processing Job", pj_src2, "cutting_job"), cj2.name)
		self.assertEqual(frappe.db.get_value("Glass Processing Job Input", {"parent": pj_src1}, "qty"), 3.0)
		self.assertEqual(frappe.db.get_value("Glass Processing Job Input", {"parent": pj_src2}, "qty"), 1.0)

	def test_scenario_a_original_reference_geometry(self):
		self._run_breakage_and_replacement_scenario(
			planned_remnants=[(2403, 975), (775, 2581)],
			modify_first_remnant_to=(2403, 900),
			expected_recovered=2.162700,
			expected_lost_remnant=2.180500,
			expected_kerf=0.142601,
			expected_waste=3.283101,
			expected_posted_scrap=3.283,
			expected_diff=0.000101,
		)

	def test_scenario_b_latest_alternate_geometry(self):
		self._run_breakage_and_replacement_scenario(
			planned_remnants=[(1575, 2403), (3181, 175)],
			modify_first_remnant_to=(1575, 2200),
			expected_recovered=3.465000,
			expected_lost_remnant=0.876400,
			expected_kerf=0.144401,
			expected_waste=1.980801,
			expected_posted_scrap=1.981,
			expected_diff=-0.000199,
		)

	def test_draft_vs_posted_vs_cancelled_scrap_accuracy(self):
		raw_item = self._ensure_raw_sheet_3201x2601()
		so, so_item = self._create_so(qty_pieces=4.0)
		batch_no = self._receive_raw_batch(raw_item, qty=1.0, rate=83258.01)
		cj, _plan = self._make_cj_with_plan(so, so_item, raw_item=raw_item, batch_no=batch_no, qty=4.0, planned_remnants=[(1575, 2403), (3181, 175)])
		initialize_actual_execution(cj.name, use_planned_as_actual=1)
		confirm_cutting_execution(cj.name)
		cj = frappe.get_doc("Cutting Job", cj.name)
		savedocs(frappe.as_json(cj.as_dict()), "Submit")
		cj = frappe.get_doc("Cutting Job", cj.name)

		# Confirmed awaiting repack: physical waste = 0.144401, posted = 0, diff = 0
		self.assertEqual(flt(cj.calculated_waste_area_m2, 6), 0.144401)
		self.assertEqual(flt(cj.posted_scrap_area_m2, 6), 0.0)
		self.assertEqual(flt(cj.area_reconciliation_diff_m2, 6), 0.0)

		# Draft Repack #1: still unposted!
		res = cj.create_repack_stock_entry()
		cj.reload()
		self.assertEqual(flt(cj.posted_scrap_area_m2, 6), 0.0)
		self.assertEqual(flt(cj.area_reconciliation_diff_m2, 6), 0.0)
		_cols, rows, *_ = run_yield_waste({"company": self.company, "cutting_job": cj.name})
		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0]["scrap_posting_status"], "Unposted (Draft Repack)")
		self.assertEqual(rows[0]["projected_scrap_m2"], 0.144)
		self.assertEqual(rows[0]["posted_scrap_m2"], 0.0)
		self.assertEqual(rows[0]["reconciliation_diff_m2"], 0.0)

		# Submitted Repack #1: posted = 0.144, diff = +0.000401
		cj.submit_repack_stock_entry()
		cj.reload()
		self.assertEqual(flt(cj.posted_scrap_area_m2, 6), 0.144)
		self.assertAlmostEqual(flt(cj.area_reconciliation_diff_m2, 6), 0.000401, places=6)
		_cols, rows, *_ = run_yield_waste({"company": self.company, "cutting_job": cj.name})
		self.assertEqual(rows[0]["scrap_posting_status"], "Posted")
		self.assertEqual(rows[0]["posted_scrap_m2"], 0.144)
		self.assertAlmostEqual(rows[0]["reconciliation_diff_m2"], 0.000401, places=6)

		# Cancelled Repack #1: posted resets to 0, diff resets to 0, physical waste preserved!
		frappe.get_doc("Stock Entry", res["stock_entry"]).cancel()
		cj.reload()
		self.assertEqual(flt(cj.calculated_waste_area_m2, 6), 0.144401)
		self.assertEqual(flt(cj.posted_scrap_area_m2, 6), 0.0)
		self.assertEqual(flt(cj.area_reconciliation_diff_m2, 6), 0.0)
		_cols, rows, *_ = run_yield_waste({"company": self.company, "cutting_job": cj.name})
		self.assertEqual(rows[0]["scrap_posting_status"], "Unposted")
		self.assertEqual(rows[0]["posted_scrap_m2"], 0.0)

	def test_processing_eligibility_hardening_all_cases(self):
		raw_item = self._ensure_raw_sheet_3201x2601()
		so, so_item = self._create_so(qty_pieces=4.0)
		batch_no = self._receive_raw_batch(raw_item, qty=2.0, rate=83258.01)
		cj, _plan = self._make_cj_with_plan(so, so_item, raw_item=raw_item, batch_no=batch_no, qty=4.0, planned_remnants=[(1575, 2403), (3181, 175)])
		initialize_actual_execution(cj.name, use_planned_as_actual=1)
		confirm_cutting_execution(cj.name)
		cj = frappe.get_doc("Cutting Job", cj.name)
		savedocs(frappe.as_json(cj.as_dict()), "Submit")
		cj = frappe.get_doc("Cutting Job", cj.name)

		# 1. Empty linked draft before Repack #1 -> REJECTED
		empty_pj = frappe.new_doc("Glass Processing Job")
		empty_pj.company = self.company
		empty_pj.cutting_job = cj.name
		with self.assertRaisesRegex(frappe.ValidationError, "Repack #1|no submitted cutting stock movement"):
			empty_pj.insert(ignore_permissions=True)

		# 2. Populated linked draft before Repack #1 -> REJECTED
		pop_pj = frappe.new_doc("Glass Processing Job")
		pop_pj.company = self.company
		pop_pj.cutting_job = cj.name
		pop_pj.append("inputs", {"sales_order": so.name, "sales_order_item": so_item.name, "cut_wip_item": so_item.gf_cut_wip_item, "warehouse": self.wip_wh, "qty": 1.0})
		pop_pj.append("outputs", {"sales_order": so.name, "sales_order_item": so_item.name, "final_item": so_item.gf_final_item or so_item.item_code, "warehouse": self.final_wh, "qty": 1.0})
		with self.assertRaisesRegex(frappe.ValidationError, "Repack #1|no submitted cutting stock movement"):
			pop_pj.insert(ignore_permissions=True)

		# 3. Eligible Processing Job after Repack #1 -> ACCEPTED
		cj.create_repack_stock_entry()
		cj.submit_repack_stock_entry()
		full_pj = frappe.new_doc("Glass Processing Job")
		full_pj.company = self.company
		full_pj.cutting_job = cj.name
		full_pj.append("inputs", {"sales_order": so.name, "sales_order_item": so_item.name, "cut_wip_item": so_item.gf_cut_wip_item, "warehouse": self.wip_wh, "qty": 4.0})
		full_pj.append("outputs", {"sales_order": so.name, "sales_order_item": so_item.name, "final_item": so_item.gf_final_item or so_item.item_code, "warehouse": self.final_wh, "qty": 4.0})
		full_pj.insert(ignore_permissions=True)
		self.assertTrue(full_pj.name)

		# 5. Fully allocated Cut WIP -> REJECTED (both empty and populated)
		extra_empty = frappe.new_doc("Glass Processing Job")
		extra_empty.company = self.company
		extra_empty.cutting_job = cj.name
		with self.assertRaisesRegex(frappe.ValidationError, "already allocated"):
			extra_empty.insert(ignore_permissions=True)

		# 4. Zero accepted output (all-broken with remnants) -> REJECTED
		so0, so0_item = self._create_so(qty_pieces=4.0)
		cj0, _p0 = self._make_cj_with_plan(so0, so0_item, raw_item=raw_item, batch_no=batch_no, qty=4.0, planned_remnants=[(2403, 900)])
		initialize_actual_execution(cj0.name, use_planned_as_actual=0)
		cj0.reload()
		cj0.pieces[0].qty_cut = 0.0
		cj0.pieces[0].qty_broken = 4.0
		cj0.pieces[0].broken_reason = "All pieces shattered"
		cj0.actual_remnants[0].recovery_status = "Recovered"
		cj0.actual_remnants[0].length_mm = 2403.0
		cj0.actual_remnants[0].width_mm = 900.0
		cj0.actual_remnants[0].qty = 1.0
		cj0.save(ignore_permissions=True)
		confirm_cutting_execution(cj0.name)
		cj0 = frappe.get_doc("Cutting Job", cj0.name)
		savedocs(frappe.as_json(cj0.as_dict()), "Submit")
		cj0 = frappe.get_doc("Cutting Job", cj0.name)
		cj0.create_repack_stock_entry()
		cj0.submit_repack_stock_entry()
		zero_pj = frappe.new_doc("Glass Processing Job")
		zero_pj.company = self.company
		zero_pj.cutting_job = cj0.name
		with self.assertRaisesRegex(frappe.ValidationError, "zero eligible posted Cut WIP"):
			zero_pj.insert(ignore_permissions=True)

		# 6. Existing empty legacy draft resolution (unlink & delete) + reject on populated
		with self.assertRaisesRegex(frappe.ValidationError, "not an empty legacy draft"):
			resolve_empty_legacy_processing_draft(full_pj.name, action="delete")

		legacy_unlink = frappe.new_doc("Glass Processing Job")
		legacy_unlink.company = self.company
		legacy_unlink.cutting_job = cj.name
		legacy_unlink.db_insert()
		res_u = resolve_empty_legacy_processing_draft(legacy_unlink.name, action="unlink", reason="Audit cleanup")
		self.assertTrue(res_u["ok"])
		self.assertIsNone(frappe.db.get_value("Glass Processing Job", legacy_unlink.name, "cutting_job"))

		legacy_del = frappe.new_doc("Glass Processing Job")
		legacy_del.company = self.company
		legacy_del.cutting_job = cj.name
		legacy_del.db_insert()
		res_d = resolve_empty_legacy_processing_draft(legacy_del.name, action="delete", reason="Remove orphan draft")
		self.assertTrue(res_d["ok"])
		self.assertFalse(frappe.db.exists("Glass Processing Job", legacy_del.name))

		# 7. Existing supported manual standalone processing (cutting_job = None) -> ACCEPTED
		manual_pj = frappe.new_doc("Glass Processing Job")
		manual_pj.company = self.company
		manual_pj.append("inputs", {"sales_order": so.name, "sales_order_item": so_item.name, "cut_wip_item": so_item.gf_cut_wip_item, "warehouse": self.wip_wh, "qty": 1.0})
		manual_pj.append("outputs", {"sales_order": so.name, "sales_order_item": so_item.name, "final_item": so_item.gf_final_item or so_item.item_code, "warehouse": self.final_wh, "qty": 1.0})
		manual_pj.insert(ignore_permissions=True)
		self.assertTrue(manual_pj.name)

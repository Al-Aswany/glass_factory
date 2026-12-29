"""Real Frappe + MariaDB integration tests for OPT-2.5.1.

Executes ONLY against an isolated validation site (never preprod/production).
Every test runs inside a database savepoint and rolls back completely in tearDown,
leaving zero persistent fixtures, zero emails, and zero background jobs.
"""

from __future__ import annotations

import datetime
import json
import unittest

import frappe
from frappe.desk.form.save import savedocs
from frappe.utils import add_days, today

from glass_factory.glass_factory.cutting_execution import (
	EXECUTION_STATUS_IN_PROGRESS,
	REMNANT_STATUS_DAMAGED_LOST,
	REMNANT_STATUS_MODIFIED,
	confirm_cutting_execution,
	get_sales_order_item_demand_summary,
	initialize_actual_execution,
	reopen_cutting_execution,
)
from glass_factory.glass_factory.optimization.api import clear_cutting_plan
from glass_factory.glass_factory.optimization.exceptions import OptimizationStaleError
from glass_factory.glass_factory.optimization.lifecycle import apply_plan_to_job_object
from glass_factory.glass_factory.optimization.models import ApplyPreview
from glass_factory.glass_factory.report.glass_production_progress_report.glass_production_progress_report import (
	build_progress_row,
	get_sales_order_item_stock_progress,
)
from glass_factory.install import sync_sales_order_item_production_field_hygiene


class TestOPT251FrappeIntegration(unittest.TestCase):
	"""Real Frappe Document & MariaDB lifecycle tests (savepoint-rolled-back)."""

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
		self._sp = f"opt251_{frappe.generate_hash(length=8)}"
		frappe.db.savepoint(self._sp)
		frappe.set_user("Administrator")
		# Temporarily bypass payment gate inside this rolled-back savepoint if enabled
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

	def _create_synthetic_so(self, *, qty_pieces: float = 4.0):
		"""Clone an existing glass SO inside the savepoint with fresh qty and cleared links."""
		sample_soi = frappe.db.sql(
			"""
			SELECT soi.parent
			FROM `tabSales Order Item` soi
			INNER JOIN `tabSales Order` so ON so.name = soi.parent
			WHERE so.docstatus = 1 AND soi.gf_is_glass_item = 1 AND soi.gf_raw_sheet_item IS NOT NULL
			  AND soi.gf_raw_sheet_item != '' AND soi.gf_cut_wip_item IS NOT NULL
			  AND so.company = %s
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
		# Adjust qty in selling UOM to match exact piece count
		cf = float(item_row.conversion_factor or 1.0)
		item_row.qty = round(qty_pieces / cf, 6) if cf else qty_pieces
		item_row.stock_qty = qty_pieces
		item_row.rate = float(item_row.rate or 10000.0)
		item_row.gf_cutting_job = None
		item_row.gf_processing_job = None
		item_row.gf_cut_qty = 0.0
		item_row.gf_processed_qty = 0.0
		item_row.gf_delivered_qty = 0.0
		so.insert(ignore_permissions=True)
		so.submit()
		return so, so.items[0]

	def _receive_raw_batch(self, raw_item: str, qty: float = 2.0, rate: float = 83258.01) -> str:
		batch = frappe.new_doc("Batch")
		batch.item = raw_item
		batch.batch_id = f"GF-OPT251-{frappe.generate_hash(length=8)}"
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

	def _create_draft_cj(self, so, so_item, *, batch_no: str, qty: float = 1.0, length_mm: float = 3210.0, width_mm: float = 2250.0, add_source: bool = True):
		cj = frappe.new_doc("Cutting Job")
		cj.company = so.company
		cj.status = "Planned"
		cj.append("sales_orders", {"sales_order": so.name, "customer": so.customer, "delivery_date": so.delivery_date})
		cj.append(
			"pieces",
			{
				"sales_order": so.name,
				"sales_order_item": so_item.name,
				"glass_specification": so_item.gf_glass_specification,
				"raw_sheet_item": so_item.gf_raw_sheet_item,
				"cut_wip_item": so_item.gf_cut_wip_item,
				"final_item": so_item.gf_final_item or so_item.item_code,
				"length_mm": so_item.gf_length_mm or 1200.0,
				"width_mm": so_item.gf_width_mm or 800.0,
				"qty_required": qty,
				"qty_assigned": qty,
				"qty_planned": qty,
				"qty_cut": 0.0,
				"qty_broken": 0.0,
			},
		)
		if add_source:
			cj.append(
				"source_sheets",
				{
					"item_code": so_item.gf_raw_sheet_item,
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

	def _make_fake_applied_plan(self, cj_name: str):
		plan = frappe.new_doc("Glass Cutting Plan")
		plan.cutting_job = cj_name
		plan.company = self.company
		plan.revision_number = 1
		plan.plan_status = "Applied"
		plan.provider = "PackingSolver"
		plan.is_valid = 1
		plan.is_complete = 1
		plan.shop_floor_ready = 1
		plan.plan_payload_json = "{}"
		plan.plan_digest = "digest"
		plan.input_fingerprint = "fp"
		plan.flags.gf_opt2_server_write = True
		plan.insert(ignore_permissions=True)
		return plan

	def test_confirm_and_savedocs_submit_full_and_partial_breakage(self):
		so, so_item = self._create_synthetic_so(qty_pieces=4.0)
		batch_no = self._receive_raw_batch(so_item.gf_raw_sheet_item, qty=2.0)

		# 1. Partial breakage (3 accepted, 1 broken) + modified + lost remnants -> reload -> savedocs Submit
		cj = self._create_draft_cj(so, so_item, batch_no=batch_no, qty=4.0, length_mm=3201.0, width_mm=2601.0)
		initialize_actual_execution(cj.name, use_planned_as_actual=0)
		cj.reload()
		cj.pieces[0].qty_cut = 3.0
		cj.pieces[0].qty_broken = 1.0
		cj.pieces[0].broken_reason = "Edge snap breakage"
		cj.append(
			"actual_remnants",
			{
				"source_sheet_ref": "SHEET-001",
				"source_sheet_instance_uid": "SHEET-001#ROW",
				"recovery_status": REMNANT_STATUS_MODIFIED,
				"length_mm": 2403.0,
				"width_mm": 900.0,
				"qty": 1.0,
				"variance_reason": "Trimmed edge",
			},
		)
		cj.append(
			"actual_remnants",
			{
				"source_sheet_ref": "SHEET-001",
				"source_sheet_instance_uid": "SHEET-001#ROW",
				"recovery_status": REMNANT_STATUS_DAMAGED_LOST,
				"planned_length_mm": 775.0,
				"planned_width_mm": 2581.0,
				"planned_qty": 1.0,
				"planned_area_m2": 2.000275,
				"variance_reason": "Cracked",
			},
		)
		cj.save(ignore_permissions=True)
		conf = confirm_cutting_execution(cj.name)
		self.assertTrue(conf["ok"])
		self.assertTrue(conf["modified"])

		reloaded = frappe.get_doc("Cutting Job", cj.name)
		orig_ts = reloaded.execution_confirmed_on
		orig_by = reloaded.execution_confirmed_by
		orig_fp = reloaded.execution_fingerprint
		savedocs(frappe.as_json(reloaded.as_dict()), "Submit")

		submitted = frappe.get_doc("Cutting Job", cj.name)
		self.assertEqual(submitted.docstatus, 1)
		self.assertEqual(submitted.execution_confirmed_on, orig_ts)
		self.assertEqual(submitted.execution_confirmed_by, orig_by)
		self.assertEqual(submitted.execution_fingerprint, orig_fp)

		# 2. Replacement job (1 piece, planned-as-actual) -> whole-second Desk string submit preserves microseconds
		cj2 = self._create_draft_cj(so, so_item, batch_no=batch_no, qty=1.0, length_mm=3201.0, width_mm=2601.0)
		initialize_actual_execution(cj2.name, use_planned_as_actual=1)
		confirm_cutting_execution(cj2.name)
		rel2 = frappe.get_doc("Cutting Job", cj2.name)
		orig_ts2 = rel2.execution_confirmed_on
		payload2 = json.loads(frappe.as_json(rel2.as_dict()))
		payload2["execution_confirmed_on"] = orig_ts2.strftime("%Y-%m-%d %H:%M:%S")
		savedocs(json.dumps(payload2), "Submit")

		sub2 = frappe.get_doc("Cutting Job", cj2.name)
		self.assertEqual(sub2.docstatus, 1)
		self.assertEqual(sub2.execution_confirmed_on, orig_ts2)

	def test_tampering_and_invalid_states_rejected_via_savedocs(self):
		so, so_item = self._create_synthetic_so(qty_pieces=1.0)
		batch_no = self._receive_raw_batch(so_item.gf_raw_sheet_item, qty=1.0)

		cj = self._create_draft_cj(so, so_item, batch_no=batch_no, qty=1.0)
		# Unconfirmed submit rejected
		with self.assertRaisesRegex(frappe.ValidationError, "Confirm Actual Cutting Execution"):
			savedocs(frappe.as_json(cj.as_dict()), "Submit")

		initialize_actual_execution(cj.name, use_planned_as_actual=1)
		cj.reload()
		stale_mod = str(cj.modified)
		confirm_cutting_execution(cj.name)

		# Duplicate confirmation rejected
		with self.assertRaisesRegex(frappe.ValidationError, "already Confirmed"):
			confirm_cutting_execution(cj.name)

		# Stale expected_modified rejected
		with self.assertRaises(OptimizationStaleError):
			reopen_cutting_execution(cj.name, reason="stale test", expected_modified=stale_mod)

		reloaded = frappe.get_doc("Cutting Job", cj.name)
		orig_ts = reloaded.execution_confirmed_on
		base = json.loads(frappe.as_json(reloaded.as_dict()))

		# Intentional tampering rejected (use existing user "Guest" for identity test so
		# our PermissionError guard runs instead of LinkValidationError)
		for field, bad_val in [
			("execution_confirmed_on", str(orig_ts + datetime.timedelta(seconds=1))),
			("execution_confirmed_on", orig_ts.strftime("%Y-%m-%d %H:%M:%S.000000")),
			("execution_confirmed_on", str(orig_ts + datetime.timedelta(microseconds=1))),
			("execution_confirmed_on", None),
			("execution_confirmed_by", "Guest"),
			("execution_status", EXECUTION_STATUS_IN_PROGRESS),
			("execution_fingerprint", "0" * 64),
		]:
			tampered = dict(base)
			tampered[field] = bad_val
			with self.assertRaises(frappe.PermissionError, msg=f"Should reject {field}={bad_val!r}"):
				savedocs(json.dumps(tampered), "Submit")

		# Reopened execution submit rejected
		reopen_cutting_execution(cj.name, reason="testing reopen guard")
		reopened = frappe.get_doc("Cutting Job", cj.name)
		with self.assertRaisesRegex(frappe.ValidationError, "Confirm Actual Cutting Execution"):
			savedocs(frappe.as_json(reopened.as_dict()), "Submit")

	def test_progress_report_and_processing_eligibility_across_real_repacks(self):
		so, so_item = self._create_synthetic_so(qty_pieces=4.0)
		batch_no = self._receive_raw_batch(so_item.gf_raw_sheet_item, qty=2.0)
		spec = {"name": so_item.gf_glass_specification, "customer": so.customer, "company": self.company}
		so_row = {
			"name": so_item.name,
			"sales_order": so.name,
			"qty": so_item.qty,
			"stock_qty": so_item.stock_qty,
			"gf_cut_qty": 0.0,
			"gf_processed_qty": 0.0,
			"gf_delivered_qty": 0.0,
			"gf_cutting_job": "",
			"gf_processing_job": "",
			"customer": so.customer,
			"company": self.company,
		}

		def _snap():
			ds = get_sales_order_item_demand_summary([so_item.name])[so_item.name]
			ss = get_sales_order_item_stock_progress([so_item.name])[so_item.name]
			return build_progress_row(spec, so_row, {}, demand_summary=ds, stock_summary=ss)

		# Planned
		cj = self._create_draft_cj(so, so_item, batch_no=batch_no, qty=4.0, length_mm=3201.0, width_mm=2601.0)
		r = _snap()
		self.assertEqual((r["qty_accepted"], r["qty_awaiting_repack"], r["qty_posted_cut_wip"], r["qty_ready_for_processing"]), (0.0, 0.0, 0.0, 0.0))
		self.assertEqual(r["current_stage"], "Planned")

		# Confirmed (3 accepted, 1 broken) — awaiting Repack #1
		initialize_actual_execution(cj.name, use_planned_as_actual=0)
		cj.reload()
		cj.pieces[0].qty_cut = 3.0
		cj.pieces[0].qty_broken = 1.0
		cj.pieces[0].broken_reason = "Breakage"
		cj.save(ignore_permissions=True)
		confirm_cutting_execution(cj.name)
		r = _snap()
		self.assertEqual((r["qty_accepted"], r["qty_awaiting_repack"], r["qty_posted_cut_wip"], r["qty_ready_for_processing"]), (3.0, 3.0, 0.0, 0.0))
		self.assertEqual(r["current_stage"], "Execution Confirmed — Awaiting Repack")

		# Submit Cutting Job via savedocs — STILL awaiting Repack #1
		cj.reload()
		savedocs(frappe.as_json(cj.as_dict()), "Submit")
		r = _snap()
		self.assertEqual((r["qty_accepted"], r["qty_awaiting_repack"], r["qty_posted_cut_wip"], r["qty_ready_for_processing"]), (3.0, 3.0, 0.0, 0.0))
		self.assertEqual(r["current_stage"], "Cutting Submitted — Awaiting Repack")

		# Direct Processing Job creation MUST be blocked before Repack #1 is submitted!
		gpj_blocked = frappe.new_doc("Glass Processing Job")
		gpj_blocked.company = self.company
		gpj_blocked.cutting_job = cj.name
		gpj_blocked.append("inputs", {"sales_order": so.name, "sales_order_item": so_item.name, "cut_wip_item": so_item.gf_cut_wip_item, "warehouse": self.wip_wh, "qty": 1.0})
		gpj_blocked.append("outputs", {"sales_order": so.name, "sales_order_item": so_item.name, "final_item": so_item.gf_final_item or so_item.item_code, "warehouse": self.final_wh, "qty": 1.0})
		with self.assertRaisesRegex(frappe.ValidationError, "no submitted cutting stock movement"):
			gpj_blocked.insert(ignore_permissions=True)

		# Draft Repack #1 — STILL 0 posted WIP
		cj.reload()
		se_res = cj.create_repack_stock_entry()
		r = _snap()
		self.assertEqual((r["qty_accepted"], r["qty_awaiting_repack"], r["qty_posted_cut_wip"], r["qty_ready_for_processing"]), (3.0, 3.0, 0.0, 0.0))
		self.assertEqual(r["current_stage"], "Cutting Submitted — Awaiting Repack")

		# Submit Repack #1 — now 3 posted WIP & 3 ready for processing!
		cj.submit_repack_stock_entry()
		r = _snap()
		self.assertEqual((r["qty_accepted"], r["qty_awaiting_repack"], r["qty_posted_cut_wip"], r["qty_ready_for_processing"]), (3.0, 0.0, 3.0, 3.0))
		self.assertEqual(r["current_stage"], "Cut WIP")
		self.assertEqual(r["cutting_stock_entry"], se_res["stock_entry"])

		# Create a draft Processing Job consuming 2 of the 3 posted pieces -> ready drops to 1
		gpj = frappe.new_doc("Glass Processing Job")
		gpj.company = self.company
		gpj.cutting_job = cj.name
		gpj.status = "Ready for Processing"
		gpj.append("inputs", {"sales_order": so.name, "sales_order_item": so_item.name, "cut_wip_item": so_item.gf_cut_wip_item, "warehouse": self.wip_wh, "qty": 2.0})
		gpj.append("outputs", {"sales_order": so.name, "sales_order_item": so_item.name, "final_item": so_item.gf_final_item or so_item.item_code, "warehouse": self.final_wh, "qty": 2.0})
		gpj.insert(ignore_permissions=True)
		r = _snap()
		self.assertEqual((r["qty_accepted"], r["qty_awaiting_repack"], r["qty_posted_cut_wip"], r["qty_ready_for_processing"]), (3.0, 0.0, 3.0, 1.0))

		# Delete draft PJ and cancel Repack #1 — drops posted WIP & ready back to 0 while preserving physical acceptance=3!
		frappe.delete_doc("Glass Processing Job", gpj.name, force=True, ignore_permissions=True)
		se1 = frappe.get_doc("Stock Entry", se_res["stock_entry"])
		se1.cancel()
		r = _snap()
		self.assertEqual((r["qty_accepted"], r["qty_awaiting_repack"], r["qty_posted_cut_wip"], r["qty_ready_for_processing"]), (3.0, 3.0, 0.0, 0.0))
		self.assertEqual(r["current_stage"], "Cutting Submitted — Awaiting Repack")

	def test_clear_plan_refreshes_area_and_restores_replaced_manual_row_in_db(self):
		so, so_item = self._create_synthetic_so(qty_pieces=1.0)
		batch_no = self._receive_raw_batch(so_item.gf_raw_sheet_item, qty=1.0)

		def _proj(plan_name):
			return {
				"source_sheets": [{
					"item_code": so_item.gf_raw_sheet_item, "source_role": "Raw Sheet", "warehouse": self.raw_wh,
					"batch_no": batch_no, "length_mm": 3210.0, "width_mm": 2250.0, "qty_consumed": 1.0,
					"gf_generated_by_plan": plan_name, "gf_source_ownership": "generated", "gf_plan_row_digest": "",
				}],
				"optimization_used_sheets": [{"sheet_id": "SHEET-001", "used_qty": 1.0}],
				"optimization_placed_pieces": [{"piece_id": "P1", "item_code": so_item.item_code, "length_mm": 1200.0, "width_mm": 800.0, "qty": 1.0, "source_sheet_id": "SHEET-001"}],
				"optimization_remnants": [{"source_sheet_id": "SHEET-001", "length_mm": 2000.0, "width_mm": 2200.0, "qty": 1.0}],
				"optimization_waste_area_m2": 1.8625,
			}

		# Empty demand-only draft
		cj_empty = self._create_draft_cj(so, so_item, batch_no=batch_no, qty=1.0, add_source=False)
		p_empty = self._make_fake_applied_plan(cj_empty.name)
		apply_plan_to_job_object(cj_empty, p_empty, projected=_proj(p_empty.name))
		cj_empty.flags.gf_opt2_server_write = True
		cj_empty.save(ignore_permissions=True)
		self.assertEqual(cj_empty.total_raw_area_m2, 7.2225)
		res_empty = clear_cutting_plan(cj_empty.name, confirmed=1, expected_modified=str(cj_empty.modified))
		cj_empty.reload()
		self.assertEqual(len(cj_empty.source_sheets), 0)
		self.assertEqual(cj_empty.total_raw_area_m2, 0.0)
		self.assertEqual(res_empty["area_summary"]["total_raw_area_m2"], 0.0)

		# Manual source replaced on Apply -> restored in DB on Clear Plan (use fresh SO item)
		so_man, so_item_man = self._create_synthetic_so(qty_pieces=1.0)
		cj_man = self._create_draft_cj(so_man, so_item_man, batch_no="", qty=1.0, length_mm=3210.0, width_mm=2250.0, add_source=True)
		p_man = self._make_fake_applied_plan(cj_man.name)
		prev = ApplyPreview(
			cutting_job=cj_man.name, plan_name=p_man.name, revision_number=1, can_apply=True,
			reconciliation_rows=[{"existing_row": "SRC-001", "proposed_action": "replace_manual"}],
		)
		proj_man = _proj(p_man.name)
		proj_man["source_sheets"][0]["item_code"] = so_item_man.gf_raw_sheet_item
		apply_plan_to_job_object(cj_man, p_man, projected=proj_man, preview=prev)
		cj_man.flags.gf_opt2_server_write = True
		cj_man.save(ignore_permissions=True)
		res_man = clear_cutting_plan(cj_man.name, confirmed=1, expected_modified=str(cj_man.modified))
		cj_man.reload()
		self.assertEqual(len(cj_man.source_sheets), 1)
		self.assertFalse(cj_man.source_sheets[0].batch_no)
		self.assertEqual(cj_man.total_raw_area_m2, 7.2225)
		self.assertEqual(res_man["area_summary"]["source_sheets_count"], 1)

	def test_sales_order_duplication_hygiene_preserves_commercial_and_resets_production(self):
		existing = frappe.db.get_value(
			"Sales Order Item",
			{"gf_cutting_job": ["is", "set"], "docstatus": 1},
			["parent", "name"],
			as_dict=True,
		)
		self.assertTrue(existing, "Expected a historical SO with production tracking fields")
		orig = frappe.get_doc("Sales Order", existing["parent"])
		orig_row = next(r for r in orig.items if r.name == existing["name"])
		orig_cj = orig_row.gf_cutting_job
		orig_spec = orig_row.gf_glass_specification

		# 1. Even with ignore_no_copy=True, before_insert resets all 5 operational fields
		dup_forced = frappe.copy_doc(orig, ignore_no_copy=True)
		dup_forced.docstatus = 0
		dup_forced.delivery_date = add_days(today(), 7)
		for r in dup_forced.items:
			r.docstatus = 0
			r.delivery_date = add_days(today(), 7)
		dup_forced.insert(ignore_permissions=True)
		reloaded = frappe.get_doc("Sales Order", dup_forced.name)
		r0 = next(r for r in reloaded.items if r.gf_glass_specification == orig_spec)
		self.assertEqual(r0.gf_glass_specification, orig_spec)
		self.assertFalse(r0.gf_cutting_job)
		self.assertFalse(r0.gf_processing_job)
		self.assertEqual(r0.gf_cut_qty, 0.0)
		self.assertEqual(r0.gf_processed_qty, 0.0)
		self.assertEqual(r0.gf_delivered_qty, 0.0)

		# 2. After idempotent hygiene sync, copy_doc(ignore_no_copy=False) clears fields BEFORE save
		sync_sales_order_item_production_field_hygiene()
		dup_clean = frappe.copy_doc(orig, ignore_no_copy=False)
		rc = next(r for r in dup_clean.items if r.gf_glass_specification == orig_spec)
		self.assertEqual(rc.gf_glass_specification, orig_spec)
		self.assertIsNone(rc.gf_cutting_job)
		self.assertIsNone(rc.gf_processing_job)
		self.assertFalse(rc.gf_cut_qty)
		self.assertFalse(rc.gf_processed_qty)
		self.assertFalse(rc.gf_delivered_qty)

		# Original SO untouched
		orig_after = frappe.get_doc("Sales Order", orig.name)
		orig_row_after = next(r for r in orig_after.items if r.name == orig_row.name)
		self.assertEqual(orig_row_after.gf_cutting_job, orig_cj)

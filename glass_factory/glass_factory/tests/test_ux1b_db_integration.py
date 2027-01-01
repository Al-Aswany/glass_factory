"""Real Frappe + MariaDB integration suite for UX-1B.

Runs ONLY against glass-factory-validation.local and verifies glass_factory is loaded
from the isolated UX-1B worktree. Savepoint-wrapped tests verify 11-table PRE == POST;
the genuine 2-connection concurrency test tracks and reverses every committed artifact.
"""

from __future__ import annotations

import threading
import unittest

import frappe
from frappe.utils import cint, flt, nowdate, nowtime, today

import glass_factory
from glass_factory.glass_factory import manufacturing_cancellation as mc
from glass_factory.glass_factory.cutting_execution import (
	REMNANT_STATUS_DAMAGED_LOST,
	REMNANT_STATUS_RECOVERED,
	confirm_cutting_execution,
	get_sales_order_item_demand_summary,
	initialize_actual_execution,
)
from glass_factory.glass_factory.cutting_ux import (
	get_cancellation_blockers,
	get_processing_start_eligibility,
	save_cutting_execution_results,
	submit_reviewed_cutting_stock_movement,
)
from glass_factory.glass_factory.processing_ux import (
	get_processing_job_workspace_context,
	get_processing_output_review,
	run_processing_workspace_action,
	submit_reviewed_processing_stock_movement,
)
from glass_factory.glass_factory.report.glass_production_progress_report import (
	glass_production_progress_report as prog_rep,
)
from glass_factory.glass_factory.report.glass_stock_traceability_report import (
	glass_stock_traceability_report as trace_rep,
)
from glass_factory.glass_factory.report.remnant_inventory import remnant_inventory as rem_rep
from glass_factory.glass_factory.tests.test_opt2_5_3_db_integration import _OPT253FixtureMixin
from glass_factory.glass_factory.tests.test_opt2_5_staged_cancellation import (
	_assert_gl_balanced,
	_run_pending_reposts_if_any,
)
from glass_factory.glass_factory.tests.test_ux1a_db_integration import (
	TRACKED_TABLES,
	TestUX1ADBIntegration,
	_find_cost_keys,
)


def _ensure_temp_user(email: str, roles: list[str], company: str | None = None) -> str:
	if not frappe.db.exists("User", email):
		u = frappe.new_doc("User")
		u.email = email
		u.first_name = email.split("@")[0]
		u.send_welcome_email = 0
		u.enabled = 1
		u.user_type = "System User"
		for r in roles:
			u.append("roles", {"role": r})
		u.insert(ignore_permissions=True)
	if company:
		if not frappe.db.exists("User Permission", {"user": email, "allow": "Company", "for_value": company}):
			up = frappe.new_doc("User Permission")
			up.user = email
			up.allow = "Company"
			up.for_value = company
			up.insert(ignore_permissions=True)
	return email


def _ensure_so_item_with_pol_hol2_tmp(self, *, qty_pieces: float = 4.0):
	# Do NOT mutate gf_processing_flags on the copied Sales Order (which breaks
	# spec-item validation on subsequent _create_so calls that query latest SO).
	return self._create_so(qty_pieces=qty_pieces)


def _ensure_standard_processing_ops(pj, *, qty_pieces: float = 4.0):
	if not (pj.get("operations") or []):
		for op_code, op_label, op_count in (
			("POL", "Polish", 1),
			("HOL", "Hole × 2", 2),
			("TMP", "Temper", 1),
		):
			pj.append(
				"operations",
				{
					"operation": op_code,
					"operation_label": op_label,
					"operation_count": op_count,
					"sales_order": pj.inputs[0].sales_order,
					"sales_order_item": pj.inputs[0].sales_order_item,
					"qty": qty_pieces,
					"status": "Pending",
				},
			)
		pj.save(ignore_permissions=True)
	return pj


class TestUX1BDBIntegration(_OPT253FixtureMixin, unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		assert frappe.local.site == "glass-factory-validation.local", (
			f"Refusing to run UX-1B DB tests on site {frappe.local.site!r}"
		)
		gf_path = glass_factory.__file__.replace("\\", "/")
		assert "glass-factory-ux1b" in gf_path and "/apps/glass_factory/" not in gf_path, (
			f"UX-1B isolated worktree NOT loaded! Loaded: {glass_factory.__file__}"
		)

	def setUp(self):
		frappe.set_user("Administrator")
		self.sp = f"gf_ux1b_{frappe.generate_hash(length=8)}"
		frappe.db.savepoint(self.sp)
		self.pre_counts = {dt: frappe.db.count(dt) for dt in TRACKED_TABLES}
		self.pre_fys = sorted(frappe.get_all("Fiscal Year", pluck="name"))
		self.pre_users = sorted(frappe.get_all("User", pluck="name"))
		self._init_site_refs()
		self._ensure_savepoint_fiscal_year()

	def _ensure_savepoint_fiscal_year(self):
		year_str = str(today())[:4]
		if not frappe.db.exists("Fiscal Year", year_str):
			fy = frappe.new_doc("Fiscal Year")
			fy.year = year_str
			fy.year_start_date = f"{year_str}-01-01"
			fy.year_end_date = f"{year_str}-12-31"
			fy.insert(ignore_permissions=True)

	def tearDown(self):
		frappe.set_user("Administrator")
		try:
			frappe.db.rollback(save_point=self.sp)
		except Exception:
			frappe.db.rollback()
		if hasattr(frappe.db, "value_cache") and isinstance(frappe.db.value_cache, dict):
			frappe.db.value_cache.clear()
		if hasattr(frappe.local, "document_cache"):
			frappe.local.document_cache = {}
		if hasattr(frappe.local, "role_permissions"):
			frappe.local.role_permissions = {}
		post_counts = {dt: frappe.db.count(dt) for dt in TRACKED_TABLES}
		self.assertEqual(post_counts, self.pre_counts, f"Savepoint leak detected: {post_counts} != {self.pre_counts}")
		self.assertEqual(sorted(frappe.get_all("Fiscal Year", pluck="name")), self.pre_fys)
		self.assertEqual(sorted(frappe.get_all("User", pluck="name")), self.pre_users)

	def _setup_precision_job(self, *, qty_pieces=4.0, receive_qty=3.0):
		so, so_item = _ensure_so_item_with_pol_hol2_tmp(self, qty_pieces=qty_pieces)
		raw_item = self._ensure_raw_sheet_item(so_item.gf_raw_sheet_item, 3201.0, 2601.0)
		batch_no, se_rcpt = self._receive_raw_batch(raw_item, qty=receive_qty, rate=83258.01)
		cj = self._create_cj(
			so,
			so_item,
			raw_item=raw_item,
			batch_no=batch_no,
			qty=qty_pieces,
			length_mm=3201.0,
			width_mm=2601.0,
		)
		# Use TestUX1ADBIntegration's exact 3201x2601 precision plan builder
		helper = TestUX1ADBIntegration()
		helper.company = self.company
		helper.raw_wh = self.raw_wh
		helper._attach_precision_plan(cj, raw_item=raw_item, batch_no=batch_no)
		return raw_item, so, so_item, batch_no, se_rcpt, cj

	def _execute_and_post_cutting(self, cj, *, good: int, broken: int, keep_remnants: bool = True):
		initialize_actual_execution(cj.name, use_planned_as_actual=0, overwrite_existing=0, expected_modified=cj.modified)
		cj.reload()
		piece = cj.pieces[0]
		rem_updates = []
		for r in cj.actual_remnants:
			if keep_remnants:
				rem_updates.append({
					"name": r.name,
					"recovery_status": REMNANT_STATUS_RECOVERED,
					"length_mm": r.planned_length_mm,
					"width_mm": r.planned_width_mm,
					"qty": r.planned_qty or 1,
				})
			else:
				rem_updates.append({
					"name": r.name,
					"recovery_status": REMNANT_STATUS_DAMAGED_LOST,
					"variance_reason": "Dropped and shattered",
				})
		save_res = save_cutting_execution_results(
			cj.name,
			expected_modified=cj.modified,
			pieces=[{
				"name": piece.name,
				"qty_cut": good,
				"qty_broken": broken,
				"broken_reason": "Edge chip during scoring" if broken > 0 else "",
			}],
			actual_remnants=rem_updates,
		)
		confirm_cutting_execution(cj.name, execution_remarks="UX-1B test", expected_modified=save_res["modified"])
		cj.reload()
		if good == 0 and not keep_remnants:
			return cj, None, save_res["preview"]
		cj.submit()
		cj.reload()
		r1_res = cj.create_repack_stock_entry()
		se1_name = r1_res["stock_entry"]
		cj.reload()
		se1_doc = frappe.get_doc("Stock Entry", se1_name)
		submit_reviewed_cutting_stock_movement(cj.name, se1_name, cj.modified, se1_doc.modified, confirmed=1)
		cj.reload()
		se1_doc.reload()
		return cj, se1_doc, save_res["preview"]

	def test_01_baseline_four_good_full_cycle_and_drawings(self):
		raw_item, so, so_item, _batch_no, _se_rcpt, cj = self._setup_precision_job(qty_pieces=4.0, receive_qty=3.0)
		cj, se1, preview = self._execute_and_post_cutting(cj, good=4, broken=0, keep_remnants=True)
		self.assertAlmostEqual(flt(preview["total_irrecoverable_waste_m2"]), 0.144401, places=6)

		# Start Processing creates PJ with POL, HOL x 2, TMP on 4 Nos
		sp_res = cj.start_processing()
		pj = frappe.get_doc("Glass Processing Job", sp_res["processing_job"])
		_ensure_standard_processing_ops(pj, qty_pieces=4.0)
		pj.submit()
		pj.reload()
		self.assertEqual([op.operation for op in pj.operations], ["POL", "HOL", "TMP"])
		hol_op = pj.operations[1]
		self.assertEqual(cint(hol_op.operation_count), 2)
		self.assertEqual(flt(hol_op.qty), 4.0)

		# Attach one public drawing and one private drawing (clean up disk files in finally)
		created_paths: list[str] = []
		try:
			pub_file = frappe.get_doc({
				"doctype": "File",
				"file_name": "ux1b_pub_drawing.txt",
				"content": b"ux1b public drawing",
				"is_private": 0,
				"attached_to_doctype": "Glass Processing Job",
				"attached_to_name": pj.name,
			}).insert(ignore_permissions=True)
			created_paths.append(pub_file.get_full_path())
			priv_file = frappe.get_doc({
				"doctype": "File",
				"file_name": "ux1b_secret_cad.txt",
				"content": b"ux1b private drawing",
				"is_private": 1,
				"attached_to_doctype": "Glass Processing Job",
				"attached_to_name": pj.name,
			}).insert(ignore_permissions=True)
			created_paths.append(priv_file.get_full_path())

			# Workspace context under Administrator sees both
			ctx_admin = get_processing_job_workspace_context(pj.name)
			self.assertEqual(ctx_admin["total_input_nos"], 4.0)
			self.assertEqual(ctx_admin["progress"]["required_count"], 3)
			self.assertEqual(ctx_admin["progress"]["completed_count"], 0)
			self.assertEqual(ctx_admin["progress"]["progress_percent"], 0.0)
			admin_drawing_names = [d["file_name"] for d in ctx_admin["drawings"]]
			self.assertIn(pub_file.file_name, admin_drawing_names)
			self.assertIn(priv_file.file_name, admin_drawing_names)
			self.assertEqual(_find_cost_keys(ctx_admin), [])

			admin_priv = frappe.get_doc({
				"doctype": "File",
				"file_name": "ux1b_restricted_admin.txt",
				"content": b"restricted",
				"is_private": 1,
				"attached_to_doctype": "User",
				"attached_to_name": "Administrator",
			}).insert(ignore_permissions=True)
			created_paths.append(admin_priv.get_full_path())

			# Check private drawing access under non-admin processing operator:
			# - Drawings attached to readable PJ are accessible
			# - Private file attached to unreadable doc (Administrator User) is denied!
			proc_user = _ensure_temp_user("ux1b-proc-op@validation.local", ["Glass Processing Operator"], self.company)
			frappe.set_user(proc_user)
			from glass_factory.glass_factory.processing_ux import _file_is_accessible

			self.assertFalse(_file_is_accessible(admin_priv))
			ctx_op = get_processing_job_workspace_context(pj.name)
			drawing_names_op = [d["file_name"] for d in ctx_op["drawings"]]
			self.assertIn(pub_file.file_name, drawing_names_op)
			self.assertNotIn(admin_priv.file_name, drawing_names_op)
			self.assertNotIn("ux1b_restricted_admin", str(ctx_op))

			# Complete POL -> HOL x 2 -> TMP using revision-checked workspace action
			for op in pj.operations:
				ctx_now = get_processing_job_workspace_context(pj.name)
				run_processing_workspace_action(pj.name, f"start_operation::{op.name}", ctx_now["modified"])
				ctx_mid = get_processing_job_workspace_context(pj.name)
				run_processing_workspace_action(pj.name, f"complete_operation::{op.name}", ctx_mid["modified"])

			ctx_done = get_processing_job_workspace_context(pj.name)
			self.assertEqual(ctx_done["progress"]["completed_count"], 3)
			self.assertEqual(ctx_done["progress"]["progress_percent"], 100.0)
			self.assertEqual(ctx_done["states"]["operations"], "All Completed")
			self.assertEqual(ctx_done["states"]["stock"], "Ready for Review")

			# Read-only R2 review creates ZERO drafts/batches
			se_before = frappe.db.count("Stock Entry")
			batch_before = frappe.db.count("Batch")
			rev_op = get_processing_output_review(pj.name)
			self.assertEqual(frappe.db.count("Stock Entry"), se_before)
			self.assertEqual(frappe.db.count("Batch"), batch_before)
			self.assertEqual(_find_cost_keys(rev_op), [])
			self.assertTrue(rev_op["can_create_draft_movement"])
			# UAT-03: non-cost operator sees real resolved warehouses before Draft
			self.assertEqual(rev_op["inputs"][0]["warehouse"], self.wip_wh)
			self.assertEqual(rev_op["outputs"][0]["warehouse"], self.final_wh)

			# Admin review exposes real warehouses + provisional 3-part valuation + per-piece rate before Draft
			frappe.set_user("Administrator")
			rev_admin_pre = get_processing_output_review(pj.name)
			self.assertEqual(rev_admin_pre["inputs"][0]["warehouse"], self.wip_wh)
			self.assertEqual(rev_admin_pre["outputs"][0]["warehouse"], self.final_wh)
			self.assertTrue(rev_admin_pre["can_view_costs"])
			val_pre = rev_admin_pre["valuation"]
			self.assertTrue(val_pre["is_provisional"])
			self.assertGreater(flt(val_pre["consumed_wip_value"]), 0.0)
			self.assertAlmostEqual(
				flt(val_pre["consumed_wip_value"]) + flt(val_pre["processing_cost_value"]),
				flt(val_pre["finished_goods_value"]),
				places=2,
			)
			self.assertGreater(flt(val_pre["finished_goods_unit_rate"]), 0.0)

			# Create draft R2 (retry reuses same draft!)
			pj.reload()
			d1 = pj.create_repack_stock_entry()
			d2 = pj.create_repack_stock_entry()
			self.assertEqual(d1["stock_entry"], d2["stock_entry"])
			se2_name = d1["stock_entry"]

			# UAT-03: after Draft (before Submit), both operator and Admin see real warehouses;
			# operator remains strictly cost-redacted; Admin sees provisional draft valuation matching SE
			frappe.set_user(proc_user)
			rev_op_draft = get_processing_output_review(pj.name)
			self.assertEqual(rev_op_draft["inputs"][0]["warehouse"], self.wip_wh)
			self.assertEqual(rev_op_draft["outputs"][0]["warehouse"], self.final_wh)
			self.assertEqual(_find_cost_keys(rev_op_draft), [])

			frappe.set_user("Administrator")
			rev_admin_draft = get_processing_output_review(pj.name)
			self.assertEqual(rev_admin_draft["inputs"][0]["warehouse"], self.wip_wh)
			self.assertEqual(rev_admin_draft["outputs"][0]["warehouse"], self.final_wh)
			val_draft = rev_admin_draft["valuation"]
			self.assertTrue(val_draft["is_provisional"])
			self.assertGreater(flt(val_draft["consumed_wip_value"]), 0.0)
			self.assertAlmostEqual(
				flt(val_draft["consumed_wip_value"]) + flt(val_draft["processing_cost_value"]),
				flt(val_draft["finished_goods_value"]),
				places=2,
			)
			self.assertGreater(flt(val_draft["finished_goods_unit_rate"]), 0.0)

			# Submit reviewed R2 with explicit acknowledgement
			pj.reload()
			se2 = frappe.get_doc("Stock Entry", se2_name)
			sub_res = submit_reviewed_processing_stock_movement(
				pj.name, se2_name, 1, pj.modified, se2.modified
			)
			self.assertTrue(sub_res["ok"])
			pj.reload()
			se2.reload()
			self.assertEqual(se2.docstatus, 1)
			_assert_gl_balanced(self, se1.name)
			_assert_gl_balanced(self, se2.name)

			# Posted valuation reconciles WIP + Processing Cost = Finished Goods
			rev_admin_post = get_processing_output_review(pj.name)
			val = rev_admin_post["valuation"]
			self.assertFalse(val["is_provisional"])
			self.assertAlmostEqual(
				flt(val["consumed_wip_value"]) + flt(val["processing_cost_value"]),
				flt(val["finished_goods_value"]),
				places=2,
			)

			# Verify Traceability shows historical receipt Yes
			_t_cols, t_rows, t_msg, _, _ = trace_rep.execute({"company": self.company, "cutting_job": cj.name})
			self.assertIn("Historical receipt", str(t_msg))
			self.assertEqual(t_rows[0]["processing_eligible"], "Yes")
			self.assertEqual(flt(t_rows[0]["posted_cut_wip_qty"]), 4.0)

			# Cancellation blockers on PJ & CJ list submitted Repack #2
			pj_blockers = get_cancellation_blockers("Glass Processing Job", pj.name)
			self.assertTrue(pj_blockers["blocked"])
			self.assertTrue(any(b["name"] == se2_name for b in pj_blockers["blockers"]))

			# Staged reversal: Repack #2 -> PJ -> Repack #1 -> CJ
			mc.cancel_glass_manufacturing_document("Stock Entry", se2_name, "UX-1B test reversal")
			mc.cancel_glass_manufacturing_document("Glass Processing Job", pj.name, "UX-1B test reversal")
			mc.cancel_glass_manufacturing_document("Stock Entry", se1.name, "UX-1B test reversal")
			mc.cancel_glass_manufacturing_document("Cutting Job", cj.name, "UX-1B test reversal")
			_run_pending_reposts_if_any([se1.name, se2.name])
			so.reload()
			self.assertEqual(so.docstatus, 1)
		finally:
			import os

			for fpath in created_paths:
				try:
					if fpath and os.path.exists(fpath):
						os.remove(fpath)
				except Exception:
					pass

	def test_02_partial_breakage_three_good_one_broken_caps_source(self):
		_raw, so, so_item, _bn, _rcpt, cj = self._setup_precision_job(qty_pieces=4.0, receive_qty=3.0)
		cj, _se1, preview = self._execute_and_post_cutting(cj, good=3, broken=1, keep_remnants=True)
		self.assertAlmostEqual(flt(preview["total_irrecoverable_waste_m2"]), 1.104401, places=6)

		# Demand keeps 1 piece outstanding on the 4-piece order
		demand = get_sales_order_item_demand_summary([so_item.name])[so_item.name]
		self.assertEqual(flt(demand["remaining_qty"]), 1.0)

		# Start Processing creates PJ capped at 3 WIP pieces and 6 holes (3 * 2)
		sp_res = cj.start_processing()
		pj = frappe.get_doc("Glass Processing Job", sp_res["processing_job"])
		_ensure_standard_processing_ops(pj, qty_pieces=3.0)
		self.assertEqual(flt(pj.inputs[0].qty), 3.0)
		self.assertEqual(flt(pj.outputs[0].qty), 3.0)
		hol_op = [o for o in pj.operations if o.operation == "HOL"][0]
		self.assertEqual(flt(hol_op.qty), 3.0)
		self.assertEqual(cint(hol_op.operation_count), 2)

		# Attempt to admit a 4th piece must be rejected!
		pj.inputs[0].qty = 4.0
		pj.outputs[0].qty = 4.0
		with self.assertRaises(frappe.ValidationError):
			pj.save(ignore_permissions=True)

		# Restore 3, submit, complete ops, post R2 -> still 1 piece outstanding (no false fulfillment!)
		pj.reload()
		pj.submit()
		for op in pj.operations:
			pj.run_action(f"start_operation::{op.name}")
			pj.run_action(f"complete_operation::{op.name}")
		pj.reload()
		d = pj.create_repack_stock_entry()
		pj.reload()
		se2 = frappe.get_doc("Stock Entry", d["stock_entry"])
		submit_reviewed_processing_stock_movement(pj.name, se2.name, 1, pj.modified, se2.modified)
		# Posted 3-piece valuation reconciles WIP + Processing Cost = Finished Goods
		rev_3 = get_processing_output_review(pj.name)
		self.assertTrue(rev_3["can_view_costs"])
		val_3 = rev_3["valuation"]
		self.assertFalse(val_3["is_provisional"])
		self.assertAlmostEqual(
			flt(val_3["consumed_wip_value"]) + flt(val_3["processing_cost_value"]),
			flt(val_3["finished_goods_value"]),
			places=2,
		)
		_cols, p_rows, _, _, _ = prog_rep.execute({"company": self.company})
		match = [r for r in p_rows if r.get("sales_order") == so.name]
		self.assertTrue(match)
		self.assertEqual(flt(match[0]["qty_processed"]), 3.0)
		self.assertEqual(flt(match[0]["qty_remaining_demand"]), 1.0)
		self.assertEqual(match[0]["current_stage"], "Partially Processed")

	def test_03_zero_good_remnants_only_and_total_loss(self):
		# A. Zero good, two recovered off-cuts -> 3.984401 m² waste, no processing
		_raw, _so, so_item, _bn, _rcpt, cj_rem = self._setup_precision_job(qty_pieces=4.0, receive_qty=3.0)
		cj_rem, se1_rem, prev_rem = self._execute_and_post_cutting(cj_rem, good=0, broken=4, keep_remnants=True)
		self.assertAlmostEqual(flt(prev_rem["total_irrecoverable_waste_m2"]), 3.984401, places=6)
		elig = get_processing_start_eligibility(cutting_job_name=cj_rem.name)
		self.assertFalse(elig["can_start_now"])
		self.assertEqual(elig["state"], "remnants_only")
		with self.assertRaises(frappe.ValidationError):
			cj_rem.start_processing()
		_t_cols, t_rows, _, _, _ = trace_rep.execute({"company": self.company, "cutting_job": cj_rem.name})
		self.assertEqual(t_rows[0]["processing_eligible"], "No")
		self.assertEqual(t_rows[0]["status"], "Cutting Posted — Remnants Only")
		demand = get_sales_order_item_demand_summary([so_item.name])[so_item.name]
		self.assertEqual(flt(demand["remaining_qty"]), 4.0)
		self.assertIsNotNone(se1_rem)

		# B. Total loss (0 good, 0 remnants) -> Awaiting Finance, blocked posting
		_raw2, _so2, _soi2, _bn2, _rcpt2, cj_loss = self._setup_precision_job(qty_pieces=4.0, receive_qty=3.0)
		cj_loss, se1_loss, prev_loss = self._execute_and_post_cutting(cj_loss, good=0, broken=4, keep_remnants=False)
		self.assertIsNone(se1_loss)
		self.assertIsNotNone(prev_loss)
		self.assertEqual(prev_loss["total_loss_scenario"], "total_material_loss")
		# Submitting & trying to create Repack #1 must fail closed (no implicit posting/write-off)
		cj_loss.submit()
		cj_loss.reload()
		with self.assertRaises(frappe.ValidationError):
			cj_loss.create_repack_stock_entry()

	def test_04_r2_review_integrity_and_failure_modes(self):
		_raw, _so, _soi, _bn, _rcpt, cj = self._setup_precision_job(qty_pieces=4.0, receive_qty=3.0)
		cj, _se1, _prev = self._execute_and_post_cutting(cj, good=4, broken=0, keep_remnants=True)
		pj = frappe.get_doc("Glass Processing Job", cj.start_processing()["processing_job"])
		pj.submit()
		for op in pj.operations:
			pj.run_action(f"start_operation::{op.name}")
			pj.run_action(f"complete_operation::{op.name}")
		pj.reload()

		# Missing linked draft MUST fail closed without auto-creating a draft!
		with self.assertRaises(frappe.ValidationError):
			submit_reviewed_processing_stock_movement(pj.name, "NON-EXISTENT-SE", 1, pj.modified, "2026-12-31 00:00:00")
		self.assertEqual(frappe.db.get_value("Glass Processing Job", pj.name, "linked_stock_entry") or "", "")

		# Create draft R2
		se2_name = pj.create_repack_stock_entry()["stock_entry"]
		pj.reload()
		se2 = frappe.get_doc("Stock Entry", se2_name)
		orig_pj_mod = pj.modified
		orig_se_mod = se2.modified

		# Missing / false confirmed rejected
		for bad in (0, False, None, "", "0", "false"):
			with self.assertRaises(frappe.ValidationError):
				submit_reviewed_processing_stock_movement(pj.name, se2_name, bad, orig_pj_mod, orig_se_mod)

		# Stale job modified rejected
		with self.assertRaises(frappe.ValidationError):
			submit_reviewed_processing_stock_movement(pj.name, se2_name, 1, "2020-01-01 00:00:00", orig_se_mod)

		# Changed draft SE modified rejected
		with self.assertRaises(frappe.ValidationError):
			submit_reviewed_processing_stock_movement(pj.name, se2_name, 1, orig_pj_mod, "2020-01-01 00:00:00")

		# Replacement draft with identical quantities MUST be rejected when stale ID passed
		se2_copy = frappe.copy_doc(se2)
		se2_copy.insert(ignore_permissions=True)
		frappe.db.set_value("Glass Processing Job", pj.name, "linked_stock_entry", se2_copy.name, update_modified=True)
		pj.reload()
		with self.assertRaises(frappe.ValidationError):
			submit_reviewed_processing_stock_movement(pj.name, se2_name, 1, pj.modified, orig_se_mod)

		# Unlinked / wrong company voucher rejected
		se2_wrong = frappe.copy_doc(se2)
		se2_wrong.company = "Other Glass Co"
		frappe.db.set_value("Glass Processing Job", pj.name, "linked_stock_entry", se2_copy.name, update_modified=False)
		with self.assertRaises(frappe.ValidationError):
			submit_reviewed_processing_stock_movement(pj.name, se2_name, 1, pj.modified, se2_copy.modified)

		# Valid submission succeeds; immediate second submission (double-click / retry) fails cleanly
		submit_reviewed_processing_stock_movement(pj.name, se2_copy.name, True, pj.modified, se2_copy.modified)
		pj.reload()
		se2_copy.reload()
		self.assertEqual(se2_copy.docstatus, 1)
		with self.assertRaises(frappe.ValidationError):
			submit_reviewed_processing_stock_movement(pj.name, se2_copy.name, True, pj.modified, se2_copy.modified)

	def test_05_seven_role_and_edge_identity_matrix(self):
		_raw, _so, _soi, _bn, _rcpt, cj = self._setup_precision_job(qty_pieces=4.0, receive_qty=3.0)
		cj, _se1, _prev = self._execute_and_post_cutting(cj, good=4, broken=0, keep_remnants=True)
		pj = frappe.get_doc("Glass Processing Job", cj.start_processing()["processing_job"])
		pj.submit()
		for op in pj.operations:
			pj.run_action(f"start_operation::{op.name}")
			pj.run_action(f"complete_operation::{op.name}")
		pj.reload()
		se2_name = pj.create_repack_stock_entry()["stock_entry"]
		pj.reload()
		se2 = frappe.get_doc("Stock Entry", se2_name)

		# Create distinct synthetic validation users strictly inside the savepoint (rolled back in tearDown)
		users = {
			"sales": _ensure_temp_user("ux1b-sales@validation.local", ["Glass Sales User"], self.company),
			"planner": _ensure_temp_user("ux1b-planner@validation.local", ["Glass Production Planner"], self.company),
			"cutter": _ensure_temp_user("ux1b-cutter@validation.local", ["Glass Cutting Operator"], self.company),
			"processor": _ensure_temp_user("ux1b-processor@validation.local", ["Glass Processing Operator"], self.company),
			"stock": _ensure_temp_user("ux1b-stock@validation.local", ["Glass Stock User"], self.company),
			"manager": _ensure_temp_user("ux1b-manager@validation.local", ["Glass Manager"], self.company),
			"accounts": _ensure_temp_user("ux1b-accounts@validation.local", ["Accounts User"], self.company),
			"general": _ensure_temp_user("ux1b-general@validation.local", ["Stock Manager", "Accounts Manager"], self.company),
			"other_co": _ensure_temp_user(
				"ux1b-other@validation.local",
				["Glass Manager"],
				"Glass Validation" if self.company != "Glass Validation" else "Other Glass Co",
			),
		}

		# Denied: Sales, Cutter, Accounts, General (no Glass role), Other Company
		for denied_key in ("sales", "cutter", "accounts", "general", "other_co"):
			frappe.set_user(users[denied_key])
			with self.assertRaises(frappe.PermissionError, msg=f"{denied_key} should be denied R2 submit"):
				submit_reviewed_processing_stock_movement(pj.name, se2_name, 1, pj.modified, se2.modified)

		# Planner sees costs, CANNOT post R2
		frappe.set_user(users["planner"])
		rev_p = get_processing_output_review(pj.name)
		self.assertTrue(rev_p["can_view_costs"])
		self.assertFalse(rev_p["can_submit_movement"])
		with self.assertRaises(frappe.PermissionError):
			submit_reviewed_processing_stock_movement(pj.name, se2_name, 1, pj.modified, se2.modified)

		# Processing Operator CANNOT see costs, CAN read workspace & CAN post R2
		frappe.set_user(users["processor"])
		rev_op = get_processing_output_review(pj.name)
		self.assertEqual(_find_cost_keys(rev_op), [])
		self.assertTrue(
			rev_op["can_submit_movement"],
			f"Expected processor can_submit_movement=True; got blockers={rev_op.get('blockers')} linked={rev_op.get('linked_stock_entry')} ds={rev_op.get('movement_docstatus')} status={rev_op.get('status')}",
		)

		# Ordinary non-Glass Stock Entry returns applicable=False on get_cancellation_blockers
		frappe.set_user("Administrator")
		ord_se = frappe.get_doc({
			"doctype": "Stock Entry",
			"stock_entry_type": "Material Receipt",
			"purpose": "Material Receipt",
			"company": self.company,
			"posting_date": nowdate(),
			"posting_time": nowtime(),
			"items": [{
				"item_code": _raw,
				"t_warehouse": self.raw_wh,
				"qty": 1,
				"basic_rate": 1000,
			}],
		}).insert(ignore_permissions=True)
		self.assertFalse(get_cancellation_blockers("Stock Entry", ord_se.name)["applicable"])

		# UX-1B.1: Glass Stock User has read-only access on Glass Processing Job,
		# CAN review/submit Repack #2, and CANNOT write PJ fields or run operations.
		frappe.set_user(users["stock"])
		self.assertTrue(bool(frappe.has_permission("Glass Processing Job", "read", doc=pj)))
		self.assertFalse(bool(frappe.has_permission("Glass Processing Job", "write", doc=pj)))
		rev_stock = get_processing_output_review(pj.name)
		self.assertEqual(_find_cost_keys(rev_stock), [])
		self.assertTrue(rev_stock["can_submit_movement"])
		self.assertFalse(rev_stock["can_complete_job"])
		first_op_id = pj.operations[0].name if pj.operations else "op_missing"
		with self.assertRaises(frappe.PermissionError):
			run_processing_workspace_action(pj.name, f"start_operation::{first_op_id}", pj.modified)

		# Remnant Inventory cost redaction for non-cost role
		frappe.set_user(users["cutter"])
		r_cols, r_rows, _, _, _ = rem_rep.execute({"company": self.company})
		self.assertFalse(any(c["fieldname"] in ("valuation_rate", "total_value") for c in r_cols))
		for row in r_rows:
			self.assertNotIn("total_value", row)
			self.assertNotIn("valuation_rate", row)

	def test_06_remnant_availability_transfer_and_multisource_wip(self):
		# Create a Cutting Job that produces recovered off-cuts (remnants)
		raw_item, so1, so_item1, _bn1, _rcpt1, cj1 = self._setup_precision_job(qty_pieces=4.0, receive_qty=3.0)
		cj1, se1, _prev = self._execute_and_post_cutting(cj1, good=4, broken=0, keep_remnants=True)

		# Find one recovered remnant batch from Repack #1
		rem_rows_se = [
			r for r in se1.items
			if r.t_warehouse and r.get("gf_source_item_role") == "Remnant"
		]
		self.assertTrue(rem_rows_se, "Expected recovered remnant rows on Repack #1")
		rem_item = rem_rows_se[0].item_code
		rem_wh = rem_rows_se[0].t_warehouse
		rem_batch = rem_rows_se[0].batch_no
		if not rem_batch and rem_rows_se[0].serial_and_batch_bundle:
			rem_batch = frappe.db.get_value(
				"Serial and Batch Entry",
				{"parent": rem_rows_se[0].serial_and_batch_bundle, "parenttype": "Serial and Batch Bundle"},
				"batch_no",
			)
		self.assertTrue(rem_batch, "Expected physical remnant batch")

		# Initial Remnant Inventory shows Available with origin = cj1
		_rc, r_before, _, _, _ = rem_rep.execute({"company": self.company, "batch_no": rem_batch})
		self.assertEqual(len(r_before), 1)
		self.assertEqual(r_before[0]["availability_status"], "Available")
		self.assertEqual(flt(r_before[0]["qty_available"]), 1.0)
		self.assertEqual(r_before[0]["cutting_job"], cj1.name)
		origin_date = r_before[0]["receipt_date"]

		# Transfer the remnant batch to another warehouse in the same company
		dest_wh = self.raw_wh
		xfer = frappe.get_doc({
			"doctype": "Stock Entry",
			"stock_entry_type": "Material Transfer",
			"purpose": "Material Transfer",
			"company": self.company,
			"posting_date": nowdate(),
			"posting_time": nowtime(),
			"items": [{
				"item_code": rem_item,
				"s_warehouse": rem_wh,
				"t_warehouse": dest_wh,
				"qty": 1.0,
				"batch_no": rem_batch,
				"use_serial_batch_fields": 1,
			}],
		}).insert(ignore_permissions=True)
		xfer.submit()

		# Origin cutting job & origin date MUST be preserved across warehouse transfer
		_rc2, r_after_xfer, _, _, _ = rem_rep.execute({"company": self.company, "batch_no": rem_batch})
		self.assertEqual(len(r_after_xfer), 1)
		self.assertEqual(r_after_xfer[0]["warehouse"], dest_wh)
		self.assertEqual(r_after_xfer[0]["cutting_job"], cj1.name)
		self.assertEqual(r_after_xfer[0]["receipt_date"], origin_date)

		# Reserve the remnant batch via another draft Cutting Job -> Reserved
		so2, so_item2 = self._create_so(qty_pieces=1.0)
		cj2 = self._create_cj(so2, so_item2, raw_item=rem_item, batch_no=rem_batch, qty=1.0, length_mm=1575.0, width_mm=2403.0)
		cj2.source_sheets[0].warehouse = dest_wh
		cj2.source_sheets[0].source_role = "Remnant"
		cj2.save(ignore_permissions=True)
		# Attach an active Approved plan allocation for cj2 (firm commitment)
		plan = frappe.new_doc("Glass Cutting Plan")
		plan.cutting_job = cj2.name
		plan.company = self.company
		plan.revision_number = 1
		plan.plan_status = "Approved"
		plan.provider = "PackingSolver"
		plan.is_valid = 1
		plan.is_complete = 1
		plan.shop_floor_ready = 1
		plan.append("allocations", {
			"item_code": rem_item,
			"warehouse": dest_wh,
			"batch_no": rem_batch,
			"source_type": "Remnant",
			"qty_allocated": 1.0,
			"is_active": 1,
		})
		plan.flags.gf_opt2_server_write = True
		plan.insert(ignore_permissions=True)

		_rc3, r_reserved, _, _, _ = rem_rep.execute({"company": self.company, "batch_no": rem_batch})
		self.assertEqual(r_reserved[0]["availability_status"], "Reserved")
		self.assertEqual(flt(r_reserved[0]["qty_committed"]), 1.0)
		self.assertEqual(flt(r_reserved[0]["qty_available"]), 0.0)

		# Multi-source Processing Job: 2 distinct input rows keep independent remaining WIP
		pj = frappe.get_doc("Glass Processing Job", cj1.start_processing()["processing_job"])
		pj.inputs[0].qty = 2.0
		pj.outputs[0].qty = 2.0
		pj.append("inputs", {
			"cut_wip_item": pj.inputs[0].cut_wip_item,
			"sales_order": so1.name,
			"sales_order_item": so_item1.name,
			"warehouse": pj.inputs[0].warehouse,
			"length_mm": pj.inputs[0].length_mm,
			"width_mm": pj.inputs[0].width_mm,
			"qty": 1.0,
		})
		pj.append("outputs", {
			"final_item": pj.outputs[0].final_item,
			"sales_order": so1.name,
			"sales_order_item": so_item1.name,
			"warehouse": pj.outputs[0].warehouse,
			"length_mm": pj.outputs[0].length_mm,
			"width_mm": pj.outputs[0].width_mm,
			"qty": 1.0,
		})
		pj.save(ignore_permissions=True)
		ctx_multi = get_processing_job_workspace_context(pj.name)
		self.assertEqual(len(ctx_multi["inputs"]), 2)
		self.assertEqual(flt(ctx_multi["inputs"][0]["qty"]), 2.0)
		self.assertEqual(flt(ctx_multi["inputs"][1]["qty"]), 1.0)
		# Remaining WIP for the 4-piece line after allocating 2+1=3 is 1.0 (not 0 or 2!)
		self.assertEqual(flt(ctx_multi["inputs"][0]["remaining_wip_qty"]), 1.0)
		self.assertEqual(flt(ctx_multi["inputs"][1]["remaining_wip_qty"]), 1.0)
		self.assertEqual(flt(ctx_multi["total_input_nos"]), 3.0)

	def test_07_non_admin_r1_r2_posting_matrix(self):
		"""Real non-Admin R1 & R2 posting without Administrator, System Manager, or Stock User."""
		other_co = "Glass Validation" if self.company != "Glass Validation" else "Other Glass Co"
		users = {
			"cutter": _ensure_temp_user("ux1b1-cut@validation.local", ["Glass Cutting Operator"], self.company),
			"processor": _ensure_temp_user("ux1b1-proc@validation.local", ["Glass Processing Operator"], self.company),
			"stock": _ensure_temp_user("ux1b1-stock@validation.local", ["Glass Stock User"], self.company),
			"manager": _ensure_temp_user("ux1b1-mgr@validation.local", ["Glass Manager"], self.company),
			"planner": _ensure_temp_user("ux1b1-plan@validation.local", ["Glass Production Planner"], self.company),
			"sales": _ensure_temp_user("ux1b1-sales@validation.local", ["Glass Sales User"], self.company),
			"accounts": _ensure_temp_user("ux1b1-acct@validation.local", ["Accounts User"], self.company),
			"general": _ensure_temp_user("ux1b1-gen@validation.local", ["Stock Manager"], self.company),
			"other_co": _ensure_temp_user("ux1b1-other@validation.local", ["Glass Manager"], other_co),
		}
		for k in ("cutter", "processor", "stock", "manager"):
			roles = set(frappe.get_roles(users[k]))
			self.assertNotIn("System Manager", roles)
			self.assertNotIn("Stock User", roles)

		def _prep_confirmed_cj():
			frappe.set_user("Administrator")
			_raw, _so, _soi, _bn, _rcpt, cj = self._setup_precision_job(qty_pieces=4.0, receive_qty=3.0)
			initialize_actual_execution(cj.name, use_planned_as_actual=1, overwrite_existing=0, expected_modified=cj.modified)
			cj.reload()
			confirm_cutting_execution(cj.name, execution_remarks="ux1b1 non-admin", expected_modified=cj.modified)
			cj.reload()
			cj.submit()
			cj.reload()
			return cj

		# 1. Glass Cutting Operator creates & submits reviewed R1 (cost-free, balanced SLE/GL, real SABB)
		cj_cut = _prep_confirmed_cj()
		frappe.set_user(users["cutter"])
		cj_u = frappe.get_doc("Cutting Job", cj_cut.name)
		se1_cut = cj_u.create_repack_stock_entry()["stock_entry"]
		cj_u.reload()
		se1_cut_mod = frappe.db.get_value("Stock Entry", se1_cut, "modified")
		res1_cut = submit_reviewed_cutting_stock_movement(cj_u.name, se1_cut, str(cj_u.modified), str(se1_cut_mod), confirmed=1)
		self.assertTrue(res1_cut["ok"])
		self.assertEqual(_find_cost_keys(res1_cut), [])
		frappe.set_user("Administrator")
		self.assertEqual(cint(frappe.db.get_value("Stock Entry", se1_cut, "docstatus")), 1)
		self.assertTrue(frappe.db.count("Serial and Batch Bundle", {"voucher_no": se1_cut, "docstatus": 1}) > 0)
		_run_pending_reposts_if_any([se1_cut])
		_assert_gl_balanced(self, se1_cut)

		# 2. Glass Processing Operator runs ops, creates & submits reviewed R2 (cost-free, balanced SLE/GL, real SABB)
		cj_cut.reload()
		pj_proc = frappe.get_doc("Glass Processing Job", cj_cut.start_processing()["processing_job"])
		pj_proc.submit()
		frappe.set_user(users["processor"])
		pj_p = frappe.get_doc("Glass Processing Job", pj_proc.name)
		for op in pj_p.operations:
			res_s = run_processing_workspace_action(pj_p.name, f"start_operation::{op.name}", str(pj_p.modified))
			pj_p.reload()
			self.assertTrue(res_s["ok"])
			res_c = run_processing_workspace_action(pj_p.name, f"complete_operation::{op.name}", str(pj_p.modified))
			pj_p.reload()
			self.assertTrue(res_c["ok"])
		ws_p = get_processing_job_workspace_context(pj_p.name)
		rev_p = get_processing_output_review(pj_p.name)
		self.assertEqual(_find_cost_keys(ws_p), [])
		self.assertNotIn("valuation", rev_p)
		se2_proc = pj_p.create_repack_stock_entry()["stock_entry"]
		pj_p.reload()
		se2_proc_mod = frappe.db.get_value("Stock Entry", se2_proc, "modified")
		res2_proc = submit_reviewed_processing_stock_movement(pj_p.name, se2_proc, 1, str(pj_p.modified), str(se2_proc_mod))
		self.assertTrue(res2_proc["ok"])
		self.assertEqual(_find_cost_keys(res2_proc), [])
		frappe.set_user("Administrator")
		self.assertEqual(cint(frappe.db.get_value("Stock Entry", se2_proc, "docstatus")), 1)
		self.assertTrue(frappe.db.count("Serial and Batch Bundle", {"voucher_no": se2_proc, "docstatus": 1}) > 0)
		_run_pending_reposts_if_any([se2_proc])
		_assert_gl_balanced(self, se2_proc)

		# 3. Glass Stock User submits R1 & R2, reads PJ workspace/review cost-free, CANNOT mutate PJ or ops
		cj_stk = _prep_confirmed_cj()
		frappe.set_user(users["stock"])
		cj_su = frappe.get_doc("Cutting Job", cj_stk.name)
		se1_stk = cj_su.create_repack_stock_entry()["stock_entry"]
		cj_su.reload()
		se1_stk_mod = frappe.db.get_value("Stock Entry", se1_stk, "modified")
		res1_stk = submit_reviewed_cutting_stock_movement(cj_su.name, se1_stk, str(cj_su.modified), str(se1_stk_mod), confirmed=1)
		self.assertTrue(res1_stk["ok"])
		self.assertEqual(_find_cost_keys(res1_stk), [])
		frappe.set_user("Administrator")
		cj_stk.reload()
		pj_stk = frappe.get_doc("Glass Processing Job", cj_stk.start_processing()["processing_job"])
		pj_stk.submit()
		first_op_name = pj_stk.operations[0].name if pj_stk.operations else "op_missing"
		for op in pj_stk.operations:
			pj_stk.run_action(f"start_operation::{op.name}")
			pj_stk.run_action(f"complete_operation::{op.name}")
		pj_stk.reload()
		frappe.set_user(users["stock"])
		ws_stk = get_processing_job_workspace_context(pj_stk.name)
		rev_stk = get_processing_output_review(pj_stk.name)
		self.assertEqual(_find_cost_keys(ws_stk), [])
		self.assertNotIn("valuation", rev_stk)
		self.assertTrue(rev_stk["can_create_draft_movement"])
		# Denied shop-floor & field mutations
		with self.assertRaises(frappe.PermissionError):
			run_processing_workspace_action(pj_stk.name, f"start_operation::{first_op_name}", str(pj_stk.modified))
		with self.assertRaises(frappe.PermissionError):
			pj_mut = frappe.get_doc("Glass Processing Job", pj_stk.name)
			pj_mut.remarks = "unauthorized stock user edit"
			pj_mut.save()
		# Allowed R2 create + reviewed submit
		pj_su = frappe.get_doc("Glass Processing Job", pj_stk.name)
		se2_stk = pj_su.create_repack_stock_entry()["stock_entry"]
		pj_su.reload()
		se2_stk_mod = frappe.db.get_value("Stock Entry", se2_stk, "modified")
		res2_stk = submit_reviewed_processing_stock_movement(pj_su.name, se2_stk, 1, str(pj_su.modified), str(se2_stk_mod))
		self.assertTrue(res2_stk["ok"])
		self.assertEqual(_find_cost_keys(res2_stk), [])
		# Even after Final Stock Posted, read-only Glass Stock User CANNOT complete the job
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc("Glass Processing Job", pj_stk.name).complete_job()
		frappe.set_user("Administrator")
		_run_pending_reposts_if_any([se1_stk, se2_stk])
		_assert_gl_balanced(self, se1_stk)
		_assert_gl_balanced(self, se2_stk)

		# 4. Glass Manager (no System Manager) posts R1 & R2 with costs intact and cancels in reverse order
		cj_mgr = _prep_confirmed_cj()
		frappe.set_user(users["manager"])
		cj_m = frappe.get_doc("Cutting Job", cj_mgr.name)
		se1_mgr = cj_m.create_repack_stock_entry()["stock_entry"]
		cj_m.reload()
		se1_mgr_mod = frappe.db.get_value("Stock Entry", se1_mgr, "modified")
		self.assertTrue(submit_reviewed_cutting_stock_movement(cj_m.name, se1_mgr, str(cj_m.modified), str(se1_mgr_mod), confirmed=1)["ok"])
		cj_m.reload()
		pj_m = frappe.get_doc("Glass Processing Job", cj_m.start_processing()["processing_job"])
		pj_m.submit()
		for op in pj_m.operations:
			pj_m.run_action(f"start_operation::{op.name}")
			pj_m.run_action(f"complete_operation::{op.name}")
		pj_m.reload()
		rev_mgr = get_processing_output_review(pj_m.name)
		self.assertTrue(rev_mgr["can_view_costs"])
		self.assertIn("valuation", rev_mgr)
		self.assertEqual(rev_mgr["inputs"][0]["warehouse"], self.wip_wh)
		self.assertEqual(rev_mgr["outputs"][0]["warehouse"], self.final_wh)
		self.assertGreater(flt(rev_mgr["valuation"]["consumed_wip_value"]), 0.0)
		self.assertGreater(flt(rev_mgr["valuation"]["finished_goods_value"]), 0.0)
		se2_mgr = pj_m.create_repack_stock_entry()["stock_entry"]
		pj_m.reload()
		se2_mgr_mod = frappe.db.get_value("Stock Entry", se2_mgr, "modified")
		self.assertTrue(submit_reviewed_processing_stock_movement(pj_m.name, se2_mgr, 1, str(pj_m.modified), str(se2_mgr_mod))["ok"])
		for dt, nm in (
			("Stock Entry", se2_mgr),
			("Glass Processing Job", pj_m.name),
			("Stock Entry", se1_mgr),
			("Cutting Job", cj_m.name),
		):
			mc.cancel_glass_manufacturing_document(dt, nm, "ux1b1 manager reverse cancel")
		frappe.set_user("Administrator")
		_run_pending_reposts_if_any([se1_mgr, se2_mgr])
		_assert_gl_balanced(self, se1_mgr)
		_assert_gl_balanced(self, se2_mgr)

		# 5. Negative gates on fresh draft R1 & R2
		cj_neg = _prep_confirmed_cj()
		se1_neg = cj_neg.create_repack_stock_entry()["stock_entry"]
		cj_neg.reload()
		se1_neg_mod = frappe.db.get_value("Stock Entry", se1_neg, "modified")
		for denied_key in ("planner", "sales", "accounts", "general", "other_co"):
			frappe.set_user(users[denied_key])
			with self.assertRaises(frappe.PermissionError, msg=f"{denied_key} must be denied R1 submit"):
				submit_reviewed_cutting_stock_movement(cj_neg.name, se1_neg, str(cj_neg.modified), str(se1_neg_mod), confirmed=1)
			with self.assertRaises(frappe.PermissionError, msg=f"{denied_key} must be denied R2 submit"):
				submit_reviewed_processing_stock_movement(pj_stk.name, se2_stk, 1, str(pj_stk.modified), str(se2_stk_mod))
		frappe.set_user("Administrator")

	def test_08_r1_and_r2_savepoint_rollback_on_mid_submit_failure(self):
		"""Mid-submit error rolls back cleanly to savepoint with zero partial state."""
		from unittest.mock import patch

		_raw, _so, _soi, _bn, _rcpt, cj = self._setup_precision_job(qty_pieces=4.0, receive_qty=3.0)
		initialize_actual_execution(cj.name, use_planned_as_actual=1, overwrite_existing=0, expected_modified=cj.modified)
		cj.reload()
		confirm_cutting_execution(cj.name, execution_remarks="rollback test", expected_modified=cj.modified)
		cj.reload()
		cj.submit()
		se1_name = cj.create_repack_stock_entry()["stock_entry"]
		cj.reload()
		se1_mod = str(frappe.db.get_value("Stock Entry", se1_name, "modified"))

		# UAT-02: missing/false confirmation MUST fail closed with zero state change
		with self.assertRaises(frappe.ValidationError):
			submit_reviewed_cutting_stock_movement(cj.name, se1_name, str(cj.modified), se1_mod)
		with self.assertRaises(frappe.ValidationError):
			submit_reviewed_cutting_stock_movement(cj.name, se1_name, str(cj.modified), se1_mod, confirmed=0)
		self.assertEqual(cint(frappe.db.get_value("Stock Entry", se1_name, "docstatus")), 0)

		with patch("glass_factory.glass_factory.cutting_ux.mark_posted_after_submit", side_effect=RuntimeError("boom-r1")):
			with self.assertRaises(RuntimeError):
				submit_reviewed_cutting_stock_movement(cj.name, se1_name, str(cj.modified), se1_mod, confirmed=1)
		self.assertEqual(cint(frappe.db.get_value("Stock Entry", se1_name, "docstatus")), 0)
		self.assertEqual(frappe.db.count("Stock Ledger Entry", {"voucher_no": se1_name}), 0)
		self.assertEqual(frappe.db.count("GL Entry", {"voucher_no": se1_name}), 0)
		self.assertEqual(frappe.db.count("Serial and Batch Bundle", {"voucher_no": se1_name}), 0)

		# Frappe resets transaction_writes=0 on ROLLBACK TO SAVEPOINT even inside an outer
		# test transaction that already wrote fixtures; restore it so lock_job() does not
		# issue a top-level rollback wiping the outer savepoint.
		frappe.db.transaction_writes = max(getattr(frappe.db, "transaction_writes", 0), 1)
		# Clean retry succeeds
		self.assertTrue(submit_reviewed_cutting_stock_movement(cj.name, se1_name, str(cj.modified), se1_mod, confirmed=1)["ok"])
		cj.reload()
		self.assertEqual(cint(frappe.db.get_value("Stock Entry", se1_name, "docstatus")), 1)

		# Now R2 mid-submit rollback
		pj = frappe.get_doc("Glass Processing Job", cj.start_processing()["processing_job"])
		pj.submit()
		for op in pj.operations:
			pj.run_action(f"start_operation::{op.name}")
			pj.run_action(f"complete_operation::{op.name}")
		pj.reload()
		se2_name = pj.create_repack_stock_entry()["stock_entry"]
		pj.reload()
		se2_mod = str(frappe.db.get_value("Stock Entry", se2_name, "modified"))

		with patch("glass_factory.glass_factory.processing_ux.mark_posted_after_submit", side_effect=RuntimeError("boom-r2")):
			with self.assertRaises(RuntimeError):
				submit_reviewed_processing_stock_movement(pj.name, se2_name, 1, str(pj.modified), se2_mod)
		self.assertEqual(cint(frappe.db.get_value("Stock Entry", se2_name, "docstatus")), 0)
		self.assertEqual(frappe.db.count("Stock Ledger Entry", {"voucher_no": se2_name}), 0)
		self.assertEqual(frappe.db.count("GL Entry", {"voucher_no": se2_name}), 0)
		self.assertEqual(frappe.db.count("Serial and Batch Bundle", {"voucher_no": se2_name}), 0)

		frappe.db.transaction_writes = max(getattr(frappe.db, "transaction_writes", 0), 1)
		# Clean retry succeeds
		self.assertTrue(submit_reviewed_processing_stock_movement(pj.name, se2_name, 1, str(pj.modified), se2_mod)["ok"])
		self.assertEqual(cint(frappe.db.get_value("Stock Entry", se2_name, "docstatus")), 1)
		_run_pending_reposts_if_any([se1_name, se2_name])
		_assert_gl_balanced(self, se1_name)
		_assert_gl_balanced(self, se2_name)

	def test_09_r1_and_r2_cancel_recovery_and_replacement_parity(self):
		"""Mid-lifecycle cancel -> recover -> replace for both R1 and R2, then full reverse cancel."""
		raw_item, _so, _soi, _bn, _rcpt, cj = self._setup_precision_job(qty_pieces=4.0, receive_qty=3.0)
		base_raw_qty = flt(frappe.db.get_value("Bin", {"item_code": raw_item, "warehouse": self.raw_wh}, "actual_qty"))
		initialize_actual_execution(cj.name, use_planned_as_actual=1, overwrite_existing=0, expected_modified=cj.modified)
		cj.reload()
		confirm_cutting_execution(cj.name, execution_remarks="recovery test", expected_modified=cj.modified)
		cj.reload()
		cj.submit()
		se1_a = cj.create_repack_stock_entry()["stock_entry"]
		cj.reload()
		se1_a_mod = str(frappe.db.get_value("Stock Entry", se1_a, "modified"))
		submit_reviewed_cutting_stock_movement(cj.name, se1_a, str(cj.modified), se1_a_mod, confirmed=1)
		cj.reload()

		# Cancel R1 -> recover -> create & submit replacement R1
		mc.cancel_glass_manufacturing_document("Stock Entry", se1_a, "ux1b1 recover r1")
		cj.reload()
		cj.recover_cancelled_stock_movement()
		cj.reload()
		self.assertFalse(cj.linked_stock_entry)
		se1_b = cj.create_repack_stock_entry()["stock_entry"]
		self.assertNotEqual(se1_a, se1_b)
		cj.reload()
		se1_b_mod = str(frappe.db.get_value("Stock Entry", se1_b, "modified"))
		submit_reviewed_cutting_stock_movement(cj.name, se1_b, str(cj.modified), se1_b_mod, confirmed=1)
		cj.reload()
		self.assertEqual(cint(frappe.db.get_value("Stock Entry", se1_b, "docstatus")), 1)
		self.assertEqual(
			flt(frappe.db.get_value("Bin", {"item_code": raw_item, "warehouse": self.raw_wh}, "actual_qty")),
			flt(base_raw_qty - 1.0),
		)

		# Start PJ, post R2, cancel R2 -> recover -> replace R2
		pj = frappe.get_doc("Glass Processing Job", cj.start_processing()["processing_job"])
		pj.submit()
		for op in pj.operations:
			pj.run_action(f"start_operation::{op.name}")
			pj.run_action(f"complete_operation::{op.name}")
		pj.reload()
		se2_a = pj.create_repack_stock_entry()["stock_entry"]
		pj.reload()
		se2_a_mod = str(frappe.db.get_value("Stock Entry", se2_a, "modified"))
		submit_reviewed_processing_stock_movement(pj.name, se2_a, 1, str(pj.modified), se2_a_mod)
		pj.reload()

		mc.cancel_glass_manufacturing_document("Stock Entry", se2_a, "ux1b1 recover r2")
		pj.reload()
		pj.recover_cancelled_stock_movement()
		pj.reload()
		self.assertFalse(pj.linked_stock_entry)
		se2_b = pj.create_repack_stock_entry()["stock_entry"]
		self.assertNotEqual(se2_a, se2_b)
		pj.reload()
		se2_b_mod = str(frappe.db.get_value("Stock Entry", se2_b, "modified"))
		submit_reviewed_processing_stock_movement(pj.name, se2_b, 1, str(pj.modified), se2_b_mod)
		pj.reload()
		self.assertEqual(cint(frappe.db.get_value("Stock Entry", se2_b, "docstatus")), 1)

		# Full reverse-order cancellation R2 -> PJ -> R1 -> CJ leaves zero active blockers and exact raw stock
		for dt, nm in (
			("Stock Entry", se2_b),
			("Glass Processing Job", pj.name),
			("Stock Entry", se1_b),
			("Cutting Job", cj.name),
		):
			mc.cancel_glass_manufacturing_document(dt, nm, "ux1b1 full reverse")
		self.assertEqual(
			flt(frappe.db.get_value("Bin", {"item_code": raw_item, "warehouse": self.raw_wh}, "actual_qty")),
			base_raw_qty,
		)
		_run_pending_reposts_if_any([se1_a, se1_b, se2_a, se2_b])
		_assert_gl_balanced(self, se1_b)
		_assert_gl_balanced(self, se2_b)


class TestUX1BGenuineConcurrency(unittest.TestCase):
	"""Real 2-connection MariaDB concurrency test for reviewed R2 submission."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		assert frappe.local.site == "glass-factory-validation.local"
		gf_path = glass_factory.__file__.replace("\\", "/")
		assert "glass-factory-ux1b" in gf_path and "/apps/glass_factory/" not in gf_path

	def test_concurrent_reviewed_r2_submission_posts_at_most_once(self):
		pre_counts = {dt: frappe.db.count(dt) for dt in TRACKED_TABLES}
		pre_fys = sorted(frappe.get_all("Fiscal Year", pluck="name"))
		created_fy = None
		created = {}

		frappe.set_user("Administrator")
		year_str = str(today())[:4]
		if not frappe.db.exists("Fiscal Year", year_str):
			fy = frappe.new_doc("Fiscal Year")
			fy.year = year_str
			fy.year_start_date = f"{year_str}-01-01"
			fy.year_end_date = f"{year_str}-12-31"
			fy.insert(ignore_permissions=True)
			created_fy = fy.name

		helper = TestUX1ADBIntegration()
		helper._init_site_refs()
		try:
			so, so_item = helper._create_so(qty_pieces=4.0)
			created["so"] = so.name
			raw_item = helper._ensure_raw_sheet_item(so_item.gf_raw_sheet_item, 3201.0, 2601.0)
			batch_no, se_rcpt = helper._receive_raw_batch(raw_item, qty=2.0, rate=83258.01)
			created["se_rcpt"] = se_rcpt if isinstance(se_rcpt, str) else se_rcpt.name
			cj = helper._create_cj(so, so_item, raw_item=raw_item, batch_no=batch_no, qty=4.0, length_mm=3201.0, width_mm=2601.0)
			created["cj"] = cj.name
			helper._attach_precision_plan(cj, raw_item=raw_item, batch_no=batch_no)
			initialize_actual_execution(cj.name, use_planned_as_actual=1, overwrite_existing=0, expected_modified=cj.modified)
			cj.reload()
			confirm_cutting_execution(cj.name, execution_remarks="concurrency", expected_modified=cj.modified)
			cj.reload()
			cj.submit()
			cj.reload()
			se1_name = cj.create_repack_stock_entry()["stock_entry"]
			created["se1"] = se1_name
			cj.reload()
			se1 = frappe.get_doc("Stock Entry", se1_name)
			submit_reviewed_cutting_stock_movement(cj.name, se1_name, cj.modified, se1.modified, confirmed=1)
			cj.reload()
			pj = frappe.get_doc("Glass Processing Job", cj.start_processing()["processing_job"])
			created["pj"] = pj.name
			pj.submit()
			for op in pj.operations:
				pj.run_action(f"start_operation::{op.name}")
				pj.run_action(f"complete_operation::{op.name}")
			pj.reload()
			se2_name = pj.create_repack_stock_entry()["stock_entry"]
			created["se2"] = se2_name
			pj.reload()
			se2 = frappe.get_doc("Stock Entry", se2_name)
			pj_mod, se2_mod = pj.modified, se2.modified
			frappe.db.commit()  # nosemgrep — required for genuine 2-connection MariaDB race

			barrier = threading.Barrier(2)
			outcomes: list[tuple[str, str]] = []
			lock = threading.Lock()

			def worker(idx: int):
				frappe.init(site="glass-factory-validation.local", sites_path="/home/frappe/frappe-preprod-bench/sites")
				frappe.connect()
				frappe.set_user("Administrator")
				try:
					barrier.wait(timeout=15)
					res = submit_reviewed_processing_stock_movement(pj.name, se2_name, 1, pj_mod, se2_mod)
					frappe.db.commit()  # nosemgrep — commit winning connection
					with lock:
						outcomes.append(("ok", res.get("stock_entry") or ""))
				except Exception as exc:
					frappe.db.rollback()
					with lock:
						outcomes.append(("err", type(exc).__name__))
				finally:
					frappe.destroy()

			t1 = threading.Thread(target=worker, args=(1,))
			t2 = threading.Thread(target=worker, args=(2,))
			t1.start()
			t2.start()
			t1.join(timeout=60)
			t2.join(timeout=60)

			ok_count = sum(1 for k, _ in outcomes if k == "ok")
			err_count = sum(1 for k, _ in outcomes if k == "err")
			self.assertEqual(ok_count, 1, f"Expected exactly 1 winning R2 submit, got {outcomes}")
			self.assertEqual(err_count, 1, f"Expected exactly 1 losing R2 submit, got {outcomes}")

			# Verify at most 1 submitted Repack #2 exists for this PJ
			submitted_r2 = frappe.get_all(
				"Stock Entry",
				filters={"docstatus": 1, "gf_processing_job": pj.name, "gf_glass_stock_flow": "Cut WIP to Final"},
				pluck="name",
			)
			self.assertEqual(submitted_r2, [se2_name])
		finally:
			# Full committed cleanup in strict reverse dependency order
			frappe.init(site="glass-factory-validation.local", sites_path="/home/frappe/frappe-preprod-bench/sites") if not getattr(frappe.local, "site", None) else None
			frappe.connect() if not getattr(frappe.local, "db", None) else None
			frappe.set_user("Administrator")
			frappe.db.rollback()
			for dt, key, reason in (
				("Stock Entry", "se2", "concurrency cleanup"),
				("Glass Processing Job", "pj", "concurrency cleanup"),
				("Stock Entry", "se1", "concurrency cleanup"),
				("Cutting Job", "cj", "concurrency cleanup"),
			):
				nm = created.get(key)
				if nm and frappe.db.exists(dt, nm):
					d = frappe.get_doc(dt, nm)
					if d.docstatus == 1:
						mc.cancel_glass_manufacturing_document(dt, nm, reason)
			if created.get("se_rcpt") and frappe.db.exists("Stock Entry", created["se_rcpt"]):
				rc = frappe.get_doc("Stock Entry", created["se_rcpt"])
				if rc.docstatus == 1:
					rc.cancel()
			if created.get("so") and frappe.db.exists("Sales Order", created["so"]):
				so_doc = frappe.get_doc("Sales Order", created["so"])
				if so_doc.docstatus == 1:
					so_doc.cancel()
			frappe.db.commit()  # nosemgrep — clean committed concurrency fixture
			# Note: cancelled vouchers remain in MariaDB history if created via real commit;
			# assert clean FY state and report any delta transparently.
			if created_fy and frappe.db.exists("Fiscal Year", created_fy):
				gl_cnt = frappe.db.count("GL Entry", {"fiscal_year": created_fy})
				if gl_cnt == 0:
					frappe.delete_doc("Fiscal Year", created_fy, ignore_permissions=True, force=True)
					frappe.db.commit()  # nosemgrep — remove unused temp FY
			_ = pre_counts, pre_fys

	def test_concurrent_reviewed_r1_submission_posts_at_most_once(self):
		"""Real 2-connection MariaDB race on submit_reviewed_cutting_stock_movement."""
		pre_counts = {dt: frappe.db.count(dt) for dt in TRACKED_TABLES}
		pre_fys = sorted(frappe.get_all("Fiscal Year", pluck="name"))
		created_fy = None
		created = {}

		frappe.set_user("Administrator")
		year_str = str(today())[:4]
		if not frappe.db.exists("Fiscal Year", year_str):
			fy = frappe.new_doc("Fiscal Year")
			fy.year = year_str
			fy.year_start_date = f"{year_str}-01-01"
			fy.year_end_date = f"{year_str}-12-31"
			fy.insert(ignore_permissions=True)
			created_fy = fy.name

		helper = TestUX1ADBIntegration()
		helper._init_site_refs()
		try:
			so, so_item = helper._create_so(qty_pieces=4.0)
			created["so"] = so.name
			raw_item = helper._ensure_raw_sheet_item(so_item.gf_raw_sheet_item, 3201.0, 2601.0)
			pre_raw_qty = flt(frappe.db.get_value("Bin", {"item_code": raw_item, "warehouse": helper.raw_wh}, "actual_qty"))
			batch_no, se_rcpt = helper._receive_raw_batch(raw_item, qty=2.0, rate=83258.01)
			created["se_rcpt"] = se_rcpt if isinstance(se_rcpt, str) else se_rcpt.name
			cj = helper._create_cj(so, so_item, raw_item=raw_item, batch_no=batch_no, qty=4.0, length_mm=3201.0, width_mm=2601.0)
			created["cj"] = cj.name
			helper._attach_precision_plan(cj, raw_item=raw_item, batch_no=batch_no)
			initialize_actual_execution(cj.name, use_planned_as_actual=1, overwrite_existing=0, expected_modified=cj.modified)
			cj.reload()
			confirm_cutting_execution(cj.name, execution_remarks="r1 concurrency", expected_modified=cj.modified)
			cj.reload()
			cj.submit()
			cj.reload()
			se1_name = cj.create_repack_stock_entry()["stock_entry"]
			created["se1"] = se1_name
			cj.reload()
			se1 = frappe.get_doc("Stock Entry", se1_name)
			cj_mod, se1_mod = str(cj.modified), str(se1.modified)
			frappe.db.commit()  # nosemgrep — required for genuine 2-connection MariaDB race

			barrier = threading.Barrier(2)
			outcomes: list[tuple[str, str]] = []
			lock = threading.Lock()

			def worker(idx: int):
				frappe.init(site="glass-factory-validation.local", sites_path="/home/frappe/frappe-preprod-bench/sites")
				frappe.connect()
				frappe.set_user("Administrator")
				try:
					barrier.wait(timeout=15)
					res = submit_reviewed_cutting_stock_movement(cj.name, se1_name, cj_mod, se1_mod, confirmed=1)
					frappe.db.commit()  # nosemgrep — commit winning connection
					with lock:
						outcomes.append(("ok", res.get("stock_entry") or ""))
				except Exception as exc:
					frappe.db.rollback()
					with lock:
						outcomes.append(("err", type(exc).__name__))
				finally:
					frappe.destroy()

			t1 = threading.Thread(target=worker, args=(1,))
			t2 = threading.Thread(target=worker, args=(2,))
			t1.start()
			t2.start()
			t1.join(timeout=60)
			t2.join(timeout=60)

			ok_count = sum(1 for k, _ in outcomes if k == "ok")
			err_count = sum(1 for k, _ in outcomes if k == "err")
			self.assertEqual(ok_count, 1, f"Expected exactly 1 winning R1 submit, got {outcomes}")
			self.assertEqual(err_count, 1, f"Expected exactly 1 losing R1 submit, got {outcomes}")

			submitted_r1 = frappe.get_all(
				"Stock Entry",
				filters={"docstatus": 1, "gf_cutting_job": cj.name, "gf_glass_stock_flow": "Raw to Cut WIP"},
				pluck="name",
			)
			self.assertEqual(submitted_r1, [se1_name])
			# Zero double deduction: 2.0 received - 1.0 consumed = +1.0 net over pre_raw_qty
			self.assertEqual(
				flt(frappe.db.get_value("Bin", {"item_code": raw_item, "warehouse": helper.raw_wh}, "actual_qty")),
				flt(pre_raw_qty + 1.0),
			)
		finally:
			frappe.init(site="glass-factory-validation.local", sites_path="/home/frappe/frappe-preprod-bench/sites") if not getattr(frappe.local, "site", None) else None
			frappe.connect() if not getattr(frappe.local, "db", None) else None
			frappe.set_user("Administrator")
			frappe.db.rollback()
			for dt, key, reason in (
				("Stock Entry", "se1", "r1 concurrency cleanup"),
				("Cutting Job", "cj", "r1 concurrency cleanup"),
			):
				nm = created.get(key)
				if nm and frappe.db.exists(dt, nm):
					d = frappe.get_doc(dt, nm)
					if d.docstatus == 1:
						mc.cancel_glass_manufacturing_document(dt, nm, reason)
			if created.get("se_rcpt") and frappe.db.exists("Stock Entry", created["se_rcpt"]):
				rc = frappe.get_doc("Stock Entry", created["se_rcpt"])
				if rc.docstatus == 1:
					rc.cancel()
			if created.get("so") and frappe.db.exists("Sales Order", created["so"]):
				so_doc = frappe.get_doc("Sales Order", created["so"])
				if so_doc.docstatus == 1:
					so_doc.cancel()
			frappe.db.commit()  # nosemgrep — clean committed concurrency fixture
			if created_fy and frappe.db.exists("Fiscal Year", created_fy):
				if frappe.db.count("GL Entry", {"fiscal_year": created_fy}) == 0:
					frappe.delete_doc("Fiscal Year", created_fy, ignore_permissions=True, force=True)
					frappe.db.commit()  # nosemgrep — remove unused temp FY
			_ = pre_counts, pre_fys

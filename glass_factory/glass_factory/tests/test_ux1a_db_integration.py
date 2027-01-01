"""Real Frappe + MariaDB integration suite for UX-1A Operational Simplification.

Runs ONLY against glass-factory-validation.local and verifies glass_factory is loaded
from the isolated UX-1A candidate checkout. Strictly savepoint-wrapped with 11-table
PRE vs POST row count verification.
"""

from __future__ import annotations

import json
import unittest

import frappe
from frappe.utils import add_days, flt, today

import glass_factory
from glass_factory.glass_factory import manufacturing_cancellation as mc
from glass_factory.glass_factory.cutting_execution import (
	REMNANT_STATUS_DAMAGED_LOST,
	REMNANT_STATUS_MODIFIED,
	REMNANT_STATUS_RECOVERED,
	confirm_cutting_execution,
	get_sales_order_item_demand_summary,
	initialize_actual_execution,
)
from glass_factory.glass_factory.cutting_ux import (
	COST_KEY_SUBSTRINGS,
	get_cancellation_blockers,
	get_cutting_job_workspace_context,
	get_cutting_output_review,
	get_processing_start_eligibility,
	preview_cutting_execution,
	save_cutting_execution_results,
	submit_reviewed_cutting_stock_movement,
)
from glass_factory.glass_factory.doctype.glass_processing_job.glass_processing_job import (
	resolve_empty_legacy_processing_draft,
)
from glass_factory.glass_factory.optimization.api import suggest_sources
from glass_factory.glass_factory.optimization.lifecycle import (
	compute_job_demand_fingerprint,
	compute_plan_digest,
	deserialize_plan_groups,
)
from glass_factory.glass_factory.optimization.stock_selector import (
	FrappeStockBackend,
	suggest_available_sources,
)
from glass_factory.glass_factory.report.glass_stock_traceability_report import (
	glass_stock_traceability_report as trace_rep,
)
from glass_factory.glass_factory.stock_entry_hooks import start_processing_from_stock_entry
from glass_factory.glass_factory.tests.test_opt2_5_3_db_integration import _OPT253FixtureMixin
from glass_factory.glass_factory.tests.test_opt2_5_staged_cancellation import (
	_assert_gl_balanced,
	_bin_snapshot,
	_run_pending_reposts_if_any,
)

TRACKED_TABLES = (
	"Sales Order",
	"Cutting Job",
	"Glass Processing Job",
	"Glass Cutting Plan",
	"Glass Cutting Plan Allocation",
	"Stock Entry",
	"Stock Ledger Entry",
	"GL Entry",
	"Batch",
	"Bin",
	"Serial and Batch Bundle",
)


def _find_cost_keys(obj, path=""):
	hits = []
	if isinstance(obj, dict):
		for k, v in obj.items():
			p = f"{path}.{k}" if path else str(k)
			kl = str(k).lower()
			if any(sub in kl for sub in COST_KEY_SUBSTRINGS):
				hits.append(p)
			hits.extend(_find_cost_keys(v, p))
	elif isinstance(obj, list):
		for idx, item in enumerate(obj):
			hits.extend(_find_cost_keys(item, f"{path}[{idx}]"))
	return hits


class TestUX1ADBIntegration(_OPT253FixtureMixin, unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		assert frappe.local.site == "glass-factory-validation.local", (
			f"Refusing to run UX-1A DB tests on site {frappe.local.site!r}"
		)
		gf_path = glass_factory.__file__.replace("\\", "/")
		assert ("ux1a_checkout" in gf_path or "glass-factory-ux1b" in gf_path) and "/apps/glass_factory/" not in gf_path, (
			f"Candidate checkout NOT loaded! Loaded module: {glass_factory.__file__}"
		)

	def setUp(self):
		frappe.set_user("Administrator")
		self.sp = f"gf_ux1a_{frappe.generate_hash(length=8)}"
		frappe.db.savepoint(self.sp)
		self.pre_counts = {dt: frappe.db.count(dt) for dt in TRACKED_TABLES}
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
		post_counts = {dt: frappe.db.count(dt) for dt in TRACKED_TABLES}
		self.assertEqual(post_counts, self.pre_counts, f"Savepoint leak detected: {post_counts} != {self.pre_counts}")

	def _setup_job(self, *, qty_pieces=4.0, receive_qty=3.0, use_so_raw_item=True):
		so, so_item = self._create_so(qty_pieces=qty_pieces)
		raw_code = so_item.gf_raw_sheet_item if use_so_raw_item else "GLS-CLEAR-8MM-3201X2601"
		raw_item = self._ensure_raw_sheet_item(raw_code, 3201.0, 2601.0)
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
		return raw_item, so, so_item, batch_no, se_rcpt, cj

	def _attach_precision_plan(self, cj, *, raw_item: str, batch_no: str):
		"""Attach an applied Glass Cutting Plan with exact UX-1A precision math:
		1 x 3201x2601 mm (8.325801 m²), 4 x 1200x800 mm (3.840000 m²),
		off-cuts 1575x2403 (3.784725 m²) + 3181x175 (0.556675 m²) = 4.341400 m²,
		kerf/trim = 0.144401 m².
		"""
		piece = cj.pieces[0]
		constraints = {
			"min_remnant_width_mm": 100.0,
			"min_remnant_height_mm": 100.0,
			"min_remnant_area_m2": 0.1,
		}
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
						"constraints": constraints,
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
								"original_area_m2": 8.325801,
								"used_piece_area_m2": 3.84,
								"reusable_remnant_area_m2": 4.3414,
								"kerf_loss_area_m2": 0.144401,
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
							for idx in range(1, 5)
						],
						"remaining_rectangles": [
							{
								"rect_id": "REM-1",
								"reusable": True,
								"classification": "reusable_remnant",
								"sheet_instance_id": "S1",
								"source_sheet_id": "SHEET-001",
								"width_mm": 1575.0,
								"height_mm": 2403.0,
								"area_m2": 3.784725,
							},
							{
								"rect_id": "REM-2",
								"reusable": True,
								"classification": "reusable_remnant",
								"sheet_instance_id": "S1",
								"source_sheet_id": "SHEET-001",
								"width_mm": 3181.0,
								"height_mm": 175.0,
								"area_m2": 0.556675,
							},
						],
					},
				}
			]
		}
		inputs, _results = deserialize_plan_groups(payload)
		fp = compute_job_demand_fingerprint(
			cj,
			selected_sources=[
				{
					"item_code": s.item_code,
					"warehouse": s.warehouse,
					"batch_no": s.batch_no,
					"source_role": s.source_type,
					"qty_consumed": s.available_qty,
				}
				for inp in inputs
				for s in inp.sheets
			],
			provider=str(cj.get("optimization_provider") or ""),
			constraints=inputs[0].constraints if inputs else constraints,
		)
		plan = frappe.new_doc("Glass Cutting Plan")
		plan.cutting_job = cj.name
		plan.company = self.company
		plan.revision_number = 1
		plan.plan_status = "Applied"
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
				"qty_allocated": 1.0,
				"is_active": 1,
			},
		)
		plan.flags.gf_opt2_server_write = True
		plan.insert(ignore_permissions=True)
		frappe.db.set_value(
			"Cutting Job",
			cj.name,
			{
				"active_cutting_plan": plan.name,
				"applied_cutting_plan": plan.name,
				"applied_plan_revision": 1,
				"cutting_plan_status": "Applied",
			},
			update_modified=False,
		)
		cj.reload()
		return plan

	def test_preview_zero_side_effects_and_exact_precision_fixture(self):
		raw_item, so, so_item, batch_no, _se_rcpt, cj = self._setup_job(qty_pieces=4.0, receive_qty=3.0)
		# Normalize piece dimensions to exact 1200x800 mm for the precision fixture
		cj.pieces[0].length_mm = 1200.0
		cj.pieces[0].width_mm = 800.0
		cj.pieces[0].area_m2 = 0.96
		cj.save(ignore_permissions=True)
		cj.reload()
		self._attach_precision_plan(cj, raw_item=raw_item, batch_no=batch_no)

		initialize_actual_execution(cj.name, use_planned_as_actual=1)
		cj.reload()
		orig_modified = str(cj.modified)
		pre_snapshot = {dt: frappe.db.count(dt) for dt in TRACKED_TABLES}

		# 1. Exact 4/0 saved baseline
		p40 = preview_cutting_execution(cj.name)
		self.assertFalse(p40["is_unsaved_preview"])
		self.assertEqual(p40["total_raw_area_m2"], 8.325801)
		self.assertEqual(p40["total_actual_cut_area_m2"], 3.84)
		self.assertEqual(p40["total_broken_area_m2"], 0.0)
		self.assertEqual(p40["total_actual_remnant_area_m2"], 4.3414)
		self.assertEqual(p40["total_irrecoverable_waste_m2"], 0.144401)
		self.assertEqual(p40["expected_posted_scrap_m2"], 0.144)

		# 2. Unsaved preview 3/1
		p31 = preview_cutting_execution(
			cj.name,
			draft_state=json.dumps({
				"pieces": [{"name": cj.pieces[0].name, "qty_cut": 3, "qty_broken": 1, "broken_reason": "Corner chip"}],
			}),
		)
		self.assertTrue(p31["is_unsaved_preview"])
		self.assertEqual(p31["total_actual_cut_area_m2"], 2.88)
		self.assertEqual(p31["total_broken_area_m2"], 0.96)
		self.assertEqual(p31["total_irrecoverable_waste_m2"], 1.104401)
		self.assertEqual(p31["expected_posted_scrap_m2"], 1.104)

		# 3. Unsaved preview 0/4 (zero DB writes!)
		p04 = preview_cutting_execution(
			cj.name,
			draft_state=json.dumps({
				"pieces": [{"name": cj.pieces[0].name, "qty_cut": 0, "qty_broken": 4, "broken_reason": "Dropped sheet"}],
			}),
		)
		self.assertTrue(p04["is_unsaved_preview"])
		self.assertEqual(p04["total_actual_cut_area_m2"], 0.0)
		self.assertEqual(p04["total_broken_area_m2"], 3.84)
		self.assertEqual(p04["total_irrecoverable_waste_m2"], 3.984401)
		self.assertEqual(p04["expected_posted_scrap_m2"], 3.984)
		self.assertFalse(p04["is_posted"])
		self.assertEqual(p04["posted_scrap_area_m2"], 0.0)

		# 4. Unsaved preview resized (1500x2200) + lost (3181x175) off-cuts at 4/0
		rem_by_len = {flt(r.planned_length_mm): r for r in cj.actual_remnants}
		r_big = rem_by_len[1575.0]
		r_small = rem_by_len[3181.0]
		p_mod = preview_cutting_execution(
			cj.name,
			draft_state=json.dumps({
				"actual_remnants": [
					{
						"name": r_big.name,
						"recovery_status": REMNANT_STATUS_MODIFIED,
						"length_mm": 1500,
						"width_mm": 2200,
						"qty": 1,
						"variance_reason": "Trimmed damaged edge",
					},
					{
						"name": r_small.name,
						"recovery_status": REMNANT_STATUS_DAMAGED_LOST,
						"length_mm": 0,
						"width_mm": 0,
						"qty": 0,
						"variance_reason": "Dropped strip",
					},
				]
			}),
		)
		expected_lost = round((3.784725 - 3.3) + 0.556675, 6)  # 1.041400
		expected_waste = round(0.144401 + expected_lost, 6)  # 1.185801
		self.assertEqual(p_mod["total_actual_remnant_area_m2"], 3.3)
		self.assertEqual(p_mod["total_lost_remnant_area_m2"], expected_lost)
		self.assertEqual(p_mod["total_irrecoverable_waste_m2"], expected_waste)
		self.assertEqual(p_mod["expected_posted_scrap_m2"], 1.186)

		# Verify ZERO DB writes across all previews!
		cj.reload()
		self.assertEqual(str(cj.modified), orig_modified)
		self.assertEqual(cj.pieces[0].qty_cut, 4.0)
		self.assertEqual({dt: frappe.db.count(dt) for dt in TRACKED_TABLES}, pre_snapshot)

		# 5. Persist 0/4 with both planned off-cuts recovered, confirm, submit, draft Repack #1
		save_res = save_cutting_execution_results(
			cj.name,
			expected_modified=str(cj.modified),
			pieces=json.dumps([{"name": cj.pieces[0].name, "qty_cut": 0, "qty_broken": 4, "broken_reason": "Dropped"}]),
			actual_remnants=json.dumps([
				{"name": r_big.name, "recovery_status": REMNANT_STATUS_RECOVERED},
				{"name": r_small.name, "recovery_status": REMNANT_STATUS_RECOVERED},
			]),
		)
		self.assertTrue(save_res["ok"])
		cj.reload()
		confirm_cutting_execution(cj.name, execution_remarks="0/4 with both off-cuts", expected_modified=str(cj.modified))
		cj.reload()
		cj.submit()

		draft_res = cj.create_repack_stock_entry()
		se1_name = draft_res["stock_entry"]
		cj.reload()
		self.assertEqual(flt(cj.posted_scrap_area_m2), 0.0)

		# Read-only review before submit
		rev = get_cutting_output_review(cj.name)
		self.assertFalse(rev["is_posted"])
		self.assertEqual(rev["posted_scrap_area_m2"], 0.0)
		self.assertEqual(rev["projected_stock_scrap_m2"], 3.984)
		self.assertTrue(rev["can_submit_movement"])

		# Unacknowledged / falsy confirmed MUST be rejected (UAT-02 strict server gate)
		se1_doc = frappe.get_doc("Stock Entry", se1_name)
		with self.assertRaises(frappe.ValidationError):
			submit_reviewed_cutting_stock_movement(cj.name, se1_name, str(cj.modified), str(se1_doc.modified))
		with self.assertRaises(frappe.ValidationError):
			submit_reviewed_cutting_stock_movement(cj.name, se1_name, str(cj.modified), str(se1_doc.modified), confirmed=0)

		# Stale draft review MUST be rejected
		with self.assertRaises(frappe.ValidationError):
			submit_reviewed_cutting_stock_movement(cj.name, se1_name, str(cj.modified), "2000-01-01 00:00:00", confirmed=1)

		# Valid reviewed submission
		se1_doc = frappe.get_doc("Stock Entry", se1_name)
		sub_res = submit_reviewed_cutting_stock_movement(cj.name, se1_name, str(cj.modified), str(se1_doc.modified), confirmed=1)
		self.assertTrue(sub_res["ok"])
		cj.reload()
		self.assertEqual(flt(cj.posted_scrap_area_m2, 3), 3.984)
		p_posted = preview_cutting_execution(cj.name)
		self.assertTrue(p_posted["is_posted"])
		self.assertEqual(p_posted["posted_scrap_area_m2"], 3.984)
		self.assertEqual(p_posted["posted_reconciliation_diff_m2"], 0.000401)

		# Processing eligibility is ZERO WIP (remnants only), remaining order demand = 4
		elig = get_processing_start_eligibility(cutting_job_name=cj.name)
		self.assertFalse(elig["can_start_now"])
		self.assertEqual(elig["state"], "remnants_only")
		self.assertEqual(elig["posted_cut_wip_qty"], 0.0)
		self.assertEqual(elig["remaining_order_demand_qty"], 4.0)

		# Traceability report preserves processing_eligible == "No"
		_cols, trace_rows, *_ = trace_rep.execute({"sales_order": so.name, "cutting_job": cj.name})
		self.assertTrue(trace_rows)
		self.assertEqual(trace_rows[0]["processing_eligible"], "No")

		# Direct execution-time rejection on BOTH CJ and Stock Entry
		with self.assertRaises(frappe.ValidationError):
			cj.start_processing()
		with self.assertRaises(frappe.ValidationError):
			start_processing_from_stock_entry(se1_name)

		# Replacement Job B for the 4 remaining pieces -> deduplicated order demand becomes 0
		cj_b = self._create_cj(so, so_item, raw_item=raw_item, batch_no=batch_no, qty=4.0, length_mm=3201.0, width_mm=2601.0)
		initialize_actual_execution(cj_b.name, use_planned_as_actual=1)
		cj_b.reload()
		confirm_cutting_execution(cj_b.name, execution_remarks="Replacement 4/4", expected_modified=str(cj_b.modified))
		cj_b.reload()
		cj_b.submit()
		cj_b.submit_repack_stock_entry()
		cj_b.reload()

		elig_b = get_processing_start_eligibility(cutting_job_name=cj_b.name)
		self.assertTrue(elig_b["can_start_now"])
		self.assertEqual(elig_b["ready_to_process_qty"], 4.0)
		self.assertEqual(elig_b["remaining_order_demand_qty"], 0.0)
		self.assertFalse(get_processing_start_eligibility(cutting_job_name=cj.name)["can_start_now"])

	def test_scenario_b_total_loss_and_cancellation_blockers(self):
		_raw_item, _so, _so_item, _batch_no, _se_rcpt, cj = self._setup_job()
		initialize_actual_execution(cj.name, use_planned_as_actual=0)
		cj.reload()
		save_cutting_execution_results(
			cj.name,
			expected_modified=str(cj.modified),
			pieces=json.dumps([{"name": cj.pieces[0].name, "qty_cut": 0, "qty_broken": 4, "broken_reason": "Shattered"}]),
		)
		cj.reload()
		confirm_cutting_execution(cj.name, execution_remarks="Total loss", expected_modified=str(cj.modified))
		cj.reload()
		ws = get_cutting_job_workspace_context(cj.name)
		self.assertTrue(ws["is_total_material_loss"])
		self.assertEqual(ws["primary_action"]["key"], "awaiting_finance")
		self.assertFalse(ws["primary_action"]["enabled"])
		cj.submit()
		with self.assertRaises(frappe.ValidationError):
			cj.create_repack_stock_entry()

	def test_roles_cost_omission_and_posting_authority_separation(self):
		_raw_item, _so, _so_item, _batch_no, _se_rcpt, cj = self._setup_job()
		initialize_actual_execution(cj.name, use_planned_as_actual=1)
		cj.reload()
		confirm_cutting_execution(cj.name, expected_modified=str(cj.modified))
		cj.reload()
		cj.submit()

		# 1. Planner (COST_VIEW_ROLES, NOT in CUTTING_STOCK_ROLES): sees costs, CANNOT post stock!
		frappe.set_user("gf-planner@validation.local")
		try:
			rev_planner = get_cutting_output_review(cj.name)
			self.assertTrue(rev_planner["can_view_costs"])
			self.assertFalse(rev_planner["can_create_draft_movement"])
			with self.assertRaises(frappe.PermissionError):
				cj_p = frappe.get_doc("Cutting Job", cj.name)
				cj_p.create_repack_stock_entry()
			with self.assertRaises(frappe.PermissionError):
				submit_reviewed_cutting_stock_movement(cj.name, "MAT-STE-FAKE", str(cj.modified), str(cj.modified), confirmed=1)
		finally:
			frappe.set_user("Administrator")

		# 2. Operator (CUTTING_STOCK_ROLES, NOT in COST_VIEW_ROLES): ALL cost keys omitted recursively!
		frappe.set_user("gf-operator@validation.local")
		try:
			rev_op = get_cutting_output_review(cj.name)
			self.assertFalse(bool(rev_op.get("can_view_costs")))
			self.assertEqual(_find_cost_keys(rev_op), [], f"Cost leak in operator output review: {_find_cost_keys(rev_op)}")
			self.assertEqual(_find_cost_keys(get_cutting_job_workspace_context(cj.name)), [])
			self.assertEqual(_find_cost_keys(preview_cutting_execution(cj.name)), [])
			# Operator cannot call planner-only suggest_sources; verify cost omission in suggest_sources for non-cost context
			frappe.set_user("Administrator")
			_ri2, _so2, _soi2, _bn2, _se2, cj_draft = self._setup_job(qty_pieces=4.0, receive_qty=1.0)
			frappe.set_user("gf-operator@validation.local")
			with self.assertRaises(frappe.PermissionError):
				suggest_sources(cj_draft.name, include_remnants=0)
		finally:
			frappe.set_user("Administrator")

		# Verify suggest_sources omits valuation & cost_basis_by_material when can_view_costs() is False
		from unittest.mock import patch

		with patch("glass_factory.glass_factory.optimization.api.can_view_costs", return_value=False):
			sug_nocost = suggest_sources(cj_draft.name, include_remnants=0)
		self.assertFalse(bool(sug_nocost.get("can_view_costs")))
		self.assertNotIn("cost_basis_by_material", sug_nocost)
		for cand in sug_nocost.get("candidates") or []:
			self.assertNotIn("valuation", cand)

		# 3. Cross-company operator (Glass Validation) must be denied on Other Glass Co job
		frappe.set_user("gf-other@validation.local")
		try:
			with self.assertRaises(frappe.PermissionError):
				preview_cutting_execution(cj.name)
			with self.assertRaises(frappe.PermissionError):
				get_cutting_output_review(cj.name)
			with self.assertRaises(frappe.PermissionError):
				get_cutting_job_workspace_context(cj.name)
			with self.assertRaises(frappe.PermissionError):
				save_cutting_execution_results(cj.name, expected_modified=str(cj.modified), pieces="[]")
		finally:
			frappe.set_user("Administrator")

		# 4. Sales / Reader users must be denied execution save & stock posting
		for denied_user in ("gf-sales@validation.local", "gf-reader@validation.local"):
			frappe.set_user(denied_user)
			try:
				with self.assertRaises(frappe.PermissionError):
					save_cutting_execution_results(cj.name, expected_modified=str(cj.modified), pieces="[]")
				with self.assertRaises(frappe.PermissionError):
					submit_reviewed_cutting_stock_movement(cj.name, "MAT-STE-FAKE", str(cj.modified), str(cj.modified), confirmed=1)
			finally:
				frappe.set_user("Administrator")

	def test_allocation_and_stock_reconciliation_3_3_to_2_2_to_3_3(self):
		raw_item, so, so_item, batch_no, _se_rcpt, cj1 = self._setup_job(qty_pieces=4.0, receive_qty=3.0, use_so_raw_item=True)
		backend = FrappeStockBackend()
		snap_date = add_days(today(), 1)
		snap_time = "23:59:59"
		base_bins = _bin_snapshot([(raw_item, self.raw_wh), (so_item.gf_cut_wip_item, self.wip_wh)])

		def _avail_from_other_job():
			so2, soi2 = self._create_so(qty_pieces=4.0)
			cj2 = self._create_cj(so2, soi2, raw_item=raw_item, batch_no=batch_no, qty=4.0, include_source=False)
			res = suggest_available_sources(
				cj2,
				backend=backend,
				include_remnants=False,
				posting_date=snap_date,
				posting_time=snap_time,
			)
			cand = next((c for c in res.candidates if c.item_code == raw_item and c.batch_no == batch_no), None)
			self.assertIsNotNone(cand, f"Expected batch {batch_no} for {raw_item}; got {[(c.item_code, c.batch_no) for c in res.candidates]}")
			return flt(cand.physical_qty), flt(cand.available_qty)

		# 1. Uncommitted draft -> 3 / 3
		self.assertEqual(_avail_from_other_job(), (3.0, 3.0))

		# 2. Applied plan reserving 1 sheet -> 3 / 2
		self._make_applied_plan_doc(cj1, raw_item=raw_item, batch_no=batch_no, qty_allocated=1.0)
		self.assertEqual(_avail_from_other_job(), (3.0, 2.0))

		# Confirm + submit CJ1 + Draft Repack #1 -> STILL 3 / 2 (no double deduction)
		initialize_actual_execution(cj1.name, use_planned_as_actual=1)
		cj1.reload()
		confirm_cutting_execution(cj1.name, expected_modified=str(cj1.modified))
		cj1.reload()
		cj1.submit()
		draft_res = cj1.create_repack_stock_entry()
		se1_name = draft_res["stock_entry"]
		self.assertEqual(_avail_from_other_job(), (3.0, 2.0))

		# 3. Submit Repack #1 -> 2 / 2 + batch provenance + SLE + balanced GL + Bin balance
		cj1.reload()
		se1_doc = frappe.get_doc("Stock Entry", se1_name)
		submit_reviewed_cutting_stock_movement(cj1.name, se1_name, str(cj1.modified), str(se1_doc.modified), confirmed=1)
		_run_pending_reposts_if_any([se1_name])
		self.assertEqual(_avail_from_other_job(), (2.0, 2.0))
		_assert_gl_balanced(self, [se1_name])
		# Verify Batch provenance on received Cut WIP batch and source raw batch on Repack #1
		wip_batch = frappe.db.get_value(
			"Batch",
			{"item": so_item.gf_cut_wip_item, "gf_cutting_job": cj1.name},
			["name", "gf_cutting_job"],
			as_dict=True,
		)
		self.assertIsNotNone(wip_batch)
		self.assertEqual(wip_batch["gf_cutting_job"], cj1.name)
		se1_src_batch = frappe.db.get_value(
			"Stock Entry Detail",
			{"parent": se1_name, "s_warehouse": self.raw_wh, "item_code": raw_item},
			"batch_no",
		)
		self.assertEqual(se1_src_batch, batch_no)
		mid_bins = _bin_snapshot([(raw_item, self.raw_wh), (so_item.gf_cut_wip_item, self.wip_wh)])
		self.assertEqual(flt(mid_bins[(raw_item, self.raw_wh)][0]), flt(base_bins[(raw_item, self.raw_wh)][0]) - 1.0)
		self.assertEqual(flt(mid_bins[(so_item.gf_cut_wip_item, self.wip_wh)][0]), flt(base_bins[(so_item.gf_cut_wip_item, self.wip_wh)][0]) + 4.0)

		# 4. Wrong-order cancellation blocker check
		blockers = get_cancellation_blockers("Cutting Job", cj1.name)
		self.assertTrue(blockers["blocked"])
		self.assertTrue(any(b["name"] == se1_name for b in blockers["blockers"]))

		# 5. Cancel Repack #1 -> 3 / 2
		mc.cancel_glass_manufacturing_document("Stock Entry", se1_name, reason="UX-1A reconciliation cancel repack")
		_run_pending_reposts_if_any([se1_name])
		self.assertEqual(_avail_from_other_job(), (3.0, 2.0))

		# 6. Cancel CJ1 -> 3 / 3, SO preserved, Bin restored
		mc.cancel_glass_manufacturing_document("Cutting Job", cj1.name, reason="UX-1A reconciliation cancel CJ")
		self.assertEqual(_avail_from_other_job(), (3.0, 3.0))
		self.assertEqual(frappe.db.get_value("Sales Order", so.name, "docstatus"), 1)
		self.assertEqual(flt(get_sales_order_item_demand_summary([so_item.name])[so_item.name]["remaining_qty"]), 4.0)
		self.assertEqual(_bin_snapshot([(raw_item, self.raw_wh), (so_item.gf_cut_wip_item, self.wip_wh)]), base_bins)

	def test_defect_2b_full_lifecycle_partial_full_cancel_multijob_and_traceability(self):
		# Create a 6-piece SO so Job 1 covers 4 and Job 2 covers 2 (shared sales_order_item!)
		raw_item, so, so_item, batch_no, _se_rcpt, cj1 = self._setup_job(qty_pieces=6.0, receive_qty=4.0, use_so_raw_item=True)
		# Adjust CJ1 to 4 assigned/planned pieces (2 remain unallocated on SO line)
		cj1.pieces[0].qty_required = 6.0
		cj1.pieces[0].qty_assigned = 4.0
		cj1.pieces[0].qty_planned = 4.0
		cj1.save(ignore_permissions=True)
		initialize_actual_execution(cj1.name, use_planned_as_actual=1)
		cj1.reload()
		confirm_cutting_execution(cj1.name, expected_modified=str(cj1.modified))
		cj1.reload()
		cj1.submit()
		cj1.submit_repack_stock_entry()
		cj1.reload()
		se1_name = cj1.linked_stock_entry

		# 1. Positive eligible (4 ready, 2 remaining on SO)
		elig_cj = get_processing_start_eligibility(cutting_job_name=cj1.name)
		elig_se = get_processing_start_eligibility(stock_entry_name=se1_name)
		self.assertTrue(elig_cj["can_start_now"])
		self.assertTrue(elig_se["can_start_now"])
		self.assertEqual(elig_cj["ready_to_process_qty"], 4.0)
		self.assertEqual(elig_cj["remaining_order_demand_qty"], 2.0)

		# 2. Partial consumption: PJ1 takes 2 -> 2 ready remain
		pj1 = frappe.new_doc("Glass Processing Job")
		pj1.company = self.company
		pj1.cutting_job = cj1.name
		pj1.append("inputs", {"sales_order": so.name, "sales_order_item": so_item.name, "cut_wip_item": so_item.gf_cut_wip_item, "warehouse": self.wip_wh, "qty": 2.0})
		pj1.append("outputs", {"sales_order": so.name, "sales_order_item": so_item.name, "final_item": so_item.gf_final_item or so_item.item_code, "warehouse": self.final_wh, "qty": 2.0})
		pj1.insert(ignore_permissions=True)
		pj1.submit()
		pj1.create_repack_stock_entry()
		pj1.submit_repack_stock_entry()
		pj1.reload()

		elig_partial = get_processing_start_eligibility(cutting_job_name=cj1.name)
		self.assertTrue(elig_partial["can_start_now"])
		self.assertEqual(elig_partial["ready_to_process_qty"], 2.0)
		self.assertEqual(elig_partial["processed_qty"], 2.0)

		# 3. Full consumption: PJ2 takes remaining 2 + Repack #2 -> 0 ready, view_existing_work
		pj2 = frappe.new_doc("Glass Processing Job")
		pj2.company = self.company
		pj2.cutting_job = cj1.name
		pj2.append("inputs", {"sales_order": so.name, "sales_order_item": so_item.name, "cut_wip_item": so_item.gf_cut_wip_item, "warehouse": self.wip_wh, "qty": 2.0})
		pj2.append("outputs", {"sales_order": so.name, "sales_order_item": so_item.name, "final_item": so_item.gf_final_item or so_item.item_code, "warehouse": self.final_wh, "qty": 2.0})
		pj2.insert(ignore_permissions=True)
		pj2.submit()
		se2_res = pj2.create_repack_stock_entry()
		se2_name = se2_res["stock_entry"]
		pj2.submit_repack_stock_entry()
		pj2.reload()

		elig_full = get_processing_start_eligibility(cutting_job_name=cj1.name)
		self.assertFalse(elig_full["can_start_now"])
		self.assertEqual(elig_full["state"], "processed")
		self.assertEqual(elig_full["ui_action"], "view_existing_work")
		self.assertEqual(elig_full["ready_to_process_qty"], 0.0)
		with self.assertRaises(frappe.ValidationError):
			cj1.start_processing()
		with self.assertRaises(frappe.ValidationError):
			start_processing_from_stock_entry(se1_name)

		# Traceability report preserves historical processing_eligible == "Yes"
		_cols, trace_rows, *_ = trace_rep.execute({"sales_order": so.name, "cutting_job": cj1.name})
		self.assertTrue(trace_rows)
		self.assertEqual(trace_rows[0]["processing_eligible"], "Yes")

		# 4. Cancel PJ2's Repack #2 then PJ2 -> 2 ready WIP restored!
		mc.cancel_glass_manufacturing_document("Stock Entry", se2_name, reason="Restore 2 ready WIP")
		mc.cancel_glass_manufacturing_document("Glass Processing Job", pj2.name, reason="Restore 2 ready WIP")
		elig_restored = get_processing_start_eligibility(cutting_job_name=cj1.name)
		self.assertTrue(elig_restored["can_start_now"])
		self.assertEqual(elig_restored["ready_to_process_qty"], 2.0)

		# 5. Second Cutting Job sharing the same sales_order_item covers the remaining 2 pieces
		cj2 = self._create_cj(so, so_item, raw_item=raw_item, batch_no=batch_no, qty=2.0, length_mm=3201.0, width_mm=2601.0)
		initialize_actual_execution(cj2.name, use_planned_as_actual=1)
		cj2.reload()
		confirm_cutting_execution(cj2.name, expected_modified=str(cj2.modified))
		cj2.reload()
		cj2.submit()
		cj2.submit_repack_stock_entry()
		cj2.reload()

		# Independent ready WIP per job (2 on cj1, 2 on cj2) while SO remaining demand is deduplicated (0)!
		self.assertEqual(get_processing_start_eligibility(cutting_job_name=cj1.name)["ready_to_process_qty"], 2.0)
		self.assertEqual(get_processing_start_eligibility(cutting_job_name=cj2.name)["ready_to_process_qty"], 2.0)
		self.assertEqual(get_processing_start_eligibility(cutting_job_name=cj1.name)["remaining_order_demand_qty"], 0.0)
		self.assertEqual(get_processing_start_eligibility(cutting_job_name=cj2.name)["remaining_order_demand_qty"], 0.0)

	def test_concurrency_incomplete_save_idempotent_submit_legacy_empty_draft_and_blockers(self):
		_raw_item, _so, _so_item, _batch_no, _se_rcpt, cj = self._setup_job(qty_pieces=4.0, receive_qty=2.0)
		initialize_actual_execution(cj.name, use_planned_as_actual=0)
		cj.reload()
		pname = cj.pieces[0].name

		# 1. Incomplete blank save allowed; never classified as broken; confirm_ready is False
		inc_res = save_cutting_execution_results(
			cj.name,
			expected_modified=str(cj.modified),
			pieces=json.dumps([{"name": pname, "qty_cut": "", "qty_broken": ""}]),
		)
		self.assertTrue(inc_res["ok"])
		self.assertFalse(inc_res["preview"]["confirm_ready"])
		self.assertEqual(inc_res["preview"]["total_unaccounted_qty"], 4.0)
		self.assertEqual(inc_res["preview"]["total_broken_qty"], 0.0)

		# 2. Stale expected_modified, foreign row, duplicate row, out-of-plan qty all rejected cleanly
		cj.reload()
		with self.assertRaises(frappe.ValidationError):
			save_cutting_execution_results(cj.name, expected_modified="2000-01-01 00:00:00", pieces="[]")
		with self.assertRaises(frappe.ValidationError):
			save_cutting_execution_results(cj.name, expected_modified=str(cj.modified), pieces=json.dumps([{"name": "FOREIGN", "qty_cut": 4}]))
		with self.assertRaises(frappe.ValidationError):
			save_cutting_execution_results(cj.name, expected_modified=str(cj.modified), pieces=json.dumps([{"name": pname, "qty_cut": 4}, {"name": pname, "qty_cut": 3}]))
		with self.assertRaises(frappe.ValidationError):
			save_cutting_execution_results(cj.name, expected_modified=str(cj.modified), pieces=json.dumps([{"name": pname, "qty_cut": 99}]))

		# 3. Valid save -> confirm -> submit -> submit_reviewed refuses when no draft exists (never auto-creates!)
		save_cutting_execution_results(
			cj.name,
			expected_modified=str(cj.modified),
			pieces=json.dumps([{"name": pname, "qty_cut": 4, "qty_broken": 0}]),
		)
		cj.reload()
		confirm_cutting_execution(cj.name, expected_modified=str(cj.modified))
		cj.reload()
		cj.submit()
		with self.assertRaises(frappe.ValidationError):
			submit_reviewed_cutting_stock_movement(cj.name, "", str(cj.modified), "", confirmed=1)
		cj.reload()
		self.assertFalse(cj.linked_stock_entry)

		# Create & submit draft -> duplicate submit returns already_submitted=True
		se1_name = cj.create_repack_stock_entry()["stock_entry"]
		cj.reload()
		se1 = frappe.get_doc("Stock Entry", se1_name)
		r1 = submit_reviewed_cutting_stock_movement(cj.name, se1_name, str(cj.modified), str(se1.modified), confirmed=1)
		self.assertTrue(r1["ok"])
		cj.reload()
		se1.reload()
		r2 = submit_reviewed_cutting_stock_movement(cj.name, se1_name, str(cj.modified), str(se1.modified), confirmed=1)
		self.assertTrue(r2["ok"])
		self.assertTrue(r2.get("already_submitted"))

		# 4. Empty legacy draft PJ does NOT consume ready WIP and resolves cleanly
		empty_pj = frappe.new_doc("Glass Processing Job")
		empty_pj.company = self.company
		empty_pj.cutting_job = cj.name
		empty_pj.status = "Draft"
		empty_pj.docstatus = 0
		empty_pj.name = f"GF-PROC-LEG-{frappe.generate_hash(length=6)}"
		empty_pj.db_insert()
		elig = get_processing_start_eligibility(cutting_job_name=cj.name)
		self.assertTrue(elig["can_start_now"])
		self.assertEqual(elig["ready_to_process_qty"], 4.0)
		self.assertTrue(mc.is_empty_legacy_processing_draft(empty_pj.name))
		res_clean = resolve_empty_legacy_processing_draft(empty_pj.name, action="delete", reason="UX-1A test cleanup")
		self.assertTrue(res_clean["ok"])
		self.assertFalse(frappe.db.exists("Glass Processing Job", empty_pj.name))

		# 5. Cancellation blockers hide unreadable Stock Entry name for restricted reader
		frappe.set_user("gf-reader@validation.local")
		try:
			if frappe.has_permission("Cutting Job", "read", doc=cj.name):
				blk = get_cancellation_blockers("Cutting Job", cj.name)
				for b in blk.get("blockers") or []:
					if b.get("doctype") == "Stock Entry" and not frappe.has_permission("Stock Entry", "read", doc=se1_name):
						self.assertFalse(b["readable"])
						self.assertIsNone(b["name"])
		finally:
			frappe.set_user("Administrator")
		# Ensure Administrator sees the exact blocker name
		blk_admin = get_cancellation_blockers("Cutting Job", cj.name)
		self.assertTrue(blk_admin["blocked"])
		self.assertTrue(any(b["name"] == se1_name and b["readable"] for b in blk_admin["blockers"]))

	def _create_savepoint_user(self, email: str, roles: list[str], *, company: str | None = None):
		if frappe.db.exists("User", email):
			return frappe.get_doc("User", email)
		user = frappe.new_doc("User")
		user.email = email
		user.first_name = "UX1A1"
		user.last_name = "Test"
		user.send_welcome_email = 0
		for r in roles:
			user.append("roles", {"role": r})
		user.insert(ignore_permissions=True)
		if company:
			up = frappe.new_doc("User Permission")
			up.user = email
			up.allow = "Company"
			up.for_value = company
			up.insert(ignore_permissions=True)
		return user

	def test_ux1a1_applied_workspace_roles_and_premature_submit_blocked(self):
		raw_item, so, so_item, batch_no, _se_rcpt, cj = self._setup_job(qty_pieces=4.0, receive_qty=3.0)
		cj.pieces[0].length_mm = 1200.0
		cj.pieces[0].width_mm = 800.0
		cj.pieces[0].area_m2 = 0.96
		cj.save(ignore_permissions=True)
		cj.reload()
		self._attach_precision_plan(cj, raw_item=raw_item, batch_no=batch_no)
		# Also ensure applied_rows_digest matches current rows so validation passes cleanly
		from glass_factory.glass_factory.optimization.lifecycle import compute_applied_rows_digest

		frappe.db.set_value(
			"Cutting Job",
			cj.name,
			"applied_rows_digest",
			compute_applied_rows_digest(cj),
			update_modified=False,
		)
		cj.reload()

		# Premature submit MUST be rejected before execution confirmation
		with self.assertRaises(frappe.ValidationError):
			cj.submit()

		# 1. Elevated general UAT persona (System Manager, NO Glass roles!)
		elev_email = f"ux1a1-elev-{frappe.generate_hash(length=6)}@validation.local"
		self._create_savepoint_user(elev_email, ["System Manager", "Stock User", "Sales User"])
		frappe.set_user(elev_email)
		try:
			ws_elev = get_cutting_job_workspace_context(cj.name)
			self.assertEqual(ws_elev["states"], {
				"document": "Draft",
				"plan": "Applied",
				"execution": "Not Started",
				"stock": "Not Posted",
			})
			self.assertTrue(ws_elev["capabilities"]["can_record_execution"])
			self.assertEqual(ws_elev["primary_action"]["key"], "record_results")
			self.assertTrue(ws_elev["primary_action"]["enabled"])
		finally:
			frappe.set_user("Administrator")

		# 2. Permitted Glass Cutting Operator
		frappe.set_user("gf-operator@validation.local")
		try:
			ws_op = get_cutting_job_workspace_context(cj.name)
			self.assertEqual(ws_op["states"]["plan"], "Applied")
			self.assertTrue(ws_op["capabilities"]["can_record_execution"])
			self.assertEqual(ws_op["primary_action"]["key"], "record_results")
			self.assertTrue(ws_op["primary_action"]["enabled"])
			self.assertEqual(_find_cost_keys(ws_op), [])
		finally:
			frappe.set_user("Administrator")

		# 3. Read-only Glass Stock User -> handoff, NOT record_results button enabled
		ro_email = f"ux1a1-ro-{frappe.generate_hash(length=6)}@validation.local"
		self._create_savepoint_user(ro_email, ["Glass Stock User"], company=self.company)
		frappe.set_user(ro_email)
		try:
			ws_ro = get_cutting_job_workspace_context(cj.name)
			self.assertFalse(ws_ro["capabilities"]["can_record_execution"])
			self.assertEqual(ws_ro["primary_action"]["key"], "record_results")
			self.assertFalse(ws_ro["primary_action"]["enabled"])
			self.assertTrue(ws_ro["primary_action"]["handoff_message"])
			self.assertEqual(_find_cost_keys(ws_ro), [])
		finally:
			frappe.set_user("Administrator")

	def test_ux1a1_clear_plan_both_intents_observer_reload_and_protections(self):
		from glass_factory.glass_factory.optimization.api import clear_cutting_plan
		from glass_factory.glass_factory.optimization.lifecycle import (
			compute_applied_rows_digest,
			compute_source_row_digest,
		)
		from glass_factory.glass_factory.report.glass_production_progress_report import (
			glass_production_progress_report as progress_rep,
		)

		backend = FrappeStockBackend()
		snap_date = add_days(today(), 1)
		snap_time = "23:59:59"

		# Create 6-piece SO: CJ1 gets 4 pieces (clear/re-optimize/release), CJ_OTHER keeps 2 pieces intact!
		raw_item, so, so_item, batch_no, _se_rcpt, cj_other = self._setup_job(qty_pieces=6.0, receive_qty=3.0)
		cj_other.pieces[0].qty_required = 6.0
		cj_other.pieces[0].qty_assigned = 2.0
		cj_other.pieces[0].qty_planned = 0.0
		cj_other.pieces[0].length_mm = 1200.0
		cj_other.pieces[0].width_mm = 800.0
		cj_other.pieces[0].area_m2 = 0.96
		cj_other.save(ignore_permissions=True)

		# Create CJ1 with 4 pieces from the same SO line (no source sheet initially)
		cj1 = self._create_cj(so, so_item, raw_item=raw_item, batch_no=batch_no, qty=4.0, include_source=False)
		cj1.pieces[0].qty_required = 6.0
		cj1.pieces[0].qty_assigned = 4.0
		cj1.pieces[0].qty_planned = 0.0
		cj1.pieces[0].length_mm = 1200.0
		cj1.pieces[0].width_mm = 800.0
		cj1.pieces[0].area_m2 = 0.96
		cj1.save(ignore_permissions=True)
		cj1.reload()

		def _avail():
			so_obs, soi_obs = self._create_so(qty_pieces=4.0)
			cj_obs = self._create_cj(so_obs, soi_obs, raw_item=raw_item, batch_no=batch_no, qty=4.0, include_source=False)
			res = suggest_available_sources(cj_obs, backend=backend, include_remnants=False, posting_date=snap_date, posting_time=snap_time)
			cand = next(c for c in res.candidates if c.item_code == raw_item and c.batch_no == batch_no)
			return flt(cand.physical_qty), flt(cand.available_qty)

		def _rem_demand():
			return flt(get_sales_order_item_demand_summary([so_item.name])[so_item.name]["remaining_qty"])

		# BEFORE Apply: stock 3/3, remaining demand 0 (4 on CJ1 + 2 on CJ_OTHER)
		self.assertEqual(_avail(), (3.0, 3.0))
		self.assertEqual(_rem_demand(), 0.0)
		self.assertEqual(flt(cj1.pieces[0].qty_planned), 0.0)
		self.assertEqual(flt(cj1.pieces[0].qty_assigned), 4.0)

		# Apply plan with generated source row reserving 1 sheet -> stock 3/2, qty_planned=4
		plan1 = self._attach_precision_plan(cj1, raw_item=raw_item, batch_no=batch_no)
		cj1.append(
			"source_sheets",
			{
				"item_code": raw_item,
				"source_role": "Raw Sheet",
				"warehouse": self.raw_wh,
				"batch_no": batch_no,
				"length_mm": 3201.0,
				"width_mm": 2601.0,
				"qty_consumed": 1.0,
				"gf_generated_by_plan": plan1.name,
				"gf_source_ownership": "generated",
			},
		)
		cj1.source_sheets[0].gf_plan_row_digest = compute_source_row_digest(cj1.source_sheets[0])
		cj1.pieces[0].qty_planned = 4.0
		cj1.flags.gf_opt2_server_write = True
		cj1.save(ignore_permissions=True)
		frappe.db.set_value("Cutting Job", cj1.name, "applied_rows_digest", compute_applied_rows_digest(cj1), update_modified=False)
		cj1.reload()
		self.assertEqual(_avail(), (3.0, 2.0))
		self.assertEqual(_rem_demand(), 0.0)
		self.assertEqual(flt(cj1.pieces[0].qty_planned), 4.0)

		# Negative protections while plan is Applied
		with self.assertRaises(frappe.ValidationError):
			cj1.pieces[0].qty_assigned = 0.0
			cj1.save(ignore_permissions=True)
		cj1.reload()
		# Stale expected_modified rejected
		with self.assertRaises(frappe.ValidationError):
			clear_cutting_plan(cj1.name, confirmed=1, expected_modified="2000-01-01 00:00:00")
		# Unauthorized user rejected
		ro_email = f"ux1a1-clr-ro-{frappe.generate_hash(length=6)}@validation.local"
		self._create_savepoint_user(ro_email, ["Glass Stock User"], company=self.company)
		frappe.set_user(ro_email)
		try:
			with self.assertRaises(frappe.PermissionError):
				clear_cutting_plan(cj1.name, confirmed=1, expected_modified=str(cj1.modified))
		finally:
			frappe.set_user("Administrator")
		frappe.set_user("gf-other@validation.local")
		try:
			with self.assertRaises(frappe.PermissionError):
				clear_cutting_plan(cj1.name, confirmed=1, expected_modified=str(cj1.modified))
		finally:
			frappe.set_user("Administrator")

		# INTENT 1: Clear Plan to re-optimize -> sheet released (3/3), qty_assigned retained (4), qty_planned reset (0)!
		clr = clear_cutting_plan(cj1.name, confirmed=1, expected_modified=str(cj1.modified))
		self.assertTrue(clr["ok"])
		cj1.reload()
		self.assertEqual(len(cj1.source_sheets), 0)
		self.assertEqual(flt(cj1.pieces[0].qty_planned), 0.0)
		self.assertEqual(flt(cj1.pieces[0].qty_assigned), 4.0)
		self.assertEqual(flt(cj1.pieces[0].qty_remaining), 4.0)
		self.assertEqual(flt(cj1.pieces[0].qty_unaccounted), 0.0)
		self.assertEqual(cj1.execution_status, "Not Started")
		self.assertEqual(_avail(), (3.0, 3.0))
		self.assertEqual(_rem_demand(), 0.0)

		# Re-apply a plan does NOT duplicate demand
		self._attach_precision_plan(cj1, raw_item=raw_item, batch_no=batch_no)
		self.assertEqual(_rem_demand(), 0.0)
		self.assertEqual(_avail(), (3.0, 2.0))

		# Clear again for Intent 2
		cj1.reload()
		clear_cutting_plan(cj1.name, confirmed=1, expected_modified=str(cj1.modified))
		cj1.reload()

		# INTENT 2: Explicitly release unstarted assignment (zero-assignment edit on source-less unstarted draft)
		cj1.pieces[0].qty_assigned = 0.0
		cj1.save(ignore_permissions=True)
		cj1.reload()
		self.assertEqual(flt(cj1.pieces[0].qty_planned), 0.0)
		self.assertEqual(flt(cj1.pieces[0].qty_assigned), 0.0)
		self.assertEqual(_rem_demand(), 4.0)
		self.assertEqual(_avail(), (3.0, 3.0))

		# Progress report confirms released demand=4 while CJ_OTHER keeps 2 intact
		_cols, prog_rows, *_ = progress_rep.execute({"company": self.company})
		match_row = next((r for r in prog_rows if r.get("sales_order") == so.name), None)
		self.assertIsNotNone(match_row)
		self.assertEqual(flt(match_row["qty_remaining_demand"]), 4.0)
		cj_other.reload()
		self.assertEqual(flt(cj_other.pieces[0].qty_assigned), 2.0)

		# Negative protection: cannot set qty_assigned=0 once a source sheet exists
		cj1.append("source_sheets", {"item_code": raw_item, "source_role": "Raw Sheet", "warehouse": self.raw_wh, "batch_no": batch_no, "length_mm": 3201.0, "width_mm": 2601.0, "qty_consumed": 1.0})
		with self.assertRaises(frappe.ValidationError):
			cj1.save(ignore_permissions=True)

	def test_ux1a1_progress_report_planned_vs_submitted_cut_wip_db(self):
		from glass_factory.glass_factory.report.glass_production_progress_report import (
			glass_production_progress_report as progress_rep,
		)

		_raw_item, so, so_item, _batch_no, _se_rcpt, cj = self._setup_job(qty_pieces=4.0, receive_qty=3.0)
		# Planned-only negative case (before any submitted Repack #1)
		_cols, rows_before, *_ = progress_rep.execute({"company": self.company})
		r_before = next((r for r in rows_before if r.get("sales_order") == so.name), None)
		self.assertIsNotNone(r_before)
		self.assertEqual(r_before["current_stage"], "Planned")
		self.assertEqual(flt(r_before["qty_posted_cut_wip"]), 0.0)

		# Submit confirmed Cut WIP receipt
		initialize_actual_execution(cj.name, use_planned_as_actual=1)
		cj.reload()
		confirm_cutting_execution(cj.name, expected_modified=str(cj.modified))
		cj.reload()
		cj.submit()
		cj.submit_repack_stock_entry()
		cj.reload()
		se1_name = cj.linked_stock_entry

		# Verify actual Cut WIP receipt linkage in Stock Entry Detail
		sed_wip = frappe.db.get_value(
			"Stock Entry Detail",
			{"parent": se1_name, "gf_source_item_role": "Cut WIP", "gf_sales_order_item": so_item.name},
			["item_code", "qty", "t_warehouse"],
			as_dict=True,
		)
		self.assertIsNotNone(sed_wip)
		self.assertEqual(flt(sed_wip["qty"]), 4.0)

		# Progress report positive case -> Cut WIP
		_cols, rows_after, *_ = progress_rep.execute({"company": self.company})
		r_after = next((r for r in rows_after if r.get("sales_order") == so.name), None)
		self.assertIsNotNone(r_after)
		self.assertEqual(r_after["current_stage"], "Cut WIP")
		self.assertEqual(flt(r_after["qty_posted_cut_wip"]), 4.0)
		self.assertEqual(r_after["cutting_stock_entry"], se1_name)

		# Traceability historical processing_eligible == "Yes" alongside live ready_to_process_qty == 4
		_tcols, trace_rows, *_ = trace_rep.execute({"sales_order": so.name, "cutting_job": cj.name})
		self.assertTrue(trace_rows)
		self.assertEqual(trace_rows[0]["processing_eligible"], "Yes")
		self.assertEqual(get_processing_start_eligibility(cutting_job_name=cj.name)["ready_to_process_qty"], 4.0)

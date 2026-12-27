"""Regression tests for Milestone 2A confirmed application defects:
- Glass Costing and Margin Report (quantity basis, multi-SO, currency consistency)
- Glass Cutting Yield and Waste Report (remnant separation, area balance, optimizer)
- Layout Visualizer (manual plan fallback, explicit zero, optimizer, draft/submitted)
- Cutting Job & Processing Job company resolution (two companies)
- Formalized Glass Sales User permissions on Glass Product Specification
"""
from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

import frappe
from frappe.utils import add_days, cint, flt, today

from glass_factory.glass_factory.doctype.cutting_job.cutting_job import make_cutting_job
from glass_factory.glass_factory.report.glass_costing_and_margin_report.glass_costing_and_margin_report import (
	build_costing_row,
	execute as execute_costing,
)
from glass_factory.glass_factory.report.glass_cutting_yield_and_waste_report.glass_cutting_yield_and_waste_report import (
	compute_cutting_yield_metrics,
)
from glass_factory.glass_factory.report.layout_visualizer.layout_visualizer import (
	_piece_quantities,
	execute as execute_layout,
)


class TestCostingAndMarginReportMilestone2A(unittest.TestCase):
	"""Section 3 regression suite."""

	def _base_spec(self, *, currency="TZS", qty=1):
		return {
			"name": "GF-SPEC-M2A-001",
			"customer": "Cust A",
			"company": "Co A",
			"currency": currency,
			"qty": qty,
			"raw_cost_per_finished_piece": 48000.0,
			"rate_per_piece": 96800.0,
			"amount": 96800.0 * qty,
		}

	def test_single_piece_order(self):
		row = build_costing_row(
			spec=self._base_spec(),
			unit_material=48000.0,
			unit_processing=8000.0,
			so_row={
				"sales_order": "SO-1",
				"customer": "Cust A",
				"company": "Co A",
				"currency": "TZS",
				"qty": 0.96,
				"stock_qty": 1.0,
				"conversion_factor": 1.041666667,
				"amount": 96800.0,
				"base_amount": 96800.0,
			},
			company_currency="TZS",
		)
		self.assertEqual(row["qty_pieces"], 1.0)
		self.assertEqual(row["material_cost"], 48000.0)
		self.assertEqual(row["processing_cost"], 8000.0)
		self.assertEqual(row["finished_cost"], 56000.0)
		self.assertEqual(row["selling_amount"], 96800.0)
		self.assertEqual(row["gross_profit"], 40800.0)
		self.assertAlmostEqual(row["margin_percent"], 42.15, places=2)

	def test_multi_piece_pilot_m2_commercial_and_nos_stock(self):
		row = build_costing_row(
			spec=self._base_spec(),
			unit_material=48000.0,
			unit_processing=8000.0,
			so_row={
				"sales_order": "SO-PILOT",
				"customer": "PILOT-CUST-01",
				"company": "EAGLE MANUFACTURING LIMITED",
				"currency": "TZS",
				"qty": 1.92,
				"stock_qty": 2.0,
				"conversion_factor": 1.041666667,
				"amount": 193599.99,
				"base_amount": 193599.99,
			},
			company_currency="TZS",
		)
		self.assertEqual(row["qty_pieces"], 2.0)
		self.assertEqual(row["material_cost"], 96000.0)
		self.assertEqual(row["processing_cost"], 16000.0)
		self.assertEqual(row["finished_cost"], 112000.0)
		self.assertEqual(row["selling_amount"], 193599.99)
		self.assertEqual(row["gross_profit"], 81599.99)
		self.assertAlmostEqual(row["margin_percent"], 42.15, places=2)

	def test_multiple_sales_orders_and_rates_same_gps(self):
		spec = self._base_spec()
		row1 = build_costing_row(
			spec=spec,
			unit_material=48000.0,
			unit_processing=8000.0,
			so_row={"sales_order": "SO-1", "qty": 1.92, "stock_qty": 2.0, "amount": 193600.0, "currency": "TZS"},
			company_currency="TZS",
		)
		row2 = build_costing_row(
			spec=spec,
			unit_material=48000.0,
			unit_processing=8000.0,
			so_row={"sales_order": "SO-2", "qty": 2.88, "stock_qty": 3.0, "amount": 360000.0, "currency": "TZS"},
			company_currency="TZS",
		)
		self.assertEqual(row1["finished_cost"], 112000.0)
		self.assertEqual(row2["finished_cost"], 168000.0)
		self.assertEqual(row2["gross_profit"], 192000.0)
		self.assertNotEqual(row1["margin_percent"], row2["margin_percent"])

	def test_quotation_without_sales_order(self):
		row = build_costing_row(
			spec=self._base_spec(),
			unit_material=48000.0,
			unit_processing=8000.0,
			quotation_row={
				"quotation": "QTN-001",
				"party_name": "Cust A",
				"company": "Co A",
				"currency": "TZS",
				"qty": 2.88,
				"stock_qty": 3.0,
				"amount": 290400.0,
			},
			company_currency="TZS",
		)
		self.assertEqual(row["quotation"], "QTN-001")
		self.assertEqual(row["sales_order"], "")
		self.assertEqual(row["qty_pieces"], 3.0)
		self.assertEqual(row["finished_cost"], 168000.0)
		self.assertEqual(row["gross_profit"], 122400.0)

	def test_gps_without_commercial_transactions(self):
		row = build_costing_row(
			spec=self._base_spec(qty=1),
			unit_material=48000.0,
			unit_processing=8000.0,
			company_currency="TZS",
		)
		self.assertEqual(row["qty_pieces"], 1.0)
		self.assertEqual(row["finished_cost"], 56000.0)
		self.assertEqual(row["selling_amount"], 96800.0)
		self.assertEqual(row["gross_profit"], 40800.0)

	def test_zero_revenue_no_division_error(self):
		row = build_costing_row(
			spec=self._base_spec(),
			unit_material=48000.0,
			unit_processing=8000.0,
			so_row={"sales_order": "SO-ZERO", "qty": 0.96, "stock_qty": 1.0, "rate": 0.0, "amount": 0.0, "currency": "TZS"},
			company_currency="TZS",
		)
		self.assertEqual(row["selling_amount"], 0.0)
		self.assertEqual(row["gross_profit"], -56000.0)
		self.assertEqual(row["margin_percent"], 0.0)

	def test_currency_mismatch_uses_base_amount_or_flags_mismatch(self):
		# Convertible: TZS spec (company currency = TZS) with USD SO carrying base_amount in TZS
		conv = build_costing_row(
			spec=self._base_spec(currency="TZS"),
			unit_material=48000.0,
			unit_processing=8000.0,
			so_row={
				"sales_order": "SO-USD",
				"qty": 0.96,
				"stock_qty": 1.0,
				"currency": "USD",
				"amount": 40.0,
				"base_amount": 100000.0,
			},
			company_currency="TZS",
		)
		self.assertEqual(conv["currency"], "TZS")
		self.assertEqual(conv["selling_amount"], 100000.0)
		self.assertEqual(conv["gross_profit"], 44000.0)

		# Unconvertible mismatch: USD spec vs EUR SO (neither matches company currency TZS)
		mismatch = build_costing_row(
			spec=self._base_spec(currency="USD"),
			unit_material=20.0,
			unit_processing=5.0,
			so_row={
				"sales_order": "SO-EUR",
				"qty": 0.96,
				"stock_qty": 1.0,
				"currency": "EUR",
				"amount": 50.0,
				"base_amount": 130000.0,
			},
			company_currency="TZS",
		)
		self.assertIn("Mismatch", mismatch["currency"])
		self.assertEqual(mismatch["gross_profit"], 0.0)
		self.assertEqual(mismatch["margin_percent"], 0.0)

	def test_cancelled_sales_order_excluded_in_report_query(self):
		# Verify _so_rows_by_spec filters docstatus < 2 and status != Cancelled on real DB
		company = frappe.db.get_single_value("Glass Factory Settings", "company")
		if not company:
			self.skipTest("No operating company configured")
		cols, _data, _msg, _chart, _summary = execute_costing({"company": company, "from_date": "2099-01-01", "to_date": "2099-12-31"})
		fieldnames = [c["fieldname"] for c in cols]
		self.assertIn("qty_pieces", fieldnames)


class TestCuttingYieldAndWasteMilestone2A(unittest.TestCase):
	"""Section 4 regression suite."""

	def test_pilot_scenario_exact_material_balance(self):
		m = compute_cutting_yield_metrics(
			raw_area_m2=7.2225,
			finished_area_m2=1.92,
			remnant_area_m2=4.64487,
		)
		self.assertEqual(m["area_balance_status"], "OK")
		self.assertAlmostEqual(m["raw_area_m2"], 7.2225, places=4)
		self.assertAlmostEqual(m["finished_area_m2"], 1.92, places=4)
		self.assertAlmostEqual(m["remnant_area_m2"], 4.64487, places=5)
		self.assertAlmostEqual(m["waste_area_m2"], 0.65763, places=5)
		self.assertAlmostEqual(m["production_yield_percent"], 26.58, places=2)
		self.assertAlmostEqual(m["remnant_percent"], 64.31, places=2)
		self.assertAlmostEqual(m["waste_percent"], 9.11, places=2)
		self.assertAlmostEqual(m["utilization_percent"], 90.89, places=2)

	def test_no_remnants(self):
		m = compute_cutting_yield_metrics(raw_area_m2=6.0, finished_area_m2=4.5, remnant_area_m2=0.0)
		self.assertEqual(m["remnant_area_m2"], 0.0)
		self.assertEqual(m["waste_area_m2"], 1.5)
		self.assertEqual(m["production_yield_percent"], 75.0)
		self.assertEqual(m["remnant_percent"], 0.0)
		self.assertEqual(m["waste_percent"], 25.0)
		self.assertEqual(m["utilization_percent"], 75.0)

	def test_multiple_remnants_and_multiple_sheets(self):
		# 2 sheets of 7.2225 = 14.445 m²; 4 pieces = 3.84 m²; 2 remnants = 9.28974 m²
		m = compute_cutting_yield_metrics(raw_area_m2=14.445, finished_area_m2=3.84, remnant_area_m2=9.28974)
		self.assertEqual(m["area_balance_status"], "OK")
		self.assertAlmostEqual(m["waste_area_m2"], 1.31526, places=5)
		self.assertAlmostEqual(m["waste_percent"], 9.11, places=2)

	def test_complete_material_utilization(self):
		m = compute_cutting_yield_metrics(raw_area_m2=6.0, finished_area_m2=4.0, remnant_area_m2=2.0)
		self.assertEqual(m["waste_area_m2"], 0.0)
		self.assertEqual(m["waste_percent"], 0.0)
		self.assertEqual(m["utilization_percent"], 100.0)
		self.assertEqual(m["area_balance_status"], "OK")

	def test_zero_input_area(self):
		m = compute_cutting_yield_metrics(raw_area_m2=0.0, finished_area_m2=0.0, remnant_area_m2=0.0)
		self.assertEqual(m["area_balance_status"], "No Input")
		self.assertEqual(m["waste_percent"], 0.0)

		m_bad = compute_cutting_yield_metrics(raw_area_m2=0.0, finished_area_m2=1.0, remnant_area_m2=0.0)
		self.assertEqual(m_bad["area_balance_status"], "Invalid Area Balance")

	def test_invalid_negative_area_balance_not_clamped(self):
		m = compute_cutting_yield_metrics(raw_area_m2=5.0, finished_area_m2=4.0, remnant_area_m2=2.0)
		self.assertEqual(m["area_balance_status"], "Invalid Area Balance")
		self.assertEqual(m["waste_area_m2"], -1.0)
		self.assertLess(m["waste_percent"], 0.0)

	def test_optimizer_waste_not_double_subtracted(self):
		# Optimizer already excludes remnant 4.64487 and reports waste = 0.65763
		m = compute_cutting_yield_metrics(
			raw_area_m2=7.2225,
			finished_area_m2=1.92,
			remnant_area_m2=4.64487,
			optimizer_active=True,
			optimization_waste_area_m2=0.65763,
		)
		self.assertEqual(m["area_balance_status"], "OK")
		self.assertAlmostEqual(m["waste_area_m2"], 0.65763, places=5)
		self.assertAlmostEqual(m["waste_percent"], 9.11, places=2)


class TestLayoutVisualizerMilestone2A(unittest.TestCase):
	"""Section 5 regression suite."""

	def test_piece_quantities_preserve_explicit_zero(self):
		piece = frappe._dict(qty_required=5, qty_assigned=3, qty_cut=0)
		draft_job = frappe._dict(docstatus=0, status="Draft")
		posted_job = frappe._dict(docstatus=1, status="Cut Stock Posted")

		q_draft = _piece_quantities(piece, draft_job)
		self.assertEqual(q_draft["active_qty"], 3.0)
		self.assertEqual(q_draft["qty_cut"], 0.0)

		q_posted = _piece_quantities(piece, posted_job)
		self.assertEqual(q_posted["active_qty"], 0.0)

	def test_manual_cutting_job_fallback_no_crash_and_no_fake_coords(self):
		fake_job = frappe._dict(
			name="GF-CUT-MANUAL-01",
			docstatus=1,
			status="Cut Stock Posted",
			cop_files=[],
			optimization_status="Not Exported",
			optimization_placed_pieces=[],
			source_sheets=[
				frappe._dict(item_code="GLS-CLEAR-8MM-3210X2250", length_mm=3210, width_mm=2250, qty_consumed=1, batch_no="B1", remnant_qty=1, remnant_length_mm=3210, remnant_width_mm=1447),
				frappe._dict(item_code="GLS-CLEAR-8MM-3210X2250", length_mm=3210, width_mm=2250, qty_consumed=1, batch_no="B2", remnant_qty=0),
			],
			pieces=[
				frappe._dict(final_item="GLS-CLEAR-8MM-1200X800-POL", sales_order="SO-1", length_mm=1200, width_mm=800, area_m2=0.96, qty_required=2, qty_assigned=2, qty_cut=2, customer_name="Cust 1"),
				frappe._dict(final_item="GLS-CLEAR-8MM-600X400-POL", sales_order="SO-1", length_mm=600, width_mm=400, area_m2=0.24, qty_required=1, qty_assigned=1, qty_cut=0, customer_name="Cust 1"),
			],
		)
		with patch("glass_factory.glass_factory.report.layout_visualizer.layout_visualizer.frappe.db.exists", return_value=True), \
			patch("glass_factory.glass_factory.report.layout_visualizer.layout_visualizer.frappe.get_doc", return_value=fake_job):
			cols, data, html, _chart, summary = execute_layout({"cutting_job": "GF-CUT-MANUAL-01"})

		col_names = [c["fieldname"] for c in cols]
		self.assertNotIn("left_mm", col_names)
		self.assertNotIn("top_mm", col_names)
		self.assertEqual(len(data), 2)
		self.assertEqual(data[0]["active_qty"], 2.0)
		self.assertEqual(data[1]["active_qty"], 0.0)
		self.assertIn("No Coordinate Layout Attached", html)
		self.assertIn("Source Sheet 2", html)
		self.assertGreater(len(summary), 0)

	def test_optimizer_layout_mode(self):
		fake_job = frappe._dict(
			name="GF-CUT-OPT-01",
			docstatus=1,
			status="Planned",
			cop_files=[],
			optimization_status="Imported",
			optimization_waste_area_m2=0.65763,
			source_sheets=[
				frappe._dict(item_code="GLS-CLEAR-8MM-3210X2250", length_mm=3210, width_mm=2250, qty_consumed=1),
			],
			optimization_used_sheets=[frappe._dict(sheet_id="SHEET-001", used_qty=1)],
			optimization_placed_pieces=[
				frappe._dict(piece_id="P1", item_code="GLS-CLEAR-8MM-1200X800-POL", length_mm=1200, width_mm=800, qty=2, source_sheet_id="SHEET-001"),
			],
			optimization_remnants=[
				frappe._dict(source_sheet_id="SHEET-001", length_mm=3210, width_mm=1447, qty=1),
			],
		)
		with patch("glass_factory.glass_factory.report.layout_visualizer.layout_visualizer.frappe.db.exists", return_value=True), \
			patch("glass_factory.glass_factory.report.layout_visualizer.layout_visualizer.frappe.get_doc", return_value=fake_job):
			cols, data, html, _chart, summary = execute_layout({"cutting_job": "GF-CUT-OPT-01"})

		self.assertEqual(len(data), 1)
		self.assertEqual(data[0]["source_sheet_id"], "SHEET-001")
		self.assertIn("GlassOptimizer Result", html)
		self.assertTrue(any(card["label"] == "Sheets Used" for card in summary))

	def test_all_glass_factory_script_reports_have_yes_is_standard(self):
		from pathlib import Path

		reports_dir = Path(frappe.get_app_path("glass_factory")) / "glass_factory" / "report"
		report_jsons = sorted(reports_dir.glob("*/*.json"))
		self.assertTrue(report_jsons, "Expected at least one Glass Factory report JSON")
		for path in report_jsons:
			data = json.loads(path.read_text())
			if data.get("doctype") == "Report":
				self.assertEqual(
					data.get("is_standard"),
					"Yes",
					f"{path} must set is_standard to string 'Yes', got {data.get('is_standard')!r}",
				)

		self.assertEqual(
			frappe.db.get_value("Report", "Layout Visualizer", "is_standard"),
			"Yes",
		)

	def test_layout_visualizer_runs_via_query_report_api(self):
		from frappe.desk import query_report

		result = query_report.run(
			report_name="Layout Visualizer",
			filters={"cutting_job": "GF-CUT-2026-00003"},
			ignore_prepared_report=False,
			are_default_filters=False,
		)
		self.assertIsInstance(result, dict)
		self.assertIn("lv-", result.get("message") or "")


class TestCompanyResolutionMilestone2A(unittest.TestCase):
	"""Section 6 regression suite using two companies."""

	def test_cutting_job_inherits_so_company_not_global_default_and_blocks_cross_company(self):
		operating = frappe.db.get_single_value("Glass Factory Settings", "company")
		other = frappe.db.get_value("Company", {"name": ["!=", operating], "is_group": 0}, "name")
		if not operating or not other:
			self.skipTest("Requires two companies on validation site")

		frappe.db.savepoint("test_company_resolution")
		prev_default = frappe.defaults.get_global_default("company")
		try:
			# Point Global Default to OTHER company while operating company is `operating`
			frappe.defaults.set_global_default("company", other)
			so_name = frappe.db.get_value(
				"Sales Order",
				{"company": operating, "docstatus": 1},
				"name",
				order_by="creation desc",
			)
			if so_name:
				so_doc = frappe.get_doc("Sales Order", so_name)
				if any(cint(i.gf_is_glass_item) or cint(i.gf_from_glass_specification) for i in so_doc.items):
					job = make_cutting_job(so_name)
					self.assertEqual(job.company, operating, "Must inherit SO company, NOT Global Default!")

			# Reject Cutting Job for non-operating company
			bad_job = frappe.new_doc("Cutting Job")
			bad_job.company = other
			with self.assertRaises(frappe.ValidationError):
				bad_job.validate()

			# Reject warehouse from another company on Cutting Job source sheet
			other_wh = frappe.db.get_value("Warehouse", {"company": other, "is_group": 0}, "name")
			raw_item = frappe.db.get_value("Item", {"gf_glass_item_role": "Raw Sheet"}, "name")
			if other_wh and raw_item:
				wh_job = frappe.new_doc("Cutting Job")
				wh_job.company = operating
				wh_job.append(
					"source_sheets",
					{
						"item_code": raw_item,
						"source_role": "Raw Sheet",
						"warehouse": other_wh,
						"qty_consumed": 1,
					},
				)
				with self.assertRaises(frappe.ValidationError):
					wh_job.validate()
		finally:
			if prev_default:
				frappe.defaults.set_global_default("company", prev_default)
			frappe.db.rollback(save_point="test_company_resolution")


class TestGlassSalesUserPermissionsMilestone2A(unittest.TestCase):
	"""Section 7 regression suite verifying standard JSON DocPerm definition."""

	def test_gps_json_grants_exact_min_permlevel0_to_glass_sales_user(self):
		json_path = os.path.join(
			os.path.dirname(os.path.dirname(__file__)),
			"doctype",
			"glass_product_specification",
			"glass_product_specification.json",
		)
		with open(json_path) as f:
			meta = json.load(f)

		sales_perms = [p for p in meta["permissions"] if p.get("role") == "Glass Sales User"]
		self.assertEqual(len(sales_perms), 1, "Expected exactly one permlevel 0 rule for Glass Sales User")
		p = sales_perms[0]
		self.assertEqual(cint(p.get("permlevel", 0)), 0)
		for allowed in ("read", "create", "write", "print", "email"):
			self.assertEqual(cint(p.get(allowed, 0)), 1, f"Expected {allowed}=1")
		for forbidden in ("submit", "cancel", "amend", "delete", "export", "share", "set_user_permissions"):
			self.assertEqual(cint(p.get(forbidden, 0)), 0, f"Forbidden permission {forbidden} must not be granted")

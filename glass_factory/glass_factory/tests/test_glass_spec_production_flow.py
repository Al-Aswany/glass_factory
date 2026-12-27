import unittest
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, cint, flt, today

from glass_factory.glass_factory.doctype.cutting_job.cutting_job import make_cutting_job
from glass_factory.glass_factory.selling_validations import validate_delivery_note
from glass_factory.glass_factory.spec_production import (
	build_cutting_piece_from_so_item,
	build_processing_operations_from_piece,
	is_glass_production_row,
	is_spec_production_row,
	resolve_processing_job_customer,
	validate_spec_so_item_for_production,
)
from glass_factory.glass_factory.spec_transaction import add_spec_to_transaction, map_spec_to_transaction_row
from glass_factory.glass_factory.stock_posting import build_cutting_repack, build_processing_repack
from glass_factory.glass_factory.tests.test_glass_product_specification_items import (
	RAW_SHEET_ITEM,
	_insert_full_spec,
)


def _spec_so_item(**overrides):
	row = frappe._dict(
		{
			"name": "SOI-SPEC-001",
			"idx": 1,
			"item_code": "GLS-CLEAR-8MM-1200X800-POL-HOL02-SHOL01-SLT03-SSLT01-TMP",
			"qty": 10,
			"gf_from_glass_specification": 1,
			"gf_glass_specification": "GF-SPEC-TEST",
			"gf_raw_sheet_item": RAW_SHEET_ITEM,
			"gf_cut_wip_item": "GLS-CLEAR-8MM-1200X800-CUT",
			"gf_final_item": "GLS-CLEAR-8MM-1200X800-POL-HOL02-SHOL01-SLT03-SSLT01-TMP",
			"gf_length_mm": 1200,
			"gf_width_mm": 800,
			"gf_thickness_mm": 8,
			"gf_area_m2": flt(0.96, 6),
			"gf_technical_summary": "CLEAR 8mm test",
			"gf_design_attachment_summary": "Primary: front.dxf",
		}
	)
	row.update(overrides)
	return row


def _cancel_and_delete(doctype, name):
	if not name or not frappe.db.exists(doctype, name):
		return
	doc = frappe.get_doc(doctype, name)
	if doc.docstatus == 1:
		doc.cancel()
	frappe.delete_doc(doctype, name, force=1)


class TestSpecProductionHelpers(unittest.TestCase):
	def test_is_glass_production_row_detects_spec_rows_without_gf_is_glass_item(self):
		row = frappe._dict(gf_from_glass_specification=1, gf_is_glass_item=0)
		self.assertTrue(is_glass_production_row(row))
		self.assertTrue(is_spec_production_row(row))

	def test_build_cutting_piece_from_spec_so_item(self):
		so = frappe._dict(name="SO-001", customer="CUST-001", customer_name="Test Customer")
		item = _spec_so_item()
		piece = build_cutting_piece_from_so_item(so, item, 10)
		self.assertEqual(piece["from_glass_specification"], 1)
		self.assertEqual(piece["glass_specification"], "GF-SPEC-TEST")
		self.assertEqual(piece["cut_wip_item"], "GLS-CLEAR-8MM-1200X800-CUT")
		self.assertEqual(piece["final_item"], item.gf_final_item)
		self.assertEqual(piece["technical_summary"], "CLEAR 8mm test")

	def test_build_processing_operations_from_spec_piece(self):
		piece = frappe._dict(
			from_glass_specification=1,
			polish=1,
			hole_count=2,
			special_hole_count=1,
			slot_count=3,
			special_slot_count=1,
			temper=1,
			sales_order="SO-001",
			sales_order_item="SOI-001",
			glass_specification="GF-SPEC-TEST",
		)
		operations = build_processing_operations_from_piece(piece, 10)
		labels = [row["operation_label"] for row in operations]
		self.assertIn("Polish", labels)
		self.assertIn("Hole × 2", labels)
		self.assertIn("Special Hole", labels)
		self.assertIn("Slot × 3", labels)
		self.assertIn("Special Slot", labels)
		self.assertIn("Temper", labels)

	def test_resolve_processing_job_customer_single(self):
		rows = [frappe._dict(customer="CUST-1", customer_name="Alpha")]
		customer, _name, display = resolve_processing_job_customer(rows)
		self.assertEqual(customer, "CUST-1")
		self.assertEqual(display, "Alpha")

	def test_resolve_processing_job_customer_multiple(self):
		rows = [
			frappe._dict(customer="CUST-1", customer_name="Alpha"),
			frappe._dict(customer="CUST-2", customer_name="Beta"),
		]
		customer, _name, display = resolve_processing_job_customer(rows)
		self.assertIsNone(customer)
		self.assertEqual(display, "Multiple Customers")

	def test_validate_spec_so_item_missing_final_item(self):
		item = _spec_so_item(gf_final_item=None, item_code=None)
		with self.assertRaises(frappe.ValidationError) as ctx:
			validate_spec_so_item_for_production(item)
		self.assertIn("Final Item", str(ctx.exception))

	def test_validate_spec_so_item_missing_cut_wip(self):
		item = _spec_so_item(gf_cut_wip_item=None)
		with self.assertRaises(frappe.ValidationError) as ctx:
			validate_spec_so_item_for_production(item)
		self.assertIn("Cut WIP Item", str(ctx.exception))

	def test_old_glass_piece_operations_use_processing_flags(self):
		piece = frappe._dict(processing_flags="POL-HOL02-TMP", from_glass_specification=0)
		operations = build_processing_operations_from_piece(piece, 1)
		codes = [row["operation"] for row in operations]
		self.assertEqual(codes, ["POL", "HOL", "TMP"])
		self.assertEqual(operations[1]["operation_count"], 2)

	def test_start_processing_returns_route_payload(self):
		job = frappe.get_doc({"doctype": "Cutting Job", "name": "CJ-ROUTE-1"})
		job.docstatus = 1
		job.status = "Cut Stock Posted"
		job.linked_stock_entry = "STE-001"
		job.append(
			"pieces",
			{
				"processing_flags": "POL",
				"qty_required": 1,
				"qty_cut": 1,
				"cut_wip_item": "CUT",
				"final_item": "FINAL",
				"sales_order": "SO-1",
				"sales_order_item": "SOI-1",
			},
		)

		with patch.object(job, "make_processing_job", return_value={"processing_job": "GPJ-001"}), \
			patch("glass_factory.glass_factory.doctype.cutting_job.cutting_job.movement_docstatus", return_value=1), \
			patch("glass_factory.glass_factory.doctype.cutting_job.cutting_job.require_doc_permission"), \
			patch.object(job, "save"):
			result = job.start_processing()
		self.assertEqual(result["doctype"], "Glass Processing Job")
		self.assertEqual(result["name"], "GPJ-001")


class TestSpecProductionRepack(unittest.TestCase):
	def test_repack1_uses_spec_cut_wip_item_and_trace_fields(self):
		cutting_job = frappe._dict(
			name="CJ-SPEC-001",
			company="_Test Company",
			source_sheets=[
				frappe._dict(
					idx=1,
					item_code=RAW_SHEET_ITEM,
					warehouse="Stores - _TC",
					qty_consumed=1,
					source_role="Raw Sheet",
					batch_no="RAW-BATCH",
				),
			],
			pieces=[
				frappe._dict(
					idx=1,
					cut_wip_item="GLS-CLEAR-8MM-1200X800-CUT",
					final_item="GLS-CLEAR-8MM-1200X800-POL-HOL02-SHOL01-SLT03-SSLT01-TMP",
					sales_order="SO-SPEC-001",
					sales_order_item="SOI-SPEC-001",
					glass_specification="GF-SPEC-001",
					from_glass_specification=1,
					technical_summary="CLEAR 8mm",
					length_mm=1200,
					width_mm=800,
					qty_required=2,
					qty_cut=2,
				),
			],
		)

		with patch("glass_factory.glass_factory.stock_posting._settings", return_value=frappe._dict({"raw_warehouse": "Stores - _TC", "cut_wip_warehouse": "WIP - _TC"})), \
			patch("glass_factory.glass_factory.stock_posting._company_from_job", return_value="_Test Company"), \
			patch("glass_factory.glass_factory.stock_posting.item_role", side_effect=lambda item: "Raw Sheet" if item == RAW_SHEET_ITEM else "Cut WIP"), \
			patch("glass_factory.glass_factory.stock_posting._stock_uom", return_value="Nos"), \
			patch("glass_factory.glass_factory.stock_posting.ensure_output_batch", return_value="CUT-BATCH"), \
			patch("glass_factory.glass_factory.stock_posting.batch_row_fields", side_effect=lambda item, batch: {"batch_no": batch, "use_serial_batch_fields": 1} if batch else {}), \
			patch("glass_factory.glass_factory.stock_posting._allocate_cutting_repack_rates"):
			se = build_cutting_repack(cutting_job)

		cut_rows = [row for row in se.items if row.item_code == "GLS-CLEAR-8MM-1200X800-CUT"]
		self.assertEqual(len(cut_rows), 1)
		self.assertEqual(cut_rows[0].batch_no, "CUT-BATCH")
		self.assertEqual(cint(cut_rows[0].gf_from_glass_specification), 1)
		self.assertEqual(cut_rows[0].gf_glass_specification, "GF-SPEC-001")
		self.assertEqual(cut_rows[0].gf_technical_summary, "CLEAR 8mm")

	def test_repack1_requires_source_batch_for_spec_rows(self):
		cutting_job = frappe._dict(
			name="CJ-NO-BATCH",
			source_sheets=[frappe._dict(idx=1, item_code=RAW_SHEET_ITEM)],
			pieces=[
				frappe._dict(
					idx=1,
					cut_wip_item="GLS-CLEAR-8MM-1200X800-CUT",
					from_glass_specification=1,
					qty_required=1,
				),
			],
		)
		with self.assertRaises(frappe.ValidationError):
			build_cutting_repack(cutting_job)

	def test_repack2_uses_spec_final_item_and_trace_fields(self):
		processing_job = frappe._dict(
			name="GPJ-SPEC-001",
			cutting_job="CJ-SPEC-001",
			company="_Test Company",
			inputs=[
				frappe._dict(
					idx=1,
					cut_wip_item="GLS-CLEAR-8MM-1200X800-CUT",
					sales_order="SO-SPEC-001",
					sales_order_item="SOI-SPEC-001",
					glass_specification="GF-SPEC-001",
					from_glass_specification=1,
					technical_summary="CLEAR 8mm",
					length_mm=1200,
					width_mm=800,
					qty=2,
				),
			],
			outputs=[
				frappe._dict(
					idx=1,
					final_item="GLS-CLEAR-8MM-1200X800-POL-HOL02-SHOL01-SLT03-SSLT01-TMP",
					sales_order="SO-SPEC-001",
					sales_order_item="SOI-SPEC-001",
					glass_specification="GF-SPEC-001",
					from_glass_specification=1,
					technical_summary="CLEAR 8mm",
					length_mm=1200,
					width_mm=800,
					qty=2,
				),
			],
			operations=[
				frappe._dict(idx=1, operation="POL", operation_label="Polish", status="Completed", qty=2, operation_count=1, sales_order_item="SOI-SPEC-001"),
				frappe._dict(idx=2, operation="SHOL", operation_label="Special Hole", status="Completed", qty=2, operation_count=1, sales_order_item="SOI-SPEC-001"),
				frappe._dict(idx=3, operation="TMP", operation_label="Temper", status="Completed", qty=2, operation_count=1, sales_order_item="SOI-SPEC-001"),
			],
		)

		real_get_cached_value = frappe.get_cached_value

		def _fake_cached_value(doctype, name, fieldname=None, *args, **kwargs):
			if doctype == "Company" and name == "_Test Company" and fieldname == "default_currency":
				return "TZS"
			return real_get_cached_value(doctype, name, fieldname, *args, **kwargs)

		with patch("glass_factory.glass_factory.stock_posting._settings", return_value=frappe._dict({"cut_wip_warehouse": "WIP - _TC", "final_goods_warehouse": "Finished - _TC"})), \
			patch("glass_factory.glass_factory.stock_posting._glass_factory_settings", return_value=frappe._dict({"capitalize_processing_costs": 0})), \
			patch("glass_factory.glass_factory.stock_posting._company_from_processing_job", return_value="_Test Company"), \
			patch("glass_factory.glass_factory.stock_posting.item_role", side_effect=lambda item: "Cut WIP" if "CUT" in item else "Final"), \
			patch("glass_factory.glass_factory.stock_posting._stock_uom", return_value="Nos"), \
			patch("glass_factory.glass_factory.stock_posting.ensure_output_batch", side_effect=lambda item, *args, **kwargs: "CUT-BATCH" if "CUT" in item else "FINAL-BATCH"), \
			patch("glass_factory.glass_factory.stock_posting.batch_row_fields", side_effect=lambda item, batch: {"batch_no": batch, "use_serial_batch_fields": 1} if batch else {}), \
			patch("frappe.get_cached_value", side_effect=_fake_cached_value), \
			patch("frappe.db.get_value", return_value=frappe._dict(item_code="GLS-CLEAR-8MM-1200X800-POL-HOL02-SHOL01-SLT03-SSLT01-TMP", gf_final_item="GLS-CLEAR-8MM-1200X800-POL-HOL02-SHOL01-SLT03-SSLT01-TMP")):
			se = build_processing_repack(processing_job)

		final_rows = [row for row in se.items if row.item_code.endswith("-TMP")]
		self.assertEqual(len(final_rows), 1)
		self.assertEqual(final_rows[0].item_code, "GLS-CLEAR-8MM-1200X800-POL-HOL02-SHOL01-SLT03-SSLT01-TMP")
		self.assertEqual(final_rows[0].batch_no, "FINAL-BATCH")
		self.assertEqual(cint(final_rows[0].gf_from_glass_specification), 1)
		self.assertEqual(final_rows[0].gf_glass_specification, "GF-SPEC-001")
		self.assertEqual(final_rows[0].gf_technical_summary, "CLEAR 8mm")
		self.assertEqual(se.get("additional_costs") or [], [])

	def test_repack2_usd_path_with_complete_rates_and_intentional_zero(self):
		processing_job = frappe._dict(
			name="GPJ-UAT5-USD-OK",
			cutting_job="CJ-UAT5-USD-OK",
			company="UAT5 USD Co",
			inputs=[
				frappe._dict(
					idx=1,
					cut_wip_item="GLS-CLEAR-8MM-1200X800-CUT",
					sales_order="SO-UAT5-USD",
					sales_order_item="SOI-UAT5-USD",
					glass_specification="GF-SPEC-UAT5-USD",
					from_glass_specification=1,
					technical_summary="CLEAR 8mm USD",
					length_mm=1200,
					width_mm=800,
					qty=2,
				),
			],
			outputs=[
				frappe._dict(
					idx=1,
					final_item="GLS-CLEAR-8MM-1200X800-POL-HOL02-SHOL01-SLT03-SSLT01-TMP",
					sales_order="SO-UAT5-USD",
					sales_order_item="SOI-UAT5-USD",
					glass_specification="GF-SPEC-UAT5-USD",
					from_glass_specification=1,
					technical_summary="CLEAR 8mm USD",
					length_mm=1200,
					width_mm=800,
					qty=2,
				),
			],
			operations=[
				frappe._dict(idx=1, operation="POL", operation_label="Polish", status="Completed", qty=2, operation_count=1, sales_order_item="SOI-UAT5-USD"),
				frappe._dict(idx=2, operation="SHOL", operation_label="Special Hole", status="Completed", qty=2, operation_count=1, sales_order_item="SOI-UAT5-USD"),
				frappe._dict(idx=3, operation="TMP", operation_label="Temper", status="Completed", qty=2, operation_count=1, sales_order_item="SOI-UAT5-USD"),
			],
		)
		usd_settings = frappe._dict(
			company="UAT5 USD Co",
			capitalize_processing_costs=1,
			processing_cost_expense_account="Expenses Included In Valuation - U5",
			operation_rates=[
				frappe._dict(operation="Polish", currency="USD", pricing_basis="Per Edge Meter", rate=4.0, cost_rate=2.0, cost_rate_set=1, enabled=1),
				frappe._dict(operation="Special Hole", currency="USD", pricing_basis="Per Unit", rate=0.0, cost_rate=0.0, cost_rate_set=1, enabled=1),
				frappe._dict(operation="Temper", currency="USD", pricing_basis="Per Square Meter", rate=10.0, cost_rate=5.0, cost_rate_set=1, enabled=1),
			],
		)
		real_get_value = frappe.db.get_value
		real_exists = frappe.db.exists
		real_get_cached_value = frappe.get_cached_value

		def _fake_cached_value(doctype, name, fieldname=None, *args, **kwargs):
			if doctype == "Company" and name == "UAT5 USD Co" and fieldname == "default_currency":
				return "USD"
			return real_get_cached_value(doctype, name, fieldname, *args, **kwargs)

		def _fake_exists(doctype, name=None, *args, **kwargs):
			if doctype == "Account" and name == "Expenses Included In Valuation - U5":
				return True
			return real_exists(doctype, name, *args, **kwargs)

		def _fake_get_value(doctype, *args, **kwargs):
			name = args[0] if args else kwargs.get("filters")
			if doctype == "Sales Order Item":
				return frappe._dict(
					item_code="GLS-CLEAR-8MM-1200X800-POL-HOL02-SHOL01-SLT03-SSLT01-TMP",
					gf_final_item="GLS-CLEAR-8MM-1200X800-POL-HOL02-SHOL01-SLT03-SSLT01-TMP",
				)
			if doctype == "Account" and name == "Expenses Included In Valuation - U5":
				return frappe._dict(
					disabled=0,
					is_group=0,
					company="UAT5 USD Co",
					account_type="Expenses Included In Valuation",
					account_name="Expenses Included In Valuation",
					report_type="Profit and Loss",
				)
			return real_get_value(doctype, *args, **kwargs)

		with patch("glass_factory.glass_factory.stock_posting._settings", return_value=frappe._dict({"cut_wip_warehouse": "WIP - U5", "final_goods_warehouse": "Finished - U5"})), \
			patch("glass_factory.glass_factory.stock_posting._glass_factory_settings", return_value=usd_settings), \
			patch("glass_factory.glass_factory.processing_cost.frappe.get_single", return_value=usd_settings), \
			patch("glass_factory.glass_factory.spec_pricing.frappe.get_single", return_value=usd_settings), \
			patch("glass_factory.glass_factory.stock_posting._company_from_processing_job", return_value="UAT5 USD Co"), \
			patch("glass_factory.glass_factory.stock_posting.item_role", side_effect=lambda item: "Cut WIP" if "CUT" in item else "Final"), \
			patch("glass_factory.glass_factory.stock_posting._stock_uom", return_value="Nos"), \
			patch("glass_factory.glass_factory.stock_posting.ensure_output_batch", side_effect=lambda item, *args, **kwargs: "UAT5-CUT-BATCH" if "CUT" in item else "UAT5-FINAL-BATCH"), \
			patch("glass_factory.glass_factory.stock_posting.batch_row_fields", side_effect=lambda item, batch: {"batch_no": batch, "use_serial_batch_fields": 1} if batch else {}), \
			patch("frappe.get_cached_value", side_effect=_fake_cached_value), \
			patch("frappe.db.exists", side_effect=_fake_exists), \
			patch("frappe.db.get_value", side_effect=_fake_get_value):
			se = build_processing_repack(processing_job)

		# Independent calculation: Polish (2.0 * 4.0 edge m * 2 pcs = 16.0) + Special Hole (0.0 intentional * 1 * 2 = 0.0) + Temper (5.0 * 0.96 m2 * 2 pcs = 9.6) = 25.60
		expected_cost = flt(2.0 * 4.0 * 2 + 0.0 * 1 * 2 + 5.0 * 0.96 * 2, 2)
		self.assertEqual(expected_cost, 25.60)
		self.assertEqual(len(se.get("additional_costs") or []), 1)
		self.assertEqual(se.additional_costs[0].account_currency, "USD")
		self.assertEqual(se.additional_costs[0].expense_account, "Expenses Included In Valuation - U5")
		self.assertAlmostEqual(flt(se.additional_costs[0].amount), expected_cost, places=2)
		self.assertAlmostEqual(flt(se.additional_costs[0].base_amount), expected_cost, places=2)

		final_rows = [row for row in se.items if row.item_code.endswith("-TMP")]
		self.assertEqual(len(final_rows), 1)
		self.assertAlmostEqual(flt(final_rows[0].gf_processing_cost), expected_cost, places=2)
		self.assertEqual(final_rows[0].batch_no, "UAT5-FINAL-BATCH")
		self.assertEqual(cint(final_rows[0].gf_from_glass_specification), 1)
		self.assertEqual(final_rows[0].gf_glass_specification, "GF-SPEC-UAT5-USD")

	def test_repack2_usd_path_blocks_missing_and_unset_zero_rates(self):
		processing_job = frappe._dict(
			name="GPJ-UAT5-USD-MISS",
			cutting_job="CJ-UAT5-USD-MISS",
			company="UAT5 USD Co",
			inputs=[
				frappe._dict(
					idx=1,
					cut_wip_item="GLS-CLEAR-8MM-1200X800-CUT",
					sales_order="SO-UAT5-USD",
					sales_order_item="SOI-UAT5-USD",
					length_mm=1200,
					width_mm=800,
					qty=2,
				),
			],
			outputs=[
				frappe._dict(
					idx=1,
					final_item="GLS-CLEAR-8MM-1200X800-POL-HOL02-SHOL01-SLT03-SSLT01-TMP",
					sales_order="SO-UAT5-USD",
					sales_order_item="SOI-UAT5-USD",
					length_mm=1200,
					width_mm=800,
					qty=2,
				),
			],
			operations=[
				frappe._dict(idx=1, operation="POL", operation_label="Polish", status="Completed", qty=2, operation_count=1, sales_order_item="SOI-UAT5-USD"),
				frappe._dict(idx=2, operation="SHOL", operation_label="Special Hole", status="Completed", qty=2, operation_count=1, sales_order_item="SOI-UAT5-USD"),
				frappe._dict(idx=3, operation="TMP", operation_label="Temper", status="Completed", qty=2, operation_count=1, sales_order_item="SOI-UAT5-USD"),
			],
		)
		incomplete_usd_settings = frappe._dict(
			company="UAT5 USD Co",
			capitalize_processing_costs=1,
			processing_cost_expense_account="Expenses Included In Valuation - U5",
			operation_rates=[
				frappe._dict(operation="Polish", currency="USD", pricing_basis="Per Edge Meter", rate=4.0, cost_rate=2.0, cost_rate_set=1, enabled=1),
				frappe._dict(operation="Special Hole", currency="USD", pricing_basis="Per Unit", rate=0.0, cost_rate=0.0, cost_rate_set=0, enabled=1),
			],
		)
		real_get_cached_value = frappe.get_cached_value

		def _fake_cached_value(doctype, name, fieldname=None, *args, **kwargs):
			if doctype == "Company" and name == "UAT5 USD Co" and fieldname == "default_currency":
				return "USD"
			return real_get_cached_value(doctype, name, fieldname, *args, **kwargs)

		with patch("glass_factory.glass_factory.stock_posting._settings", return_value=frappe._dict({"cut_wip_warehouse": "WIP - U5", "final_goods_warehouse": "Finished - U5"})), \
			patch("glass_factory.glass_factory.stock_posting._glass_factory_settings", return_value=incomplete_usd_settings), \
			patch("glass_factory.glass_factory.processing_cost.frappe.get_single", return_value=incomplete_usd_settings), \
			patch("glass_factory.glass_factory.stock_posting._company_from_processing_job", return_value="UAT5 USD Co"), \
			patch("glass_factory.glass_factory.stock_posting.item_role", side_effect=lambda item: "Cut WIP" if "CUT" in item else "Final"), \
			patch("glass_factory.glass_factory.stock_posting._stock_uom", return_value="Nos"), \
			patch("glass_factory.glass_factory.stock_posting.ensure_output_batch", side_effect=lambda item, *args, **kwargs: "UAT5-CUT-BATCH" if "CUT" in item else "UAT5-FINAL-BATCH"), \
			patch("glass_factory.glass_factory.stock_posting.batch_row_fields", side_effect=lambda item, batch: {"batch_no": batch, "use_serial_batch_fields": 1} if batch else {}), \
			patch("frappe.get_cached_value", side_effect=_fake_cached_value), \
			patch("frappe.db.get_value", return_value=frappe._dict(item_code="GLS-CLEAR-8MM-1200X800-POL-HOL02-SHOL01-SLT03-SSLT01-TMP", gf_final_item="GLS-CLEAR-8MM-1200X800-POL-HOL02-SHOL01-SLT03-SSLT01-TMP")):
			with self.assertRaises(frappe.ValidationError) as ctx:
				build_processing_repack(processing_job)

		msg = str(ctx.exception)
		self.assertIn("Special Hole (Per Unit, USD)", msg)
		self.assertIn("Temper (Per Square Meter, USD)", msg)
		self.assertNotIn("Polish (Per Edge Meter, USD)", msg)

	def test_pending_special_operations_block_repack2(self):
		processing_job = frappe._dict(
			name="GPJ-PENDING",
			inputs=[frappe._dict(idx=1, cut_wip_item="GLS-CLEAR-8MM-1200X800-CUT", qty=1)],
			outputs=[frappe._dict(idx=1, final_item="GLS-CLEAR-8MM-1200X800-POL-TMP", qty=1, sales_order_item="SOI-1")],
			operations=[
				frappe._dict(idx=1, operation="POL", status="Completed"),
				frappe._dict(idx=2, operation="SHOL", operation_label="Special Hole", status="Pending"),
			],
		)
		with self.assertRaises(frappe.ValidationError):
			build_processing_repack(processing_job)


def _fake_delivery_note(items):
	class _FakeDoc:
		doctype = "Delivery Note"
		docstatus = 0

		def __init__(self, rows):
			self.items = rows

		def get(self, key, default=None):
			return getattr(self, key, default)

	return _FakeDoc(items)


class TestSpecDeliveryValidation(unittest.TestCase):
	def test_delivery_blocks_before_processing_for_spec_row(self):
		row = frappe._dict(
			idx=1,
			item_code="GLS-CLEAR-8MM-1200X800-POL-TMP",
			gf_is_glass_item=0,
			against_sales_order="SO-001",
			so_detail="SOI-001",
			qty=1,
		)
		doc = _fake_delivery_note([row])

		with patch(
			"glass_factory.glass_factory.selling_validations.frappe.db.get_value",
			side_effect=[
				frappe._dict(gf_is_glass_item=0, gf_from_glass_specification=1),
				frappe._dict(
					item_code="GLS-CLEAR-8MM-1200X800-POL-TMP",
					gf_final_item="GLS-CLEAR-8MM-1200X800-POL-TMP",
					gf_cutting_job="CJ-001",
					gf_processing_job=None,
					gf_glass_specification="GF-SPEC-001",
					gf_from_glass_specification=1,
					gf_processed_qty=0,
					gf_technical_summary="CLEAR 8mm",
					delivered_qty=0,
				),
			],
		), patch(
			"glass_factory.glass_factory.selling_validations.item_role",
			return_value="Final",
		):
			with self.assertRaises(frappe.ValidationError) as ctx:
				validate_delivery_note(doc)
			self.assertIn("processed", str(ctx.exception).lower())

	def test_delivery_allows_spec_row_after_processing(self):
		row = frappe._dict(
			idx=1,
			item_code="GLS-CLEAR-8MM-1200X800-POL-TMP",
			gf_is_glass_item=0,
			against_sales_order="SO-001",
			so_detail="SOI-001",
			qty=2,
		)
		doc = _fake_delivery_note([row])

		with patch(
			"glass_factory.glass_factory.selling_validations.frappe.db.get_value",
			side_effect=[
				frappe._dict(gf_is_glass_item=0, gf_from_glass_specification=1),
				frappe._dict(
					item_code="GLS-CLEAR-8MM-1200X800-POL-TMP",
					gf_final_item="GLS-CLEAR-8MM-1200X800-POL-TMP",
					gf_cutting_job="CJ-001",
					gf_processing_job="GPJ-001",
					gf_glass_specification="GF-SPEC-001",
					gf_from_glass_specification=1,
					gf_processed_qty=5,
					gf_technical_summary="CLEAR 8mm",
					delivered_qty=0,
				),
			],
		), patch(
			"glass_factory.glass_factory.selling_validations.item_role",
			return_value="Final",
		):
			validate_delivery_note(doc)
			self.assertEqual(cint(row.gf_from_glass_specification), 1)
			self.assertEqual(row.gf_glass_specification, "GF-SPEC-001")
			self.assertEqual(row.gf_technical_summary, "CLEAR 8mm")


class TestSpecProductionIntegration(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Item", RAW_SHEET_ITEM):
			raise unittest.SkipTest("Sample raw sheet Item is not installed on this site.")

	def setUp(self):
		super().setUp()
		self._sp = f"sp_pf_{self._testMethodName[:40]}"
		frappe.db.savepoint(self._sp)

	def tearDown(self):
		frappe.db.rollback(save_point=self._sp)
		super().tearDown()

	def test_map_spec_to_transaction_row_includes_production_fields(self):
		spec = _insert_full_spec()
		spec.generate_items()
		spec.reload()
		row = map_spec_to_transaction_row(spec)
		self.assertEqual(cint(row["gf_is_glass_item"]), 1)
		self.assertEqual(flt(row["gf_length_mm"]), 1200)
		self.assertTrue(row["gf_processing_flags"])
		spec.delete()

	def _create_priced_spec_and_sales_order(self):
		from glass_factory.glass_factory.item_resolver import ensure_item_uom_conversion
		from glass_factory.glass_factory.operation_rates import OPERATION_PRICING_BASIS
		from glass_factory.glass_factory.settings_validation import get_area_uom, get_operating_company

		company = get_operating_company() or frappe.db.get_value("Company", {"is_group": 0}, "name")
		customer = frappe.db.get_value("Customer", {}, "name")
		if not company or not customer:
			self.skipTest("Company/Customer required for Sales Order.")
		currency = frappe.db.get_value("Company", company, "default_currency") or "USD"
		area_uom = get_area_uom()
		ensure_item_uom_conversion(RAW_SHEET_ITEM, area_uom, flt(1 / 7.2225, 9))

		buy_pl = f"GF-PROD-BUY-{currency}"
		sell_pl = f"GF-PROD-SELL-{currency}"
		for pl_name, is_buy, is_sell in ((buy_pl, 1, 0), (sell_pl, 0, 1)):
			if not frappe.db.exists("Price List", pl_name):
				frappe.get_doc(
					{
						"doctype": "Price List",
						"price_list_name": pl_name,
						"currency": currency,
						"buying": is_buy,
						"selling": is_sell,
						"enabled": 1,
					}
				).insert(ignore_permissions=True)
		if not frappe.db.exists("Item Price", {"item_code": RAW_SHEET_ITEM, "price_list": buy_pl, "buying": 1, "currency": currency}):
			frappe.get_doc(
				{
					"doctype": "Item Price",
					"item_code": RAW_SHEET_ITEM,
					"price_list": buy_pl,
					"currency": currency,
					"uom": "Nos",
					"buying": 1,
					"selling": 0,
					"price_list_rate": 500.0,
				}
			).insert(ignore_permissions=True)
		if not frappe.db.exists("Item Price", {"item_code": RAW_SHEET_ITEM, "price_list": sell_pl, "selling": 1, "currency": currency, "uom": area_uom}):
			frappe.get_doc(
				{
					"doctype": "Item Price",
					"item_code": RAW_SHEET_ITEM,
					"price_list": sell_pl,
					"currency": currency,
					"uom": area_uom,
					"buying": 0,
					"selling": 1,
					"price_list_rate": 120.0,
				}
			).insert(ignore_permissions=True)

		settings = frappe.get_single("Glass Factory Settings")
		settings.default_buying_price_list = buy_pl
		settings.default_selling_price_list = sell_pl
		existing = {(r.operation, r.currency, r.pricing_basis): r for r in (settings.get("operation_rates") or [])}
		for op, basis in OPERATION_PRICING_BASIS.items():
			row = existing.get((op, currency, basis))
			if row:
				if flt(row.rate) <= 0:
					row.rate = 10.0
				if flt(row.cost_rate) <= 0:
					row.cost_rate = 5.0
					row.cost_rate_set = 1
				row.enabled = 1
			else:
				settings.append(
					"operation_rates",
					{
						"operation": op,
						"currency": currency,
						"pricing_basis": basis,
						"rate": 10.0,
						"cost_rate": 5.0,
						"cost_rate_set": 1,
						"enabled": 1,
					},
				)
		settings.save(ignore_permissions=True)

		spec = _insert_full_spec(
			company=company,
			customer=customer,
			currency=currency,
			price_list=sell_pl,
			skip_pricing_setup=True,
		)
		spec.refresh_pricing()
		spec.reload()
		spec.generate_items()
		spec.reload()
		result = add_spec_to_transaction(spec.name, "Sales Order")
		return spec, result

	def test_cutting_job_pulls_spec_generated_sales_order_item(self):
		spec, result = self._create_priced_spec_and_sales_order()
		so = frappe.get_doc("Sales Order", result["name"])
		so_item = so.items[0]
		self.assertEqual(cint(so_item.gf_from_glass_specification), 1)
		self.assertEqual(cint(so_item.gf_is_glass_item), 1)
		so.submit()

		job = make_cutting_job(so.name)
		self.assertEqual(len(job.pieces), 1)
		piece = job.pieces[0]
		self.assertEqual(cint(piece.from_glass_specification), 1)
		self.assertEqual(piece.glass_specification, spec.name)
		self.assertEqual(piece.cut_wip_item, spec.cut_wip_item_code)
		self.assertEqual(piece.final_item, spec.final_item_code)
		self.assertEqual(piece.raw_sheet_item, RAW_SHEET_ITEM)
		self.assertGreaterEqual(cint(piece.hole_count), 0)

		_cancel_and_delete("Cutting Job", job.name)
		so.cancel()
		spec.delete()

	def test_cutting_job_pulls_spec_row_without_gf_is_glass_item(self):
		spec, result = self._create_priced_spec_and_sales_order()
		so = frappe.get_doc("Sales Order", result["name"])
		frappe.db.set_value("Sales Order Item", so.items[0].name, "gf_is_glass_item", 0, update_modified=False)
		so.reload()
		self.assertEqual(cint(so.items[0].gf_from_glass_specification), 1)
		self.assertEqual(cint(so.items[0].gf_is_glass_item), 0)
		so.submit()

		job = make_cutting_job(so.name)
		self.assertEqual(len(job.pieces), 1)
		self.assertEqual(cint(job.pieces[0].from_glass_specification), 1)

		_cancel_and_delete("Cutting Job", job.name)
		so.cancel()
		spec.delete()

	def test_make_processing_job_from_spec_pieces(self):
		spec, result = self._create_priced_spec_and_sales_order()
		so = frappe.get_doc("Sales Order", result["name"])
		so.submit()

		raw_wh = frappe.db.get_single_value("Glass Factory Settings", "raw_warehouse")
		batch = frappe.get_doc({"doctype": "Batch", "batch_id": f"GF-PF-{frappe.generate_hash(length=6)}", "item": RAW_SHEET_ITEM}).insert(ignore_permissions=True)
		receipt = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Receipt",
				"company": so.company,
				"items": [
					{
						"item_code": RAW_SHEET_ITEM,
						"t_warehouse": raw_wh,
						"qty": 1,
						"basic_rate": 500.0,
						"batch_no": batch.name,
						"use_serial_batch_fields": 1,
					}
				],
			}
		).insert(ignore_permissions=True)
		receipt.submit()

		job = make_cutting_job(so.name)
		job.source_sheets[0].batch_no = batch.name
		if not job.name:
			job.insert(ignore_permissions=True)
		job.submit()
		job.create_repack_stock_entry()
		r1 = job.submit_repack_stock_entry()
		job.reload()

		proc_result = job.make_processing_job()
		processing = frappe.get_doc("Glass Processing Job", proc_result["processing_job"])
		self.assertEqual(processing.inputs[0].cut_wip_item, spec.cut_wip_item_code)
		self.assertEqual(processing.outputs[0].final_item, spec.final_item_code)
		self.assertTrue(processing.customer_display)
		labels = [row.operation_label for row in processing.operations]
		self.assertIn("Polish", labels)
		self.assertIn("Hole × 2", labels)
		self.assertIn("Special Hole", labels)
		self.assertIn("Temper", labels)

		_cancel_and_delete("Glass Processing Job", processing.name)
		frappe.db.set_value("Cutting Job", job.name, "linked_stock_entry", None)
		for dt, nm in (("Stock Entry", r1["stock_entry"]), ("Cutting Job", job.name), ("Stock Entry", receipt.name)):
			if frappe.db.exists(dt, nm):
				d = frappe.get_doc(dt, nm)
				if d.docstatus == 1:
					d.flags.ignore_links = True
					d.cancel()
				frappe.delete_doc(dt, nm, force=True, ignore_permissions=True)
		so.cancel()
		spec.delete()

	def test_old_glass_pieces_cutting_job_still_works(self):
		customer = frappe.db.get_value("Customer", {}, "name")
		company = frappe.db.get_value("Company", {"is_group": 0}, "name")
		if not customer or not company:
			self.skipTest("Company/Customer required for Sales Order.")

		company_currency = frappe.db.get_value("Company", company, "default_currency")
		price_list = frappe.db.get_value("Price List", {"selling": 1, "currency": company_currency}, "name")
		if not price_list:
			self.skipTest("No selling price list matches company currency on this site.")

		quotation = frappe.new_doc("Quotation")
		quotation.quotation_to = "Customer"
		quotation.party_name = customer
		quotation.customer = customer
		quotation.company = company
		quotation.transaction_date = today()
		quotation.selling_price_list = price_list
		quotation.currency = company_currency
		quotation.valid_till = add_days(today(), 30)
		quotation.append("glass_pieces", {
			"raw_sheet_item": RAW_SHEET_ITEM,
			"length_mm": 600,
			"width_mm": 400,
			"thickness_mm": 8,
			"qty": 1,
			"process_polish": 1,
		})
		from glass_factory.glass_factory.quotation_glass import sync_glass_pieces_to_items

		sync_glass_pieces_to_items(quotation)
		quotation.save()
		self.assertTrue(quotation.items[0].gf_is_glass_item)
		self.assertEqual(cint(quotation.items[0].gf_from_glass_specification), 0)
		quotation.submit()

		from erpnext.selling.doctype.quotation.quotation import make_sales_order

		so = frappe.get_doc(make_sales_order(quotation.name))
		if not so.delivery_date or so.delivery_date <= so.transaction_date:
			so.delivery_date = add_days(so.transaction_date, 7)
		so.insert(ignore_permissions=True)
		so.submit()

		job = make_cutting_job(so.name)
		self.assertEqual(len(job.pieces), 1)
		self.assertEqual(cint(job.pieces[0].from_glass_specification), 0)
		self.assertTrue(job.pieces[0].processing_flags)

		_cancel_and_delete("Cutting Job", job.name)
		so.cancel()
		_cancel_and_delete("Quotation", quotation.name)


class TestUAT5TwoModeProcessingCosting(unittest.TestCase):
	"""Strictly savepoint-isolated UAT-5 verification of both capitalization modes and USD policy."""

	CUSTOMER = "UAT5-CUST-COSTING"
	BUY_PL_TZS = "UAT5-BUY-TZS"
	SELL_PL_TZS = "UAT5-SELL-TZS"
	BUY_PL_USD = "UAT5-BUY-USD"
	SELL_PL_USD = "UAT5-SELL-USD"

	def setUp(self):
		from glass_factory.glass_factory.settings_validation import get_operating_company

		frappe.set_user("Administrator")
		self._sp = f"sp_uat5_{self._testMethodName[-30:]}"
		frappe.db.savepoint(self._sp)

		self.company = get_operating_company()
		if not self.company:
			self.skipTest("Operating company is not configured on this site.")
		self.company_currency = frappe.get_cached_value("Company", self.company, "default_currency") or "TZS"
		self.raw_item = (
			"GLS-CLEAR-8MM-3201X2601"
			if frappe.db.exists("Item", "GLS-CLEAR-8MM-3201X2601")
			else frappe.db.get_value("Item", {"gf_glass_item_role": "Raw Sheet"}, "name")
		)
		if not self.raw_item:
			self.skipTest("No Raw Sheet Item available on this site.")
		self.val_account = frappe.db.get_value(
			"Account",
			{"company": self.company, "account_type": "Expenses Included In Valuation", "is_group": 0, "disabled": 0},
			"name",
		)
		if not self.val_account:
			self.skipTest("No active Expenses Included In Valuation account on operating company.")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point=self._sp)
		frappe.clear_document_cache("Glass Factory Settings", "Glass Factory Settings")
		super().tearDown()

	def _ensure_customer(self) -> str:
		if not frappe.db.exists("Customer", self.CUSTOMER):
			c = frappe.new_doc("Customer")
			c.customer_name = self.CUSTOMER
			c.customer_group = frappe.db.get_value("Customer Group", {"is_group": 0}, "name") or "All Customer Groups"
			c.territory = frappe.db.get_value("Territory", {"is_group": 0}, "name") or "All Territories"
			c.insert(ignore_permissions=True)
		return self.CUSTOMER

	def _ensure_price_list(self, name: str, currency: str, *, buying: int = 0, selling: int = 0) -> str:
		if not frappe.db.exists("Price List", name):
			pl = frappe.new_doc("Price List")
			pl.price_list_name = name
			pl.currency = currency
			pl.buying = buying
			pl.selling = selling
			pl.enabled = 1
			pl.insert(ignore_permissions=True)
		return name

	def _ensure_item_price(self, item_code: str, price_list: str, currency: str, uom: str, rate: float, *, buying: int = 0, selling: int = 0):
		existing = frappe.db.get_value(
			"Item Price",
			{"item_code": item_code, "price_list": price_list, "currency": currency, "uom": uom},
			"name",
		)
		if existing:
			frappe.db.set_value("Item Price", existing, "price_list_rate", rate, update_modified=False)
			return existing
		ip = frappe.new_doc("Item Price")
		ip.item_code = item_code
		ip.price_list = price_list
		ip.currency = currency
		ip.uom = uom
		ip.buying = buying
		ip.selling = selling
		ip.price_list_rate = rate
		ip.insert(ignore_permissions=True)
		return ip.name

	def _ensure_batch(self, item_code: str, batch_id: str) -> str:
		if not frappe.db.exists("Batch", batch_id):
			b = frappe.new_doc("Batch")
			b.batch_id = batch_id
			b.item = item_code
			b.insert(ignore_permissions=True)
		return batch_id

	def _configure_tzs_test_settings(self, *, capitalize: int, op_specs: list[tuple]):
		from glass_factory.glass_factory.settings_validation import get_area_uom

		area_uom = get_area_uom()
		self._ensure_price_list(self.BUY_PL_TZS, "TZS", buying=1)
		self._ensure_price_list(self.SELL_PL_TZS, "TZS", selling=1)
		self._ensure_item_price(self.raw_item, self.BUY_PL_TZS, "TZS", "Nos", 83258.01, buying=1)
		self._ensure_item_price(self.raw_item, self.SELL_PL_TZS, "TZS", area_uom, 15000.0, selling=1)

		settings = frappe.get_single("Glass Factory Settings")
		settings.default_buying_price_list = self.BUY_PL_TZS
		settings.default_selling_price_list = self.SELL_PL_TZS
		settings.capitalize_processing_costs = 1 if capitalize else 0
		settings.processing_cost_expense_account = self.val_account

		cpls = [r for r in (settings.get("currency_price_lists") or []) if r.currency != "TZS"]
		cpls.append(
			{
				"currency": "TZS",
				"buying_price_list": self.BUY_PL_TZS,
				"selling_price_list": self.SELL_PL_TZS,
				"enabled": 1,
			}
		)
		settings.set("currency_price_lists", cpls)

		rates = [r for r in (settings.get("operation_rates") or []) if r.currency != "TZS"]
		for op, basis, sell_rate, cost_rate, cost_set, enabled in op_specs:
			rates.append(
				{
					"operation": op,
					"currency": "TZS",
					"pricing_basis": basis,
					"rate": sell_rate,
					"cost_rate": cost_rate,
					"cost_rate_set": cost_set,
					"enabled": enabled,
				}
			)
		settings.set("operation_rates", rates)
		settings.save(ignore_permissions=True)
		frappe.clear_document_cache("Glass Factory Settings", "Glass Factory Settings")
		return settings

	def _run_two_piece_flow(self, *, prefix: str, sell_price_list: str, raw_batch_id: str, settings, deliver_and_invoice: bool = True):
		from erpnext.selling.doctype.quotation.quotation import make_sales_order
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
		from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice

		customer = self._ensure_customer()
		raw_batch = self._ensure_batch(self.raw_item, raw_batch_id)

		mr = frappe.new_doc("Stock Entry")
		mr.stock_entry_type = "Material Receipt"
		mr.purpose = "Material Receipt"
		mr.company = self.company
		mr.posting_date = today()
		mr.append(
			"items",
			{
				"item_code": self.raw_item,
				"t_warehouse": settings.raw_warehouse,
				"qty": 1,
				"basic_rate": 83258.01,
				"batch_no": raw_batch,
				"use_serial_batch_fields": 1,
			},
		)
		mr.insert(ignore_permissions=True)
		mr.submit()

		spec = frappe.new_doc("Glass Product Specification")
		spec.company = self.company
		spec.customer = customer
		spec.currency = "TZS"
		spec.price_list = sell_price_list
		spec.raw_sheet_item = self.raw_item
		spec.length_mm = 1200
		spec.width_mm = 800
		spec.qty = 2
		spec.polish = 1
		spec.hole_count = 2
		spec.temper = 1
		spec.insert(ignore_permissions=True)
		spec.refresh_pricing()
		spec.reload()
		spec.generate_items()
		spec.reload()
		spec.submit()
		spec.reload()

		q_res = add_spec_to_transaction(
			spec.name,
			"Quotation",
			target_header={
				"quotation_to": "Customer",
				"party_name": customer,
				"company": self.company,
				"currency": "TZS",
				"selling_price_list": sell_price_list,
			},
			existing_items=[],
		)
		qtn = frappe.get_doc("Quotation", q_res["name"])
		qtn.submit()

		so = frappe.get_doc(make_sales_order(qtn.name))
		so.delivery_date = today()
		so.insert(ignore_permissions=True)
		so.submit()

		cj = make_cutting_job(so.name)
		cj.source_sheets[0].batch_no = raw_batch
		cj.source_sheets[0].qty_consumed = 1
		cj.source_sheets[0].remnant_length_mm = 3201
		cj.source_sheets[0].remnant_width_mm = 1801
		cj.source_sheets[0].remnant_qty = 1
		cj.source_sheets[0].scrap_qty = 0.640800
		cj.save(ignore_permissions=True)
		cj.submit()

		r1_name = cj.create_repack_stock_entry()["stock_entry"]
		cj.submit_repack_stock_entry()
		r1 = frappe.get_doc("Stock Entry", r1_name)

		gpj = frappe.get_doc("Glass Processing Job", cj.start_processing()["processing_job"])
		for op in gpj.operations:
			op.status = "Completed"
		gpj.save(ignore_permissions=True)
		gpj.submit()

		r2_name = gpj.create_repack_stock_entry()["stock_entry"]
		gpj.submit_repack_stock_entry()
		r2 = frappe.get_doc("Stock Entry", r2_name)

		dn = si = None
		fin_batch = next((r.batch_no for r in r2.items if r.t_warehouse and r.get("gf_source_item_role") == "Final"), None)
		if deliver_and_invoice:
			dn = frappe.get_doc(make_delivery_note(so.name))
			dn.posting_date = today()
			dn.items[0].warehouse = settings.final_goods_warehouse
			dn.items[0].batch_no = fin_batch
			dn.items[0].use_serial_batch_fields = 1
			dn.insert(ignore_permissions=True)
			dn.submit()

			si = frappe.get_doc(make_sales_invoice(dn.name))
			si.posting_date = today()
			si.insert(ignore_permissions=True)
			si.submit()

		vouchers = [
			("Stock Entry", mr.name),
			("Stock Entry", r1.name),
			("Stock Entry", r2.name),
		]
		if dn:
			vouchers.append(("Delivery Note", dn.name))
		if si:
			vouchers.append(("Sales Invoice", si.name))

		batches = list({r.batch_no for se in (mr, r1, r2) for r in se.items if r.get("batch_no")})
		cut_row = next(r for r in r1.items if r.t_warehouse and r.get("gf_source_item_role") == "Cut WIP")
		rem_row = next((r for r in r1.items if r.t_warehouse and r.get("gf_source_item_role") == "Remnant"), None)
		scrap_row = next((r for r in r1.items if r.t_warehouse and r.get("gf_source_item_role") == "Scrap"), None)
		fin_row = next(r for r in r2.items if r.t_warehouse and r.get("gf_source_item_role") == "Final")

		r1_cut_sle_val = flt(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_type": "Stock Entry", "voucher_no": r1.name, "item_code": cut_row.item_code, "is_cancelled": 0},
				"stock_value_difference",
			),
			2,
		)
		r2_fin_sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Stock Entry", "voucher_no": r2.name, "item_code": fin_row.item_code, "is_cancelled": 0},
			["stock_value_difference", "valuation_rate"],
			as_dict=True,
		)
		r2_gl = {
			r.account: flt(r.debit - r.credit, 2)
			for r in frappe.db.sql(
				"SELECT account, SUM(debit) AS debit, SUM(credit) AS credit "
				"FROM `tabGL Entry` WHERE voucher_type='Stock Entry' AND voucher_no=%s AND is_cancelled=0 GROUP BY account",
				(r2.name,),
				as_dict=True,
			)
		}
		dn_gl = {}
		if dn:
			dn_gl = {
				r.account: flt(r.debit - r.credit, 2)
				for r in frappe.db.sql(
					"SELECT account, SUM(debit) AS debit, SUM(credit) AS credit "
					"FROM `tabGL Entry` WHERE voucher_type='Delivery Note' AND voucher_no=%s AND is_cancelled=0 GROUP BY account",
					(dn.name,),
					as_dict=True,
				)
			}

		evidence = {
			"prefix": prefix,
			"spec_processing_cost_per_piece": flt(spec.processing_cost_per_piece, 2),
			"wip_val": r1_cut_sle_val,
			"remnant_val": flt(rem_row.basic_amount, 2) if rem_row else 0.0,
			"scrap_qty": flt(scrap_row.qty, 6) if scrap_row else 0.0,
			"scrap_val": flt(scrap_row.basic_amount, 2) if scrap_row else 0.0,
			"r2_additional_costs": [
				{
					"expense_account": c.expense_account,
					"amount": flt(c.amount, 2),
					"base_amount": flt(c.base_amount, 2),
					"account_currency": c.account_currency,
				}
				for c in (r2.get("additional_costs") or [])
			],
			"fin_sle_val": flt(r2_fin_sle.stock_value_difference, 2) if r2_fin_sle else 0.0,
			"fin_unit_rate": flt(r2_fin_sle.valuation_rate, 4) if r2_fin_sle else 0.0,
			"r2_gl": r2_gl,
			"dn_gl": dn_gl,
			"si_grand_total": flt(si.grand_total, 2) if si else 0.0,
		}

		# Reverse-cancel all UAT5 vouchers in strict dependency order
		if si:
			si.reload()
			si.cancel()
		if dn:
			dn.reload()
			dn.cancel()
		r2.reload()
		r2.cancel()
		gpj.reload()
		gpj.cancel()
		r1.reload()
		r1.cancel()
		cj.reload()
		cj.cancel()
		so.reload()
		so.cancel()
		qtn.reload()
		qtn.cancel()
		mr.reload()
		mr.cancel()

		# Assert zero active GL, SLE, batch qty, and AR for this UAT5 run
		active_gl = 0
		active_sle = 0
		for vtype, vno in vouchers:
			active_gl += frappe.db.count("GL Entry", {"voucher_type": vtype, "voucher_no": vno, "is_cancelled": 0})
			active_sle += frappe.db.count("Stock Ledger Entry", {"voucher_type": vtype, "voucher_no": vno, "is_cancelled": 0})
		self.assertEqual(active_gl, 0, f"{prefix}: expected 0 active GL entries after cancel")
		self.assertEqual(active_sle, 0, f"{prefix}: expected 0 active SLE entries after cancel")
		for bno in batches:
			bqty = flt(
				frappe.db.sql(
					"SELECT COALESCE(SUM(actual_qty), 0) FROM `tabStock Ledger Entry` "
					"WHERE batch_no=%s AND is_cancelled=0",
					(bno,),
				)[0][0],
				6,
			)
			self.assertEqual(bqty, 0.0, f"{prefix}: batch {bno} not zeroed after cancel")
		if si:
			ar_net = flt(
				frappe.db.sql(
					"SELECT COALESCE(SUM(debit - credit), 0) FROM `tabGL Entry` "
					"WHERE party_type='Customer' AND party=%s AND is_cancelled=0",
					(customer,),
				)[0][0],
				2,
			)
			self.assertEqual(ar_net, 0.0, f"{prefix}: expected 0 AR net for {customer} after cancel")

		return evidence

	def test_uat5_tzs_two_piece_capitalization_off_and_on_reconciliation(self):
		op_specs = [
			("Polish", "Per Edge Meter", 1000.0, 500.0, 1, 1),
			("Hole", "Per Unit", 2000.0, 1000.0, 1, 1),
			("Temper", "Per Square Meter", 5000.0, 2500.0, 1, 1),
		]
		# Independent calculation for 2 pcs of 1200x800 (edge=4.0m, area=0.96m2, holes=2)
		expected_per_piece = flt(500.0 * 4.0 + 1000.0 * 2 + 2500.0 * 0.96, 2)
		expected_two_pcs = flt(expected_per_piece * 2, 2)
		self.assertEqual(expected_per_piece, 6400.0)
		self.assertEqual(expected_two_pcs, 12800.0)

		inv_acct = frappe.db.get_value("Company", self.company, "default_inventory_account")
		cogs_acct = frappe.db.get_value("Company", self.company, "default_expense_account")

		# Mode A: Capitalization OFF
		frappe.db.savepoint("sp_uat5_mode_off")
		try:
			settings_off = self._configure_tzs_test_settings(capitalize=0, op_specs=op_specs)
			ev_off = self._run_two_piece_flow(
				prefix="UAT5-OFF",
				sell_price_list=self.SELL_PL_TZS,
				raw_batch_id="UAT5-OFF-RAW-01",
				settings=settings_off,
			)
		finally:
			frappe.db.rollback(save_point="sp_uat5_mode_off")
			frappe.clear_document_cache("Glass Factory Settings", "Glass Factory Settings")

		self.assertEqual(ev_off["spec_processing_cost_per_piece"], expected_per_piece)
		self.assertEqual(ev_off["r2_additional_costs"], [])
		self.assertAlmostEqual(ev_off["fin_sle_val"], ev_off["wip_val"], places=2)
		self.assertEqual(flt(ev_off["r2_gl"].get(self.val_account, 0.0), 2), 0.0)
		self.assertAlmostEqual(flt(ev_off["dn_gl"].get(cogs_acct, 0.0), 2), ev_off["wip_val"], places=2)

		# Mode B: Capitalization ON
		frappe.db.savepoint("sp_uat5_mode_on")
		try:
			settings_on = self._configure_tzs_test_settings(capitalize=1, op_specs=op_specs)
			ev_on = self._run_two_piece_flow(
				prefix="UAT5-ON",
				sell_price_list=self.SELL_PL_TZS,
				raw_batch_id="UAT5-ON-RAW-01",
				settings=settings_on,
			)
		finally:
			frappe.db.rollback(save_point="sp_uat5_mode_on")
			frappe.clear_document_cache("Glass Factory Settings", "Glass Factory Settings")

		self.assertEqual(ev_on["spec_processing_cost_per_piece"], expected_per_piece)
		self.assertEqual(len(ev_on["r2_additional_costs"]), 1)
		add_row = ev_on["r2_additional_costs"][0]
		self.assertEqual(add_row["expense_account"], self.val_account)
		self.assertAlmostEqual(add_row["amount"], expected_two_pcs, places=2)
		self.assertAlmostEqual(add_row["base_amount"], expected_two_pcs, places=2)
		final_wh_acct = frappe.db.get_value("Warehouse", settings_on.final_goods_warehouse, "account") or inv_acct
		cut_wip_wh_acct = frappe.db.get_value("Warehouse", settings_on.cut_wip_warehouse, "account") or inv_acct
		if final_wh_acct != cut_wip_wh_acct:
			net_inv_delta = flt(ev_on["r2_gl"].get(final_wh_acct, 0.0) + ev_on["r2_gl"].get(cut_wip_wh_acct, 0.0), 2)
		else:
			net_inv_delta = flt(ev_on["r2_gl"].get(inv_acct, 0.0), 2)
		self.assertAlmostEqual(net_inv_delta, expected_two_pcs, places=2)
		self.assertAlmostEqual(flt(ev_on["r2_gl"].get(self.val_account, 0.0), 2), -expected_two_pcs, places=2)
		self.assertAlmostEqual(ev_on["fin_sle_val"], flt(ev_on["wip_val"] + expected_two_pcs, 2), places=2)
		self.assertAlmostEqual(ev_on["fin_unit_rate"], flt((ev_on["wip_val"] + expected_two_pcs) / 2, 4), places=4)
		self.assertAlmostEqual(flt(ev_on["dn_gl"].get(cogs_acct, 0.0), 2), flt(ev_on["wip_val"] + expected_two_pcs, 2), places=2)
		self.assertAlmostEqual(ev_on["si_grand_total"], ev_off["si_grand_total"], places=2)

	def test_uat5_live_deployed_settings_tzs_job_and_zero_vs_unset_policy(self):
		from glass_factory.glass_factory.processing_cost import missing_operation_cost_rates
		from glass_factory.glass_factory.stock_posting import build_processing_repack

		live_settings = frappe.get_single("Glass Factory Settings")
		if not live_settings.default_selling_price_list:
			self.skipTest("No default selling price list configured on live site.")

		mock_job = frappe._dict(
			name="GPJ-UAT5-LIVE-CHECK",
			operations=[
				frappe._dict(operation="POL"),
				frappe._dict(operation="HOL"),
				frappe._dict(operation="TMP"),
			],
		)
		# Missing USD rates must NOT affect a valid TZS job on EAGLE MANUFACTURING LIMITED.
		self.assertEqual(missing_operation_cost_rates(mock_job, self.company), [])

		# Compute expected addition directly from live Settings (read-only)
		live_map = {
			(r.operation, r.currency, r.pricing_basis): flt(r.cost_rate)
			for r in (live_settings.get("operation_rates") or [])
			if cint(r.enabled)
		}
		if cint(live_settings.get("capitalize_processing_costs")):
			expected_live_add = flt(
				(
					live_map.get(("Polish", self.company_currency, "Per Edge Meter"), 0.0) * 4.0
					+ live_map.get(("Hole", self.company_currency, "Per Unit"), 0.0) * 2
					+ live_map.get(("Temper", self.company_currency, "Per Square Meter"), 0.0) * 0.96
				)
				* 2,
				2,
			)
		else:
			expected_live_add = 0.0

		ev_live = self._run_two_piece_flow(
			prefix="UAT5-LIVE",
			sell_price_list=live_settings.default_selling_price_list,
			raw_batch_id="UAT5-LIVE-RAW-01",
			settings=live_settings,
			deliver_and_invoice=False,
		)
		actual_live_add = flt(sum(r["amount"] for r in ev_live["r2_additional_costs"]), 2)
		self.assertAlmostEqual(actual_live_add, expected_live_add, places=2)

		# Verify unset zero (cost_rate=0, cost_rate_set=0) blocks Repack #2,
		# while intentional zero (cost_rate=0, cost_rate_set=1) succeeds with 0 added.
		self._configure_tzs_test_settings(
			capitalize=1,
			op_specs=[
				("Polish", "Per Edge Meter", 1000.0, 500.0, 1, 1),
				("Special Hole", "Per Unit", 0.0, 0.0, 0, 1),
			],
		)
		shol_job = frappe._dict(
			name="GPJ-UAT5-SHOL",
			cutting_job="CJ-UAT5-SHOL",
			company=self.company,
			inputs=[
				frappe._dict(
					idx=1,
					cut_wip_item="GLS-CLEAR-8MM-1200X800-CUT",
					sales_order="SO-UAT5-SHOL",
					sales_order_item="SOI-UAT5-SHOL",
					length_mm=1200,
					width_mm=800,
					qty=1,
				)
			],
			outputs=[
				frappe._dict(
					idx=1,
					final_item="GLS-CLEAR-8MM-1200X800-POL-HOL02-TMP",
					sales_order="SO-UAT5-SHOL",
					sales_order_item="SOI-UAT5-SHOL",
					length_mm=1200,
					width_mm=800,
					qty=1,
				)
			],
			operations=[
				frappe._dict(idx=1, operation="POL", operation_label="Polish", status="Completed", qty=1, operation_count=1, sales_order_item="SOI-UAT5-SHOL"),
				frappe._dict(idx=2, operation="SHOL", operation_label="Special Hole", status="Completed", qty=1, operation_count=1, sales_order_item="SOI-UAT5-SHOL"),
			],
		)
		real_get_value = frappe.db.get_value

		def _fake_get_value(doctype, *args, **kwargs):
			if doctype == "Sales Order Item":
				return frappe._dict(item_code="GLS-CLEAR-8MM-1200X800-POL-HOL02-TMP", gf_final_item="GLS-CLEAR-8MM-1200X800-POL-HOL02-TMP")
			return real_get_value(doctype, *args, **kwargs)

		with patch("glass_factory.glass_factory.stock_posting.item_role", side_effect=lambda item: "Cut WIP" if "CUT" in item else "Final"), \
			patch("glass_factory.glass_factory.stock_posting._stock_uom", return_value="Nos"), \
			patch("glass_factory.glass_factory.stock_posting.ensure_output_batch", side_effect=lambda item, *a, **kw: "UAT5-CUT-SHOL" if "CUT" in item else "UAT5-FIN-SHOL"), \
			patch("glass_factory.glass_factory.stock_posting.batch_row_fields", side_effect=lambda item, b: {"batch_no": b, "use_serial_batch_fields": 1}), \
			patch("frappe.db.get_value", side_effect=_fake_get_value):
			with self.assertRaises(frappe.ValidationError) as ctx:
				build_processing_repack(shol_job)
			self.assertIn("Special Hole (Per Unit, TZS)", str(ctx.exception))

			# Flip Special Hole to intentional zero (cost_rate_set=1)
			self._configure_tzs_test_settings(
				capitalize=1,
				op_specs=[
					("Polish", "Per Edge Meter", 1000.0, 500.0, 1, 1),
					("Special Hole", "Per Unit", 0.0, 0.0, 1, 1),
				],
			)
			se = build_processing_repack(shol_job)
			self.assertEqual(len(se.additional_costs), 1)
			self.assertAlmostEqual(flt(se.additional_costs[0].amount), 2000.0, places=2)

	def test_uat5_usd_commercial_spec_complete_rates_and_missing_rate_policy(self):
		from glass_factory.glass_factory.settings_validation import get_area_uom
		from glass_factory.glass_factory.spec_pricing import collect_pricing_warnings

		if not frappe.db.exists("Currency", "USD") or not cint(frappe.db.get_value("Currency", "USD", "enabled")):
			self.skipTest("USD currency is not enabled on this site.")

		area_uom = get_area_uom()
		customer = self._ensure_customer()
		self._ensure_price_list(self.BUY_PL_USD, "USD", buying=1)
		self._ensure_price_list(self.SELL_PL_USD, "USD", selling=1)
		self._ensure_item_price(self.raw_item, self.BUY_PL_USD, "USD", "Nos", 35.0, buying=1)
		self._ensure_item_price(self.raw_item, self.SELL_PL_USD, "USD", area_uom, 6.0, selling=1)

		settings = frappe.get_single("Glass Factory Settings")
		cpls = [r for r in (settings.get("currency_price_lists") or []) if r.currency != "USD"]
		cpls.append(
			{
				"currency": "USD",
				"buying_price_list": self.BUY_PL_USD,
				"selling_price_list": self.SELL_PL_USD,
				"enabled": 1,
			}
		)
		settings.set("currency_price_lists", cpls)
		rates = [r for r in (settings.get("operation_rates") or []) if r.currency != "USD"]
		rates.extend(
			[
				{"operation": "Polish", "currency": "USD", "pricing_basis": "Per Edge Meter", "rate": 1.0, "cost_rate": 0.5, "cost_rate_set": 1, "enabled": 1},
				{"operation": "Hole", "currency": "USD", "pricing_basis": "Per Unit", "rate": 2.0, "cost_rate": 1.0, "cost_rate_set": 1, "enabled": 1},
				{"operation": "Temper", "currency": "USD", "pricing_basis": "Per Square Meter", "rate": 5.0, "cost_rate": 2.5, "cost_rate_set": 1, "enabled": 1},
				{"operation": "Bevel", "currency": "USD", "pricing_basis": "Per Edge Meter", "rate": 1.5, "cost_rate": 0.0, "cost_rate_set": 1, "enabled": 1},
			]
		)
		settings.set("operation_rates", rates)
		settings.save(ignore_permissions=True)
		frappe.clear_document_cache("Glass Factory Settings", "Glass Factory Settings")

		# Complete USD spec
		spec_ok = frappe.new_doc("Glass Product Specification")
		spec_ok.company = self.company
		spec_ok.customer = customer
		spec_ok.currency = "USD"
		spec_ok.price_list = self.SELL_PL_USD
		spec_ok.raw_sheet_item = self.raw_item
		spec_ok.length_mm = 1200
		spec_ok.width_mm = 800
		spec_ok.qty = 2
		spec_ok.polish = 1
		spec_ok.hole_count = 2
		spec_ok.temper = 1
		spec_ok.insert(ignore_permissions=True)
		spec_ok.refresh_pricing()
		spec_ok.reload()

		expected_usd_cost = flt(0.5 * 4.0 + 1.0 * 2 + 2.5 * 0.96, 2)
		expected_usd_sell_ops = flt(1.0 * 4.0 + 2.0 * 2 + 5.0 * 0.96, 2)
		self.assertEqual(expected_usd_cost, 6.40)
		self.assertAlmostEqual(flt(spec_ok.processing_cost_per_piece), expected_usd_cost, places=2)
		self.assertAlmostEqual(flt(spec_ok.processing_amount_per_piece), expected_usd_sell_ops, places=2)

		# Intentional zero cost on Bevel USD must NOT emit missing-cost warning
		spec_bev = frappe.new_doc("Glass Product Specification")
		spec_bev.company = self.company
		spec_bev.customer = customer
		spec_bev.currency = "USD"
		spec_bev.price_list = self.SELL_PL_USD
		spec_bev.raw_sheet_item = self.raw_item
		spec_bev.length_mm = 1200
		spec_bev.width_mm = 800
		spec_bev.qty = 1
		spec_bev.bevel = 1
		spec_bev.insert(ignore_permissions=True)
		spec_bev.refresh_pricing()
		spec_bev.reload()
		warnings = collect_pricing_warnings(spec_bev)
		self.assertFalse(any("Bevel" in w for w in warnings), f"Intentional zero should not warn: {warnings}")

		# Missing USD rate (Sandblast) must raise ValidationError (no silent mispricing)
		spec_miss = frappe.new_doc("Glass Product Specification")
		spec_miss.company = self.company
		spec_miss.customer = customer
		spec_miss.currency = "USD"
		spec_miss.price_list = self.SELL_PL_USD
		spec_miss.raw_sheet_item = self.raw_item
		spec_miss.length_mm = 1200
		spec_miss.width_mm = 800
		spec_miss.qty = 1
		spec_miss.sandblast = 1
		spec_miss.insert(ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError) as ctx:
			spec_miss.refresh_pricing()
		self.assertIn("Missing operation rate", str(ctx.exception))
		self.assertIn("Sandblast", str(ctx.exception))

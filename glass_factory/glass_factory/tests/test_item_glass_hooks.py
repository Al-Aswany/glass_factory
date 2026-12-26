import math
import unittest

import frappe
from frappe.utils import cint, flt

from glass_factory.glass_factory.item_glass_hooks import sync_glass_item_from_code, validate_glass_item
from glass_factory.glass_factory.item_resolver import ensure_raw_sheet_item


class TestItemGlassHooks(unittest.TestCase):
	def test_sync_fills_readonly_fields_and_sheet_area_from_item_code(self):
		doc = frappe._dict(
			doctype="Item",
			item_code="GLS-CLEAR-8MM-3210X2250",
			gf_glass_item_role="Raw Sheet",
		)
		sync_glass_item_from_code(doc)
		self.assertEqual(doc.gf_base_glass_type, "CLEAR")
		self.assertEqual(doc.gf_thickness_mm, 8)
		self.assertEqual(doc.gf_length_mm, 3210)
		self.assertEqual(doc.gf_width_mm, 2250)
		self.assertAlmostEqual(flt(doc.gf_sheet_area_m2), 7.2225, places=6)

	def test_sync_clears_fields_when_code_does_not_match(self):
		doc = frappe._dict(
			doctype="Item",
			item_code="RANDOM-ITEM",
			gf_glass_item_role="",
		)
		sync_glass_item_from_code(doc)
		self.assertEqual(doc.gf_base_glass_type, "")
		self.assertEqual(doc.gf_thickness_mm, 0)
		self.assertEqual(doc.gf_length_mm, 0)
		self.assertEqual(doc.gf_width_mm, 0)
		self.assertEqual(doc.gf_sheet_area_m2, 0)

	def test_validate_blocks_glass_role_with_invalid_code(self):
		doc = frappe._dict(
			doctype="Item",
			item_code="RANDOM-ITEM",
			gf_glass_item_role="Raw Sheet",
		)
		with self.assertRaises(frappe.ValidationError):
			validate_glass_item(doc)

	def test_validate_enforces_batch_and_sheet_area_for_new_raw_sheet(self):
		doc = frappe.new_doc("Item")
		doc.item_code = "GLS-CLEAR-8MM-3210X2250"
		doc.gf_glass_item_role = "Raw Sheet"
		doc.stock_uom = "Nos"
		doc.has_batch_no = 0
		doc.has_serial_no = 1
		validate_glass_item(doc)
		self.assertAlmostEqual(flt(doc.gf_sheet_area_m2), 7.2225, places=6)
		self.assertEqual(cint(doc.has_batch_no), 1)
		self.assertEqual(cint(doc.has_serial_no), 0)
		self.assertTrue(any(r.uom == "Square Meter" for r in doc.uoms))

	def test_batch_behavior_across_all_roles_and_standard_items(self):
		# All 4 batch-tracked roles get has_batch_no=1, has_serial_no=0 on new items
		for role, code in (
			("Raw Sheet", "GLS-CLEAR-8MM-3210X2250"),
			("Cut WIP", "GLS-CLEAR-8MM-1200X800-CUT"),
			("Final", "GLS-CLEAR-8MM-1200X800-POL"),
			("Remnant", "GLS-CLEAR-8MM-2000X1000-REM"),
		):
			doc = frappe.new_doc("Item")
			doc.item_code = code
			doc.gf_glass_item_role = role
			doc.stock_uom = "Nos"
			doc.has_batch_no = 0
			doc.has_serial_no = 0
			validate_glass_item(doc)
			self.assertEqual(cint(doc.has_batch_no), 1, f"{role} should enable batch tracking")
			self.assertEqual(cint(doc.has_serial_no), 0, f"{role} should disable serial tracking")
			self.assertGreater(flt(doc.gf_sheet_area_m2), 0)

		# Scrap stays non-batched
		scrap = frappe.new_doc("Item")
		scrap.item_code = "Glass Scrap Test"
		scrap.gf_glass_item_role = "Scrap"
		scrap.stock_uom = "Square Meter"
		scrap.has_batch_no = 0
		validate_glass_item(scrap)
		self.assertEqual(cint(scrap.has_batch_no), 0)

		# Ordinary non-glass item is untouched
		ordinary = frappe.new_doc("Item")
		ordinary.item_code = "ORDINARY-SILICONE-01"
		ordinary.stock_uom = "Nos"
		ordinary.has_batch_no = 0
		ordinary.has_serial_no = 0
		validate_glass_item(ordinary)
		self.assertEqual(cint(ordinary.has_batch_no), 0)
		self.assertFalse(ordinary.get("gf_glass_item_role"))
		self.assertEqual(flt(ordinary.get("gf_sheet_area_m2")), 0)

	def test_existing_item_batch_flag_not_forcibly_flipped(self):
		doc = frappe.new_doc("Item")
		doc.item_code = "GLS-CLEAR-8MM-3210X2250"
		doc.gf_glass_item_role = "Raw Sheet"
		doc.stock_uom = "Nos"
		doc.has_batch_no = 0
		doc.flags.in_insert = False
		# Simulate an already-saved item (is_new() == False)
		doc.is_new = lambda: False
		validate_glass_item(doc)
		self.assertEqual(cint(doc.has_batch_no), 0)
		self.assertAlmostEqual(flt(doc.gf_sheet_area_m2), 7.2225, places=6)

	def test_programmatic_and_ui_raw_sheet_creation_consistency(self):
		frappe.db.savepoint("test_raw_item_consistency")
		try:
			prog_code = ensure_raw_sheet_item("CLEAR", 10, 3210, 2250)
			prog_item = frappe.get_doc("Item", prog_code)
			self.assertAlmostEqual(flt(prog_item.gf_sheet_area_m2), 7.2225, places=6)
			self.assertEqual(cint(prog_item.has_batch_no), 1)
			self.assertEqual(cint(prog_item.has_serial_no), 0)

			ui_item = frappe.new_doc("Item")
			ui_item.item_code = "GLS-CLEAR-12MM-3210X2250"
			ui_item.item_name = "Clear Glass 12mm"
			ui_item.item_group = "Glass Raw"
			ui_item.stock_uom = "Nos"
			ui_item.is_stock_item = 1
			ui_item.gf_glass_item_role = "Raw Sheet"
			ui_item.insert(ignore_permissions=True)
			ui_item.reload()

			self.assertAlmostEqual(flt(ui_item.gf_sheet_area_m2), 7.2225, places=6)
			self.assertEqual(cint(ui_item.has_batch_no), 1)
			self.assertEqual(cint(ui_item.has_serial_no), 0)
			area_uoms = [r for r in ui_item.uoms if r.uom == "Square Meter"]
			self.assertEqual(len(area_uoms), 1)
			self.assertAlmostEqual(flt(area_uoms[0].conversion_factor), flt(1 / 7.2225, 9), places=6)
		finally:
			frappe.db.rollback(save_point="test_raw_item_consistency")

	def test_ensure_raw_sheet_item_rejects_invalid_dimensions_and_types(self):
		invalid_cases = [
			("CLEAR", None, 3210, 2250),
			("CLEAR", 0, 3210, 2250),
			("CLEAR", -8, 3210, 2250),
			("CLEAR", 8, None, 2250),
			("CLEAR", 8, 3210, None),
			("CLEAR", 8, 0, 2250),
			("CLEAR", 8, 3210, 0),
			("CLEAR", 8, -3210, 2250),
			("CLEAR", 8, 3210, -2250),
			("CLEAR", "abc", 3210, 2250),
			("CLEAR", 8, "wide", 2250),
			("CLEAR", True, 3210, 2250),
			("CLEAR", float("nan"), 3210, 2250),
			("CLEAR", float("inf"), 3210, 2250),
			("CLEAR", 8, float("-inf"), 2250),
			("CLEAR", 1e-9, 3210, 2250),
			("", 8, 3210, 2250),
			("INVALIDTYPE999", 8, 3210, 2250),
		]
		for glass_type, thk, length, width in invalid_cases:
			with self.subTest(args=(glass_type, thk, length, width)):
				with self.assertRaises(frappe.ValidationError):
					ensure_raw_sheet_item(glass_type, thk, length, width)

	def test_ensure_raw_sheet_item_preserves_decimal_thickness(self):
		frappe.db.savepoint("test_decimal_thickness")
		try:
			code = ensure_raw_sheet_item("CLEAR", 6.38, 3210, 2250)
			self.assertEqual(code, "GLS-CLEAR-6.38MM-3210X2250")
			item = frappe.get_doc("Item", code)
			self.assertAlmostEqual(flt(item.gf_thickness_mm), 6.38, places=4)
			self.assertAlmostEqual(flt(item.gf_sheet_area_m2), 7.2225, places=6)
		finally:
			frappe.db.rollback(save_point="test_decimal_thickness")

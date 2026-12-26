"""Database persistence integration tests for Milestone 2B schema additions:
- schema_migrated_raw_sheet_defaults_db_persistence
- schema_migrated_currency_price_lists_db_persistence

These tests use NO in-memory mapping patches. They persist settings through standard
Frappe APIs, clear caches, reload from MariaDB, and verify end-to-end raw sheet generation
and TZS/USD pricing resolution against real migrated tables.

On an unmigrated site (where DDL has not been run), tests explicitly report BLOCKED
rather than passing or mutating schema.
"""
from __future__ import annotations

import unittest

import frappe
from frappe.utils import cint, flt

from glass_factory.glass_factory.item_resolver import ensure_item_uom_conversion, ensure_raw_sheet_item
from glass_factory.glass_factory.price_lists import resolve_buying_price_list, resolve_selling_price_list
from glass_factory.glass_factory.settings_validation import get_operating_company, require_area_uom


def _schema_is_migrated() -> tuple[bool, list[str]]:
	missing: list[str] = []
	if not frappe.db.exists("DocType", "Glass Currency Price List"):
		missing.append("DocType Glass Currency Price List")
	meta = frappe.get_meta("Glass Factory Settings")
	for fn in (
		"default_sheet_length_mm",
		"default_sheet_width_mm",
		"default_sheet_area_m2",
		"currency_price_lists",
	):
		if not meta.has_field(fn):
			missing.append(f"Glass Factory Settings.{fn}")
	return (len(missing) == 0), missing


class TestMilestone2BDatabasePersistence(unittest.TestCase):
	"""Section 10: Real-DB persistence tests requiring a migrated isolated site."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		migrated, missing = _schema_is_migrated()
		if not migrated:
			raise unittest.SkipTest(
				"BLOCKED: Schema migration required on dedicated isolated site "
				f"(missing: {', '.join(missing)}). Run bench --site <isolated-site> migrate first."
			)

	def _ensure_pl(self, name: str, currency: str, *, buying: int = 0, selling: int = 0) -> str:
		if frappe.db.exists("Price List", name):
			return name
		return frappe.get_doc(
			{
				"doctype": "Price List",
				"price_list_name": name,
				"currency": currency,
				"buying": buying,
				"selling": selling,
				"enabled": 1,
			}
		).insert().name

	def test_schema_migrated_raw_sheet_defaults_and_currency_price_lists_db_persistence(self):
		"""Execute all 12 Section 10 persistence verifications without in-memory patches."""
		frappe.db.savepoint("test_m2b_db_persistence")
		try:
			for curr in ("TZS", "USD"):
				if frappe.db.exists("Currency", curr) and not cint(frappe.db.get_value("Currency", curr, "enabled")):
					c = frappe.get_doc("Currency", curr)
					c.enabled = 1
					c.save()

			buy_tzs = self._ensure_pl("M2B-PERSIST-BUY-TZS", "TZS", buying=1)
			sell_tzs = self._ensure_pl("M2B-PERSIST-SELL-TZS", "TZS", selling=1)
			buy_usd = self._ensure_pl("M2B-PERSIST-BUY-USD", "USD", buying=1)
			sell_usd = self._ensure_pl("M2B-PERSIST-SELL-USD", "USD", selling=1)
			# Extra USD buying PL proves persisted mapping wins over ambiguity!
			self._ensure_pl("M2B-PERSIST-BUY-USD-ALT", "USD", buying=1)

			# 1–3. Save Glass Factory Settings through standard Frappe APIs
			settings = frappe.get_single("Glass Factory Settings")
			settings.default_sheet_length_mm = 3210
			settings.default_sheet_width_mm = 2250
			settings.default_buying_price_list = buy_tzs
			settings.default_selling_price_list = sell_tzs
			settings.set(
				"currency_price_lists",
				[
					{"currency": "TZS", "buying_price_list": buy_tzs, "selling_price_list": sell_tzs, "enabled": 1},
					{"currency": "USD", "buying_price_list": buy_usd, "selling_price_list": sell_usd, "enabled": 1},
				],
			)
			for op, curr, rate, cost in (("Polish", "TZS", 5000.0, 2000.0), ("Polish", "USD", 2.50, 0.80)):
				found = False
				for row in settings.get("operation_rates") or []:
					if row.operation == op and row.currency == curr and row.pricing_basis == "Per Edge Meter":
						row.rate = rate
						row.cost_rate = cost
						row.cost_rate_set = 1
						row.enabled = 1
						found = True
				if not found:
					settings.append(
						"operation_rates",
						{
							"operation": op,
							"currency": curr,
							"pricing_basis": "Per Edge Meter",
							"rate": rate,
							"cost_rate": cost,
							"cost_rate_set": 1,
							"enabled": 1,
						},
					)
			settings.save()

			# 4–6. Clear caches, reload fresh document, verify persisted values
			frappe.clear_cache(doctype="Glass Factory Settings")
			reloaded = frappe.get_single("Glass Factory Settings")
			self.assertEqual(flt(reloaded.default_sheet_length_mm), 3210.0)
			self.assertEqual(flt(reloaded.default_sheet_width_mm), 2250.0)
			self.assertAlmostEqual(flt(reloaded.default_sheet_area_m2, 6), 7.2225, places=6)
			self.assertEqual(len(reloaded.currency_price_lists), 2)

			# 7. Generate raw sheet using ONLY glass type and thickness (no explicit dims!)
			raw_3210 = ensure_raw_sheet_item("CLEAR", 8)
			self.assertEqual(raw_3210, "GLS-CLEAR-8MM-3210X2250")
			raw_doc = frappe.get_doc("Item", raw_3210)
			self.assertAlmostEqual(flt(raw_doc.gf_sheet_area_m2, 6), 7.2225, places=4)

			# 8. Resolve TZS and USD pricing through persisted DB mappings (zero patches!)
			self.assertEqual(resolve_buying_price_list("TZS"), buy_tzs)
			self.assertEqual(resolve_selling_price_list("TZS"), sell_tzs)
			self.assertEqual(resolve_buying_price_list("USD"), buy_usd)
			self.assertEqual(resolve_selling_price_list("USD"), sell_usd)

			area_uom = require_area_uom()
			ensure_item_uom_conversion(raw_3210, area_uom, flt(1 / 7.2225, 9))
			for pl, curr, uom, buying, selling, rate in (
				(buy_tzs, "TZS", "Nos", 1, 0, 361125.0),
				(sell_tzs, "TZS", area_uom, 0, 1, 80000.0),
				(buy_usd, "USD", "Nos", 1, 0, 144.45),
				(sell_usd, "USD", area_uom, 0, 1, 35.0),
			):
				frappe.get_doc(
					{
						"doctype": "Item Price",
						"item_code": raw_3210,
						"price_list": pl,
						"currency": curr,
						"uom": uom,
						"buying": buying,
						"selling": selling,
						"price_list_rate": rate,
					}
				).insert()

			company = get_operating_company()
			customer = frappe.db.get_value("Customer", {}, "name") or frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": "M2B-PERSIST-CUST",
					"customer_type": "Company",
					"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name") or "Commercial",
					"territory": frappe.db.get_value("Territory", {"is_group": 0}, "name") or "All Territories",
				}
			).insert().name

			spec_usd = frappe.get_doc(
				{
					"doctype": "Glass Product Specification",
					"company": company,
					"customer": customer,
					"currency": "USD",
					"raw_sheet_item": raw_3210,
					"length_mm": 1200,
					"width_mm": 800,
					"qty": 1,
					"polish": 1,
				}
			).insert()
			spec_usd.refresh_pricing()
			spec_usd.reload()
			self.assertEqual(spec_usd.price_list, sell_usd)
			self.assertAlmostEqual(flt(spec_usd.raw_sheet_rate_per_piece, 2), 144.45, places=2)
			self.assertAlmostEqual(flt(spec_usd.estimated_cost_per_piece, 2), 22.40, places=2)
			self.assertAlmostEqual(flt(spec_usd.calculated_amount_per_piece, 2), 43.60, places=2)
			self.assertAlmostEqual(flt(spec_usd.gross_profit_percent, 2), 48.62, places=2)
			spec_usd.generate_items()
			spec_usd.reload()
			spec_usd.submit()
			spec_usd.reload()

			# 9. Verify duplicate enabled currency mapping rejection on settings save
			dup_settings = frappe.get_single("Glass Factory Settings")
			dup_settings.append(
				"currency_price_lists",
				{"currency": "USD", "buying_price_list": buy_usd, "selling_price_list": sell_usd, "enabled": 1},
			)
			with self.assertRaises(frappe.ValidationError):
				dup_settings.save()

			# 10–12. Update configured dimensions -> existing raw item & submitted GPS unchanged; new item uses new dims
			upd_settings = frappe.get_single("Glass Factory Settings")
			upd_settings.default_sheet_length_mm = 3660
			upd_settings.default_sheet_width_mm = 2440
			upd_settings.save()
			frappe.clear_cache(doctype="Glass Factory Settings")

			raw_3210_after = frappe.get_doc("Item", raw_3210)
			self.assertEqual(flt(raw_3210_after.gf_length_mm), 3210.0)
			self.assertEqual(flt(raw_3210_after.gf_width_mm), 2250.0)

			raw_3660 = ensure_raw_sheet_item("CLEAR", 8)
			self.assertEqual(raw_3660, "GLS-CLEAR-8MM-3660X2440")

			spec_usd.reload()
			self.assertAlmostEqual(flt(spec_usd.raw_sheet_rate_per_piece, 2), 144.45, places=2)
			self.assertAlmostEqual(flt(spec_usd.calculated_amount_per_piece, 2), 43.60, places=2)
		finally:
			frappe.db.rollback(save_point="test_m2b_db_persistence")
			frappe.clear_cache(doctype="Glass Factory Settings")

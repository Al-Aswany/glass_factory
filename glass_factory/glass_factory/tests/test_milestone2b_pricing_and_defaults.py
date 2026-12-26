"""Regression and integration tests for Milestone 2B:
- Centralized Raw Glass Sheet Defaults (settings validation, resolution, item generation)
- Deterministic Multi-Currency Price List Configuration & Resolution
- Strict Item Price Lookup (UOM, dates, price-list scoping, no silent cross-list fallback)
- Glass Product Specification Pricing Refresh, Currency Switching (TZS <-> USD),
  Operation Rates, Stale Rate Prevention, Historical Preservation, and Cost Confidentiality.
"""
from __future__ import annotations

import json
import math
import os
import unittest
from unittest.mock import patch

import frappe
from frappe.utils import add_days, cint, flt, today

from glass_factory.glass_factory.item_resolver import (
	calculate_sheet_area_m2,
	ensure_item_uom_conversion,
	ensure_raw_sheet_item,
	get_raw_sheet_dialog_defaults,
	resolve_raw_sheet_dimensions,
)
from glass_factory.glass_factory.operation_rates import OPERATION_PRICING_BASIS
from glass_factory.glass_factory.price_lists import (
	lookup_raw_sheet_buying_rate,
	lookup_raw_sheet_selling_rate_per_m2,
	lookup_strict_item_price,
	resolve_buying_price_list,
	resolve_selling_price_list,
)
from glass_factory.glass_factory.settings_validation import (
	_validate_currency_price_lists,
	_validate_raw_sheet_defaults,
	require_area_uom,
)
from glass_factory.glass_factory.spec_pricing import (
	collect_pricing_warnings,
	get_operation_cost_info,
)


class TestRawSheetDimensionDefaultsMilestone2B(unittest.TestCase):
	"""Sections 3, 4, 5, 12: Centralized Raw Sheet Dimensions & Programmatic Creation."""

	def test_settings_and_child_doctype_json_schema(self):
		base = os.path.dirname(os.path.dirname(__file__))
		settings_json = os.path.join(base, "doctype", "glass_factory_settings", "glass_factory_settings.json")
		child_json = os.path.join(base, "doctype", "glass_currency_price_list", "glass_currency_price_list.json")

		with open(settings_json) as f:
			smeta = json.load(f)
		fields = {df["fieldname"]: df for df in smeta["fields"]}
		self.assertIn("default_sheet_length_mm", fields)
		self.assertIn("default_sheet_width_mm", fields)
		self.assertIn("default_sheet_area_m2", fields)
		self.assertEqual(cint(fields["default_sheet_area_m2"].get("read_only")), 1)
		self.assertEqual(str(fields["default_sheet_area_m2"].get("precision")), "6")
		self.assertIn("currency_price_lists", fields)
		self.assertEqual(fields["currency_price_lists"]["options"], "Glass Currency Price List")
		# Must NOT hardcode Eagle Glass dimensions into application defaults
		self.assertFalse(fields["default_sheet_length_mm"].get("default"))
		self.assertFalse(fields["default_sheet_width_mm"].get("default"))

		with open(child_json) as f:
			cmeta = json.load(f)
		self.assertEqual(cint(cmeta.get("istable")), 1)
		cfields = {df["fieldname"]: df for df in cmeta["fields"]}
		for req in ("currency", "buying_price_list", "selling_price_list"):
			self.assertIn(req, cfields)
			self.assertEqual(cint(cfields[req].get("reqd")), 1)
		self.assertIn("enabled", cfields)
		self.assertEqual(str(cfields["enabled"].get("default")), "1")

	def test_settings_validation_both_empty_valid(self):
		# Both genuinely empty (None/blank) AND Frappe Desk's normalized untouched Float (0 / 0.0)
		for length, width in ((None, None), ("", ""), (0, 0), (0.0, 0.0)):
			s = frappe._dict(default_sheet_length_mm=length, default_sheet_width_mm=width)
			errors = _validate_raw_sheet_defaults(s)
			self.assertEqual(errors, [], f"Expected valid unconfigured defaults for ({length!r}, {width!r})")
			self.assertEqual(s.default_sheet_area_m2, 0.0)

	def test_settings_validation_valid_configured_defaults(self):
		s = frappe._dict(default_sheet_length_mm=3210, default_sheet_width_mm=2250)
		errors = _validate_raw_sheet_defaults(s)
		self.assertEqual(errors, [])
		self.assertAlmostEqual(s.default_sheet_area_m2, 7.2225, places=6)

	def test_settings_validation_rejects_partial_zero_negative_and_non_finite(self):
		bad_pairs = [
			(3210, None),
			(None, 2250),
			(3210, ""),
			(0, 2250),
			(3210, 0),
			(-3210, 2250),
			(3210, -100),
			(-1, 0),
			(float("nan"), 2250),
			(3210, float("inf")),
			(float("-inf"), 2250),
			("abc", 2250),
			(True, 2250),
			(False, False),
		]
		for length, width in bad_pairs:
			s = frappe._dict(default_sheet_length_mm=length, default_sheet_width_mm=width)
			errors = _validate_raw_sheet_defaults(s)
			self.assertTrue(errors, f"Expected validation error for ({length!r}, {width!r})")
			self.assertEqual(s.default_sheet_area_m2, 0.0)

	def test_resolve_raw_sheet_dimensions_priority_and_guards(self):
		configured = frappe._dict(default_sheet_length_mm=3210, default_sheet_width_mm=2250)
		empty = frappe._dict(default_sheet_length_mm=None, default_sheet_width_mm=None)

		# 1. Explicit valid pair overrides defaults
		self.assertEqual(resolve_raw_sheet_dimensions(3660, 2440, settings=configured), (3660.0, 2440.0))
		# 2. Both omitted -> uses configured defaults
		self.assertEqual(resolve_raw_sheet_dimensions(None, None, settings=configured), (3210.0, 2250.0))
		# 3. Both omitted & defaults empty -> clear error
		with self.assertRaises(frappe.ValidationError):
			resolve_raw_sheet_dimensions(None, None, settings=empty)
		# 4. Partial explicit dimension -> rejected (NEVER combines explicit length with default width)
		with self.assertRaises(frappe.ValidationError):
			resolve_raw_sheet_dimensions(3660, None, settings=configured)
		with self.assertRaises(frappe.ValidationError):
			resolve_raw_sheet_dimensions(None, 2440, settings=configured)
		# 5. Explicit zero NEVER triggers fallback to defaults
		for bad_l, bad_w in ((0, 0), (0, 2250), (3210, 0), ("0", "0")):
			with self.assertRaises(frappe.ValidationError):
				resolve_raw_sheet_dimensions(bad_l, bad_w, settings=configured)

	def test_ensure_raw_sheet_item_defaults_overrides_reuse_and_immutability(self):
		frappe.db.savepoint("test_m2b_raw_items")
		try:
			cfg_default_1 = frappe._dict(default_sheet_length_mm=3210, default_sheet_width_mm=2250)
			cfg_default_2 = frappe._dict(default_sheet_length_mm=3660, default_sheet_width_mm=2440)

			# Default dimensions path: ensure_raw_sheet_item("CLEAR", 8)
			with patch(
				"glass_factory.glass_factory.item_resolver.get_configured_raw_sheet_defaults",
				return_value={
					"default_sheet_length_mm": 3210.0,
					"default_sheet_width_mm": 2250.0,
					"default_sheet_area_m2": 7.2225,
				},
			):
				code_default = ensure_raw_sheet_item("CLEAR", 8)
			self.assertEqual(code_default, "GLS-CLEAR-8MM-3210X2250")

			# Explicit identical dimensions reuse the exact same Item
			code_reuse = ensure_raw_sheet_item("CLEAR", 8, 3210, 2250)
			self.assertEqual(code_reuse, code_default)

			# Explicit alternative size produces a distinct Item for the same glass type & thickness
			code_alt = ensure_raw_sheet_item("CLEAR", 8, 3660, 2440)
			self.assertEqual(code_alt, "GLS-CLEAR-8MM-3660X2440")
			self.assertNotEqual(code_alt, code_default)

			# Updating centralized defaults must NOT alter existing raw item's dimensions or code
			self.assertEqual(resolve_raw_sheet_dimensions(settings=cfg_default_2), (3660.0, 2440.0))
			doc_orig = frappe.get_doc("Item", code_default)
			self.assertEqual(flt(doc_orig.gf_length_mm), 3210.0)
			self.assertEqual(flt(doc_orig.gf_width_mm), 2250.0)
			self.assertAlmostEqual(flt(doc_orig.gf_sheet_area_m2, 6), 7.2225, places=4)
			self.assertEqual(cint(doc_orig.has_batch_no), 1)
			self.assertEqual(cint(doc_orig.has_serial_no), 0)

			# UOM conversion check
			area_uom = require_area_uom()
			ensure_item_uom_conversion(code_alt, area_uom, flt(1 / calculate_sheet_area_m2(3660, 2440), 9))
			doc_alt = frappe.get_doc("Item", code_alt)
			self.assertAlmostEqual(flt(doc_alt.gf_sheet_area_m2, 6), flt(3660 * 2440 / 1_000_000, 6), places=4)
			conv = next((r.conversion_factor for r in doc_alt.uoms if r.uom == area_uom), 0)
			self.assertAlmostEqual(flt(conv, 6), flt(1 / (3660 * 2440 / 1_000_000), 6), places=5)
		finally:
			frappe.db.rollback(save_point="test_m2b_raw_items")

	def test_dialog_defaults_endpoint_returns_minimal_non_confidential_payload(self):
		payload = get_raw_sheet_dialog_defaults()
		self.assertEqual(
			set(payload.keys()),
			{
				"allowed_glass_types",
				"default_sheet_length_mm",
				"default_sheet_width_mm",
				"default_sheet_area_m2",
			},
		)


class TestCurrencyPriceListResolutionMilestone2B(unittest.TestCase):
	"""Sections 6, 7, 8, 12: Multi-Currency Price List Validation, Resolution & Strict Lookup."""

	def _ensure_currency(self, code: str) -> None:
		if frappe.db.exists("Currency", code) and not cint(frappe.db.get_value("Currency", code, "enabled")):
			c = frappe.get_doc("Currency", code)
			c.enabled = 1
			c.save()

	def _make_pl(self, name: str, currency: str, *, buying: int = 0, selling: int = 0, enabled: int = 1) -> str:
		if frappe.db.exists("Price List", name):
			pl = frappe.get_doc("Price List", name)
			pl.currency = currency
			pl.buying = buying
			pl.selling = selling
			pl.enabled = enabled
			pl.save()
			return pl.name
		pl = frappe.new_doc("Price List")
		pl.price_list_name = name
		pl.currency = currency
		pl.buying = buying
		pl.selling = selling
		pl.enabled = enabled
		pl.insert()
		return pl.name

	def test_currency_price_list_validation_rules(self):
		frappe.db.savepoint("test_m2b_cpl_val")
		try:
			self._ensure_currency("TZS")
			self._ensure_currency("USD")
			buy_tzs = self._make_pl("M2B Buy TZS", "TZS", buying=1, selling=0)
			sell_tzs = self._make_pl("M2B Sell TZS", "TZS", buying=0, selling=1)
			buy_usd = self._make_pl("M2B Buy USD", "USD", buying=1, selling=0)
			sell_usd = self._make_pl("M2B Sell USD", "USD", buying=0, selling=1)
			disabled_usd = self._make_pl("M2B Disabled USD", "USD", buying=1, selling=1, enabled=0)

			# Valid TZS + USD mappings
			valid = frappe._dict(
				currency_price_lists=[
					frappe._dict(currency="TZS", buying_price_list=buy_tzs, selling_price_list=sell_tzs, enabled=1),
					frappe._dict(currency="USD", buying_price_list=buy_usd, selling_price_list=sell_usd, enabled=1),
				]
			)
			self.assertEqual(_validate_currency_price_lists(valid), [])

			# Duplicate enabled currency mapping -> rejected
			dup = frappe._dict(
				currency_price_lists=[
					frappe._dict(currency="USD", buying_price_list=buy_usd, selling_price_list=sell_usd, enabled=1),
					frappe._dict(currency="USD", buying_price_list=buy_usd, selling_price_list=sell_usd, enabled=1),
				]
			)
			self.assertTrue(any("Duplicate" in e for e in _validate_currency_price_lists(dup)))

			# Disabled duplicate mapping -> allowed (ignored)
			dup_disabled = frappe._dict(
				currency_price_lists=[
					frappe._dict(currency="USD", buying_price_list=buy_usd, selling_price_list=sell_usd, enabled=1),
					frappe._dict(currency="USD", buying_price_list=buy_usd, selling_price_list=sell_usd, enabled=0),
				]
			)
			self.assertEqual(_validate_currency_price_lists(dup_disabled), [])

			# Disabled Price List on enabled row -> rejected
			dis_pl = frappe._dict(
				currency_price_lists=[
					frappe._dict(currency="USD", buying_price_list=disabled_usd, selling_price_list=sell_usd, enabled=1),
				]
			)
			self.assertTrue(any("disabled" in e.lower() for e in _validate_currency_price_lists(dis_pl)))

			# Currency mismatch -> rejected
			curr_mis = frappe._dict(
				currency_price_lists=[
					frappe._dict(currency="USD", buying_price_list=buy_tzs, selling_price_list=sell_usd, enabled=1),
				]
			)
			self.assertTrue(any("uses currency" in e for e in _validate_currency_price_lists(curr_mis)))

			# Buying-only list used for selling -> rejected
			wrong_sell = frappe._dict(
				currency_price_lists=[
					frappe._dict(currency="USD", buying_price_list=buy_usd, selling_price_list=buy_usd, enabled=1),
				]
			)
			self.assertTrue(any("not enabled for selling" in e for e in _validate_currency_price_lists(wrong_sell)))

			# Selling-only list used for buying -> rejected
			wrong_buy = frappe._dict(
				currency_price_lists=[
					frappe._dict(currency="USD", buying_price_list=sell_usd, selling_price_list=sell_usd, enabled=1),
				]
			)
			self.assertTrue(any("not enabled for buying" in e for e in _validate_currency_price_lists(wrong_buy)))
		finally:
			frappe.db.rollback(save_point="test_m2b_cpl_val")

	def test_deterministic_price_list_resolution_all_priorities(self):
		frappe.db.savepoint("test_m2b_cpl_res")
		try:
			self._ensure_currency("TZS")
			self._ensure_currency("USD")
			self._ensure_currency("KES")
			buy_tzs = self._make_pl("M2B Res Buy TZS", "TZS", buying=1, selling=0)
			sell_tzs = self._make_pl("M2B Res Sell TZS", "TZS", buying=0, selling=1)
			buy_usd_1 = self._make_pl("M2B Res Buy USD 1", "USD", buying=1, selling=0)
			buy_usd_2 = self._make_pl("M2B Res Buy USD 2", "USD", buying=1, selling=0)
			sell_usd = self._make_pl("M2B Res Sell USD", "USD", buying=0, selling=1)
			buy_kes_unique = self._make_pl("M2B Res Buy KES Unique", "KES", buying=1, selling=0)

			settings_mapped = frappe._dict(
				default_buying_price_list=buy_tzs,
				default_selling_price_list=sell_tzs,
				currency_price_lists=[
					frappe._dict(currency="TZS", buying_price_list=buy_tzs, selling_price_list=sell_tzs, enabled=1),
					frappe._dict(currency="USD", buying_price_list=buy_usd_1, selling_price_list=sell_usd, enabled=1),
				],
			)

			# Explicit compatible price list wins over mapping
			self.assertEqual(
				resolve_buying_price_list("USD", explicit_price_list=buy_usd_2, settings=settings_mapped),
				buy_usd_2,
			)
			# Invalid explicit price list (wrong currency or wrong purpose) -> raises
			with self.assertRaises(frappe.ValidationError):
				resolve_buying_price_list("USD", explicit_price_list=buy_tzs, settings=settings_mapped)
			with self.assertRaises(frappe.ValidationError):
				resolve_selling_price_list("USD", explicit_price_list=buy_usd_1, settings=settings_mapped)

			# Enabled mapping resolves USD deterministically even when default_buying_price_list is TZS AND 2 USD PLs exist!
			self.assertEqual(resolve_buying_price_list("USD", settings=settings_mapped), buy_usd_1)
			self.assertEqual(resolve_selling_price_list("USD", settings=settings_mapped), sell_usd)
			self.assertEqual(resolve_buying_price_list("TZS", settings=settings_mapped), buy_tzs)

			# Legacy compatible default works when no currency_price_lists row exists
			settings_legacy = frappe._dict(
				default_buying_price_list=buy_tzs,
				default_selling_price_list=sell_tzs,
				currency_price_lists=[],
			)
			self.assertEqual(resolve_buying_price_list("TZS", settings=settings_legacy), buy_tzs)
			self.assertEqual(resolve_selling_price_list("TZS", settings=settings_legacy), sell_tzs)

			# Incompatible legacy default (TZS) must NOT be used for USD; with 2+ enabled USD buying PLs -> explicit ambiguity error!
			with self.assertRaises(frappe.ValidationError) as ctx_ambig:
				resolve_buying_price_list("USD", settings=settings_legacy)
			self.assertIn("Multiple enabled buying Price Lists", str(ctx_ambig.exception))

			# Unique enabled compatible fallback (KES has only 1 enabled buying PL)
			# Ensure no other KES buying PL exists on site before asserting unique fallback
			existing_kes = frappe.get_all("Price List", filters={"currency": "KES", "buying": 1, "enabled": 1}, pluck="name")
			if len(existing_kes) == 1:
				self.assertEqual(resolve_buying_price_list("KES", settings=settings_legacy), buy_kes_unique)

			# Disabled mapping is ignored (falls back to ambiguity check -> error)
			settings_disabled = frappe._dict(
				default_buying_price_list=buy_tzs,
				currency_price_lists=[
					frappe._dict(currency="USD", buying_price_list=buy_usd_1, selling_price_list=sell_usd, enabled=0),
				],
			)
			with self.assertRaises(frappe.ValidationError):
				resolve_buying_price_list("USD", settings=settings_disabled)
		finally:
			frappe.db.rollback(save_point="test_m2b_cpl_res")

	def test_strict_item_price_lookup_scoping_dates_and_uom(self):
		frappe.db.savepoint("test_m2b_strict_ip")
		try:
			self._ensure_currency("USD")
			area_uom = require_area_uom()
			raw_item = ensure_raw_sheet_item("CLEAR", 8, 3210, 2250)
			ensure_item_uom_conversion(raw_item, area_uom, flt(1 / 7.2225, 9))

			pl_cfg = self._make_pl("M2B Strict Buy USD Configured", "USD", buying=1, selling=0)
			pl_other = self._make_pl("M2B Strict Buy USD Other", "USD", buying=1, selling=0)
			pl_sell = self._make_pl("M2B Strict Sell USD", "USD", buying=0, selling=1)

			# Item Price exists ONLY in another list -> MUST NOT be returned when scoped to pl_cfg
			frappe.get_doc(
				{
					"doctype": "Item Price",
					"item_code": raw_item,
					"price_list": pl_other,
					"currency": "USD",
					"uom": "Nos",
					"buying": 1,
					"selling": 0,
					"price_list_rate": 199.99,
				}
			).insert()

			settings = frappe._dict(
				currency_price_lists=[
					frappe._dict(currency="USD", buying_price_list=pl_cfg, selling_price_list=pl_sell, enabled=1),
				]
			)
			with self.assertRaises(frappe.ValidationError) as ctx_miss:
				lookup_raw_sheet_buying_rate(raw_item, currency="USD", settings=settings, throw_if_missing=True)
			# Error must be actionable and must NOT leak the 199.99 rate from pl_other
			self.assertIn("No valid buying price", str(ctx_miss.exception))
			self.assertNotIn("199.99", str(ctx_miss.exception))

			# Wrong UOM (Square Meter on buying raw sheet) -> ignored
			frappe.get_doc(
				{
					"doctype": "Item Price",
					"item_code": raw_item,
					"price_list": pl_cfg,
					"currency": "USD",
					"uom": area_uom,
					"buying": 1,
					"selling": 0,
					"price_list_rate": 25.0,
				}
			).insert()
			self.assertEqual(
				lookup_strict_item_price(raw_item, price_list=pl_cfg, currency="USD", purpose="buying", uom="Nos"),
				0.0,
			)

			# Wrong UOM (Nos on selling raw sheet) -> ignored (never substitute per-sheet for per-m²)
			frappe.get_doc(
				{
					"doctype": "Item Price",
					"item_code": raw_item,
					"price_list": pl_sell,
					"currency": "USD",
					"uom": "Nos",
					"buying": 0,
					"selling": 1,
					"price_list_rate": 250.0,
				}
			).insert()
			self.assertEqual(
				lookup_strict_item_price(raw_item, price_list=pl_sell, currency="USD", purpose="selling", uom=area_uom),
				0.0,
			)

			# Expired Item Price -> ignored
			frappe.get_doc(
				{
					"doctype": "Item Price",
					"item_code": raw_item,
					"price_list": pl_cfg,
					"currency": "USD",
					"uom": "Nos",
					"buying": 1,
					"selling": 0,
					"price_list_rate": 111.0,
					"valid_from": add_days(today(), -30),
					"valid_upto": add_days(today(), -1),
				}
			).insert()
			self.assertEqual(
				lookup_strict_item_price(raw_item, price_list=pl_cfg, currency="USD", purpose="buying", uom="Nos"),
				0.0,
			)

			# Future Item Price -> ignored
			frappe.get_doc(
				{
					"doctype": "Item Price",
					"item_code": raw_item,
					"price_list": pl_cfg,
					"currency": "USD",
					"uom": "Nos",
					"buying": 1,
					"selling": 0,
					"price_list_rate": 122.0,
					"valid_from": add_days(today(), 5),
				}
			).insert()
			self.assertEqual(
				lookup_strict_item_price(raw_item, price_list=pl_cfg, currency="USD", purpose="buying", uom="Nos"),
				0.0,
			)

			# Active valid Item Price -> matched!
			frappe.get_doc(
				{
					"doctype": "Item Price",
					"item_code": raw_item,
					"price_list": pl_cfg,
					"currency": "USD",
					"uom": "Nos",
					"buying": 1,
					"selling": 0,
					"price_list_rate": 144.45,
					"valid_from": add_days(today(), -1),
					"valid_upto": add_days(today(), 30),
				}
			).insert()
			rate, chosen_pl = lookup_raw_sheet_buying_rate(raw_item, currency="USD", settings=settings, throw_if_missing=True)
			self.assertEqual(chosen_pl, pl_cfg)
			self.assertAlmostEqual(rate, 144.45, places=4)

			# Conflicting active Item Prices (identical validity & specificity, different rates) -> MUST raise!
			# (ERPNext blocks creating exact duplicates via UI/insert, so simulate legacy/imported duplicates via get_all)
			conflicting_rows = [
				frappe._dict(name="IP-CONFLICT-1", uom="Nos", price_list_rate=144.45, valid_from=add_days(today(), -1), valid_upto=add_days(today(), 30), customer=None, supplier=None, min_qty=0),
				frappe._dict(name="IP-CONFLICT-2", uom="Nos", price_list_rate=155.55, valid_from=add_days(today(), -1), valid_upto=add_days(today(), 30), customer=None, supplier=None, min_qty=0),
			]
			with patch("glass_factory.glass_factory.price_lists.frappe.get_all", return_value=conflicting_rows):
				with self.assertRaises(frappe.ValidationError) as ctx_conflict:
					lookup_strict_item_price(raw_item, price_list=pl_cfg, currency="USD", purpose="buying", uom="Nos")
			self.assertIn("Conflicting active buying Item Prices", str(ctx_conflict.exception))
			# Error must NOT leak either buying rate figure
			self.assertNotIn("144.45", str(ctx_conflict.exception))
			self.assertNotIn("155.55", str(ctx_conflict.exception))

			# Customer-specific selling Item Price beats generic, and never matches another customer
			cust_a = frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": "M2B-CUST-A",
					"customer_type": "Company",
					"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name") or "Commercial",
					"territory": frappe.db.get_value("Territory", {"is_group": 0}, "name") or "All Territories",
				}
			).insert().name
			cust_b = frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": "M2B-CUST-B",
					"customer_type": "Company",
					"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name") or "Commercial",
					"territory": frappe.db.get_value("Territory", {"is_group": 0}, "name") or "All Territories",
				}
			).insert().name
			frappe.get_doc(
				{
					"doctype": "Item Price",
					"item_code": raw_item,
					"price_list": pl_sell,
					"currency": "USD",
					"uom": area_uom,
					"selling": 1,
					"price_list_rate": 35.0,
				}
			).insert()
			frappe.get_doc(
				{
					"doctype": "Item Price",
					"item_code": raw_item,
					"price_list": pl_sell,
					"currency": "USD",
					"uom": area_uom,
					"selling": 1,
					"customer": cust_a,
					"price_list_rate": 31.5,
				}
			).insert()
			self.assertAlmostEqual(
				lookup_strict_item_price(raw_item, price_list=pl_sell, currency="USD", purpose="selling", uom=area_uom, customer=cust_a),
				31.5,
				places=4,
			)
			self.assertAlmostEqual(
				lookup_strict_item_price(raw_item, price_list=pl_sell, currency="USD", purpose="selling", uom=area_uom, customer=cust_b),
				35.0,
				places=4,
			)
		finally:
			frappe.db.rollback(save_point="test_m2b_strict_ip")


class TestMultiCurrencyGPSPricingMilestone2B(unittest.TestCase):
	"""Sections 9, 10, 11, 12: Real-DB TZS & USD GPS Pricing, Switching, Overrides, and Confidentiality."""

	def _setup_multicurrency_fixture(self):
		for code in ("TZS", "USD"):
			if frappe.db.exists("Currency", code) and not cint(frappe.db.get_value("Currency", code, "enabled")):
				c = frappe.get_doc("Currency", code)
				c.enabled = 1
				c.save()

		company = frappe.db.get_single_value("Glass Factory Settings", "company")
		area_uom = require_area_uom()

		# Create synthetic customer
		cust = frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": "M2B-TEST-CUST",
				"customer_type": "Company",
				"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name") or "Commercial",
				"territory": frappe.db.get_value("Territory", {"is_group": 0}, "name") or "All Territories",
			}
		).insert()

		# Create dedicated TZS and USD price lists
		def make_pl(name, curr, buying=0, selling=0):
			if frappe.db.exists("Price List", name):
				return name
			return frappe.get_doc(
				{
					"doctype": "Price List",
					"price_list_name": name,
					"currency": curr,
					"buying": buying,
					"selling": selling,
					"enabled": 1,
				}
			).insert().name

		pl_buy_tzs = make_pl("M2B Standard Buying TZS", "TZS", buying=1)
		pl_sell_tzs = make_pl("M2B Standard Selling TZS", "TZS", selling=1)
		pl_sell_tzs_vip = make_pl("M2B VIP Selling TZS", "TZS", selling=1)
		pl_buy_usd = make_pl("M2B Standard Buying USD", "USD", buying=1)
		pl_sell_usd = make_pl("M2B Standard Selling USD", "USD", selling=1)

		# Ensure raw sheets (CLEAR 8mm and CLEAR 10mm for raw-item switching)
		raw_8 = ensure_raw_sheet_item("CLEAR", 8, 3210, 2250)
		raw_10 = ensure_raw_sheet_item("CLEAR", 10, 3210, 2250)
		for rc in (raw_8, raw_10):
			ensure_item_uom_conversion(rc, area_uom, flt(1 / 7.2225, 9))

		# Seed exact Section 11 TZS & USD Item Prices (NEVER setting spec.raw_sheet_rate_per_piece manually!)
		prices = [
			(raw_8, pl_buy_tzs, "TZS", "Nos", 1, 0, 361125.0),
			(raw_8, pl_sell_tzs, "TZS", area_uom, 0, 1, 80000.0),
			(raw_8, pl_sell_tzs_vip, "TZS", area_uom, 0, 1, 90000.0),
			(raw_8, pl_buy_usd, "USD", "Nos", 1, 0, 144.45),
			(raw_8, pl_sell_usd, "USD", area_uom, 0, 1, 35.0),
			(raw_10, pl_buy_tzs, "TZS", "Nos", 1, 0, 433350.0),
			(raw_10, pl_sell_tzs, "TZS", area_uom, 0, 1, 95000.0),
		]
		for item_code, pl, curr, uom, buying, selling, rate in prices:
			frappe.get_doc(
				{
					"doctype": "Item Price",
					"item_code": item_code,
					"price_list": pl,
					"currency": curr,
					"uom": uom,
					"buying": buying,
					"selling": selling,
					"price_list_rate": rate,
				}
			).insert()

		# Configure Polish TZS & USD operation rates in Glass Factory Settings (plus explicit zero cost op test)
		settings = frappe.get_single("Glass Factory Settings")
		settings.default_buying_price_list = pl_buy_tzs
		settings.default_selling_price_list = pl_sell_tzs
		# Update or append Polish TZS & USD rows
		def upsert_op(op, curr, basis, rate, cost_rate, cost_rate_set=1, enabled=1):
			for row in settings.get("operation_rates") or []:
				if row.operation == op and row.currency == curr and row.pricing_basis == basis:
					row.rate = rate
					row.cost_rate = cost_rate
					row.cost_rate_set = cost_rate_set
					row.enabled = enabled
					return
			settings.append(
				"operation_rates",
				{
					"operation": op,
					"currency": curr,
					"pricing_basis": basis,
					"rate": rate,
					"cost_rate": cost_rate,
					"cost_rate_set": cost_rate_set,
					"enabled": enabled,
				},
			)

		upsert_op("Polish", "TZS", "Per Edge Meter", 5000.0, 2000.0, 1, 1)
		upsert_op("Polish", "USD", "Per Edge Meter", 2.50, 0.80, 1, 1)
		upsert_op("Bevel", "TZS", "Per Edge Meter", 3000.0, 0.0, 1, 1)  # explicit zero cost
		upsert_op("Temper", "USD", "Per Square Meter", 10.0, 4.0, 1, 0)  # disabled USD rate
		settings.save()

		mappings = [
			frappe._dict(currency="TZS", buying_price_list=pl_buy_tzs, selling_price_list=pl_sell_tzs, enabled=1),
			frappe._dict(currency="USD", buying_price_list=pl_buy_usd, selling_price_list=pl_sell_usd, enabled=1),
		]
		return frappe._dict(
			company=company,
			customer=cust.name,
			raw_8=raw_8,
			raw_10=raw_10,
			pl_buy_tzs=pl_buy_tzs,
			pl_sell_tzs=pl_sell_tzs,
			pl_sell_tzs_vip=pl_sell_tzs_vip,
			pl_buy_usd=pl_buy_usd,
			pl_sell_usd=pl_sell_usd,
			mappings=mappings,
		)

	def test_all_nine_operations_and_zero_vs_missing_cost_distinction(self):
		expected = {
			"Polish": "Per Edge Meter",
			"Bevel": "Per Edge Meter",
			"Hole": "Per Unit",
			"Special Hole": "Per Unit",
			"Slot": "Per Unit",
			"Special Slot": "Per Unit",
			"Temper": "Per Square Meter",
			"Sandblast": "Per Square Meter",
			"Laminate": "Per Square Meter",
		}
		self.assertEqual(OPERATION_PRICING_BASIS, expected)

		frappe.db.savepoint("test_m2b_zero_cost")
		try:
			fx = self._setup_multicurrency_fixture()
			# Explicit zero cost on Bevel TZS (cost_rate=0, cost_rate_set=1) must NOT warn as missing cost
			cost_rate, cost_set, found = get_operation_cost_info("Bevel", "TZS", "Per Edge Meter")
			self.assertTrue(found)
			self.assertTrue(cost_set)
			self.assertEqual(cost_rate, 0.0)

			# Disabled Temper USD must NOT be returned
			t_cost, t_set, t_found = get_operation_cost_info("Temper", "USD", "Per Square Meter")
			self.assertFalse(t_found)

			spec_bevel = frappe._dict(
				currency="TZS",
				raw_sheet_rate_per_piece=361125.0,
				raw_selling_rate_per_m2=80000.0,
				operation_pricing=[
					frappe._dict(operation="Bevel", pricing_basis="Per Edge Meter", rate=3000.0, cost_rate=0.0)
				],
			)
			warnings = collect_pricing_warnings(spec_bevel)
			self.assertFalse(any("Bevel" in w for w in warnings), f"Explicit zero cost should not warn: {warnings}")
		finally:
			frappe.db.rollback(save_point="test_m2b_zero_cost")

	def test_tzs_and_usd_scenarios_switching_overrides_history_and_confidentiality(self):
		frappe.db.savepoint("test_m2b_e2e_pricing")
		try:
			fx = self._setup_multicurrency_fixture()

			# Patch _get_currency_mappings to simulate migrated Currency Price Lists table
			with patch(
				"glass_factory.glass_factory.price_lists._get_currency_mappings",
				return_value=fx.mappings,
			):
				# 1. New TZS GPS (NO manual raw_sheet_rate_per_piece!)
				spec_tzs = frappe.get_doc(
					{
						"doctype": "Glass Product Specification",
						"company": fx.company,
						"customer": fx.customer,
						"currency": "TZS",
						"price_list": fx.pl_sell_tzs,
						"raw_sheet_item": fx.raw_8,
						"length_mm": 1200,
						"width_mm": 800,
						"qty": 1,
						"polish": 1,
					}
				).insert()
				spec_tzs.refresh_pricing()
				spec_tzs.reload()

				self.assertAlmostEqual(flt(spec_tzs.raw_sheet_rate_per_piece, 2), 361125.0, places=2)
				self.assertAlmostEqual(flt(spec_tzs.raw_cost_per_m2, 2), 50000.0, places=2)
				self.assertAlmostEqual(flt(spec_tzs.raw_cost_per_finished_piece, 2), 48000.0, places=2)
				self.assertAlmostEqual(flt(spec_tzs.processing_cost_per_piece, 2), 8000.0, places=2)
				self.assertAlmostEqual(flt(spec_tzs.estimated_cost_per_piece, 2), 56000.0, places=2)
				self.assertAlmostEqual(flt(spec_tzs.raw_selling_amount_per_finished_piece, 2), 76800.0, places=2)
				self.assertAlmostEqual(flt(spec_tzs.processing_amount_per_piece, 2), 20000.0, places=2)
				self.assertAlmostEqual(flt(spec_tzs.calculated_amount_per_piece, 2), 96800.0, places=2)
				self.assertAlmostEqual(flt(spec_tzs.gross_profit_per_piece, 2), 40800.0, places=2)
				self.assertAlmostEqual(flt(spec_tzs.gross_profit_percent, 2), 42.15, places=2)

				# 2. New USD GPS (NO manual raw_sheet_rate_per_piece! Independent non-FX prices!)
				spec_usd = frappe.get_doc(
					{
						"doctype": "Glass Product Specification",
						"company": fx.company,
						"customer": fx.customer,
						"currency": "USD",
						"price_list": fx.pl_sell_usd,
						"raw_sheet_item": fx.raw_8,
						"length_mm": 1200,
						"width_mm": 800,
						"qty": 1,
						"polish": 1,
					}
				).insert()
				spec_usd.refresh_pricing()
				spec_usd.reload()

				self.assertAlmostEqual(flt(spec_usd.raw_sheet_rate_per_piece, 2), 144.45, places=2)
				self.assertAlmostEqual(flt(spec_usd.raw_cost_per_m2, 2), 20.00, places=2)
				self.assertAlmostEqual(flt(spec_usd.raw_cost_per_finished_piece, 2), 19.20, places=2)
				self.assertAlmostEqual(flt(spec_usd.processing_cost_per_piece, 2), 3.20, places=2)
				self.assertAlmostEqual(flt(spec_usd.estimated_cost_per_piece, 2), 22.40, places=2)
				self.assertAlmostEqual(flt(spec_usd.raw_selling_amount_per_finished_piece, 2), 33.60, places=2)
				self.assertAlmostEqual(flt(spec_usd.processing_amount_per_piece, 2), 10.00, places=2)
				self.assertAlmostEqual(flt(spec_usd.calculated_amount_per_piece, 2), 43.60, places=2)
				self.assertAlmostEqual(flt(spec_usd.gross_profit_per_piece, 2), 21.20, places=2)
				self.assertAlmostEqual(flt(spec_usd.gross_profit_percent, 2), 48.62, places=2)

				# 3. Manual selling-rate & operation-rate overrides in TZS keep internal costs independent
				spec_tzs.manual_selling_rate_per_m2 = 150000.0
				spec_tzs.operation_pricing[0].is_overridden = 1
				spec_tzs.operation_pricing[0].rate = 9000.0
				spec_tzs.save()
				spec_tzs.refresh_pricing()
				spec_tzs.reload()
				self.assertEqual(cint(spec_tzs.price_override), 1)
				self.assertAlmostEqual(flt(spec_tzs.processing_cost_per_piece, 2), 8000.0, places=2)
				self.assertAlmostEqual(flt(spec_tzs.estimated_cost_per_piece, 2), 56000.0, places=2)
				self.assertAlmostEqual(flt(spec_tzs.operation_pricing[0].rate, 2), 9000.0, places=2)

				# 4. Switch TZS -> USD: MUST clear stale TZS buying rate, clear TZS manual overrides, and load USD prices!
				spec_tzs.currency = "USD"
				spec_tzs.refresh_pricing()
				spec_tzs.reload()
				self.assertEqual(spec_tzs.price_list, fx.pl_sell_usd)
				self.assertEqual(cint(spec_tzs.price_override), 0)
				self.assertEqual(flt(spec_tzs.manual_selling_rate_per_m2), 0.0)
				self.assertAlmostEqual(flt(spec_tzs.raw_sheet_rate_per_piece, 2), 144.45, places=2)
				self.assertAlmostEqual(flt(spec_tzs.estimated_cost_per_piece, 2), 22.40, places=2)
				self.assertAlmostEqual(flt(spec_tzs.calculated_amount_per_piece, 2), 43.60, places=2)
				self.assertEqual(cint(spec_tzs.operation_pricing[0].is_overridden), 0)
				self.assertAlmostEqual(flt(spec_tzs.operation_pricing[0].rate, 2), 2.50, places=2)

				# 5. Switch USD -> TZS back cleanly
				spec_tzs.currency = "TZS"
				spec_tzs.refresh_pricing()
				spec_tzs.reload()
				self.assertEqual(spec_tzs.price_list, fx.pl_sell_tzs)
				self.assertAlmostEqual(flt(spec_tzs.raw_sheet_rate_per_piece, 2), 361125.0, places=2)
				self.assertAlmostEqual(flt(spec_tzs.calculated_amount_per_piece, 2), 96800.0, places=2)

				# 6. Switch selling price list (Standard Selling TZS -> VIP Selling TZS)
				spec_tzs.price_list = fx.pl_sell_tzs_vip
				spec_tzs.refresh_pricing()
				spec_tzs.reload()
				self.assertAlmostEqual(flt(spec_tzs.raw_selling_rate_per_m2, 2), 90000.0, places=2)
				self.assertAlmostEqual(flt(spec_tzs.raw_selling_amount_per_finished_piece, 2), 86400.0, places=2)

				# 7. Switch raw item (CLEAR 8mm -> CLEAR 10mm) — stale 8mm buying/selling rates replaced!
				spec_tzs.price_list = fx.pl_sell_tzs
				spec_tzs.raw_sheet_item = fx.raw_10
				spec_tzs.refresh_pricing()
				spec_tzs.reload()
				self.assertAlmostEqual(flt(spec_tzs.raw_sheet_rate_per_piece, 2), 433350.0, places=2)
				self.assertAlmostEqual(flt(spec_tzs.raw_selling_rate_per_m2, 2), 95000.0, places=2)

				# 8. Repeated refresh is idempotent & prevents injected stale buying rate
				spec_tzs.raw_sheet_rate_per_piece = 999999.0
				spec_tzs.refresh_pricing()
				spec_tzs.reload()
				self.assertAlmostEqual(flt(spec_tzs.raw_sheet_rate_per_piece, 2), 433350.0, places=2)

				# 9. Historical submitted specification preserves its values even after Item Prices change
				spec_usd.generate_items()
				spec_usd.reload()
				spec_usd.submit()
				spec_usd.reload()
				saved_usd_buy = flt(spec_usd.raw_sheet_rate_per_piece, 2)
				saved_usd_sell = flt(spec_usd.calculated_amount_per_piece, 2)

				# Mutate USD buying Item Price
				ip_name = frappe.db.get_value(
					"Item Price",
					{"item_code": fx.raw_8, "price_list": fx.pl_buy_usd, "buying": 1},
					"name",
				)
				frappe.db.set_value("Item Price", ip_name, "price_list_rate", 250.0)
				spec_usd.reload()
				self.assertEqual(flt(spec_usd.raw_sheet_rate_per_piece, 2), saved_usd_buy)
				self.assertEqual(flt(spec_usd.calculated_amount_per_piece, 2), saved_usd_sell)
				with self.assertRaises(frappe.ValidationError):
					spec_usd.refresh_pricing()

				# 10. Sales user cost confidentiality (refresh_preview & refresh_pricing leak zero cost keys)
				sales_email = "m2b-sales-conf@eagle.local"
				frappe.get_doc(
					{
						"doctype": "User",
						"email": sales_email,
						"first_name": "M2B Sales",
						"enabled": 1,
						"send_welcome_email": 0,
						"roles": [{"role": "Glass Sales User"}, {"role": "Sales User"}],
					}
				).insert()
				frappe.permissions.add_permission("Glass Product Specification", "Glass Sales User", 0)
				for ptype in ("read", "write", "create", "print", "email"):
					frappe.permissions.update_permission_property("Glass Product Specification", "Glass Sales User", 0, ptype, 1)
				for ptype in ("submit", "cancel", "amend", "delete", "export", "share", "report"):
					frappe.permissions.update_permission_property("Glass Product Specification", "Glass Sales User", 0, ptype, 0)
				frappe.clear_cache(doctype="Glass Product Specification")

				orig_user = frappe.session.user
				try:
					frappe.set_user(sales_email)
					preview_res = spec_tzs.refresh_preview()
					refresh_res = spec_tzs.refresh_pricing()
					cost_keys = (
						"raw_sheet_rate_per_piece",
						"raw_cost_per_m2",
						"raw_cost_per_finished_piece",
						"processing_cost_per_piece",
						"estimated_cost_per_piece",
						"gross_profit_per_piece",
						"gross_profit_per_m2",
						"gross_profit_percent",
						"total_gross_profit",
					)
					for k in cost_keys:
						self.assertNotIn(k, preview_res, f"refresh_preview leaked {k} to Glass Sales User!")
						self.assertNotIn(k, refresh_res, f"refresh_pricing leaked {k} to Glass Sales User!")

					# Untrusted client tampering: unauthorized user cannot alter raw_sheet_rate_per_piece on save
					spec_tzs.reload()
					spec_tzs.raw_sheet_rate_per_piece = 1.0
					spec_tzs.save()
					spec_tzs.reload()
					self.assertAlmostEqual(flt(spec_tzs.raw_sheet_rate_per_piece, 2), 433350.0, places=2)
				finally:
					frappe.set_user(orig_user)
					frappe.clear_cache(doctype="Glass Product Specification")

				# 11. Duplicate enabled operation rates rejected by settings validation
				from glass_factory.glass_factory.settings_validation import _validate_operation_rates

				dup_ops = frappe._dict(
					operation_rates=[
						frappe._dict(operation="Polish", currency="USD", pricing_basis="Per Edge Meter", rate=2.5, cost_rate=0.8, enabled=1),
						frappe._dict(operation="Polish", currency="USD", pricing_basis="Per Edge Meter", rate=3.0, cost_rate=0.9, enabled=1),
					]
				)
				self.assertTrue(any("Duplicate enabled operation rate" in e for e in _validate_operation_rates(dup_ops)))
		finally:
			frappe.db.rollback(save_point="test_m2b_e2e_pricing")

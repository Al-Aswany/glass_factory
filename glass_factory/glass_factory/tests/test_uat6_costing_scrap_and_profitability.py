"""UAT-6 Regression Test Suite: Costing Accuracy, Scrap Allocation and Profitability.

Strictly savepoint-isolated (ZERO frappe.db.commit()) with unique UAT6- prefixes.
Every test clears Glass Factory Settings document cache after rollback so live
singleton settings and Redis cache remain untouched.

Covers:
1. Operation Pricing auto-population, rebuild, override preservation, duplication,
   cut-only specs, invalid submission rejection, and GF-SPEC-2026-00005 historical fallback.
2. Waste Percentage (Settings default, draft spec editable, 0 <= w < 100, formula,
   selling-price preservation, GF-SPEC-2026-00006 reference & historical safety).
3. Document Status filter (Submitted default / Draft / All; Cancelled excluded) on
   Glass Costing and Margin Report and Glass Processing Cost Report, plus exact totals.
4. Estimated vs Actual Costing (Repack #2 + ERPNext Gross Profit via explicit so_detail,
   never item_code; partial production, multi-batch, partial delivery/invoice, returns,
   cancellations, blank unavailable vs legitimate zero, N+1 and permission guards).
5. Scrap Cost Reporting (Total Scrap Cost on Yield & Waste Report using unrounded scrap
   area; Allocated Scrap Cost on Costing & Margin Report; multi-sheet/multi-rate/multi-spec;
   informational only — never double-counted).
6. Accounting Regression (dedicated warehouse accounts, MAT-STE-2026-00016,
   MAT-STE-2026-00017, ACC-SINV-2026-00005).
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return as make_credit_note
from erpnext.selling.doctype.quotation.quotation import make_sales_order
from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
from erpnext.stock.doctype.delivery_note.delivery_note import (
	make_sales_invoice,
	make_sales_return as make_dn_return,
)
from frappe.desk.query_report import run as run_query_report
from frappe.utils import cint, flt, today

from glass_factory.glass_factory.doctype.cutting_job.cutting_job import make_cutting_job
from glass_factory.glass_factory.report.glass_costing_and_margin_report.glass_costing_and_margin_report import (
	execute as run_costing_margin,
)
from glass_factory.glass_factory.report.glass_cutting_yield_and_waste_report.glass_cutting_yield_and_waste_report import (
	execute as run_yield_waste,
)
from glass_factory.glass_factory.report.glass_processing_cost_report.glass_processing_cost_report import (
	execute as run_processing_cost,
)
from glass_factory.glass_factory.report.glass_product_specification_summary.glass_product_specification_summary import (
	execute as run_spec_summary,
)
from glass_factory.glass_factory.spec_transaction import add_spec_to_transaction

COMPANY = "EAGLE MANUFACTURING LIMITED"
LIVE_CUSTOMER = "UAT-GLASS-261227"
RAW_CODE = "GLS-CLEAR-8MM-3201X2601"
SELL_PL = "Standard Selling"
BUY_PL = "Standard Buying"
UAT6_CUST = "UAT6-CUST-COSTING"
UAT6_BUY_PL = "UAT6-BUY-TZS"
UAT6_SELL_PL = "UAT6-SELL-TZS"


def _ensure_customer(name: str = UAT6_CUST) -> str:
	if not frappe.db.exists("Customer", name):
		c = frappe.new_doc("Customer")
		c.customer_name = name
		c.customer_group = frappe.db.get_value("Customer Group", {"is_group": 0}, "name") or "All Customer Groups"
		c.territory = frappe.db.get_value("Territory", {"is_group": 0}, "name") or "All Territories"
		c.insert(ignore_permissions=True)
	return name


def _ensure_batch(item_code: str, batch_id: str) -> str:
	if not frappe.db.exists("Batch", batch_id):
		b = frappe.new_doc("Batch")
		b.batch_id = batch_id
		b.item = item_code
		b.insert(ignore_permissions=True)
	return batch_id


def _ensure_price_list(name: str, currency: str = "TZS", *, buying: int = 0, selling: int = 0) -> str:
	if not frappe.db.exists("Price List", name):
		pl = frappe.new_doc("Price List")
		pl.price_list_name = name
		pl.currency = currency
		pl.buying = buying
		pl.selling = selling
		pl.enabled = 1
		pl.insert(ignore_permissions=True)
	return name


def _ensure_item_price(item_code: str, price_list: str, currency: str, uom: str, rate: float, *, buying: int = 0, selling: int = 0):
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


def _receive_raw(settings, batch_id: str, qty: float = 1.0, rate: float = 83258.01):
	_ensure_batch(RAW_CODE, batch_id)
	mr = frappe.new_doc("Stock Entry")
	mr.stock_entry_type = "Material Receipt"
	mr.purpose = "Material Receipt"
	mr.company = COMPANY
	mr.posting_date = today()
	mr.append(
		"items",
		{
			"item_code": RAW_CODE,
			"t_warehouse": settings.raw_warehouse,
			"qty": qty,
			"basic_rate": rate,
			"batch_no": batch_id,
			"use_serial_batch_fields": 1,
		},
	)
	mr.insert(ignore_permissions=True)
	mr.submit()
	return mr


def _make_user(email: str, role: str) -> str:
	if not frappe.db.exists("User", email):
		u = frappe.new_doc("User")
		u.email = email
		u.first_name = role
		u.send_welcome_email = 0
		u.append("roles", {"role": role})
		u.insert(ignore_permissions=True)
	return email


def _make_spec(
	*,
	customer: str = UAT6_CUST,
	price_list: str = SELL_PL,
	length_mm: float = 1200,
	width_mm: float = 800,
	qty: float = 1,
	polish: int = 0,
	bevel: int = 0,
	hole_count: int = 0,
	slot_count: int = 0,
	temper: int = 0,
	waste_percent=None,
	generate: bool = False,
	submit: bool = False,
):
	_ensure_customer(customer)
	spec = frappe.new_doc("Glass Product Specification")
	spec.company = COMPANY
	spec.customer = customer
	spec.currency = "TZS"
	spec.price_list = price_list
	spec.raw_sheet_item = RAW_CODE
	spec.length_mm = length_mm
	spec.width_mm = width_mm
	spec.qty = qty
	spec.polish = polish
	spec.bevel = bevel
	spec.hole_count = hole_count
	spec.slot_count = slot_count
	spec.temper = temper
	if waste_percent is not None:
		spec.waste_percent = waste_percent
	spec.insert(ignore_permissions=True)
	if generate or submit:
		spec.refresh_pricing()
		spec.reload()
		spec.generate_items()
		spec.reload()
	if submit:
		spec.submit()
		spec.reload()
	return spec


def _make_qtn_so(spec_name: str, *, customer: str = UAT6_CUST, price_list: str = SELL_PL, piece_qty: int = 1):
	_ensure_customer(customer)
	res = add_spec_to_transaction(
		spec_name,
		"Quotation",
		target_header={
			"quotation_to": "Customer",
			"party_name": customer,
			"company": COMPANY,
			"currency": "TZS",
			"selling_price_list": price_list,
		},
		existing_items=[],
	)
	qtn = frappe.get_doc("Quotation", res["name"])
	if piece_qty != 1:
		unit_area = flt(qtn.items[0].gf_area_m2 or 0.96, 6)
		qtn.items[0].qty = flt(unit_area * piece_qty, 6)
		qtn.save(ignore_permissions=True)
	qtn.submit()
	so = frappe.get_doc(make_sales_order(qtn.name))
	so.delivery_date = today()
	so.insert(ignore_permissions=True)
	so.submit()
	return qtn, so


class TestUAT6CostingScrapAndProfitability(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self._sp = f"sp_uat6_{self._testMethodName[-30:]}"
		frappe.db.savepoint(self._sp)
		self.settings = frappe.get_single("Glass Factory Settings")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point=self._sp)
		frappe.clear_document_cache("Glass Factory Settings", "Glass Factory Settings")
		super().tearDown()

	def _configure_tzs_settings(
		self,
		*,
		capitalize: int | None = None,
		default_waste_percent: float | None = None,
		op_rates: list[tuple] | None = None,
	):
		from glass_factory.glass_factory.settings_validation import get_area_uom

		area_uom = get_area_uom()
		_ensure_price_list(UAT6_BUY_PL, "TZS", buying=1)
		_ensure_price_list(UAT6_SELL_PL, "TZS", selling=1)
		_ensure_item_price(RAW_CODE, UAT6_BUY_PL, "TZS", "Nos", 83258.01, buying=1)
		_ensure_item_price(RAW_CODE, UAT6_SELL_PL, "TZS", area_uom, 15000.0, selling=1)

		s = frappe.get_single("Glass Factory Settings")
		s.default_buying_price_list = UAT6_BUY_PL
		s.default_selling_price_list = UAT6_SELL_PL
		cpls = [r for r in (s.get("currency_price_lists") or []) if r.currency != "TZS"]
		cpls.append({"currency": "TZS", "buying_price_list": UAT6_BUY_PL, "selling_price_list": UAT6_SELL_PL, "enabled": 1})
		s.set("currency_price_lists", cpls)
		if capitalize is not None:
			s.capitalize_processing_costs = 1 if capitalize else 0
		if default_waste_percent is not None:
			s.default_waste_percent = default_waste_percent
		if op_rates is not None:
			rates = [r for r in (s.get("operation_rates") or []) if r.currency != "TZS"]
			for op, basis, sell_rate, cost_rate, cost_set, enabled in op_rates:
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
			s.set("operation_rates", rates)
		s.save(ignore_permissions=True)
		frappe.clear_document_cache("Glass Factory Settings", "Glass Factory Settings")
		return s

	# ------------------------------------------------------------------
	# 1. OPERATION PRICING
	# ------------------------------------------------------------------
	def test_s1_auto_populate_rebuild_overrides_duplicate_cut_only_and_invalid_submit(self):
		# First draft save MUST auto-populate operation_pricing WITHOUT calling refresh_pricing()
		spec = _make_spec(length_mm=1200, width_mm=800, qty=1, polish=1, hole_count=2, temper=1)
		self.assertEqual([r.operation for r in spec.operation_pricing], ["Polish", "Hole", "Temper"])
		expected_sum = flt(sum(flt(r.cost_amount) for r in spec.operation_pricing), 2)
		self.assertAlmostEqual(flt(spec.processing_cost_per_piece), expected_sum, places=2)

		# Override Polish selling rate; internal cost must stay driven by Settings
		pol_row = next(r for r in spec.operation_pricing if r.operation == "Polish")
		orig_pol_cost_rate = flt(pol_row.cost_rate)
		pol_row.is_overridden = 1
		pol_row.rate = 9999.0
		spec.save(ignore_permissions=True)
		spec.reload()

		# Rebuild on dimension + count + operation change while preserving manual override
		spec.length_mm = 1500
		spec.hole_count = 4
		spec.temper = 0
		spec.bevel = 1
		spec.save(ignore_permissions=True)
		spec.reload()

		op_map = {r.operation: r for r in spec.operation_pricing}
		self.assertEqual(set(op_map.keys()), {"Polish", "Bevel", "Hole"})
		self.assertAlmostEqual(flt(op_map["Polish"].quantity), 4.6, places=4)
		self.assertEqual(cint(op_map["Polish"].is_overridden), 1)
		self.assertAlmostEqual(flt(op_map["Polish"].rate), 9999.0, places=2)
		self.assertAlmostEqual(flt(op_map["Polish"].cost_rate), orig_pol_cost_rate, places=2)
		self.assertEqual(flt(op_map["Hole"].quantity), 4.0)
		self.assertAlmostEqual(
			flt(spec.processing_cost_per_piece),
			flt(sum(flt(r.cost_amount) for r in spec.operation_pricing), 2),
			places=2,
		)

		# Duplicate spec -> clean Draft preserving same-currency manual override
		dup = frappe.copy_doc(spec)
		dup.insert(ignore_permissions=True)
		dup.reload()
		self.assertEqual(dup.docstatus, 0)
		self.assertEqual(dup.status, "Draft")
		self.assertEqual(cint(dup.items_generated), 0)
		dup_pol = next(r for r in dup.operation_pricing if r.operation == "Polish")
		self.assertEqual(cint(dup_pol.is_overridden), 1)
		self.assertAlmostEqual(flt(dup_pol.rate), 9999.0, places=2)
		dup.refresh_pricing()
		dup.reload()
		dup.generate_items()
		dup.reload()
		dup.submit()
		self.assertEqual(dup.docstatus, 1)

		# Cut-only spec (no operations) submits cleanly with empty operation_pricing
		cut_only = _make_spec(length_mm=1000, width_mm=500, qty=1, generate=True, submit=True)
		self.assertEqual(cut_only.docstatus, 1)
		self.assertEqual(len(cut_only.operation_pricing or []), 0)
		self.assertEqual(flt(cut_only.processing_cost_per_piece), 0.0)

		# Invalid submission matrix — corrupt directly in DB so draft validate() does not heal it
		def _assert_submit_rejected(mut_fn, label: str):
			bad = _make_spec(length_mm=1200, width_mm=800, qty=1, polish=1, hole_count=2, generate=True)
			mut_fn(bad)
			bad.reload()
			with self.assertRaises(frappe.ValidationError, msg=f"Expected submit rejection for: {label}"):
				bad.submit()

		# (a) Missing all operation_pricing rows when ops selected
		_assert_submit_rejected(
			lambda d: frappe.db.delete("Glass Spec Operation Pricing", {"parent": d.name}),
			"missing all rows",
		)
		# (b) Incomplete rows (one selected op deleted)
		_assert_submit_rejected(
			lambda d: frappe.db.delete("Glass Spec Operation Pricing", {"parent": d.name, "operation": "Hole"}),
			"incomplete rows",
		)
		# (c) Duplicate operation row
		def _dup_row(d):
			clone = frappe.copy_doc(d.operation_pricing[0])
			clone.parent = d.name
			clone.parenttype = "Glass Product Specification"
			clone.parentfield = "operation_pricing"
			clone.idx = len(d.operation_pricing) + 1
			clone.docstatus = 0
			clone.db_insert()
		_assert_submit_rejected(_dup_row, "duplicate operation row")
		# (d) Unselected extra operation row
		def _extra_row(d):
			extra = frappe.get_doc(
				{
					"doctype": "Glass Spec Operation Pricing",
					"parent": d.name,
					"parenttype": "Glass Product Specification",
					"parentfield": "operation_pricing",
					"idx": len(d.operation_pricing) + 1,
					"operation": "Temper",
					"operation_label": "Temper",
					"pricing_basis": "Per Square Meter",
					"quantity": 0.96,
					"rate": 1000.0,
					"amount": 960.0,
					"cost_rate": 500.0,
					"cost_amount": 480.0,
					"currency": "TZS",
				}
			)
			extra.db_insert()
		_assert_submit_rejected(_extra_row, "extra unselected op row")
		# (e) Wrong pricing basis / quantity
		_assert_submit_rejected(
			lambda d: frappe.db.set_value("Glass Spec Operation Pricing", d.operation_pricing[0].name, "quantity", 99.0),
			"wrong quantity",
		)
		_assert_submit_rejected(
			lambda d: frappe.db.set_value("Glass Spec Operation Pricing", d.operation_pricing[0].name, "pricing_basis", "Per Unit"),
			"wrong pricing_basis",
		)
		# (f) sum(cost_amount) != processing_cost_per_piece
		_assert_submit_rejected(
			lambda d: frappe.db.set_value("Glass Product Specification", d.name, "processing_cost_per_piece", flt(d.processing_cost_per_piece) + 100.0),
			"cost_amount sum mismatch",
		)
		# (g) Non-empty operation_pricing on cut-only spec
		cut_bad = _make_spec(length_mm=1000, width_mm=500, qty=1, generate=True)
		frappe.get_doc(
			{
				"doctype": "Glass Spec Operation Pricing",
				"parent": cut_bad.name,
				"parenttype": "Glass Product Specification",
				"parentfield": "operation_pricing",
				"idx": 1,
				"operation": "Polish",
				"operation_label": "Polish",
				"pricing_basis": "Per Edge Meter",
				"quantity": 3.0,
				"rate": 1000.0,
				"amount": 3000.0,
				"cost_rate": 500.0,
				"cost_amount": 1500.0,
				"currency": "TZS",
			}
		).db_insert()
		cut_bad.reload()
		with self.assertRaises(frappe.ValidationError):
			cut_bad.submit()

	def test_s1_historical_spec_00005_uses_saved_parent_processing_cost(self):
		# Even after changing live Settings rates, reports MUST return saved parent 151.00 for GF-SPEC-2026-00005
		self._configure_tzs_settings(
			op_rates=[
				("Polish", "Per Edge Meter", 9999.0, 8888.0, 1, 1),
				("Bevel", "Per Edge Meter", 9999.0, 8888.0, 1, 1),
				("Hole", "Per Unit", 9999.0, 8888.0, 1, 1),
				("Slot", "Per Unit", 9999.0, 8888.0, 1, 1),
			]
		)
		_c, sum_rows, *_ = run_spec_summary({"company": COMPANY})
		_c, cm_rows, *_ = run_costing_margin({"company": COMPANY, "document_status": "Submitted"})
		_c, pc_rows, *_ = run_processing_cost({"company": COMPANY, "document_status": "Submitted"})

		s5 = next(r for r in sum_rows if r["specification"] == "GF-SPEC-2026-00005")
		self.assertEqual(flt(s5["material_cost"], 2), 60000.0)
		self.assertEqual(flt(s5["processing_cost"], 2), 151.0)
		self.assertEqual(flt(s5["total_cost"], 2), 60151.0)
		self.assertEqual(flt(s5["selling_amount"], 2), 90301.98)
		self.assertEqual(flt(s5["gross_profit"], 2), 30150.98)

		c5 = next(r for r in cm_rows if r["specification"] == "GF-SPEC-2026-00005")
		self.assertEqual(flt(c5["material_cost"], 2), 60000.0)
		self.assertEqual(flt(c5["processing_cost"], 2), 151.0)
		self.assertEqual(flt(c5["finished_cost"], 2), 60151.0)
		self.assertEqual(flt(c5["selling_amount"], 2), 90301.98)
		self.assertEqual(flt(c5["gross_profit"], 2), 30150.98)

		p5_rows = [r for r in pc_rows if r["specification"] == "GF-SPEC-2026-00005"]
		self.assertEqual(len(p5_rows), 1)
		self.assertEqual(flt(p5_rows[0]["cost_amount"], 2), 151.0)
		self.assertEqual(p5_rows[0]["document_status"], "Submitted")

	# ------------------------------------------------------------------
	# 2. WASTE PERCENTAGE
	# ------------------------------------------------------------------
	def test_s2_waste_percent_settings_defaults_boundaries_formula_and_historical_safety(self):
		# Settings boundary validation: 0 <= default_waste_percent < 100
		for bad in (-1.0, 100.0, 120.0):
			with self.assertRaises(frappe.ValidationError):
				self._configure_tzs_settings(default_waste_percent=bad)
		for good in (0.0, 4.94, 99.99):
			s = self._configure_tzs_settings(default_waste_percent=good)
			self.assertAlmostEqual(flt(s.default_waste_percent), good, places=2)

		# Draft initializes from Settings.default_waste_percent when unspecified
		self._configure_tzs_settings(default_waste_percent=4.94)
		spec_init = _make_spec(length_mm=3000, width_mm=2000, qty=1, polish=1, bevel=1, hole_count=3, slot_count=2)
		self.assertAlmostEqual(flt(spec_init.waste_percent), 4.94, places=2)

		# Explicit 0 overrides Settings default
		spec_zero = _make_spec(
			length_mm=3000, width_mm=2000, qty=1, polish=1, bevel=1, hole_count=3, slot_count=2, waste_percent=0
		)
		self.assertEqual(flt(spec_zero.waste_percent), 0.0)

		# Draft boundary validation
		for bad in (-0.5, 100.0, 150.0):
			spec_zero.waste_percent = bad
			with self.assertRaises(frappe.ValidationError):
				spec_zero.save(ignore_permissions=True)
		spec_zero.reload()

		# Controlled replica of GF-SPEC-2026-00006 (raw=60,000, proc=16,400, selling=136,500)
		spec_zero.manual_selling_rate_per_m2 = flt(136500.0 / 6.0, 2)
		spec_zero.waste_percent = 0.0
		spec_zero.save(ignore_permissions=True)
		spec_zero.reload()
		self.assertAlmostEqual(flt(spec_zero.raw_cost_per_finished_piece), 60000.0, places=2)
		self.assertAlmostEqual(flt(spec_zero.processing_cost_per_piece), 16400.0, places=2)
		self.assertAlmostEqual(flt(spec_zero.adjusted_material_cost_per_piece), 60000.0, places=2)
		self.assertAlmostEqual(flt(spec_zero.estimated_cost_per_piece), 76400.0, places=2)
		self.assertAlmostEqual(flt(spec_zero.rate_per_piece), 136500.0, places=2)
		self.assertAlmostEqual(flt(spec_zero.gross_profit_per_piece), 60100.0, places=2)

		saved_selling_rate = flt(spec_zero.selling_rate_per_m2)
		saved_rate_per_piece = flt(spec_zero.rate_per_piece)
		saved_amount = flt(spec_zero.amount)

		# Apply 4.94% waste -> estimated cost 79,518.03, selling & overrides untouched
		spec_zero.waste_percent = 4.94
		spec_zero.save(ignore_permissions=True)
		spec_zero.reload()
		self.assertAlmostEqual(flt(spec_zero.adjusted_material_cost_per_piece), 63118.03, delta=0.01)
		self.assertAlmostEqual(flt(spec_zero.estimated_cost_per_piece), 79518.03, delta=0.01)
		self.assertAlmostEqual(flt(spec_zero.gross_profit_per_piece), 56981.97, delta=0.01)
		self.assertAlmostEqual(flt(spec_zero.gross_profit_percent), 41.75, delta=0.02)
		self.assertEqual(flt(spec_zero.selling_rate_per_m2), saved_selling_rate)
		self.assertEqual(flt(spec_zero.rate_per_piece), saved_rate_per_piece)
		self.assertEqual(flt(spec_zero.amount), saved_amount)
		self.assertEqual(cint(spec_zero.price_override), 1)

		# Changing Settings.default_waste_percent MUST NOT recalculate historical GF-SPEC-2026-00006
		self._configure_tzs_settings(default_waste_percent=10.0)
		sp6 = frappe.get_doc("Glass Product Specification", "GF-SPEC-2026-00006")
		self.assertEqual(flt(sp6.waste_percent), 0.0)
		self.assertEqual(flt(sp6.estimated_cost_per_piece), 76400.0)
		_c, cm_rows, *_ = run_costing_margin({"company": COMPANY, "document_status": "Submitted"})
		c6 = next(r for r in cm_rows if r["specification"] == "GF-SPEC-2026-00006")
		self.assertEqual(flt(c6["material_cost"], 2), 60000.0)
		self.assertEqual(flt(c6["finished_cost"], 2), 76400.0)

	# ------------------------------------------------------------------
	# 3. DOCUMENT STATUS FILTER & SUBMITTED TOTALS
	# ------------------------------------------------------------------
	def test_s3_document_status_filter_and_submitted_totals(self):
		# Create a cancelled spec to verify it is always excluded under Submitted, Draft, and All
		can_spec = _make_spec(length_mm=800, width_mm=600, qty=1, polish=1, generate=True, submit=True)
		can_spec.cancel()

		# Default (omitted) == Submitted
		_c, cm_def, _m, _ch, cm_def_sum = run_costing_margin({"company": COMPANY})
		_c, cm_sub, _m, _ch, cm_sub_sum = run_costing_margin({"company": COMPANY, "document_status": "Submitted"})
		self.assertEqual(len(cm_def), len(cm_sub))
		self.assertTrue(all(r["document_status"] == "Submitted" for r in cm_sub))
		sub_names = {r["specification"] for r in cm_sub}
		self.assertTrue({"GF-SPEC-2026-00003", "GF-SPEC-2026-00005", "GF-SPEC-2026-00006"}.issubset(sub_names))
		self.assertNotIn("GF-SPEC-2026-00004", sub_names)
		self.assertNotIn(can_spec.name, sub_names)

		# Exact submitted totals for 00003, 00005, 00006
		live3 = [r for r in cm_sub if r["specification"] in ("GF-SPEC-2026-00003", "GF-SPEC-2026-00005", "GF-SPEC-2026-00006")]
		self.assertAlmostEqual(sum(flt(r["material_cost"]) for r in live3), 129600.00, places=2)
		self.assertAlmostEqual(sum(flt(r["processing_cost"]) for r in live3), 22951.00, places=2)
		self.assertAlmostEqual(sum(flt(r["finished_cost"]) for r in live3), 152551.00, places=2)
		self.assertAlmostEqual(sum(flt(r["selling_amount"]) for r in live3), 254001.98, places=2)
		self.assertAlmostEqual(sum(flt(r["gross_profit"]) for r in live3), 101450.98, places=2)

		# Summary card matches exact row totals
		card_map = {c["label"]: c["value"] for c in cm_def_sum}
		self.assertIn("129,600.00", card_map.get("Total Material Cost", ""))
		self.assertIn("22,951.00", card_map.get("Total Processing Cost", ""))
		self.assertIn("152,551.00", card_map.get("Total Finished Cost", ""))
		self.assertIn("254,001.98", card_map.get("Total Selling Amount", ""))
		self.assertIn("101,450.98", card_map.get("Gross Profit", ""))

		# Draft filter
		_c, cm_draft, *_ = run_costing_margin({"company": COMPANY, "document_status": "Draft"})
		draft_names = {r["specification"] for r in cm_draft}
		self.assertTrue(all(r["document_status"] == "Draft" for r in cm_draft))
		self.assertIn("GF-SPEC-2026-00004", draft_names)
		self.assertNotIn("GF-SPEC-2026-00003", draft_names)
		self.assertNotIn(can_spec.name, draft_names)

		# All filter (0, 1 only; cancelled excluded)
		_c, cm_all, *_ = run_costing_margin({"company": COMPANY, "document_status": "All"})
		all_names = {r["specification"] for r in cm_all}
		self.assertIn("GF-SPEC-2026-00003", all_names)
		self.assertIn("GF-SPEC-2026-00004", all_names)
		self.assertNotIn(can_spec.name, all_names)

		# Glass Processing Cost Report document_status filter
		_c, pc_sub, *_ = run_processing_cost({"company": COMPANY, "document_status": "Submitted"})
		self.assertTrue(all(r["document_status"] == "Submitted" for r in pc_sub))
		self.assertNotIn(can_spec.name, {r["specification"] for r in pc_sub})
		draft_ops = _make_spec(length_mm=700, width_mm=500, qty=1, polish=1)
		_c, pc_draft, *_ = run_processing_cost({"company": COMPANY, "document_status": "Draft"})
		self.assertTrue(all(r["document_status"] == "Draft" for r in pc_draft))
		self.assertIn(draft_ops.name, {r["specification"] for r in pc_draft})
		_c, pc_all, *_ = run_processing_cost({"company": COMPANY, "document_status": "All"})
		pc_all_names = {r["specification"] for r in pc_all}
		self.assertIn("GF-SPEC-2026-00005", pc_all_names)
		self.assertIn(draft_ops.name, pc_all_names)
		self.assertNotIn(can_spec.name, pc_all_names)

	# ------------------------------------------------------------------
	# 4. ESTIMATED VS ACTUAL COSTING
	# ------------------------------------------------------------------
	def test_s4_estimated_vs_actual_live_00005_00006_and_controlled_flows(self):
		_c, cm_rows, *_ = run_costing_margin({"company": COMPANY, "document_status": "Submitted"})
		c5 = next(r for r in cm_rows if r["specification"] == "GF-SPEC-2026-00005")
		c6 = next(r for r in cm_rows if r["specification"] == "GF-SPEC-2026-00006")

		# 00005 and 00006 share the exact same finished item — 00005 MUST stay blank (None)
		for fld in (
			"actual_material_cost", "actual_processing_cost", "actual_finished_cost",
			"allocated_scrap_cost", "cost_variance", "cost_variance_percent",
			"actual_gross_profit", "actual_margin_percent",
		):
			self.assertIsNone(c5.get(fld), f"GF-SPEC-2026-00005 {fld} must be None (no item_code leakage)")

		self.assertAlmostEqual(flt(c6["actual_material_cost"]), 63120.49, places=2)
		self.assertAlmostEqual(flt(c6["actual_processing_cost"]), 16400.00, places=2)
		self.assertAlmostEqual(flt(c6["actual_finished_cost"]), 79520.49, places=2)
		self.assertAlmostEqual(flt(c6["allocated_scrap_cost"]), 3120.49, places=2)
		self.assertAlmostEqual(flt(c6["cost_variance"]), 3120.49, places=2)
		self.assertAlmostEqual(flt(c6["cost_variance_percent"]), 4.08, places=2)
		self.assertAlmostEqual(flt(c6["actual_gross_profit"]), 56979.51, places=2)
		self.assertAlmostEqual(flt(c6["actual_margin_percent"]), 41.74, places=2)

		# Controlled E2E: Cap OFF (actual_processing_cost == 0.0, NOT None), partial production (2 of 3),
		# partial delivery + invoice + sales return + credit note
		s = self._configure_tzs_settings(
			capitalize=0,
			default_waste_percent=0.0,
			op_rates=[
				("Polish", "Per Edge Meter", 1000.0, 500.0, 1, 1),
				("Hole", "Per Unit", 2000.0, 1000.0, 1, 1),
			],
		)
		_receive_raw(s, "UAT6-S4-RAW-1", qty=1, rate=83258.01)
		_receive_raw(s, "UAT6-S4-RAW-2", qty=1, rate=83258.01)
		spec = _make_spec(
			customer=UAT6_CUST, price_list=UAT6_SELL_PL,
			length_mm=1200, width_mm=800, qty=3, polish=1, hole_count=2, generate=True, submit=True,
		)
		_qtn, so = _make_qtn_so(spec.name, customer=UAT6_CUST, price_list=UAT6_SELL_PL, piece_qty=3)

		# Batch 1: cut 1 pc, process 1 pc
		cj1 = make_cutting_job(so.name)
		cj1.pieces[0].qty_assigned = 1
		cj1.pieces[0].qty_cut = 1
		cj1.source_sheets[0].batch_no = "UAT6-S4-RAW-1"
		cj1.source_sheets[0].qty_consumed = 1
		cj1.source_sheets[0].remnant_length_mm = 3201
		cj1.source_sheets[0].remnant_width_mm = 2100
		cj1.source_sheets[0].remnant_qty = 1
		cj1.source_sheets[0].scrap_qty = flt(8.325801 - 0.96 - (3.201 * 2.1), 6)
		cj1.save(ignore_permissions=True)
		cj1.submit()
		r1a = frappe.get_doc("Stock Entry", cj1.create_repack_stock_entry()["stock_entry"])
		cj1.submit_repack_stock_entry()
		gpj1 = frappe.get_doc("Glass Processing Job", cj1.start_processing()["processing_job"])
		for op in gpj1.operations:
			op.status = "Completed"
		gpj1.save(ignore_permissions=True)
		gpj1.submit()
		r2a = frappe.get_doc("Stock Entry", gpj1.create_repack_stock_entry()["stock_entry"])
		gpj1.submit_repack_stock_entry()
		fin_batch_1 = next(r.batch_no for r in r2a.items if r.t_warehouse and r.gf_source_item_role == "Final")

		# Batch 2: cut 1 pc, process 1 pc (total produced = 2 of 3 SO pieces)
		cj2 = make_cutting_job(so.name)
		cj2.pieces[0].qty_assigned = 1
		cj2.pieces[0].qty_cut = 1
		cj2.source_sheets[0].batch_no = "UAT6-S4-RAW-2"
		cj2.source_sheets[0].qty_consumed = 1
		cj2.source_sheets[0].remnant_length_mm = 3201
		cj2.source_sheets[0].remnant_width_mm = 2100
		cj2.source_sheets[0].remnant_qty = 1
		cj2.source_sheets[0].scrap_qty = flt(8.325801 - 0.96 - (3.201 * 2.1), 6)
		cj2.save(ignore_permissions=True)
		cj2.submit()
		cj2.create_repack_stock_entry()
		cj2.submit_repack_stock_entry()
		gpj2 = frappe.get_doc("Glass Processing Job", cj2.start_processing()["processing_job"])
		for op in gpj2.operations:
			op.status = "Completed"
		gpj2.save(ignore_permissions=True)
		gpj2.submit()
		r2b = frappe.get_doc("Stock Entry", gpj2.create_repack_stock_entry()["stock_entry"])
		gpj2.submit_repack_stock_entry()

		# Deliver & invoice 1 pc from Batch 1 and 1 pc from Batch 2 (partial vs 3-pc SO)
		dn = frappe.get_doc(make_delivery_note(so.name))
		dn.posting_date = today()
		dn.items[0].qty = 0.96
		dn.items[0].warehouse = s.final_goods_warehouse
		dn.items[0].batch_no = fin_batch_1
		dn.items[0].use_serial_batch_fields = 1
		dn.insert(ignore_permissions=True)
		dn.submit()
		si1 = frappe.get_doc(make_sales_invoice(dn.name))
		si1.posting_date = today()
		si1.insert(ignore_permissions=True)
		si1.submit()

		fin_batch_2 = next(r.batch_no for r in r2b.items if r.t_warehouse and r.gf_source_item_role == "Final")
		dn2 = frappe.get_doc(make_delivery_note(so.name))
		dn2.posting_date = today()
		dn2.items[0].qty = 0.96
		dn2.items[0].warehouse = s.final_goods_warehouse
		dn2.items[0].batch_no = fin_batch_2
		dn2.items[0].use_serial_batch_fields = 1
		dn2.insert(ignore_permissions=True)
		dn2.submit()
		si2 = frappe.get_doc(make_sales_invoice(dn2.name))
		si2.posting_date = today()
		si2.insert(ignore_permissions=True)
		si2.submit()

		# Return 1 pc on DN2 & credit note on SI2 (net delivered & invoiced = 1 pc!)
		dn_ret = frappe.get_doc(make_dn_return(dn2.name))
		dn_ret.posting_date = today()
		dn_ret.items[0].qty = -0.96
		dn_ret.insert(ignore_permissions=True)
		dn_ret.submit()
		cn = frappe.get_doc(make_credit_note(si2.name))
		cn.posting_date = today()
		cn.items[0].qty = -0.96
		cn.insert(ignore_permissions=True)
		cn.submit()

		_c, rows, *_ = run_costing_margin({"company": COMPANY, "customer": UAT6_CUST, "document_status": "Submitted"})
		row = next(r for r in rows if r["specification"] == spec.name)

		# Cap OFF: legitimate 0.0 (NOT None!)
		self.assertEqual(row["actual_processing_cost"], 0.0)
		expected_act_mat = flt(
			sum(flt(r.basic_amount) for se in (r2a, r2b) for r in se.items if r.t_warehouse and r.gf_source_item_role == "Final"),
			2,
		)
		self.assertAlmostEqual(flt(row["actual_material_cost"]), expected_act_mat, places=2)
		self.assertAlmostEqual(flt(row["actual_finished_cost"]), expected_act_mat, places=2)
		# Variance MUST compare 2 produced pcs actual vs 2 produced pcs estimate (NOT 3 ordered pcs!)
		est_for_2 = flt((flt(spec.raw_cost_per_finished_piece) + flt(spec.processing_cost_per_piece)) * 2, 2)
		self.assertAlmostEqual(flt(row["cost_variance"]), flt(expected_act_mat - est_for_2, 2), places=2)
		# Net invoiced = SI1 only (1 pc) because SI2 + CN cancel out!
		si1_cogs = flt(
			frappe.db.sql(
				"SELECT COALESCE(SUM(-stock_value_difference), 0) FROM `tabStock Ledger Entry` "
				"WHERE voucher_type='Delivery Note' AND voucher_no=%s AND is_cancelled=0",
				(dn.name,),
			)[0][0],
			2,
		)
		self.assertAlmostEqual(flt(row["actual_gross_profit"]), flt(si1.net_total - si1_cogs, 2), places=2)

		# Cancel SI1 -> remaining SI2 (+1 pc) and CN (-1 pc) net out to legitimate 0.0
		si1.reload()
		si1.cancel()
		_c, rows_after, *_ = run_costing_margin({"company": COMPANY, "customer": UAT6_CUST, "document_status": "Submitted"})
		row_after = next(r for r in rows_after if r["specification"] == spec.name)
		self.assertEqual(row_after["actual_gross_profit"], 0.0)

		# Cancel CN and SI2 -> no active invoices remain, so actual_gross_profit is blank (None)
		cn.reload()
		cn.cancel()
		si2.reload()
		si2.cancel()
		_c, rows_none, *_ = run_costing_margin({"company": COMPANY, "customer": UAT6_CUST, "document_status": "Submitted"})
		row_none = next(r for r in rows_none if r["specification"] == spec.name)
		self.assertIsNone(row_none["actual_gross_profit"])

		# Permission guard: Glass Sales User cannot run cost reports
		sales_user = _make_user("uat6-sales@eagle.local", "Glass Sales User")
		frappe.set_user(sales_user)
		with self.assertRaises(frappe.PermissionError):
			run_query_report("Glass Costing and Margin Report", {"company": COMPANY})
		frappe.set_user("Administrator")

	# ------------------------------------------------------------------
	# 5. SCRAP COST REPORTING (LIVE + MULTI-SHEET / MULTI-RATE / MULTI-SPEC)
	# ------------------------------------------------------------------
	def test_s5_scrap_cost_reporting_live_and_multi_sheet_multi_rate_multi_spec(self):
		_c, y_rows, _m, _ch, y_sum = run_yield_waste({"company": COMPANY, "cutting_job": "GF-CUT-2026-00005"})
		y5 = next(r for r in y_rows if r["cutting_job"] == "GF-CUT-2026-00005")
		self.assertAlmostEqual(flt(y5["raw_area_m2"]), 8.325801, places=6)
		self.assertAlmostEqual(flt(y5["finished_area_m2"]), 6.000000, places=6)
		self.assertAlmostEqual(flt(y5["remnant_area_m2"]), 1.914198, places=6)
		self.assertAlmostEqual(flt(y5["waste_area_m2"]), 0.411603, places=6)
		self.assertAlmostEqual(flt(y5["posted_scrap_m2"]), 0.412, places=3)
		self.assertAlmostEqual(flt(y5["total_scrap_cost"]), 4116.03, places=2)
		self.assertTrue(any("Total Scrap Cost" in c["label"] and "4,116.03" in c["value"] for c in y_sum))

		# Multi-sheet, multi-rate, multi-spec Cutting Job
		s = self._configure_tzs_settings(capitalize=0, default_waste_percent=0.0)
		_receive_raw(s, "UAT6-MS-RAW-A", qty=1, rate=83258.01)   # 10,000 TZS/m2
		_receive_raw(s, "UAT6-MS-RAW-B", qty=1, rate=99909.61)   # 12,000 TZS/m2

		spec_a = _make_spec(customer=UAT6_CUST, price_list=UAT6_SELL_PL, length_mm=2000, width_mm=1500, qty=1, generate=True, submit=True)
		spec_b = _make_spec(customer=UAT6_CUST, price_list=UAT6_SELL_PL, length_mm=2500, width_mm=1600, qty=1, generate=True, submit=True)
		res_q = add_spec_to_transaction(
			spec_a.name, "Quotation",
			target_header={"quotation_to": "Customer", "party_name": UAT6_CUST, "company": COMPANY, "currency": "TZS", "selling_price_list": UAT6_SELL_PL},
			existing_items=[],
		)
		add_spec_to_transaction(spec_b.name, "Quotation", target_name=res_q["name"])
		qtn = frappe.get_doc("Quotation", res_q["name"])
		qtn.submit()
		so = frappe.get_doc(make_sales_order(qtn.name))
		so.delivery_date = today()
		so.insert(ignore_permissions=True)
		so.submit()

		cj = make_cutting_job(so.name)
		cj.source_sheets[0].batch_no = "UAT6-MS-RAW-A"
		cj.source_sheets[0].qty_consumed = 1
		# Add 2nd source sheet row manually with different rate
		cj.append(
			"source_sheets",
			{
				"item_code": RAW_CODE,
				"warehouse": s.raw_warehouse,
				"qty_consumed": 1,
				"source_role": "Raw Sheet",
				"length_mm": 3201,
				"width_mm": 2601,
				"batch_no": "UAT6-MS-RAW-B",
			},
		)
		# Total raw = 16.651602 m2; produced = 3.0 + 4.0 = 7.0 m2; remnant = 3.201 * 2.5 = 8.0025 m2; waste = 1.649102 m2
		cj.source_sheets[0].remnant_length_mm = 3201
		cj.source_sheets[0].remnant_width_mm = 2500
		cj.source_sheets[0].remnant_qty = 1
		cj.source_sheets[0].scrap_qty = flt(16.651602 - 7.0 - 8.0025, 6)
		cj.save(ignore_permissions=True)
		cj.submit()
		r1 = frappe.get_doc("Stock Entry", cj.create_repack_stock_entry()["stock_entry"])
		cj.submit_repack_stock_entry()

		blended_rate = flt((83258.01 + 99909.61) / 16.651602, 6)
		expected_total_scrap = flt(blended_rate * 1.649102, 2)

		_c, ym_rows, *_ = run_yield_waste({"company": COMPANY, "cutting_job": cj.name})
		ym = next(r for r in ym_rows if r["cutting_job"] == cj.name)
		self.assertAlmostEqual(flt(ym["total_scrap_cost"]), expected_total_scrap, delta=0.05)

		# Allocated scrap across spec_a + spec_b + remnant MUST equal total_scrap_cost (no double count)
		out_by_role = {}
		for r in r1.items:
			if r.t_warehouse:
				out_by_role.setdefault(r.gf_source_item_role, []).append(r)
		rem_val = sum(flt(r.basic_amount) for r in out_by_role.get("Remnant", []))
		rem_absorbed = flt(rem_val - 8.0025 * blended_rate, 2)
		spec_allocs = {}
		for r in out_by_role.get("Cut WIP", []):
			area = 3.0 if r.gf_glass_specification == spec_a.name else 4.0
			spec_allocs[r.gf_glass_specification] = flt(flt(r.basic_amount) - area * blended_rate, 2)
		self.assertAlmostEqual(sum(spec_allocs.values()) + rem_absorbed, expected_total_scrap, delta=0.05)

	# ------------------------------------------------------------------
	# 6. ACCOUNTING REGRESSION
	# ------------------------------------------------------------------
	def test_s6_accounting_regression_warehouse_accounts_and_live_vouchers(self):
		for wh in (
			"Glass Raw Stock - EML",
			"Glass Cut WIP - EML",
			"Glass Remnants - EML",
			"Glass Scrap - EML",
			"Glass Final Goods - EML",
		):
			self.assertEqual(frappe.db.get_value("Warehouse", wh, "account"), wh)

		def _gl_map(vtype, vno):
			return {
				r.account: flt(r.debit - r.credit, 2)
				for r in frappe.db.sql(
					"SELECT account, SUM(debit) AS debit, SUM(credit) AS credit "
					"FROM `tabGL Entry` WHERE voucher_type=%s AND voucher_no=%s AND is_cancelled=0 GROUP BY account",
					(vtype, vno),
					as_dict=True,
				)
			}

		gl16 = _gl_map("Stock Entry", "MAT-STE-2026-00016")
		self.assertAlmostEqual(gl16.get("Glass Raw Stock - EML", 0.0), -83258.01, places=2)
		self.assertAlmostEqual(gl16.get("Glass Cut WIP - EML", 0.0), 63120.49, places=2)
		self.assertAlmostEqual(gl16.get("Glass Remnants - EML", 0.0), 20137.52, places=2)
		scrap_val = flt(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_type": "Stock Entry", "voucher_no": "MAT-STE-2026-00016", "item_code": "Glass Scrap", "is_cancelled": 0},
				"stock_value_difference",
			),
			2,
		)
		self.assertEqual(scrap_val, 0.0)

		gl17 = _gl_map("Stock Entry", "MAT-STE-2026-00017")
		self.assertAlmostEqual(gl17.get("Glass Cut WIP - EML", 0.0), -63120.49, places=2)
		self.assertAlmostEqual(gl17.get("Glass Final Goods - EML", 0.0), 79520.49, places=2)
		self.assertAlmostEqual(gl17.get("Expenses Included In Valuation - EML", 0.0), -16400.00, places=2)

		_c, cm_rows, *_ = run_costing_margin({"company": COMPANY, "document_status": "Submitted"})
		c6 = next(r for r in cm_rows if r["specification"] == "GF-SPEC-2026-00006")
		self.assertAlmostEqual(flt(c6["selling_amount"]), 136500.00, places=2)
		self.assertAlmostEqual(flt(c6["actual_finished_cost"]), 79520.49, places=2)
		self.assertAlmostEqual(flt(c6["cost_variance"]), 3120.49, places=2)
		self.assertAlmostEqual(flt(c6["cost_variance_percent"]), 4.08, places=2)
		self.assertAlmostEqual(flt(c6["actual_gross_profit"]), 56979.51, places=2)
		self.assertAlmostEqual(flt(c6["actual_margin_percent"]), 41.74, places=2)

	# ------------------------------------------------------------------
	# 7. FINAL CODE REVIEW EDGE CASES
	# ------------------------------------------------------------------
	def test_s7_code_review_edge_cases_multi_so_advance_invoice_credit_note_permissions_and_scrap_independence(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice as make_si_from_so
		from glass_factory.glass_factory.doctype.glass_product_specification.glass_product_specification import (
			get_default_waste_percent,
		)

		s = self._configure_tzs_settings(
			capitalize=0,
			default_waste_percent=0.0,
			op_rates=[
				("Polish", "Per Edge Meter", 1000.0, 500.0, 1, 1),
				("Hole", "Per Unit", 2000.0, 1000.0, 1, 1),
			],
		)
		_receive_raw(s, "UAT6-S7-RAW-1", qty=1, rate=83258.01)

		# Spec with explicit waste_percent = 4.94% -> verifies Allocated Scrap Cost is independent of waste %
		spec = _make_spec(
			customer=UAT6_CUST, price_list=UAT6_SELL_PL,
			length_mm=3000, width_mm=2000, qty=1, polish=1, hole_count=2,
			waste_percent=4.94, generate=True, submit=True,
		)
		# Direct submit with corrupted waste_percent >= 100 MUST be rejected
		bad_w = _make_spec(customer=UAT6_CUST, price_list=UAT6_SELL_PL, length_mm=1000, width_mm=500, qty=1, generate=True)
		frappe.db.set_value("Glass Product Specification", bad_w.name, "waste_percent", 100.0, update_modified=False)
		bad_w.reload()
		with self.assertRaises(frappe.ValidationError):
			bad_w.submit()

		# Two separate Sales Orders referencing the SAME specification
		_q1, so1 = _make_qtn_so(spec.name, customer=UAT6_CUST, price_list=UAT6_SELL_PL, piece_qty=1)
		_q2, so2 = _make_qtn_so(spec.name, customer=UAT6_CUST, price_list=UAT6_SELL_PL, piece_qty=1)

		# Advance invoice on SO2 BEFORE any delivery -> actual_gross_profit MUST remain None (never overstated)
		adv_si = frappe.get_doc(make_si_from_so(so2.name))
		adv_si.posting_date = today()
		adv_si.insert(ignore_permissions=True)
		adv_si.submit()

		# Produce, deliver, and invoice SO1 (physical remnant 3201x598 -> scrap 0.411603 m2, rate 10,000/m2)
		cj = make_cutting_job(so1.name)
		cj.source_sheets[0].batch_no = "UAT6-S7-RAW-1"
		cj.source_sheets[0].qty_consumed = 1
		cj.source_sheets[0].remnant_length_mm = 3201
		cj.source_sheets[0].remnant_width_mm = 598
		cj.source_sheets[0].remnant_qty = 1
		cj.source_sheets[0].scrap_qty = 0.411603
		cj.save(ignore_permissions=True)
		cj.submit()
		r1 = frappe.get_doc("Stock Entry", cj.create_repack_stock_entry()["stock_entry"])
		cj.submit_repack_stock_entry()

		gpj = frappe.get_doc("Glass Processing Job", cj.start_processing()["processing_job"])
		for op in gpj.operations:
			op.status = "Completed"
		gpj.save(ignore_permissions=True)
		gpj.submit()
		r2 = frappe.get_doc("Stock Entry", gpj.create_repack_stock_entry()["stock_entry"])
		gpj.submit_repack_stock_entry()
		fin_batch = next(r.batch_no for r in r2.items if r.t_warehouse and r.gf_source_item_role == "Final")

		dn1 = frappe.get_doc(make_delivery_note(so1.name))
		dn1.posting_date = today()
		dn1.items[0].warehouse = s.final_goods_warehouse
		dn1.items[0].batch_no = fin_batch
		dn1.items[0].use_serial_batch_fields = 1
		dn1.insert(ignore_permissions=True)
		dn1.submit()

		si1 = frappe.get_doc(make_sales_invoice(dn1.name))
		si1.posting_date = today()
		si1.insert(ignore_permissions=True)
		si1.submit()

		# Return credit note for 1 whole piece (-6.0 m2) with blank so_detail linked strictly via sales_invoice_item
		cn1 = frappe.get_doc(make_credit_note(si1.name))
		cn1.posting_date = today()
		cn1.items[0].qty = -6.0
		cn1.items[0].so_detail = None
		cn1.insert(ignore_permissions=True)
		cn1.submit()

		# Check report attribution for SO1 vs SO2
		_c, rows, *_ = run_costing_margin({"company": COMPANY, "customer": UAT6_CUST, "document_status": "Submitted"})
		r_so1 = next(r for r in rows if r["sales_order"] == so1.name)
		r_so2 = next(r for r in rows if r["sales_order"] == so2.name)

		# SO2 has advance invoice only -> NO actual production, NO scrap, NO actual profit
		self.assertIsNone(r_so2["actual_finished_cost"])
		self.assertIsNone(r_so2["allocated_scrap_cost"])
		self.assertIsNone(r_so2["actual_gross_profit"])

		# SO1 allocated_scrap_cost equals physical Cut WIP - nominal (3,120.49), independent of 4.94% waste_percent
		cut_row = next(r for r in r1.items if r.t_warehouse and r.gf_source_item_role == "Cut WIP")
		self.assertAlmostEqual(flt(r_so1["allocated_scrap_cost"]), flt(cut_row.basic_amount - 60000.0, 2), places=2)
		self.assertAlmostEqual(flt(r_so1["allocated_scrap_cost"]), 3120.49, places=2)

		# SO1 net sales & COGS reflect full-piece credit note resolved via sales_invoice_item (exact legitimate 0.0)
		expected_net_sales = flt(si1.net_total + cn1.net_total, 2)
		self.assertEqual(expected_net_sales, 0.0)
		self.assertEqual(r_so1["actual_gross_profit"], 0.0)

		# N+1 query count bound check on Glass Costing and Margin Report
		orig_sql = frappe.db.sql
		query_count = 0

		def _counting_sql(query, *args, **kwargs):
			nonlocal query_count
			query_count += 1
			return orig_sql(query, *args, **kwargs)

		with patch.object(frappe.db, "sql", side_effect=_counting_sql):
			run_costing_margin({"company": COMPANY, "document_status": "Submitted"})
		self.assertLessEqual(query_count, 25, f"Unexpected N+1 query growth: {query_count}")

		# Auth & cost confidentiality checks
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			get_default_waste_percent()

		sales_user = _make_user("uat6-s7-sales@eagle.local", "Glass Sales User")
		frappe.set_user(sales_user)
		preview = spec.refresh_preview()
		self.assertNotIn("adjusted_material_cost_per_piece", preview)
		self.assertNotIn("raw_cost_per_finished_piece", preview)
		for restricted in (
			"Glass Costing and Margin Report",
			"Glass Processing Cost Report",
			"Glass Product Specification Summary",
		):
			with self.assertRaises(frappe.PermissionError):
				run_query_report(restricted, {"company": COMPANY})

		y_cols, y_rows, _m, _ch, y_sum = run_yield_waste({"company": COMPANY, "cutting_job": "GF-CUT-2026-00005"})
		self.assertNotIn("total_scrap_cost", [c["fieldname"] for c in y_cols])
		self.assertTrue(all("total_scrap_cost" not in r for r in y_rows))
		self.assertFalse(any("Total Scrap Cost" in c["label"] for c in y_sum))
		frappe.set_user("Administrator")

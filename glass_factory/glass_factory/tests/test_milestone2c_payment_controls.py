"""Comprehensive automated integration tests for Milestone 2C:
Payment Controls, Customer Payment Policies, and Audited Manager Overrides.

All accounting, payment allocation, invoicing, reconciliation, stock, and delivery
assertions run against real ERPNext v16 documents and services (no mocked payment ledgers).
Each test executes inside a database savepoint that rolls back cleanly on exit so the
validation site remains untouched.
"""

from __future__ import annotations

import unittest

import frappe
from frappe.utils import add_days, cint, flt, nowdate, today

from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return
from erpnext.selling.doctype.sales_order.sales_order import (
	make_delivery_note,
	make_sales_invoice as make_so_sales_invoice,
)
from erpnext.stock.doctype.delivery_note.delivery_note import (
	make_sales_invoice as make_dn_sales_invoice,
	make_sales_return as make_dn_sales_return,
)

from glass_factory.glass_factory.doctype.cutting_job.cutting_job import make_cutting_job
from glass_factory.glass_factory.item_resolver import (
	GlassSpec,
	ensure_cut_wip_item,
	ensure_final_item,
	ensure_raw_sheet_item,
)
from glass_factory.glass_factory.payment_controls import (
	POLICY_APPROVED_CREDIT,
	POLICY_CUSTOM,
	POLICY_INHERIT,
	STAGE_DELIVERY,
	STAGE_PRODUCTION,
	approve_payment_override,
	get_document_payment_status,
	get_sales_order_payment_status,
	request_payment_override,
)
from glass_factory.glass_factory.settings_validation import get_operating_company, require_area_uom


class _PaymentControlTestBase(unittest.TestCase):
	"""Shared real-document fixtures rolled back cleanly per test via savepoint."""

	def setUp(self):
		super().setUp()
		self._sp = f"sp_m2c_{self._testMethodName[:40]}"
		frappe.set_user("Administrator")
		frappe.db.savepoint(self._sp)
		self.company = get_operating_company()
		self.company_currency = frappe.get_cached_value("Company", self.company, "default_currency")
		self.bank_account = frappe.get_cached_value("Company", self.company, "default_bank_account")
		self.receivable_account = frappe.get_cached_value("Company", self.company, "default_receivable_account")
		self.settings = frappe.get_single("Glass Factory Settings")
		self.raw_wh = self.settings.raw_warehouse
		self.wip_wh = self.settings.cut_wip_warehouse
		self.final_wh = self.settings.final_goods_warehouse

		# Ensure CLEAR glass type is allowed & create deterministic raw/wip/final items
		allowed = (self.settings.allowed_glass_types or "").splitlines()
		if "CLEAR" not in [x.strip().upper() for x in allowed]:
			self.settings.allowed_glass_types = "\n".join(allowed + ["CLEAR"])
			self.settings.save()

		self.raw_item = ensure_raw_sheet_item("CLEAR", 8, 3210, 2250)
		raw_doc = frappe.get_doc("Item", self.raw_item)
		spec = GlassSpec(
			base_glass_type="CLEAR",
			thickness_mm=8,
			length_mm=1000,
			width_mm=1000,
			processing_flags=("POL",),
		)
		self.wip_item = ensure_cut_wip_item(raw_doc, spec)
		self.final_item = ensure_final_item(raw_doc, spec)
		self.accessory_item = self._ensure_accessory_item()
		self.customer = self._create_customer("M2C-CUST-DEFAULT")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point=self._sp)
		super().tearDown()

	def _enable_controls(
		self,
		*,
		enabled: int = 1,
		prod_pct: float = 50.0,
		deliv_pct: float = 100.0,
		allow_overrides: int = 1,
		override_role: str = "Glass Manager",
	):
		s = frappe.get_single("Glass Factory Settings")
		s.enable_payment_controls = enabled
		s.minimum_production_payment_percent = prod_pct
		s.minimum_delivery_payment_percent = deliv_pct
		s.allow_payment_overrides = allow_overrides
		s.payment_override_role = override_role
		s.save()
		return s

	def _ensure_accessory_item(self) -> str:
		code = "M2C-TEST-ACCESSORY"
		if frappe.db.exists("Item", code):
			return code
		item = frappe.new_doc("Item")
		item.item_code = code
		item.item_name = "M2C Test Accessory"
		item.item_group = "All Item Groups"
		item.stock_uom = "Nos"
		item.is_stock_item = 1
		item.is_sales_item = 1
		item.is_purchase_item = 1
		item.insert(ignore_permissions=True)
		return item.name

	def _create_customer(
		self,
		name: str,
		*,
		policy: str = POLICY_INHERIT,
		prod_pct: float | None = None,
		deliv_pct: float | None = None,
		credit_delivery_exempt: int = 0,
		credit_limit: float | None = None,
	) -> str:
		cust = frappe.new_doc("Customer")
		cust.customer_name = f"{name}-{frappe.generate_hash(length=6)}"
		cust.customer_type = "Company"
		cust.gf_payment_policy = policy
		if prod_pct is not None:
			cust.gf_production_payment_percent = prod_pct
		if deliv_pct is not None:
			cust.gf_delivery_payment_percent = deliv_pct
		cust.gf_allow_credit_delivery_exemption = credit_delivery_exempt
		if credit_limit is not None:
			cust.append("credit_limits", {"company": self.company, "credit_limit": credit_limit})
		cust.insert(ignore_permissions=True)
		return cust.name

	def _create_user(self, email_prefix: str, roles: list[str]) -> str:
		email = f"{email_prefix}_{frappe.generate_hash(length=6)}@example.com"
		user = frappe.new_doc("User")
		user.email = email
		user.first_name = email_prefix
		user.enabled = 1
		user.send_welcome_email = 0
		for role in roles:
			user.append("roles", {"role": role})
		user.insert(ignore_permissions=True)
		return email

	def _create_batch(self, item_code: str, prefix: str) -> str:
		batch = frappe.new_doc("Batch")
		batch.batch_id = f"{prefix}-{frappe.generate_hash(length=6)}"
		batch.item = item_code
		batch.insert(ignore_permissions=True)
		return batch.name

	def _receive_stock(self, item_code: str, warehouse: str, qty: float, rate: float = 10000.0) -> str | None:
		has_batch = cint(frappe.db.get_value("Item", item_code, "has_batch_no"))
		batch_no = self._create_batch(item_code, "M2C-B") if has_batch else None
		se = frappe.new_doc("Stock Entry")
		se.stock_entry_type = "Material Receipt"
		se.purpose = "Material Receipt"
		se.company = self.company
		se.posting_date = today()
		row = {
			"item_code": item_code,
			"t_warehouse": warehouse,
			"qty": qty,
			"basic_rate": rate,
		}
		if batch_no:
			row["batch_no"] = batch_no
			row["use_serial_batch_fields"] = 1
		se.append("items", row)
		se.insert(ignore_permissions=True)
		se.submit()
		return batch_no

	def _create_glass_so(
		self,
		*,
		customer: str | None = None,
		qty: float = 2,
		rate: float = 50000.0,
		currency: str | None = None,
		conversion_rate: float = 1.0,
		include_accessory_qty: float = 0,
		accessory_rate: float = 18000.0,
		tax_rate: float = 0.0,
		discount_pct: float = 0.0,
		disable_rounded_total: int = 0,
		submit: bool = True,
	):
		so = frappe.new_doc("Sales Order")
		so.company = self.company
		so.customer = customer or self.customer
		so.transaction_date = today()
		so.delivery_date = add_days(today(), 7)
		so.currency = currency or self.company_currency
		so.conversion_rate = conversion_rate
		so.disable_rounded_total = disable_rounded_total
		if discount_pct:
			so.additional_discount_percentage = discount_pct
		so.append(
			"items",
			{
				"item_code": self.final_item,
				"qty": qty,
				"uom": "Nos",
				"rate": rate,
				"warehouse": self.final_wh,
				"delivery_date": add_days(today(), 7),
				"gf_is_glass_item": 1,
				"gf_raw_sheet_item": self.raw_item,
				"gf_cut_wip_item": self.wip_item,
				"gf_final_item": self.final_item,
				"gf_length_mm": 1000,
				"gf_width_mm": 1000,
				"gf_thickness_mm": 8,
				"gf_processing_flags": "POL",
				"gf_area_m2": 1.0,
				"is_free_item": 1 if flt(rate) == 0.0 else 0,
			},
		)
		if include_accessory_qty:
			so.append(
				"items",
				{
					"item_code": self.accessory_item,
					"qty": include_accessory_qty,
					"uom": "Nos",
					"rate": accessory_rate,
					"warehouse": self.final_wh,
					"delivery_date": add_days(today(), 7),
				},
			)
		if tax_rate:
			tax_account = frappe.db.get_value(
				"Account",
				{"company": self.company, "account_type": "Tax", "is_group": 0, "disabled": 0},
				"name",
			) or frappe.db.get_value(
				"Account",
				{"company": self.company, "root_type": "Liability", "is_group": 0, "disabled": 0},
				"name",
			)
			so.append(
				"taxes",
				{
					"charge_type": "On Net Total",
					"account_head": tax_account,
					"description": f"VAT {tax_rate}%",
					"rate": tax_rate,
				},
			)
		so.insert(ignore_permissions=True)
		if submit:
			so.submit()
		so.reload()
		return so

	def _record_advance(self, so, amount: float, *, ref_no: str = "M2C-ADV"):
		pe = get_payment_entry("Sales Order", so.name, party_amount=amount)
		pe.paid_to = self.bank_account
		pe.reference_no = f"{ref_no}-{frappe.generate_hash(length=5)}"
		pe.reference_date = today()
		pe.insert(ignore_permissions=True)
		pe.submit()
		so.reload()
		return pe

	def _record_si_payment(self, si, amount: float, *, ref_no: str = "M2C-SIPAY"):
		pe = get_payment_entry("Sales Invoice", si.name, party_amount=amount)
		pe.paid_to = self.bank_account
		pe.reference_no = f"{ref_no}-{frappe.generate_hash(length=5)}"
		pe.reference_date = today()
		pe.insert(ignore_permissions=True)
		pe.submit()
		si.reload()
		return pe

	def _prepare_ready_for_delivery(self, so) -> str:
		"""Stock final glass (and accessory if present) & mark gf_processed_qty so DN can test payment gate."""
		final_batch = None
		for row in so.items:
			if cint(row.gf_is_glass_item):
				final_batch = self._receive_stock(row.item_code, row.warehouse or self.final_wh, flt(row.stock_qty), rate=25000.0)
				frappe.db.set_value("Sales Order Item", row.name, "gf_processed_qty", flt(row.stock_qty), update_modified=False)
			else:
				self._receive_stock(row.item_code, row.warehouse or self.final_wh, flt(row.stock_qty), rate=10000.0)
		so.reload()
		return final_batch

	def _make_draft_dn(self, so, final_batch: str | None, *, partial_glass_qty: float | None = None):
		dn = make_delivery_note(so.name)
		for row in dn.items:
			if row.item_code == self.final_item:
				if partial_glass_qty is not None:
					row.qty = partial_glass_qty
				if final_batch:
					row.batch_no = final_batch
					row.use_serial_batch_fields = 1
		dn.insert(ignore_permissions=True)
		return dn


class TestGlobalConfiguration(_PaymentControlTestBase):
	"""Section 14.1: Global Configuration tests."""

	def test_payment_controls_disabled_preserves_existing_workflow(self):
		self._enable_controls(enabled=0, prod_pct=50, deliv_pct=100, allow_overrides=0, override_role="")
		raw_batch = self._receive_stock(self.raw_item, self.raw_wh, 2, rate=100000.0)
		so = self._create_glass_so(qty=2, rate=50000.0)
		self.assertEqual(cint(so.gf_payment_controls_applicable), 0)
		self.assertEqual(so.gf_payment_policy_source, "Not Applicable (Disabled)")

		# Cutting Job succeeds with 0 payment when disabled
		cj = make_cutting_job(so.name)
		cj.source_sheets[0].batch_no = raw_batch
		cj.save()
		cj.submit()
		self.assertEqual(cj.docstatus, 1)

		# Delivery Note succeeds with 0 payment when disabled
		final_batch = self._prepare_ready_for_delivery(so)
		dn = self._make_draft_dn(so, final_batch)
		dn.submit()
		self.assertEqual(dn.docstatus, 1)

	def test_valid_and_invalid_percentage_configuration(self):
		# Truth table row 1: Disabled with 0 / 0 is allowed
		s = self._enable_controls(enabled=0, prod_pct=0, deliv_pct=0, allow_overrides=0, override_role="")
		self.assertEqual(cint(s.enable_payment_controls), 0)

		# Truth table row 2: Enabled with 0 / 0 is REJECTED
		s.enable_payment_controls = 1
		s.minimum_production_payment_percent = 0
		s.minimum_delivery_payment_percent = 0
		with self.assertRaises(frappe.ValidationError):
			s.save()

		# Truth table rows 3–6: (1, 0, 100), (1, 30, 100), (1, 50, 100), (1, 100, 100) allowed
		for prod_pct, deliv_pct in ((0, 100), (30, 100), (50, 100), (100, 100)):
			s = self._enable_controls(
				enabled=1,
				prod_pct=prod_pct,
				deliv_pct=deliv_pct,
				allow_overrides=1,
				override_role="Glass Manager",
			)
			self.assertEqual(flt(s.minimum_production_payment_percent), float(prod_pct))
			self.assertEqual(flt(s.minimum_delivery_payment_percent), float(deliv_pct))

		# Truth table row 7: Production > Delivery (70 / 50) rejected
		s.minimum_production_payment_percent = 70
		s.minimum_delivery_payment_percent = 50
		with self.assertRaises(frappe.ValidationError):
			s.save()

		# Truth table row 8: Negative percentage rejected
		s.reload()
		s.minimum_production_payment_percent = -5
		s.minimum_delivery_payment_percent = 100
		with self.assertRaises(frappe.ValidationError):
			s.save()

		# Truth table row 9: > 100% rejected
		s.reload()
		s.minimum_production_payment_percent = 50
		s.minimum_delivery_payment_percent = 105
		with self.assertRaises(frappe.ValidationError):
			s.save()

		# Missing override role when overrides enabled rejected
		s.reload()
		s.minimum_production_payment_percent = 50
		s.minimum_delivery_payment_percent = 100
		s.allow_payment_overrides = 1
		s.payment_override_role = ""
		with self.assertRaises(frappe.ValidationError):
			s.save()

		# Non-finite percentage rejected
		s.reload()
		s.allow_payment_overrides = 0
		s.minimum_production_payment_percent = float("nan")
		s.minimum_delivery_payment_percent = 100
		with self.assertRaises(frappe.ValidationError):
			s.save()

		# Ordinary Custom customer policy cannot reduce global 100% delivery requirement
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100, allow_overrides=1, override_role="Glass Manager")
		with self.assertRaises(frappe.ValidationError):
			self._create_customer("M2C-BAD-DELIV", policy=POLICY_CUSTOM, prod_pct=30, deliv_pct=50)
		# Custom 30% / 100% IS allowed
		cust_ok = self._create_customer("M2C-OK-DELIV", policy=POLICY_CUSTOM, prod_pct=30, deliv_pct=100)
		self.assertTrue(cust_ok)
		# Approved Credit with explicit delivery exemption IS allowed
		cust_exempt = self._create_customer("M2C-CREDIT-EX", policy=POLICY_APPROVED_CREDIT, credit_delivery_exempt=1)
		self.assertTrue(cust_exempt)

	def test_historical_pre_feature_sales_order_not_retroactively_blocked(self):
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100)
		raw_batch = self._receive_stock(self.raw_item, self.raw_wh, 2, rate=100000.0)
		so = self._create_glass_so(qty=2, rate=50000.0)

		# Simulate a historical SO submitted before payment controls existed (snapshotted=0)
		frappe.db.set_value("Sales Order", so.name, "gf_payment_policy_snapshotted", 0, update_modified=False)
		status = get_sales_order_payment_status(so.name)
		self.assertFalse(status["payment_controls_applicable"])
		self.assertEqual(status["policy_source"], "Historical (Pre-Payment Controls)")
		self.assertTrue(status["production_allowed"])
		self.assertTrue(status["delivery_allowed"])

		cj = make_cutting_job(so.name)
		cj.source_sheets[0].batch_no = raw_batch
		cj.save()
		cj.submit()
		self.assertEqual(cj.docstatus, 1)


class TestCustomerPolicies(_PaymentControlTestBase):
	"""Section 14.2: Customer Policy inheritance, credit, snapshot immutability, amendment, auth."""

	def test_inherited_custom_and_approved_credit_policies(self):
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100)
		raw_batch = self._receive_stock(self.raw_item, self.raw_wh, 10, rate=100000.0)

		# Customer A: Inherit Global Settings (50 / 100)
		cust_a = self._create_customer("M2C-A", policy=POLICY_INHERIT)
		so_a = self._create_glass_so(customer=cust_a, qty=2, rate=50000.0)
		self.assertEqual(so_a.gf_payment_policy_source, "Global Settings")
		self.assertEqual(flt(so_a.gf_production_payment_percent), 50.0)
		self.assertEqual(flt(so_a.gf_delivery_payment_percent), 100.0)

		# Customer B: Custom 30% deposit / 100% delivery
		cust_b = self._create_customer("M2C-B", policy=POLICY_CUSTOM, prod_pct=30, deliv_pct=100)
		so_b = self._create_glass_so(customer=cust_b, qty=2, rate=50000.0)
		self.assertEqual(so_b.gf_payment_policy_source, "Customer Custom")
		self.assertEqual(flt(so_b.gf_production_payment_percent), 30.0)
		self.assertEqual(flt(so_b.gf_delivery_payment_percent), 100.0)

		# 30,000 TZS (30%) unlocks production for Customer B
		self._record_advance(so_b, 30000.0)
		cj_b = make_cutting_job(so_b.name)
		cj_b.source_sheets[0].batch_no = raw_batch
		cj_b.save()
		cj_b.submit()
		self.assertEqual(cj_b.docstatus, 1)

		# Customer C: Custom 100% deposit / 100% delivery
		cust_c = self._create_customer("M2C-C", policy=POLICY_CUSTOM, prod_pct=100, deliv_pct=100)
		so_c = self._create_glass_so(customer=cust_c, qty=2, rate=50000.0)
		self._record_advance(so_c, 80000.0)
		cj_c = make_cutting_job(so_c.name)
		cj_c.source_sheets[0].batch_no = raw_batch
		cj_c.save()
		with self.assertRaises(frappe.ValidationError):
			cj_c.submit()

		# Customer D1: Approved Credit WITHOUT delivery exemption (prod allowed at 0%, delivery blocked at 0%)
		cust_d1 = self._create_customer("M2C-D1", policy=POLICY_APPROVED_CREDIT, credit_delivery_exempt=0)
		so_d1 = self._create_glass_so(customer=cust_d1, qty=2, rate=50000.0)
		self.assertEqual(cint(so_d1.gf_credit_exemption), 1)
		self.assertEqual(cint(so_d1.gf_credit_delivery_exemption), 0)
		self.assertEqual(flt(so_d1.gf_production_payment_percent), 0.0)
		self.assertEqual(flt(so_d1.gf_delivery_payment_percent), 100.0)
		cj_d1 = make_cutting_job(so_d1.name)
		cj_d1.source_sheets[0].batch_no = raw_batch
		cj_d1.save()
		cj_d1.submit()
		self.assertEqual(cj_d1.docstatus, 1)
		fin_d1 = self._prepare_ready_for_delivery(so_d1)
		dn_d1 = self._make_draft_dn(so_d1, fin_d1)
		with self.assertRaises(frappe.ValidationError):
			dn_d1.submit()

		# Customer D2: Approved Credit WITH explicit delivery exemption (both prod & delivery allowed at 0%)
		cust_d2 = self._create_customer("M2C-D2", policy=POLICY_APPROVED_CREDIT, credit_delivery_exempt=1)
		so_d2 = self._create_glass_so(customer=cust_d2, qty=2, rate=50000.0)
		self.assertEqual(cint(so_d2.gf_credit_delivery_exemption), 1)
		self.assertEqual(flt(so_d2.gf_delivery_payment_percent), 0.0)
		fin_d2 = self._prepare_ready_for_delivery(so_d2)
		dn_d2 = self._make_draft_dn(so_d2, fin_d2)
		dn_d2.submit()
		self.assertEqual(dn_d2.docstatus, 1)

	def test_zero_credit_limit_does_not_infer_credit_approval(self):
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100)
		cust_zero = self._create_customer("M2C-ZERO-CL", policy=POLICY_INHERIT, credit_limit=0)
		so = self._create_glass_so(customer=cust_zero, qty=2, rate=50000.0)
		self.assertEqual(cint(so.gf_credit_exemption), 0)
		self.assertEqual(flt(so.gf_production_payment_percent), 50.0)
		status = get_sales_order_payment_status(so.name)
		self.assertFalse(status["production_allowed"])

	def test_customer_policy_change_after_submit_and_so_amendment(self):
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100)
		cust = self._create_customer("M2C-SNAP", policy=POLICY_INHERIT)
		so1 = self._create_glass_so(customer=cust, qty=2, rate=50000.0)
		self.assertEqual(flt(so1.gf_production_payment_percent), 50.0)

		# Change customer to Custom 30% AFTER so1 is submitted
		cust_doc = frappe.get_doc("Customer", cust)
		cust_doc.gf_payment_policy = POLICY_CUSTOM
		cust_doc.gf_production_payment_percent = 30
		cust_doc.gf_delivery_payment_percent = 100
		cust_doc.save()

		# Existing submitted SO1 retains its 50% snapshot!
		st1 = get_sales_order_payment_status(so1.name)
		self.assertEqual(flt(st1["production_required_percentage"]), 50.0)

		# New SO2 inherits the new 30% policy
		so2 = self._create_glass_so(customer=cust, qty=2, rate=50000.0)
		self.assertEqual(flt(so2.gf_production_payment_percent), 30.0)

		# Cancel & amend SO1 -> amended SO resolves current 30% policy fresh!
		so1.cancel()
		amended = frappe.copy_doc(so1)
		amended.docstatus = 0
		amended.amended_from = so1.name
		amended.insert(ignore_permissions=True)
		amended.submit()
		amended.reload()
		self.assertEqual(flt(amended.gf_production_payment_percent), 30.0)
		self.assertEqual(amended.gf_payment_policy_source, "Customer Custom")

	def test_unauthorized_customer_policy_and_so_snapshot_manipulation_blocked(self):
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100)
		sales_user = self._create_user("m2c_sales", ["Sales User", "Glass Sales User"])

		# Sales User cannot grant Approved Credit or lower customer policy
		frappe.set_user(sales_user)
		cust = frappe.get_doc("Customer", self.customer)
		cust.gf_payment_policy = POLICY_APPROVED_CREDIT
		cust.gf_allow_credit_delivery_exemption = 1
		with self.assertRaises(frappe.PermissionError):
			cust.save(ignore_permissions=True)

		# Sales User cannot forge draft Sales Order snapshot fields to bypass 50/100
		so_draft = self._create_glass_so(qty=2, rate=50000.0, submit=False)
		so_draft.gf_payment_controls_applicable = 0
		so_draft.gf_production_payment_percent = 0
		so_draft.gf_delivery_payment_percent = 0
		so_draft.gf_credit_exemption = 1
		so_draft.save(ignore_permissions=True)
		so_draft.reload()
		self.assertEqual(cint(so_draft.gf_payment_controls_applicable), 1)
		self.assertEqual(flt(so_draft.gf_production_payment_percent), 50.0)
		self.assertEqual(flt(so_draft.gf_delivery_payment_percent), 100.0)
		self.assertEqual(cint(so_draft.gf_credit_exemption), 0)

		# Post-submit tampering with SO policy snapshot is rejected
		frappe.set_user("Administrator")
		so_draft.submit()
		so_draft.reload()
		so_draft.gf_production_payment_percent = 0
		so_draft.flags.ignore_validate_update_after_submit = True
		with self.assertRaises(frappe.PermissionError):
			so_draft.save()


class TestProductionEnforcement(_PaymentControlTestBase):
	"""Section 14.3: Production Cutting Job and Repack #1 enforcement tests."""

	def test_production_payment_thresholds_partial_and_cancellation(self):
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100)
		raw_batch = self._receive_stock(self.raw_item, self.raw_wh, 5, rate=100000.0)
		so = self._create_glass_so(qty=2, rate=50000.0)  # Total 100,000; 50% = 50,000

		# Draft Cutting Job is allowed with 0% payment
		cj = make_cutting_job(so.name)
		cj.source_sheets[0].batch_no = raw_batch
		cj.save()
		self.assertEqual(cj.docstatus, 0)

		# 0% payment -> BLOCKED
		with self.assertRaises(frappe.ValidationError) as ctx:
			cj.submit()
		self.assertIn(so.name, str(ctx.exception))
		cj.reload()

		# 40% payment (40,000) -> STILL BLOCKED
		pe1 = self._record_advance(so, 40000.0, ref_no="PROD-40")
		with self.assertRaises(frappe.ValidationError):
			cj.submit()
		cj.reload()

		# Multiple partial payments reaching exactly 50% (+10,000 = 50,000) -> ALLOWED
		pe2 = self._record_advance(so, 10000.0, ref_no="PROD-10")
		status50 = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(status50["paid_amount"]), 50000.0)
		self.assertTrue(status50["production_allowed"])
		self.assertFalse(status50["delivery_allowed"])

		# Cancel pe2 -> back to 40% -> eligibility removed!
		pe2.cancel()
		with self.assertRaises(frappe.ValidationError):
			cj.submit()
		cj.reload()

		# Pay 20,000 (total 60% = 60,000) -> ALLOWED
		self._record_advance(so, 20000.0, ref_no="PROD-20")
		cj.submit()
		self.assertEqual(cj.docstatus, 1)

		# Test 100% paid SO also allowed
		so_full = self._create_glass_so(qty=1, rate=50000.0)
		self._record_advance(so_full, 50000.0, ref_no="PROD-100")
		cj_full = make_cutting_job(so_full.name)
		cj_full.source_sheets[0].batch_no = raw_batch
		cj_full.save()
		cj_full.submit()
		self.assertEqual(cj_full.docstatus, 1)

	def test_multiple_sales_orders_independent_evaluation_and_same_customer_isolation(self):
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100)
		raw_batch = self._receive_stock(self.raw_item, self.raw_wh, 5, rate=100000.0)

		# Two SOs for the SAME customer: SO1 paid 100%, SO2 paid 0%
		so1 = self._create_glass_so(qty=1, rate=50000.0)
		so2 = self._create_glass_so(qty=1, rate=50000.0)
		self._record_advance(so1, 50000.0, ref_no="SO1-FULL")

		# Combined Cutting Job referencing SO1 + SO2 -> BLOCKED naming SO2!
		cj = make_cutting_job(so1.name)
		cj.append("sales_orders", {"sales_order": so2.name, "customer": so2.customer, "delivery_date": so2.delivery_date})
		cj.pull_from_sales_orders()
		cj.source_sheets[0].batch_no = raw_batch
		cj.save()

		with self.assertRaises(frappe.ValidationError) as ctx:
			cj.submit()
		self.assertIn(so2.name, str(ctx.exception))
		cj.reload()

		# Pay 50% on SO2 -> now both SO1 and SO2 qualify -> ALLOWED
		self._record_advance(so2, 25000.0, ref_no="SO2-50")
		cj.submit()
		self.assertEqual(cj.docstatus, 1)

	def test_direct_repack_stock_posting_blocked_if_payment_lost_after_cj_submit(self):
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100)
		raw_batch = self._receive_stock(self.raw_item, self.raw_wh, 2, rate=100000.0)
		so = self._create_glass_so(qty=1, rate=50000.0)
		pe = self._record_advance(so, 25000.0, ref_no="PRE-REPACK")

		cj = make_cutting_job(so.name)
		cj.source_sheets[0].batch_no = raw_batch
		cj.save()
		cj.submit()
		cj.create_repack_stock_entry()

		# Payment cancelled BEFORE Repack #1 is submitted!
		pe.cancel()
		with self.assertRaises(frappe.ValidationError):
			cj.submit_repack_stock_entry()

		# Ordinary non-glass Stock Entry is completely unaffected!
		se_ordinary = frappe.new_doc("Stock Entry")
		se_ordinary.stock_entry_type = "Material Receipt"
		se_ordinary.purpose = "Material Receipt"
		se_ordinary.company = self.company
		se_ordinary.posting_date = today()
		se_ordinary.append("items", {"item_code": self.accessory_item, "t_warehouse": self.final_wh, "qty": 1, "basic_rate": 5000})
		se_ordinary.insert(ignore_permissions=True)
		se_ordinary.submit()
		self.assertEqual(se_ordinary.docstatus, 1)


class TestDeliveryEnforcement(_PaymentControlTestBase):
	"""Section 14.4: Delivery Note and Stock-Updating Sales Invoice enforcement tests."""

	def test_delivery_thresholds_partial_delivery_overpayment_and_returns(self):
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100)
		so = self._create_glass_so(qty=2, rate=50000.0)  # Total 100,000
		final_batch = self._prepare_ready_for_delivery(so)

		# 0% payment -> full DN blocked
		dn = self._make_draft_dn(so, final_batch)
		with self.assertRaises(frappe.ValidationError):
			dn.submit()
		dn.reload()

		# 50% payment -> full DN blocked AND partial DN (qty=1 = 50k) STILL BLOCKED!
		self._record_advance(so, 50000.0, ref_no="DEL-50")
		with self.assertRaises(frappe.ValidationError):
			dn.submit()
		dn.reload()

		dn_partial = self._make_draft_dn(so, final_batch, partial_glass_qty=1)
		with self.assertRaises(frappe.ValidationError):
			dn_partial.submit()
		dn_partial.reload()

		# 99% payment (99,000) -> STILL BLOCKED!
		self._record_advance(so, 49000.0, ref_no="DEL-49")
		with self.assertRaises(frappe.ValidationError):
			dn_partial.submit()
		dn_partial.reload()

		# Complete to 100% (+1,000 = 100,000) -> ALLOWED!
		self._record_advance(so, 1000.0, ref_no="DEL-1")
		dn_partial.submit()
		self.assertEqual(dn_partial.docstatus, 1)

		# Delivery Note Return is NEVER blocked even if payment were refunded/zero
		dn_ret = make_dn_sales_return(dn_partial.name)
		dn_ret.insert(ignore_permissions=True)
		dn_ret.submit()
		self.assertEqual(dn_ret.docstatus, 1)

		# Overpayment (110,000 received with 100,000 allocated to 100,000 SO + 10,000 unallocated) -> ALLOWED
		so_over = self._create_glass_so(qty=2, rate=50000.0)
		pe_over = get_payment_entry("Sales Order", so_over.name, party_amount=100000.0)
		pe_over.paid_to = self.bank_account
		pe_over.paid_amount = 110000.0
		pe_over.received_amount = 110000.0
		pe_over.references[0].allocated_amount = 100000.0
		pe_over.reference_no = f"DEL-OVER-{frappe.generate_hash(length=5)}"
		pe_over.reference_date = today()
		pe_over.insert(ignore_permissions=True)
		pe_over.submit()
		fin_over = self._prepare_ready_for_delivery(so_over)
		dn_over = self._make_draft_dn(so_over, fin_over)
		dn_over.submit()
		self.assertEqual(dn_over.docstatus, 1)

	def test_sales_invoice_update_stock_vs_non_stock_vs_from_dn(self):
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100)
		so = self._create_glass_so(qty=1, rate=50000.0)
		final_batch = self._prepare_ready_for_delivery(so)

		# Sales Invoice with update_stock = 0 ALLOWED at 0% payment
		si_nostock = make_so_sales_invoice(so.name)
		si_nostock.update_stock = 0
		si_nostock.insert(ignore_permissions=True)
		si_nostock.submit()
		self.assertEqual(si_nostock.docstatus, 1)

		# Sales Invoice with update_stock = 1 BLOCKED at 50% payment
		so2 = self._create_glass_so(qty=1, rate=50000.0)
		fin2 = self._prepare_ready_for_delivery(so2)
		self._record_advance(so2, 25000.0, ref_no="SI-US-50")
		si_stock = make_so_sales_invoice(so2.name)
		si_stock.update_stock = 1
		si_stock.items[0].batch_no = fin2
		si_stock.items[0].use_serial_batch_fields = 1
		si_stock.insert(ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError):
			si_stock.submit()
		si_stock.reload()

		# Complete to 100% -> update_stock = 1 SI ALLOWED
		self._record_advance(so2, 25000.0, ref_no="SI-US-100")
		si_stock.submit()
		self.assertEqual(si_stock.docstatus, 1)

		# Sales Invoice created from an existing Delivery Note ALLOWED without duplicate delivery approval
		so3 = self._create_glass_so(qty=1, rate=50000.0)
		fin3 = self._prepare_ready_for_delivery(so3)
		self._record_advance(so3, 50000.0, ref_no="SI-DN-100")
		dn3 = self._make_draft_dn(so3, fin3)
		dn3.submit()
		si_from_dn = make_dn_sales_invoice(dn3.name)
		si_from_dn.update_stock = 0
		si_from_dn.set_advances()
		si_from_dn.insert(ignore_permissions=True)
		si_from_dn.submit()
		self.assertEqual(si_from_dn.docstatus, 1)
		self.assertEqual(flt(si_from_dn.outstanding_amount), 0.0)

	def test_mixed_order_multi_so_dn_direct_glass_delivery_and_accessory_only(self):
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100)

		# Mixed glass (100k) + accessory (18k) = 118,000 total -> 100k is NOT enough!
		so_mix = self._create_glass_so(qty=2, rate=50000.0, include_accessory_qty=1, accessory_rate=18000.0)
		fin_mix = self._prepare_ready_for_delivery(so_mix)
		self._record_advance(so_mix, 100000.0, ref_no="MIX-100")
		dn_mix = self._make_draft_dn(so_mix, fin_mix)
		with self.assertRaises(frappe.ValidationError):
			dn_mix.submit()
		dn_mix.reload()
		self._record_advance(so_mix, 18000.0, ref_no="MIX-18")
		dn_mix.submit()
		self.assertEqual(dn_mix.docstatus, 1)

		# Multiple Sales Orders on one DN: SO_A 100% paid + SO_B 50% paid -> BLOCKED naming SO_B
		so_a = self._create_glass_so(qty=1, rate=50000.0)
		so_b = self._create_glass_so(qty=1, rate=50000.0)
		fin_a = self._prepare_ready_for_delivery(so_a)
		fin_b = self._prepare_ready_for_delivery(so_b)
		self._record_advance(so_a, 50000.0, ref_no="MSDN-A")
		self._record_advance(so_b, 25000.0, ref_no="MSDN-B")
		dn_multi = make_delivery_note(so_a.name)
		dn_multi.items[0].batch_no = fin_a
		dn_multi.items[0].use_serial_batch_fields = 1
		dn_b_tmp = make_delivery_note(so_b.name)
		row_b = dn_b_tmp.items[0].as_dict()
		row_b["name"] = None
		row_b["batch_no"] = fin_b
		row_b["use_serial_batch_fields"] = 1
		dn_multi.append("items", row_b)
		dn_multi.insert(ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError) as ctx:
			dn_multi.submit()
		self.assertIn(so_b.name, str(ctx.exception))

		# Direct glass delivery without Sales Order -> BLOCKED
		direct_batch = self._receive_stock(self.final_item, self.final_wh, 1, rate=25000.0)
		dn_direct = frappe.new_doc("Delivery Note")
		dn_direct.company = self.company
		dn_direct.customer = self.customer
		dn_direct.append(
			"items",
			{
				"item_code": self.final_item,
				"qty": 1,
				"rate": 50000.0,
				"warehouse": self.final_wh,
				"batch_no": direct_batch,
				"use_serial_batch_fields": 1,
			},
		)
		with self.assertRaises(frappe.ValidationError):
			dn_direct.insert(ignore_permissions=True)
			dn_direct.submit()

		# Accessory-only SO has no glass manufacturing/delivery payment gate
		so_acc = frappe.new_doc("Sales Order")
		so_acc.company = self.company
		so_acc.customer = self.customer
		so_acc.transaction_date = today()
		so_acc.delivery_date = add_days(today(), 5)
		so_acc.append(
			"items",
			{
				"item_code": self.accessory_item,
				"qty": 1,
				"rate": 18000.0,
				"warehouse": self.final_wh,
				"delivery_date": add_days(today(), 5),
			},
		)
		so_acc.insert(ignore_permissions=True)
		so_acc.submit()
		self.assertEqual(cint(so_acc.gf_payment_controls_applicable), 0)
		self._receive_stock(self.accessory_item, self.final_wh, 1, rate=10000.0)
		dn_acc = make_delivery_note(so_acc.name)
		dn_acc.insert(ignore_permissions=True)
		dn_acc.submit()
		self.assertEqual(dn_acc.docstatus, 1)


class TestManagerOverrides(_PaymentControlTestBase):
	"""Section 14.5: Manager Override authorization, scoping, invalidation, atomicity, audit."""

	def test_authorized_override_lifecycle_and_stage_isolation(self):
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100, allow_overrides=1, override_role="Glass Manager")
		mgr_user = self._create_user("m2c_mgr", ["Glass Manager", "Sales User", "Stock User"])
		planner_user = self._create_user("m2c_planner_ovr", ["Glass Production Planner", "Sales User"])
		raw_batch = self._receive_stock(self.raw_item, self.raw_wh, 4, rate=100000.0)

		so = self._create_glass_so(qty=2, rate=50000.0)
		cj = make_cutting_job(so.name)
		cj.source_sheets[0].batch_no = raw_batch
		cj.save()

		# Missing / whitespace reason rejected
		with self.assertRaises(frappe.ValidationError):
			request_payment_override(so.name, STAGE_PRODUCTION, "Cutting Job", cj.name, "   \n  ")

		# Production Planner requests Production override
		frappe.set_user(planner_user)
		req = request_payment_override(so.name, STAGE_PRODUCTION, "Cutting Job", cj.name, "Urgent VIP site deadline")
		ovr_name = req["name"]

		# Unauthorized planner CANNOT approve their own override
		with self.assertRaises(frappe.PermissionError):
			approve_payment_override(ovr_name)

		# Authorized Glass Manager approves
		frappe.set_user(mgr_user)
		res = approve_payment_override(ovr_name)
		self.assertEqual(res["status"], "Approved")
		self.assertEqual(res["approved_by"], mgr_user)

		ovr = frappe.get_doc("Glass Payment Override", ovr_name)
		self.assertEqual(ovr.requested_by, planner_user)
		self.assertEqual(ovr.approved_by, mgr_user)
		self.assertEqual(flt(ovr.sales_order_total), 100000.0)
		self.assertEqual(flt(ovr.required_payment_amount), 50000.0)
		self.assertEqual(flt(ovr.shortfall_at_approval), 50000.0)

		# Cutting Job now submits and consumes override atomically
		frappe.set_user("Administrator")
		cj.submit()
		ovr.reload()
		self.assertEqual(ovr.status, "Consumed")
		self.assertEqual(ovr.consumed_by_doctype, "Cutting Job")
		self.assertEqual(ovr.consumed_by_document, cj.name)
		self.assertIsNotNone(ovr.consumed_on)

		# Production override NEVER authorizes delivery!
		fin_batch = self._prepare_ready_for_delivery(so)
		dn = self._make_draft_dn(so, fin_batch)
		with self.assertRaises(frappe.ValidationError):
			dn.submit()

		# Delivery override authorizes THIS Delivery Note only — NOT a second DN or a Cutting Job!
		dn_partial = self._make_draft_dn(so, fin_batch, partial_glass_qty=1)
		frappe.set_user(mgr_user)
		deliv_req = request_payment_override(so.name, STAGE_DELIVERY, "Delivery Note", dn_partial.name, "Approved cheque in transit")
		approve_payment_override(deliv_req["name"])
		frappe.set_user("Administrator")
		dn_partial.submit()
		self.assertEqual(dn_partial.docstatus, 1)

		# Second Delivery Note for remaining 1 piece STILL BLOCKED (single-use!)
		dn_second = self._make_draft_dn(so, fin_batch, partial_glass_qty=1)
		with self.assertRaises(frappe.ValidationError):
			dn_second.submit()

		# Delivery override does NOT authorize production on another unpaid SO
		so2 = self._create_glass_so(qty=1, rate=50000.0)
		fin2 = self._prepare_ready_for_delivery(so2)
		dn2 = self._make_draft_dn(so2, fin2)
		cj2 = make_cutting_job(so2.name)
		cj2.source_sheets[0].batch_no = raw_batch
		cj2.save()
		frappe.set_user(mgr_user)
		deliv_req2 = request_payment_override(so2.name, STAGE_DELIVERY, "Delivery Note", dn2.name, "Delivery only")
		approve_payment_override(deliv_req2["name"])
		frappe.set_user("Administrator")
		with self.assertRaises(frappe.ValidationError):
			cj2.submit()

	def test_cancelled_override_amended_so_material_change_failed_submit_and_tamper_protection(self):
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100, allow_overrides=1, override_role="Glass Manager")
		raw_batch = self._receive_stock(self.raw_item, self.raw_wh, 4, rate=100000.0)

		# 1. Cancelled override cannot be used
		so1 = self._create_glass_so(qty=2, rate=50000.0)
		cj1 = make_cutting_job(so1.name)
		cj1.source_sheets[0].batch_no = raw_batch
		cj1.save()
		r1 = request_payment_override(so1.name, STAGE_PRODUCTION, "Cutting Job", cj1.name, "Will cancel")
		approve_payment_override(r1["name"])
		ovr1 = frappe.get_doc("Glass Payment Override", r1["name"])
		ovr1.cancel()
		with self.assertRaises(frappe.ValidationError):
			cj1.submit()

		# 2. Material financial change (payment cancelled after approval -> shortfall increases!) invalidates override
		so2 = self._create_glass_so(qty=2, rate=50000.0)  # 100k, req 50k
		pe40 = self._record_advance(so2, 40000.0, ref_no="MAT-40")  # Shortfall = 10k
		cj2 = make_cutting_job(so2.name)
		cj2.source_sheets[0].batch_no = raw_batch
		cj2.save()
		r2 = request_payment_override(so2.name, STAGE_PRODUCTION, "Cutting Job", cj2.name, "Approve 10k shortfall")
		approve_payment_override(r2["name"])
		ovr2 = frappe.get_doc("Glass Payment Override", r2["name"])
		self.assertEqual(flt(ovr2.shortfall_at_approval), 10000.0)
		# Payment cancelled -> shortfall jumps from 10k to 50k -> override INVALIDATED!
		pe40.cancel()
		with self.assertRaises(frappe.ValidationError) as ctx:
			cj2.submit()
		self.assertIn("invalid", str(ctx.exception).lower())

		# 3. Amended Sales Order invalidates previous override
		so3 = self._create_glass_so(qty=1, rate=50000.0)
		cj3 = make_cutting_job(so3.name)
		cj3.source_sheets[0].batch_no = raw_batch
		cj3.save()
		r3 = request_payment_override(so3.name, STAGE_PRODUCTION, "Cutting Job", cj3.name, "Before amend")
		approve_payment_override(r3["name"])
		so3.cancel()
		ovr3 = frappe.get_doc("Glass Payment Override", r3["name"])
		self.assertEqual(ovr3.status, "Expired")
		so3_amend = frappe.copy_doc(so3)
		so3_amend.docstatus = 0
		so3_amend.amended_from = so3.name
		so3_amend.insert(ignore_permissions=True)
		so3_amend.submit()
		cj3_new = make_cutting_job(so3_amend.name)
		cj3_new.source_sheets[0].batch_no = raw_batch
		cj3_new.save()
		with self.assertRaises(frappe.ValidationError):
			cj3_new.submit()

		# 4. Failed target submission preserves Approved override (does NOT consume!)
		so4 = self._create_glass_so(qty=1, rate=50000.0)
		# Intentionally mark processed qty WITHOUT stocking the final item so DN fails on NegativeStockError!
		frappe.db.set_value("Sales Order Item", so4.items[0].name, "gf_processed_qty", 1.0, update_modified=False)
		dn4 = make_delivery_note(so4.name)
		dn4.insert(ignore_permissions=True)
		r4 = request_payment_override(so4.name, STAGE_DELIVERY, "Delivery Note", dn4.name, "Test rollback preservation")
		approve_payment_override(r4["name"])
		with self.assertRaises(Exception):
			dn4.submit()
		ovr4 = frappe.get_doc("Glass Payment Override", r4["name"])
		self.assertEqual(ovr4.status, "Approved")
		self.assertFalse(ovr4.consumed_by_document)

		# 5. Audit fields cannot be manipulated & submitted override cannot be modified/deleted
		ovr_tamper = frappe.new_doc("Glass Payment Override")
		ovr_tamper.sales_order = so4.name
		ovr_tamper.override_stage = STAGE_DELIVERY
		ovr_tamper.reference_doctype = "Delivery Note"
		ovr_tamper.reference_document = dn4.name
		ovr_tamper.reason = "Tamper test"
		ovr_tamper.status = "Approved"
		ovr_tamper.approved_by = "Administrator"
		ovr_tamper.shortfall_at_approval = 0.0
		ovr_tamper.consumed_by_document = "FAKE-DN"
		ovr_tamper.insert(ignore_permissions=True)
		ovr_tamper.reload()
		self.assertEqual(ovr_tamper.status, "Pending Approval")
		self.assertFalse(ovr_tamper.approved_by)
		self.assertFalse(ovr_tamper.consumed_by_document)
		self.assertEqual(flt(ovr_tamper.shortfall_at_approval), 50000.0)

		# Submitted override cannot be modified or deleted
		ovr4.reason = "Tampered reason"
		ovr4.flags.ignore_validate_update_after_submit = True
		with self.assertRaises(frappe.ValidationError):
			ovr4.save()
		with self.assertRaises(Exception):
			ovr4.delete()

	def test_concurrent_consumption_guard_and_permission_safe_ux_api(self):
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100, allow_overrides=1, override_role="Glass Manager")
		raw_batch = self._receive_stock(self.raw_item, self.raw_wh, 2, rate=100000.0)
		so = self._create_glass_so(qty=2, rate=50000.0)
		cj = make_cutting_job(so.name)
		cj.source_sheets[0].batch_no = raw_batch
		cj.save()
		req = request_payment_override(so.name, STAGE_PRODUCTION, "Cutting Job", cj.name, "Concurrency check")
		approve_payment_override(req["name"])

		# Simulate a concurrent worker consuming the override between before_submit and on_submit
		from glass_factory.glass_factory.payment_controls import (
			consume_cutting_job_payment_overrides,
			validate_cutting_job_payment_before_submit,
		)

		validate_cutting_job_payment_before_submit(cj)
		# Another transaction consumes it first
		frappe.db.set_value("Glass Payment Override", req["name"], "status", "Consumed", update_modified=False)
		with self.assertRaises(frappe.ValidationError):
			consume_cutting_job_payment_overrides(cj)

		# Permission-safe UX API masks monetary amounts for Cutting Operator but shows eligibility
		op_user = self._create_user("m2c_op", ["Glass Cutting Operator"])
		frappe.set_user(op_user)
		payload_op = get_document_payment_status("Cutting Job", cj.name)
		self.assertFalse(payload_op["financial_details_visible"])
		self.assertIsNone(payload_op["orders"][0]["order_total"])
		self.assertIsNone(payload_op["orders"][0]["paid_amount"])
		self.assertEqual(payload_op["orders"][0]["production_status"], "Payment Required")

		# Glass Manager sees full financial figures
		frappe.set_user("Administrator")
		payload_mgr = get_document_payment_status("Cutting Job", cj.name)
		self.assertTrue(payload_mgr["financial_details_visible"])
		self.assertEqual(flt(payload_mgr["orders"][0]["order_total"]), 100000.0)


class TestAccountingIntegrity(_PaymentControlTestBase):
	"""Section 14.6: Real ERPNext accounting integrity tests."""

	def test_advance_to_invoice_no_double_counting_partial_invoicing_and_direct_si_payment(self):
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100)
		so = self._create_glass_so(qty=2, rate=50000.0)  # Total 100,000

		# Multiple direct advances totaling 80,000 (30k + 50k)
		self._record_advance(so, 30000.0, ref_no="ACC-30")
		self._record_advance(so, 50000.0, ref_no="ACC-50")
		st = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(st["paid_amount"]), 80000.0)
		self.assertEqual(flt(st["direct_advance_paid"]), 80000.0)
		self.assertEqual(flt(st["invoiced_paid"]), 0.0)

		# Partial invoice SI1 for qty=1 (50,000) pulling 50,000 from advances -> MUST STAY 80,000 (NO DOUBLE COUNTING!)
		si1 = make_so_sales_invoice(so.name)
		si1.items[0].qty = 1
		si1.update_stock = 0
		si1.calculate_taxes_and_totals()
		si1.set_advances()
		si1.insert(ignore_permissions=True)
		si1.submit()

		st_after_si1 = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(st_after_si1["direct_advance_paid"]), 30000.0)
		self.assertEqual(flt(st_after_si1["invoiced_paid"]), 50000.0)
		self.assertEqual(flt(st_after_si1["paid_amount"]), 80000.0)
		self.assertEqual(flt(st_after_si1["remaining_amount"]), 20000.0)
		self.assertFalse(st_after_si1["delivery_allowed"])

		# Second invoice SI2 for remaining qty=1 (50,000), pulling 30k remaining advance + 20k direct SI payment!
		si2 = make_so_sales_invoice(so.name)
		si2.update_stock = 0
		si2.calculate_taxes_and_totals()
		si2.set_advances()
		si2.insert(ignore_permissions=True)
		si2.submit()
		pe_si2 = self._record_si_payment(si2, 20000.0, ref_no="ACC-SI2-20")

		st_full = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(st_full["direct_advance_paid"]), 0.0)
		self.assertEqual(flt(st_full["invoiced_paid"]), 100000.0)
		self.assertEqual(flt(st_full["paid_amount"]), 100000.0)
		self.assertEqual(flt(st_full["remaining_amount"]), 0.0)
		self.assertTrue(st_full["delivery_allowed"])

		# Cancelling SI2 payment drops paid back to 80,000
		pe_si2.cancel()
		st_cancel = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(st_cancel["paid_amount"]), 80000.0)
		self.assertFalse(st_cancel["delivery_allowed"])

	def test_unallocated_advance_ignored_until_payment_reconciliation(self):
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100)
		so = self._create_glass_so(qty=1, rate=50000.0)

		# Record an UNALLOCATED customer advance (not linked to SO or SI)
		pe_unalloc = frappe.new_doc("Payment Entry")
		pe_unalloc.payment_type = "Receive"
		pe_unalloc.company = self.company
		pe_unalloc.party_type = "Customer"
		pe_unalloc.party = self.customer
		pe_unalloc.paid_from = self.receivable_account
		pe_unalloc.paid_to = self.bank_account
		pe_unalloc.paid_amount = 50000.0
		pe_unalloc.received_amount = 50000.0
		pe_unalloc.reference_no = f"UNALLOC-{frappe.generate_hash(length=5)}"
		pe_unalloc.reference_date = today()
		pe_unalloc.insert(ignore_permissions=True)
		pe_unalloc.submit()

		# Must NOT count unallocated customer balance!
		st_before = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(st_before["paid_amount"]), 0.0)
		self.assertFalse(st_before["production_allowed"])

		# Create SI and reconcile unallocated PE using ERPNext Payment Reconciliation
		si = make_so_sales_invoice(so.name)
		si.update_stock = 0
		si.insert(ignore_permissions=True)
		si.submit()

		pr = frappe.get_doc("Payment Reconciliation")
		pr.company = self.company
		pr.party_type = "Customer"
		pr.party = self.customer
		pr.receivable_payable_account = self.receivable_account
		pr.get_unreconciled_entries()
		inv_rows = [r for r in pr.invoices if r.invoice_number == si.name]
		pay_rows = [r for r in pr.payments if r.reference_name == pe_unalloc.name]
		self.assertTrue(inv_rows and pay_rows)
		pr.allocate_entries({"invoices": [r.as_dict() for r in inv_rows], "payments": [r.as_dict() for r in pay_rows]})
		pr.reconcile()

		st_after = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(st_after["paid_amount"]), 50000.0)
		self.assertTrue(st_after["production_allowed"])
		self.assertTrue(st_after["delivery_allowed"])

	def test_credit_note_not_counted_as_payment_and_ambiguous_multi_so_invoice_fails_safely(self):
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100)
		so = self._create_glass_so(qty=1, rate=50000.0)
		si = make_so_sales_invoice(so.name)
		si.update_stock = 0
		si.insert(ignore_permissions=True)
		si.submit()
		cn = make_sales_return(si.name)
		cn.update_stock = 0
		cn.insert(ignore_permissions=True)
		cn.submit()

		# Credit note must NOT count as cash payment!
		st_cn = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(st_cn["paid_amount"]), 0.0)
		self.assertFalse(st_cn["delivery_allowed"])

		# Ambiguous multi-SO single Sales Invoice with payment fails safely!
		so_x = self._create_glass_so(qty=1, rate=50000.0)
		so_y = self._create_glass_so(qty=1, rate=50000.0)
		si_mix = make_so_sales_invoice(so_x.name)
		si_mix.update_stock = 0
		si_y_tmp = make_so_sales_invoice(so_y.name)
		row_y = si_y_tmp.items[0].as_dict()
		row_y["name"] = None
		si_mix.append("items", row_y)
		si_mix.insert(ignore_permissions=True)
		si_mix.submit()
		self._record_si_payment(si_mix, 60000.0, ref_no="AMBIG-60")

		st_x = get_sales_order_payment_status(so_x.name)
		self.assertTrue(st_x["ambiguous_allocation"])
		self.assertFalse(st_x["production_allowed"])
		self.assertFalse(st_x["delivery_allowed"])
		self.assertIn(si_mix.name, st_x["ambiguity_error"])

	def test_usd_currency_rounding_discount_vat_and_zero_value_orders(self):
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100)
		if frappe.db.exists("Currency", "USD") and not cint(frappe.db.get_value("Currency", "USD", "enabled")):
			c = frappe.get_doc("Currency", "USD")
			c.enabled = 1
			c.save()

		# 1. USD Sales Order (100 USD @ 2500 TZS/USD = 250,000 TZS)
		so_usd = self._create_glass_so(qty=1, rate=100.0, currency="USD", conversion_rate=2500.0)
		self._record_advance(so_usd, 125000.0, ref_no="USD-50")  # 50 USD in TZS party currency
		st_usd = get_sales_order_payment_status(so_usd.name)
		self.assertEqual(st_usd["currency"], "USD")
		self.assertEqual(flt(st_usd["order_total"], 2), 100.0)
		self.assertEqual(flt(st_usd["paid_amount"], 2), 50.0)
		self.assertEqual(flt(st_usd["paid_percentage"], 2), 50.0)
		self.assertTrue(st_usd["production_allowed"])
		self.assertFalse(st_usd["delivery_allowed"])

		# Invoice USD SO + allocate advance + pay remaining 50 USD (125k TZS) -> 100 USD paid!
		si_usd = make_so_sales_invoice(so_usd.name)
		si_usd.update_stock = 0
		si_usd.calculate_taxes_and_totals()
		si_usd.set_advances()
		si_usd.insert(ignore_permissions=True)
		si_usd.submit()
		self._record_si_payment(si_usd, 125000.0, ref_no="USD-100")
		st_usd_full = get_sales_order_payment_status(so_usd.name)
		self.assertEqual(flt(st_usd_full["paid_amount"], 2), 100.0)
		self.assertTrue(st_usd_full["delivery_allowed"])

		# 2. Discounted + VAT-inclusive + rounded_total vs disable_rounded_total
		so_vat = self._create_glass_so(qty=1, rate=100000.33, discount_pct=10.0, tax_rate=18.0, disable_rounded_total=0)
		st_vat = get_sales_order_payment_status(so_vat.name)
		expected_rounded = flt(so_vat.rounded_total or so_vat.grand_total, 2)
		self.assertEqual(flt(st_vat["order_total"], 2), expected_rounded)

		so_exact = self._create_glass_so(qty=1, rate=100000.33, discount_pct=10.0, tax_rate=18.0, disable_rounded_total=1)
		st_exact = get_sales_order_payment_status(so_exact.name)
		self.assertEqual(flt(st_exact["order_total"], 2), flt(so_exact.grand_total, 2))

		# 3. Zero-value order -> 100% paid, both production & delivery allowed
		so_zero = self._create_glass_so(qty=1, rate=0.0)
		st_zero = get_sales_order_payment_status(so_zero.name)
		self.assertEqual(flt(st_zero["order_total"]), 0.0)
		self.assertEqual(flt(st_zero["paid_percentage"]), 100.0)
		self.assertTrue(st_zero["production_allowed"])
		self.assertTrue(st_zero["delivery_allowed"])


class TestPaymentIntegrityHardening(_PaymentControlTestBase):
	"""Milestone 3B.1 Section 3: 20 real-document payment-integrity scenarios."""

	def setUp(self):
		super().setUp()
		self._enable_controls(enabled=1, prod_pct=50, deliv_pct=100, allow_overrides=1, override_role="Glass Manager")
		self.cash_account = frappe.get_cached_value("Company", self.company, "default_cash_account") or frappe.db.get_value(
			"Account", {"company": self.company, "account_type": "Cash", "is_group": 0, "disabled": 0}, "name"
		)
		self.write_off_account = frappe.get_cached_value("Company", self.company, "write_off_account") or frappe.db.get_value(
			"Account", {"company": self.company, "root_type": "Expense", "is_group": 0, "disabled": 0}, "name"
		)
		self.fx_account = frappe.get_cached_value("Company", self.company, "exchange_gain_loss_account") or self.write_off_account
		self.income_account = frappe.get_cached_value("Company", self.company, "default_income_account") or frappe.db.get_value(
			"Account", {"company": self.company, "root_type": "Income", "is_group": 0, "disabled": 0}, "name"
		)
		self.cost_center = frappe.get_cached_value("Company", self.company, "cost_center")

	def _create_so_and_si(self, *, qty: float = 1, rate: float = 100000.0, currency: str | None = None, conversion_rate: float = 1.0):
		so = self._create_glass_so(qty=qty, rate=rate, currency=currency, conversion_rate=conversion_rate)
		si = make_so_sales_invoice(so.name)
		si.update_stock = 0
		si.insert(ignore_permissions=True)
		si.submit()
		si.reload()
		return so, si

	def _make_je(self, voucher_type: str, accounts: list[dict], *, cheque_no: str | None = None):
		je = frappe.new_doc("Journal Entry")
		je.voucher_type = voucher_type
		je.company = self.company
		je.posting_date = today()
		if voucher_type == "Bank Entry" or cheque_no:
			je.cheque_no = cheque_no or f"CHQ-{frappe.generate_hash(length=5)}"
			je.cheque_date = today()
		for row in accounts:
			je.append("accounts", row)
		je.insert(ignore_permissions=True)
		je.submit()
		return je

	def test_01_write_off_journal_entry_excluded(self):
		so, si = self._create_so_and_si(rate=100000.0)
		self._make_je(
			"Write Off Entry",
			[
				{"account": self.write_off_account, "cost_center": self.cost_center, "debit_in_account_currency": 100000.0},
				{
					"account": self.receivable_account,
					"party_type": "Customer",
					"party": so.customer,
					"reference_type": "Sales Invoice",
					"reference_name": si.name,
					"credit_in_account_currency": 100000.0,
				},
			],
		)
		si.reload()
		st = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(si.outstanding_amount), 0.0)
		self.assertEqual(flt(st["paid_amount"]), 0.0)
		self.assertFalse(st["production_allowed"])
		self.assertFalse(st["delivery_allowed"])

	def test_02_manual_discount_journal_entry_excluded(self):
		so, si = self._create_so_and_si(rate=100000.0)
		self._make_je(
			"Journal Entry",
			[
				{"account": self.write_off_account, "cost_center": self.cost_center, "debit_in_account_currency": 100000.0},
				{
					"account": self.receivable_account,
					"party_type": "Customer",
					"party": so.customer,
					"reference_type": "Sales Invoice",
					"reference_name": si.name,
					"credit_in_account_currency": 100000.0,
				},
			],
		)
		si.reload()
		st = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(si.outstanding_amount), 0.0)
		self.assertEqual(flt(st["paid_amount"]), 0.0)
		self.assertFalse(st["production_allowed"])
		self.assertFalse(st["delivery_allowed"])

	def test_03_exchange_gain_or_loss_journal_entry_excluded(self):
		so, si = self._create_so_and_si(rate=100000.0)
		self._make_je(
			"Exchange Gain Or Loss",
			[
				{"account": self.fx_account, "cost_center": self.cost_center, "debit_in_account_currency": 100000.0},
				{
					"account": self.receivable_account,
					"party_type": "Customer",
					"party": so.customer,
					"reference_type": "Sales Invoice",
					"reference_name": si.name,
					"credit_in_account_currency": 100000.0,
				},
			],
		)
		st = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(st["paid_amount"]), 0.0)
		self.assertFalse(st["production_allowed"])
		self.assertFalse(st["delivery_allowed"])

	def test_04_exchange_rate_revaluation_journal_entry_excluded(self):
		so, si = self._create_so_and_si(rate=100000.0)
		try:
			self._make_je(
				"Exchange Rate Revaluation",
				[
					{"account": self.fx_account, "cost_center": self.cost_center, "debit_in_account_currency": 100000.0},
					{
						"account": self.receivable_account,
						"party_type": "Customer",
						"party": so.customer,
						"reference_type": "Sales Invoice",
						"reference_name": si.name,
						"credit_in_account_currency": 100000.0,
					},
				],
			)
		except frappe.ValidationError:
			# Document ERPNext's own validation if Exchange Rate Revaluation requires multi-currency setup.
			pass
		st = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(st["paid_amount"]), 0.0)
		self.assertFalse(st["production_allowed"])
		self.assertFalse(st["delivery_allowed"])

	def test_05_opening_journal_entry_excluded(self):
		so, si = self._create_so_and_si(rate=100000.0)
		opening_acc = frappe.db.get_value(
			"Account", {"company": self.company, "account_type": "Temporary", "is_group": 0, "disabled": 0}, "name"
		) or self.write_off_account
		try:
			self._make_je(
				"Opening Entry",
				[
					{"account": opening_acc, "cost_center": self.cost_center, "is_advance": "No", "debit_in_account_currency": 100000.0},
					{
						"account": self.receivable_account,
						"party_type": "Customer",
						"party": so.customer,
						"reference_type": "Sales Invoice",
						"reference_name": si.name,
						"credit_in_account_currency": 100000.0,
					},
				],
			)
		except frappe.ValidationError:
			# ERPNext may reject Opening Entry referencing a submitted SI directly.
			pass
		st = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(st["paid_amount"]), 0.0)
		self.assertFalse(st["production_allowed"])
		self.assertFalse(st["delivery_allowed"])

	def test_06_legitimate_bank_receipt_journal_entry_allowed(self):
		so, si = self._create_so_and_si(rate=100000.0)
		self._make_je(
			"Bank Entry",
			[
				{"account": self.bank_account, "debit_in_account_currency": 100000.0},
				{
					"account": self.receivable_account,
					"party_type": "Customer",
					"party": so.customer,
					"reference_type": "Sales Invoice",
					"reference_name": si.name,
					"credit_in_account_currency": 100000.0,
				},
			],
		)
		st = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(st["paid_amount"]), 100000.0)
		self.assertTrue(st["production_allowed"])
		self.assertTrue(st["delivery_allowed"])

	def test_07_legitimate_cash_receipt_journal_entry_allowed(self):
		so, si = self._create_so_and_si(rate=100000.0)
		self._make_je(
			"Cash Entry",
			[
				{"account": self.cash_account, "debit_in_account_currency": 100000.0},
				{
					"account": self.receivable_account,
					"party_type": "Customer",
					"party": so.customer,
					"reference_type": "Sales Invoice",
					"reference_name": si.name,
					"credit_in_account_currency": 100000.0,
				},
			],
		)
		st = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(st["paid_amount"]), 100000.0)
		self.assertTrue(st["production_allowed"])
		self.assertTrue(st["delivery_allowed"])

	def test_08_mixed_bank_receipt_and_write_off_je_counts_only_cash(self):
		so, si = self._create_so_and_si(rate=100000.0)
		self._make_je(
			"Bank Entry",
			[
				{"account": self.bank_account, "debit_in_account_currency": 80000.0},
				{"account": self.write_off_account, "cost_center": self.cost_center, "debit_in_account_currency": 20000.0},
				{
					"account": self.receivable_account,
					"party_type": "Customer",
					"party": so.customer,
					"reference_type": "Sales Invoice",
					"reference_name": si.name,
					"credit_in_account_currency": 100000.0,
				},
			],
		)
		si.reload()
		st = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(si.outstanding_amount), 0.0)
		self.assertEqual(flt(st["paid_amount"]), 80000.0)
		self.assertEqual(flt(st["paid_percentage"]), 80.0)
		self.assertTrue(st["production_allowed"])
		self.assertFalse(st["delivery_allowed"])
		self.assertEqual(flt(st["delivery_shortfall"]), 20000.0)

	def test_09_je_with_unrelated_cash_and_customer_write_off_fails_safely(self):
		so, si = self._create_so_and_si(rate=100000.0)
		self._make_je(
			"Journal Entry",
			[
				{"account": self.cash_account, "debit_in_account_currency": 50000.0},
				{"account": self.write_off_account, "cost_center": self.cost_center, "debit_in_account_currency": 100000.0},
				{"account": self.income_account, "cost_center": self.cost_center, "credit_in_account_currency": 50000.0},
				{
					"account": self.receivable_account,
					"party_type": "Customer",
					"party": so.customer,
					"reference_type": "Sales Invoice",
					"reference_name": si.name,
					"credit_in_account_currency": 100000.0,
				},
			],
		)
		st = get_sales_order_payment_status(so.name)
		self.assertTrue(st["ambiguous_allocation"] or flt(st["paid_amount"]) == 0.0)
		self.assertFalse(st["production_allowed"])
		self.assertFalse(st["delivery_allowed"])

	def test_10_zero_cash_payment_entry_rejected_and_guard_returns_zero(self):
		from glass_factory.glass_factory.payment_controls import _evaluate_entry_cash_amount

		so, si = self._create_so_and_si(rate=100000.0)
		pe0 = get_payment_entry("Sales Invoice", si.name, party_amount=100000.0)
		pe0.paid_to = self.bank_account
		pe0.paid_amount = 0.0
		pe0.received_amount = 0.0
		pe0.references[0].allocated_amount = 100000.0
		pe0.append("deductions", {"account": self.write_off_account, "cost_center": self.cost_center, "amount": 100000.0})
		pe0.reference_no = f"ZERO-{frappe.generate_hash(length=5)}"
		pe0.reference_date = today()
		with self.assertRaises(frappe.ValidationError):
			pe0.insert(ignore_permissions=True)
			pe0.submit()

		# Also verify our evaluator rejects a zero-cash PE record directly.
		fake_ctx = frappe._dict(
			exchange_gain_loss_account=self.fx_account,
			pe_map={"PE-ZERO": frappe._dict(payment_type="Receive", paid_amount=0.0, received_amount=0.0, base_received_amount=0.0)},
			pe_refs={},
			pe_deductions={},
			je_map={},
			je_accounts={},
			account_types={},
		)
		amt, err = _evaluate_entry_cash_amount(
			voucher_type="Payment Entry",
			voucher_no="PE-ZERO",
			target_voucher_type="Sales Invoice",
			target_voucher_name=si.name,
			customer=so.customer,
			so_name=so.name,
			signed_amount_in_entry_currency=100000.0,
			entry_currency=self.company_currency,
			base_amount=100000.0,
			so_currency=self.company_currency,
			company_currency=self.company_currency,
			conversion_rate=1.0,
			transaction_date=today(),
			voucher_ctx=fake_ctx,
		)
		self.assertEqual(amt, 0.0)
		self.assertIsNone(err)

	def test_11_payment_entry_with_cash_plus_write_off_deduction(self):
		so, si = self._create_so_and_si(rate=100000.0)
		pe = get_payment_entry("Sales Invoice", si.name, party_amount=100000.0)
		pe.paid_to = self.bank_account
		pe.paid_amount = 80000.0
		pe.received_amount = 80000.0
		pe.references[0].allocated_amount = 100000.0
		pe.append("deductions", {"account": self.write_off_account, "cost_center": self.cost_center, "amount": 20000.0})
		pe.reference_no = f"PEDED-{frappe.generate_hash(length=5)}"
		pe.reference_date = today()
		pe.insert(ignore_permissions=True)
		pe.submit()
		si.reload()
		st = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(si.outstanding_amount), 0.0)
		self.assertEqual(flt(st["paid_amount"]), 80000.0)
		self.assertTrue(st["production_allowed"])
		self.assertFalse(st["delivery_allowed"])
		self.assertEqual(flt(st["delivery_shortfall"]), 20000.0)

	def test_12_partial_payment_followed_by_separate_write_off_je(self):
		so, si = self._create_so_and_si(rate=100000.0)
		self._record_si_payment(si, 80000.0, ref_no="PART-80")
		self._make_je(
			"Write Off Entry",
			[
				{"account": self.write_off_account, "cost_center": self.cost_center, "debit_in_account_currency": 20000.0},
				{
					"account": self.receivable_account,
					"party_type": "Customer",
					"party": so.customer,
					"reference_type": "Sales Invoice",
					"reference_name": si.name,
					"credit_in_account_currency": 20000.0,
				},
			],
		)
		si.reload()
		st = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(si.outstanding_amount), 0.0)
		self.assertEqual(flt(st["paid_amount"]), 80000.0)
		self.assertTrue(st["production_allowed"])
		self.assertFalse(st["delivery_allowed"])

	def test_13_full_legitimate_payment_allows_production_and_delivery(self):
		so, si = self._create_so_and_si(rate=100000.0)
		self._record_si_payment(si, 100000.0, ref_no="FULL-100")
		st = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(st["paid_amount"]), 100000.0)
		self.assertTrue(st["production_allowed"])
		self.assertTrue(st["delivery_allowed"])

	def test_14_payment_cancellation_removes_eligibility(self):
		so, si = self._create_so_and_si(rate=100000.0)
		pe = self._record_si_payment(si, 100000.0, ref_no="CANC-100")
		self.assertTrue(get_sales_order_payment_status(so.name)["delivery_allowed"])
		pe.cancel()
		st = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(st["paid_amount"]), 0.0)
		self.assertFalse(st["production_allowed"])
		self.assertFalse(st["delivery_allowed"])

	def test_15_cash_refund_reduces_paid_amount_and_blocks_delivery(self):
		so, si = self._create_so_and_si(rate=100000.0)
		self._record_si_payment(si, 100000.0, ref_no="ORIG-100")
		self.assertTrue(get_sales_order_payment_status(so.name)["delivery_allowed"])

		cn = make_sales_return(si.name)
		cn.update_stock = 0
		cn.insert(ignore_permissions=True)
		cn.submit()

		pe_refund = frappe.new_doc("Payment Entry")
		pe_refund.payment_type = "Pay"
		pe_refund.company = self.company
		pe_refund.party_type = "Customer"
		pe_refund.party = so.customer
		pe_refund.paid_from = self.bank_account
		pe_refund.paid_to = self.receivable_account
		pe_refund.paid_amount = 30000.0
		pe_refund.received_amount = 30000.0
		pe_refund.reference_no = f"REFUND-{frappe.generate_hash(length=5)}"
		pe_refund.reference_date = today()
		pe_refund.append(
			"references",
			{
				"reference_doctype": "Sales Invoice",
				"reference_name": cn.name,
				"total_amount": flt(cn.grand_total),
				"outstanding_amount": flt(cn.outstanding_amount),
				"allocated_amount": -30000.0,
			},
		)
		pe_refund.insert(ignore_permissions=True)
		pe_refund.submit()

		st = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(st["paid_amount"]), 70000.0)
		self.assertTrue(st["production_allowed"])
		self.assertFalse(st["delivery_allowed"])

	def test_16_payment_reconciliation_counts_cash_once(self):
		so, si = self._create_so_and_si(rate=100000.0)
		pe = frappe.new_doc("Payment Entry")
		pe.payment_type = "Receive"
		pe.company = self.company
		pe.party_type = "Customer"
		pe.party = so.customer
		pe.paid_from = self.receivable_account
		pe.paid_to = self.bank_account
		pe.paid_amount = 100000.0
		pe.received_amount = 100000.0
		pe.reference_no = f"RECON-{frappe.generate_hash(length=5)}"
		pe.reference_date = today()
		pe.insert(ignore_permissions=True)
		pe.submit()
		self.assertEqual(flt(get_sales_order_payment_status(so.name)["paid_amount"]), 0.0)

		pr = frappe.get_doc("Payment Reconciliation")
		pr.company = self.company
		pr.party_type = "Customer"
		pr.party = so.customer
		pr.receivable_payable_account = self.receivable_account
		pr.get_unreconciled_entries()
		inv_rows = [r for r in pr.invoices if r.invoice_number == si.name]
		pay_rows = [r for r in pr.payments if r.reference_name == pe.name]
		pr.allocate_entries({"invoices": [r.as_dict() for r in inv_rows], "payments": [r.as_dict() for r in pay_rows]})
		pr.reconcile()

		st = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(st["paid_amount"]), 100000.0)
		self.assertTrue(st["delivery_allowed"])

	def test_17_multiple_invoice_references_pure_cash_vs_with_deduction(self):
		so1, si1 = self._create_so_and_si(rate=100000.0)
		so2, si2 = self._create_so_and_si(rate=50000.0)

		# Pure cash PE split across 2 SIs -> exact per-SO attribution!
		pe_cash = frappe.new_doc("Payment Entry")
		pe_cash.payment_type = "Receive"
		pe_cash.company = self.company
		pe_cash.party_type = "Customer"
		pe_cash.party = self.customer
		pe_cash.paid_from = self.receivable_account
		pe_cash.paid_to = self.bank_account
		pe_cash.paid_amount = 150000.0
		pe_cash.received_amount = 150000.0
		pe_cash.reference_no = f"MULTI-CASH-{frappe.generate_hash(length=5)}"
		pe_cash.reference_date = today()
		pe_cash.append("references", {"reference_doctype": "Sales Invoice", "reference_name": si1.name, "allocated_amount": 100000.0})
		pe_cash.append("references", {"reference_doctype": "Sales Invoice", "reference_name": si2.name, "allocated_amount": 50000.0})
		pe_cash.insert(ignore_permissions=True)
		pe_cash.submit()

		self.assertEqual(flt(get_sales_order_payment_status(so1.name)["paid_amount"]), 100000.0)
		self.assertEqual(flt(get_sales_order_payment_status(so2.name)["paid_amount"]), 50000.0)
		pe_cash.cancel()

		# Multi-reference PE WITH non-cash deduction -> fails safely as ambiguous!
		pe_amb = frappe.new_doc("Payment Entry")
		pe_amb.payment_type = "Receive"
		pe_amb.company = self.company
		pe_amb.party_type = "Customer"
		pe_amb.party = self.customer
		pe_amb.paid_from = self.receivable_account
		pe_amb.paid_to = self.bank_account
		pe_amb.paid_amount = 130000.0
		pe_amb.received_amount = 130000.0
		pe_amb.reference_no = f"MULTI-DED-{frappe.generate_hash(length=5)}"
		pe_amb.reference_date = today()
		pe_amb.append("references", {"reference_doctype": "Sales Invoice", "reference_name": si1.name, "allocated_amount": 100000.0})
		pe_amb.append("references", {"reference_doctype": "Sales Invoice", "reference_name": si2.name, "allocated_amount": 50000.0})
		pe_amb.append("deductions", {"account": self.write_off_account, "cost_center": self.cost_center, "amount": 20000.0})
		pe_amb.insert(ignore_permissions=True)
		pe_amb.submit()

		st1 = get_sales_order_payment_status(so1.name)
		self.assertTrue(st1["ambiguous_allocation"])
		self.assertFalse(st1["production_allowed"])
		self.assertFalse(st1["delivery_allowed"])

	def test_18_usd_receipt_against_tzs_company(self):
		if frappe.db.exists("Currency", "USD") and not cint(frappe.db.get_value("Currency", "USD", "enabled")):
			c = frappe.get_doc("Currency", "USD")
			c.enabled = 1
			c.save()
		so_usd = self._create_glass_so(qty=1, rate=100.0, currency="USD", conversion_rate=2500.0)
		self._record_advance(so_usd, 125000.0, ref_no="USD-INT-50")
		st = get_sales_order_payment_status(so_usd.name)
		self.assertEqual(flt(st["paid_amount"], 2), 50.0)
		self.assertTrue(st["production_allowed"])
		self.assertFalse(st["delivery_allowed"])

	def test_19_advance_partially_transferred_to_sales_invoice_no_double_count(self):
		so = self._create_glass_so(qty=2, rate=50000.0)
		self._record_advance(so, 80000.0, ref_no="ADV80")
		si1 = make_so_sales_invoice(so.name)
		si1.items[0].qty = 1
		si1.update_stock = 0
		si1.calculate_taxes_and_totals()
		si1.set_advances()
		si1.insert(ignore_permissions=True)
		si1.submit()
		st = get_sales_order_payment_status(so.name)
		self.assertEqual(flt(st["direct_advance_paid"]), 30000.0)
		self.assertEqual(flt(st["invoiced_paid"]), 50000.0)
		self.assertEqual(flt(st["paid_amount"]), 80000.0)
		self.assertFalse(st["delivery_allowed"])

	def test_20_multi_order_single_invoice_fails_safely(self):
		so_x = self._create_glass_so(qty=1, rate=50000.0)
		so_y = self._create_glass_so(qty=1, rate=50000.0)
		si_mix = make_so_sales_invoice(so_x.name)
		si_mix.update_stock = 0
		si_y_tmp = make_so_sales_invoice(so_y.name)
		row_y = si_y_tmp.items[0].as_dict()
		row_y["name"] = None
		si_mix.append("items", row_y)
		si_mix.insert(ignore_permissions=True)
		si_mix.submit()
		self._record_si_payment(si_mix, 60000.0, ref_no="AMBIG-M3B1")
		st_x = get_sales_order_payment_status(so_x.name)
		self.assertTrue(st_x["ambiguous_allocation"])
		self.assertFalse(st_x["production_allowed"])
		self.assertFalse(st_x["delivery_allowed"])


class TestProcessingJobAndWorkspaceHardening(_PaymentControlTestBase):
	"""Regression tests for Glass Processing Job payment gating and Workspace/Sidebar integrity."""

	def _make_draft_processing_job(self, so, *, cutting_job=None, qty=1):
		gpj = frappe.new_doc("Glass Processing Job")
		gpj.company = self.company
		if cutting_job:
			gpj.cutting_job = cutting_job
		gpj.append(
			"inputs",
			{
				"sales_order": so.name,
				"sales_order_item": so.items[0].name,
				"cut_wip_item": self.wip_item,
				"warehouse": self.wip_wh,
				"qty": qty,
			},
		)
		gpj.append(
			"outputs",
			{
				"sales_order": so.name,
				"sales_order_item": so.items[0].name,
				"final_item": self.final_item,
				"warehouse": self.final_wh,
				"qty": qty,
			},
		)
		gpj.append("operations", {"operation": "POL", "operation_label": "Polish", "status": "Pending"})
		gpj.insert(ignore_permissions=True)
		return gpj

	def test_standalone_processing_job_blocked_without_advance(self):
		self._enable_controls(enabled=1, prod_pct=50.0, deliv_pct=100.0)
		so = self._create_glass_so(qty=2, rate=50000.0)
		gpj = self._make_draft_processing_job(so, qty=1)
		with self.assertRaisesRegex(frappe.ValidationError, "Production cannot begin"):
			gpj.submit()
		# Recording exact 50% advance allows submission
		self._record_advance(so, 50000.0, ref_no="GPJ-ADV")
		gpj.reload()
		gpj.submit()
		self.assertEqual(gpj.docstatus, 1)

	def test_linked_processing_job_honors_cutting_job_override_and_blocks_on_payment_loss(self):
		self._enable_controls(enabled=1, prod_pct=50.0, deliv_pct=100.0, allow_overrides=1)
		raw_batch = self._receive_stock(self.raw_item, self.raw_wh, 2, rate=100000.0)
		so = self._create_glass_so(qty=2, rate=50000.0)
		cj = make_cutting_job(so.name)
		cj.source_sheets[0].batch_no = raw_batch
		cj.save()
		ovr = request_payment_override(so.name, STAGE_PRODUCTION, "Cutting Job", cj.name, "Approved rush run")
		approve_payment_override(ovr["name"])
		cj.submit()
		# Linked processing job reuses the Cutting Job's consumed Production override
		gpj = self._make_draft_processing_job(so, cutting_job=cj.name, qty=1)
		gpj.submit()
		self.assertEqual(gpj.docstatus, 1)
		# A processing repack Stock Entry without a Sales Order must be blocked on submit
		wip_batch = self._receive_stock(self.wip_item, self.wip_wh, 1, rate=10000.0)
		se_unlinked = frappe.new_doc("Stock Entry")
		se_unlinked.company = self.company
		se_unlinked.stock_entry_type = "Glass Processing Repack"
		se_unlinked.purpose = "Repack"
		se_unlinked.gf_glass_stock_flow = "Cut WIP to Final"
		se_unlinked.append(
			"items",
			{
				"item_code": self.wip_item,
				"s_warehouse": self.wip_wh,
				"qty": 1,
				"batch_no": wip_batch,
				"use_serial_batch_fields": 1,
			},
		)
		se_unlinked.append(
			"items",
			{
				"item_code": self.final_item,
				"t_warehouse": self.final_wh,
				"qty": 1,
				"basic_rate": 10000.0,
				"batch_no": self._create_batch(self.final_item, "M2C-FIN-UNL"),
				"use_serial_batch_fields": 1,
			},
		)
		se_unlinked.insert(ignore_permissions=True)
		with self.assertRaisesRegex(frappe.ValidationError, "no linked Sales Order"):
			se_unlinked.submit()

	def test_processing_job_blocked_after_advance_cancelled(self):
		self._enable_controls(enabled=1, prod_pct=50.0, deliv_pct=100.0)
		so = self._create_glass_so(qty=2, rate=50000.0)
		pe = self._record_advance(so, 50000.0, ref_no="GPJ-CANCEL")
		gpj = self._make_draft_processing_job(so, qty=1)
		pe.cancel()
		with self.assertRaisesRegex(frappe.ValidationError, "Production cannot begin"):
			gpj.submit()

	def test_workspace_and_sidebar_reference_valid_doctypes_and_reports(self):
		import json
		from pathlib import Path

		app_root = Path(frappe.get_app_path("glass_factory"))
		ws = json.loads((app_root / "fixtures" / "glass_factory_workspace.json").read_text())[0]
		sb = json.loads((app_root / "workspace_sidebar" / "glass_factory.json").read_text())
		required_reports = {
			"Glass Product Specification Summary",
			"Glass Costing and Margin Report",
			"Glass Production Progress Report",
			"Glass Cutting Yield and Waste Report",
			"Glass Processing Cost Report",
			"Glass Stock Traceability Report",
			"Layout Visualizer",
			"Remnant Inventory",
		}
		ws_reports = {l["link_to"] for l in ws["links"] if l.get("link_type") == "Report"}
		sb_reports = {l["link_to"] for l in sb["items"] if l.get("link_type") == "Report"}
		self.assertEqual(ws_reports, required_reports)
		self.assertEqual(sb_reports, required_reports)
		for link in ws["links"]:
			if link.get("type") == "Link":
				self.assertTrue(frappe.db.exists(link["link_type"], link["link_to"]), f"Missing {link}")
		for item in sb["items"]:
			if item.get("type") == "Link":
				self.assertTrue(frappe.db.exists(item["link_type"], item["link_to"]), f"Missing {item}")

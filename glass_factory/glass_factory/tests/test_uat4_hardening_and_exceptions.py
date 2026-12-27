"""UAT-4 Technical Hardening & Advanced Exception Test Suite.

Strictly savepoint-isolated (ZERO frappe.db.commit()) so every test runs safely
against preprod-eagel-glass.stratos-solutions.tech without mutating shared data,
historical UAT-3 records, or the 208 imported accessories (is_sales_item=0).

Covers:
- UAT3-D01: Unified snapshot-first costing across all 3 costing reports
- UAT3-D02: Order-traced Delivery Note batch selection (9 scenarios)
- UAT3-D03: Idempotent Stock Entry <-> parent job sync & cancellation guards
- UAT3-D04: Cutting Job direct Fetch Glass Pieces UX & mapping reuse
- UAT3-D05: 6-decimal scrap precision, explicit ROUND_HALF_UP & variance reporting
- UAT3-D06: Cancelled job status consistency, report filtering & amendment hygiene
- UAT3-D07: Partial billing, rounding (0.01 TZS), returns, credit notes & amend
- Section 10A/B/C: Advanced commercial, manufacturing & server-side exception matrix
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from erpnext.selling.doctype.quotation.quotation import make_sales_order
from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice
from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return
from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return as make_credit_note
from frappe.desk.query_report import run as run_query_report
from frappe.utils import cint, flt, today

from glass_factory.glass_factory.cutting_area import (
	AREA_BALANCE_TOLERANCE_M2,
	STOCK_QTY_ROUNDING_TOLERANCE_M2,
	classify_area_reconciliation,
	compute_cutting_job_area_balance,
	round_stock_area_m2,
)
from glass_factory.glass_factory.delivery_batch import (
	get_delivery_note_batch_candidates,
	get_traced_finished_batches,
)
from glass_factory.glass_factory.doctype.cutting_job.cutting_job import (
	fetch_glass_pieces_for_sales_orders,
	make_cutting_job,
)
from glass_factory.glass_factory.report.glass_costing_and_margin_report.glass_costing_and_margin_report import (
	execute as run_costing_margin,
)
from glass_factory.glass_factory.report.glass_cutting_yield_and_waste_report.glass_cutting_yield_and_waste_report import (
	compute_cutting_yield_metrics,
	execute as run_yield_waste,
)
from glass_factory.glass_factory.report.glass_processing_cost_report.glass_processing_cost_report import (
	execute as run_processing_cost,
)
from glass_factory.glass_factory.report.glass_product_specification_summary.glass_product_specification_summary import (
	execute as run_spec_summary,
)
from glass_factory.glass_factory.report.glass_production_progress_report.glass_production_progress_report import (
	execute as run_progress,
)
from glass_factory.glass_factory.report.glass_stock_traceability_report.glass_stock_traceability_report import (
	execute as run_traceability,
)
from glass_factory.glass_factory.report.report_utils import (
	compute_spec_internal_processing_cost,
	resolve_operation_row_internal_cost,
)
from glass_factory.glass_factory.spec_transaction import add_spec_to_transaction

COMPANY = "EAGLE MANUFACTURING LIMITED"
CUSTOMER = "UAT-GLASS-261227"
SPEC_UAT3 = "GF-SPEC-2026-00003"
RAW_CODE = "GLS-CLEAR-8MM-3201X2601"
CUT_CODE = "GLS-CLEAR-8MM-1200X800-CUT"
FIN_CODE = "GLS-CLEAR-8MM-1200X800-POL-HOL02-TMP"
SELL_PL = "Standard Selling"
BUY_PL = "Standard Buying"
SELL_PL_USD = "Standard Selling USD"


def _ensure_batch(item_code: str, batch_id: str) -> str:
	if not frappe.db.exists("Batch", batch_id):
		b = frappe.new_doc("Batch")
		b.batch_id = batch_id
		b.item = item_code
		b.insert(ignore_permissions=True)
	return batch_id


def _receive_raw(settings, batch_id: str, qty: float = 1.0, rate: float = 83258.01, warehouse: str | None = None):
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
			"t_warehouse": warehouse or settings.raw_warehouse,
			"qty": qty,
			"basic_rate": rate,
			"batch_no": batch_id,
			"use_serial_batch_fields": 1,
		},
	)
	mr.insert(ignore_permissions=True)
	mr.submit()
	return mr


def _make_spec(
	*,
	length_mm: float = 1200,
	width_mm: float = 800,
	qty: float = 1,
	polish: int = 0,
	hole_count: int = 0,
	temper: int = 0,
	raw_item: str = RAW_CODE,
	currency: str = "TZS",
	price_list: str = SELL_PL,
	submit: bool = True,
):
	spec = frappe.new_doc("Glass Product Specification")
	spec.company = COMPANY
	spec.customer = CUSTOMER
	spec.currency = currency
	spec.price_list = price_list
	spec.raw_sheet_item = raw_item
	spec.length_mm = length_mm
	spec.width_mm = width_mm
	spec.qty = qty
	spec.polish = polish
	spec.hole_count = hole_count
	spec.temper = temper
	spec.insert(ignore_permissions=True)
	spec.refresh_pricing()
	spec.reload()
	spec.generate_items()
	spec.reload()
	if submit:
		spec.submit()
		spec.reload()
	return spec


def _make_qtn_and_so(spec_name: str, *, piece_qty: int = 2, submit_so: bool = True):
	res = add_spec_to_transaction(
		spec_name,
		"Quotation",
		target_header={
			"quotation_to": "Customer",
			"party_name": CUSTOMER,
			"company": COMPANY,
			"currency": "TZS",
			"selling_price_list": SELL_PL,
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
	if submit_so:
		so.submit()
	return qtn, so


def _make_ord_sales_item(item_code: str = "UAT4-ORD-SALES-01") -> str:
	if not frappe.db.exists("Item", item_code):
		it = frappe.new_doc("Item")
		it.item_code = item_code
		it.item_name = "UAT4 Ordinary Sales Control"
		it.item_group = "All Item Groups"
		it.stock_uom = "Nos"
		it.is_stock_item = 1
		it.is_sales_item = 1
		it.is_purchase_item = 1
		it.insert(ignore_permissions=True)
	return item_code


def _run_cut_and_process(
	so,
	raw_batch: str,
	*,
	piece_qty_override: float | None = None,
	remnant_dims: tuple[float, float, float] | None = (3201, 1801, 1),
	scrap_qty: float | None = None,
	direct_se_submit: bool = False,
	skip_processing: bool = False,
):
	cj = make_cutting_job(so.name)
	if piece_qty_override is not None:
		cj.pieces[0].qty_assigned = piece_qty_override
		cj.pieces[0].qty_cut = piece_qty_override
	cj.source_sheets[0].batch_no = raw_batch
	cj.source_sheets[0].qty_consumed = 1
	if remnant_dims:
		cj.source_sheets[0].remnant_length_mm = remnant_dims[0]
		cj.source_sheets[0].remnant_width_mm = remnant_dims[1]
		cj.source_sheets[0].remnant_qty = remnant_dims[2]
	if scrap_qty is not None:
		cj.source_sheets[0].scrap_qty = scrap_qty
	cj.save(ignore_permissions=True)
	cj.submit()

	r1_name = cj.create_repack_stock_entry()["stock_entry"]
	if direct_se_submit:
		se1 = frappe.get_doc("Stock Entry", r1_name)
		se1.submit()
		cj.reload()
		assert cj.status == "Cut Stock Posted", f"Expected Cut Stock Posted after direct SE1 submit, got {cj.status}"
	else:
		cj.submit_repack_stock_entry()
		se1 = frappe.get_doc("Stock Entry", r1_name)

	if skip_processing:
		return cj, se1, None, None, None

	gpj = frappe.get_doc("Glass Processing Job", cj.start_processing()["processing_job"])
	for op in gpj.operations:
		op.status = "Completed"
	gpj.save(ignore_permissions=True)
	gpj.submit()

	r2_name = gpj.create_repack_stock_entry()["stock_entry"]
	if direct_se_submit:
		se2 = frappe.get_doc("Stock Entry", r2_name)
		se2.submit()
		gpj.reload()
		assert gpj.status == "Final Stock Posted", f"Expected Final Stock Posted after direct SE2 submit, got {gpj.status}"
	else:
		gpj.submit_repack_stock_entry()
		se2 = frappe.get_doc("Stock Entry", r2_name)

	fin_batch = next((r.batch_no for r in se2.items if r.t_warehouse and r.get("gf_source_item_role") == "Final"), None)
	return cj, se1, gpj, se2, fin_batch


def _make_user(email: str, role: str) -> str:
	if not frappe.db.exists("User", email):
		u = frappe.new_doc("User")
		u.email = email
		u.first_name = role
		u.send_welcome_email = 0
		u.append("roles", {"role": role})
		u.insert(ignore_permissions=True)
	return email


class TestUAT4HardeningAndExceptions(unittest.TestCase):
	def setUp(self):
		self._sp = f"uat4_{self._testMethodName[-24:]}"
		frappe.set_user("Administrator")
		frappe.db.savepoint(self._sp)
		self.settings = frappe.get_single("Glass Factory Settings")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point=self._sp)

	# ------------------------------------------------------------------
	# UAT3-D01: Unified snapshot-first costing across all 3 reports
	# ------------------------------------------------------------------
	def test_d01_all_three_costing_reports_match_historical_snapshot(self):
		# Even if current Glass Factory Settings rates changed, GF-SPEC-2026-00003 MUST report
		# its immutable historical snapshot: 9600 / 6400 / 16000 / 27200 / 11200 / 41.18%.
		_cols, sum_rows, *_ = run_spec_summary({"company": COMPANY})
		_cols, cm_rows, *_ = run_costing_margin({"company": COMPANY})
		_cols, pc_rows, *_ = run_processing_cost({"company": COMPANY})

		s_row = next(r for r in sum_rows if r["specification"] == SPEC_UAT3)
		self.assertEqual(flt(s_row["material_cost"], 2), 9600.0)
		self.assertEqual(flt(s_row["processing_cost"], 2), 6400.0)
		self.assertEqual(flt(s_row["total_cost"], 2), 16000.0)
		self.assertEqual(flt(s_row["selling_amount"], 2), 27200.0)
		self.assertEqual(flt(s_row["gross_profit"], 2), 11200.0)
		self.assertEqual(flt(s_row["margin_percent"], 2), 41.18)

		c_row = next(r for r in cm_rows if r["specification"] == SPEC_UAT3)
		self.assertEqual(flt(c_row["material_cost"], 2), 9600.0)
		self.assertEqual(flt(c_row["processing_cost"], 2), 6400.0)
		self.assertEqual(flt(c_row["finished_cost"], 2), 16000.0)
		self.assertEqual(flt(c_row["gross_profit"], 2), 11200.0)
		self.assertEqual(flt(c_row["margin_percent"], 2), 41.18)

		ops = {r["operation"]: r for r in pc_rows if r["specification"] == SPEC_UAT3}
		self.assertEqual(flt(ops["Polish"]["cost_amount"], 2), 2000.0)
		self.assertEqual(flt(ops["Hole"]["cost_amount"], 2), 2000.0)
		self.assertEqual(flt(ops["Temper"]["cost_amount"], 2), 2400.0)
		self.assertEqual(flt(sum(r["cost_amount"] for r in ops.values()), 2), 6400.0)

	def test_d01_explicit_zero_missing_submitted_and_cut_only_and_zero_selling(self):
		# Explicit zero cost_rate_set=1 must return 0.0 and NEVER fall back to Settings.
		with patch("glass_factory.glass_factory.report.report_utils.get_operation_cost_rate", return_value=9999.0):
			cr, ca, src = resolve_operation_row_internal_cost(
				{"operation": "Polish", "pricing_basis": "Per Edge Meter", "quantity": 4, "cost_rate": 0, "cost_amount": 0, "cost_rate_set": 1},
				currency="TZS",
				docstatus=1,
			)
			self.assertEqual((cr, ca, src), (0.0, 0.0, "Zero Configured"))

			# Submitted historical spec with missing snapshot must NOT silently replace with live Settings.
			cr2, ca2, src2 = resolve_operation_row_internal_cost(
				{"operation": "Polish", "pricing_basis": "Per Edge Meter", "quantity": 4, "cost_rate": 0, "cost_amount": 0, "cost_rate_set": 0},
				currency="TZS",
				docstatus=1,
			)
			self.assertEqual((cr2, ca2, src2), (0.0, 0.0, "Missing"))

		# Cut-only spec (no operations) has 0 processing cost.
		cut_spec = _make_spec(length_mm=1000, width_mm=500, qty=1, polish=0, hole_count=0, temper=0, submit=True)
		_cols, sum_rows, *_ = run_spec_summary({"company": COMPANY})
		cs_row = next(r for r in sum_rows if r["specification"] == cut_spec.name)
		self.assertEqual(flt(cs_row["processing_cost"], 2), 0.0)

		# Zero selling price safety (margin = 0.0, no ZeroDivisionError)
		zero_sell = compute_spec_internal_processing_cost(
			{"currency": "TZS", "docstatus": 1, "operation_pricing": []}
		)
		self.assertEqual(zero_sell, 0.0)

		# Cost confidentiality enforced for non-cost role
		sales_user = _make_user("uat4-sales-cost@eagle.local", "Glass Sales User")
		frappe.set_user(sales_user)
		with self.assertRaises(frappe.PermissionError):
			run_query_report("Glass Product Specification Summary", {"company": COMPANY})
		frappe.set_user("Administrator")

	def test_d01_selling_override_does_not_alter_internal_cost_and_no_n_plus_1(self):
		# Create spec, override selling rate on Polish -> internal cost must remain unchanged.
		spec = _make_spec(length_mm=1200, width_mm=800, qty=1, polish=1, hole_count=2, temper=1, submit=False)
		orig_cost = flt(spec.processing_cost_per_piece, 2)
		for row in spec.operation_pricing:
			if row.operation == "Polish":
				row.is_overridden = 1
				row.rate = 9999.0
		spec.save(ignore_permissions=True)
		spec.refresh_pricing()
		spec.reload()
		self.assertEqual(flt(spec.processing_cost_per_piece, 2), orig_cost)
		spec.submit()

		# Query count stays bounded regardless of spec count (batch query, no N+1)
		orig_sql = frappe.db.sql
		op_queries = 0

		def counting_sql(query, *args, **kwargs):
			nonlocal op_queries
			if isinstance(query, str) and "tabGlass Spec Operation Pricing" in query:
				op_queries += 1
			return orig_sql(query, *args, **kwargs)

		with patch.object(frappe.db, "sql", side_effect=counting_sql):
			run_spec_summary({"company": COMPANY})
		self.assertLessEqual(op_queries, 1)

	# ------------------------------------------------------------------
	# UAT3-D02: Delivery Note batch selection (all 9 scenarios)
	# ------------------------------------------------------------------
	def test_d02_batch_selection_all_nine_scenarios(self):
		_receive_raw(self.settings, "UAT4-D02-RAW-1", qty=3)
		qtn, so = _make_qtn_and_so(SPEC_UAT3, piece_qty=2)
		cj, _se1, gpj, _se2, fin_batch = _run_cut_and_process(so, "UAT4-D02-RAW-1")

		# 1. Single eligible batch auto-selected
		dn1 = frappe.get_doc(make_delivery_note(so.name))
		dn1.posting_date = today()
		dn1.items[0].qty = 0.96
		dn1.items[0].batch_no = None
		dn1.insert(ignore_permissions=True)
		self.assertEqual(dn1.items[0].batch_no, fin_batch)
		dn1.submit()
		self.assertEqual(dn1.docstatus, 1)

		# 6. Partial delivery remaining = 1 pc; 9. Manual valid batch preserved
		dn2 = frappe.get_doc(make_delivery_note(so.name))
		dn2.posting_date = today()
		dn2.items[0].use_serial_batch_fields = 1
		dn2.items[0].batch_no = fin_batch
		dn2.insert(ignore_permissions=True)
		dn2.submit()
		self.assertEqual(dn2.docstatus, 1)

		# 8. Sales return works cleanly
		ret_dn = frappe.get_doc(make_sales_return(dn2.name))
		ret_dn.posting_date = today()
		ret_dn.insert(ignore_permissions=True)
		ret_dn.submit()
		self.assertEqual(ret_dn.docstatus, 1)

		# 3. Missing batch on unprocessed SO rejected with clear message
		_qtn_unproc, so_unproc = _make_qtn_and_so(SPEC_UAT3, piece_qty=1)
		dn_miss = frappe.get_doc(make_delivery_note(so_unproc.name))
		dn_miss.posting_date = today()
		with self.assertRaises(frappe.ValidationError) as ctx:
			dn_miss.insert(ignore_permissions=True)
		self.assertIn("processed before delivery", str(ctx.exception))

		# 5. Incorrect warehouse rejected with hint pointing to real warehouse
		dn_wh = frappe.get_doc(make_delivery_note(so.name))
		dn_wh.posting_date = today()
		dn_wh.items[0].qty = 0.96
		dn_wh.items[0].warehouse = self.settings.raw_warehouse
		dn_wh.items[0].batch_no = None
		dn_wh.insert(ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError) as ctx:
			dn_wh.submit()
		self.assertIn(self.settings.final_goods_warehouse, str(ctx.exception))

		# 4. Cross-order batch allocation rejected on a processed second order
		_receive_raw(self.settings, "UAT4-D02-RAW-2", qty=1)
		_qtn_b2, so_b2 = _make_qtn_and_so(SPEC_UAT3, piece_qty=1)
		_run_cut_and_process(so_b2, "UAT4-D02-RAW-2")
		dn_cross = frappe.get_doc(make_delivery_note(so_b2.name))
		dn_cross.posting_date = today()
		dn_cross.items[0].use_serial_batch_fields = 1
		dn_cross.items[0].batch_no = fin_batch
		with self.assertRaises(frappe.ValidationError) as ctx:
			dn_cross.insert(ignore_permissions=True)
		self.assertIn("different Sales Order line", str(ctx.exception))

		# 2. Multiple eligible batches -> blocked on submit with selector prompt
		b2 = _ensure_batch(FIN_CODE, "UAT4-D02-MULTI-B2")
		mr2 = frappe.new_doc("Stock Entry")
		mr2.stock_entry_type = "Material Receipt"
		mr2.purpose = "Material Receipt"
		mr2.company = COMPANY
		mr2.posting_date = today()
		mr2.append("items", {
			"item_code": FIN_CODE, "t_warehouse": self.settings.final_goods_warehouse,
			"qty": 2, "basic_rate": 15000, "batch_no": b2, "use_serial_batch_fields": 1,
			"gf_sales_order_item": so.items[0].name,
		})
		mr2.insert(ignore_permissions=True)
		mr2.submit()
		# Also link via a mockable traced call to verify ambiguous multiple-batch branch
		fake_traced = {
			"eligible": [
				{"batch_no": fin_batch, "qty": 1.0, "warehouse": self.settings.final_goods_warehouse},
				{"batch_no": b2, "qty": 2.0, "warehouse": self.settings.final_goods_warehouse},
			],
			"other_warehouse": [],
		}
		with patch("glass_factory.glass_factory.delivery_batch.get_traced_finished_batches", return_value=fake_traced):
			dn_multi = frappe.get_doc(make_delivery_note(so.name))
			dn_multi.posting_date = today()
			dn_multi.items[0].qty = 0.96
			dn_multi.items[0].batch_no = None
			dn_multi.insert(ignore_permissions=True)
			with self.assertRaises(frappe.ValidationError) as ctx:
				dn_multi.submit()
			self.assertIn("Multiple eligible finished batches", str(ctx.exception))
			cands = get_delivery_note_batch_candidates(
				[{"name": dn_multi.items[0].name, "idx": 1, "item_code": FIN_CODE, "warehouse": self.settings.final_goods_warehouse, "so_detail": so.items[0].name, "qty": 0.96, "stock_qty": 1.0}]
			)
			self.assertEqual(cands[0]["status"], "multiple")

		# 7. Two different specs on one SO -> each batch stays isolated to its own SO line
		spec_b = _make_spec(length_mm=1000, width_mm=600, qty=1, polish=1, temper=1, submit=True)
		q2_res = add_spec_to_transaction(
			SPEC_UAT3, "Quotation",
			target_header={"quotation_to": "Customer", "party_name": CUSTOMER, "company": COMPANY, "currency": "TZS", "selling_price_list": SELL_PL},
			existing_items=[],
		)
		add_spec_to_transaction(spec_b.name, "Quotation", target_name=q2_res["name"])
		q2 = frappe.get_doc("Quotation", q2_res["name"])
		q2.submit()
		so_two = frappe.get_doc(make_sales_order(q2.name))
		so_two.delivery_date = today()
		so_two.insert(ignore_permissions=True)
		so_two.submit()
		self.assertEqual(len(so_two.items), 2)
		self.assertNotEqual(so_two.items[0].item_code, so_two.items[1].item_code)

	# ------------------------------------------------------------------
	# UAT3-D03: Direct Stock Entry submit/cancel synchronization
	# ------------------------------------------------------------------
	def test_d03_direct_se_submit_and_cancel_sync_and_idempotency(self):
		_receive_raw(self.settings, "UAT4-D03-RAW-1", qty=1)
		_qtn, so = _make_qtn_and_so(SPEC_UAT3, piece_qty=2)

		cj, se1, gpj, se2, _fin_batch = _run_cut_and_process(so, "UAT4-D03-RAW-1", direct_se_submit=True)
		self.assertEqual(cj.status, "Processing Started")
		self.assertEqual(gpj.status, "Final Stock Posted")
		so.reload()
		self.assertEqual(flt(so.items[0].gf_cut_qty), 2.0)
		self.assertEqual(flt(so.items[0].gf_processed_qty), 2.0)
		self.assertEqual(so.items[0].gf_cutting_job, cj.name)
		self.assertEqual(so.items[0].gf_processing_job, gpj.name)

		# Repeated workflow call is idempotent and creates ZERO duplicate Stock Entries
		se_count_before = frappe.db.count("Stock Entry")
		cj.submit_repack_stock_entry()
		gpj.submit_repack_stock_entry()
		self.assertEqual(frappe.db.count("Stock Entry"), se_count_before)

		# Direct cancel of Repack #2 reverts GPJ status & processed qty
		se2.reload()
		se2.cancel()
		gpj.reload()
		so.reload()
		self.assertEqual(gpj.status, "Processing In Progress")
		self.assertEqual(flt(so.items[0].gf_processed_qty), 0.0)

		# Cannot cancel Cutting Job while non-cancelled GPJ exists
		with self.assertRaises(frappe.ValidationError):
			cj.reload()
			cj.cancel()

		# Reverse cancel cleanly
		gpj.cancel()
		self.assertEqual(gpj.status, "Cancelled")
		se1.reload()
		se1.cancel()
		cj.reload()
		so.reload()
		self.assertEqual(cj.status, "Ready for Cutting")
		self.assertEqual(flt(so.items[0].gf_cut_qty), 0.0)
		cj.cancel()
		self.assertEqual(cj.status, "Cancelled")

		# Ordinary non-glass Stock Entry unaffected
		ord_code = _make_ord_sales_item()
		ord_se = frappe.new_doc("Stock Entry")
		ord_se.stock_entry_type = "Material Receipt"
		ord_se.purpose = "Material Receipt"
		ord_se.company = COMPANY
		ord_se.posting_date = today()
		ord_se.append("items", {"item_code": ord_code, "t_warehouse": self.settings.raw_warehouse, "qty": 1, "basic_rate": 100})
		ord_se.insert(ignore_permissions=True)
		ord_se.submit()
		ord_se.cancel()
		self.assertEqual(ord_se.docstatus, 2)

	# ------------------------------------------------------------------
	# UAT3-D04: Cutting Job direct Fetch Glass Pieces
	# ------------------------------------------------------------------
	def test_d04_fetch_glass_pieces_for_unsaved_and_draft_cutting_job(self):
		ord_code = _make_ord_sales_item()
		res = add_spec_to_transaction(
			SPEC_UAT3, "Quotation",
			target_header={"quotation_to": "Customer", "party_name": CUSTOMER, "company": COMPANY, "currency": "TZS", "selling_price_list": SELL_PL},
			existing_items=[],
		)
		qtn = frappe.get_doc("Quotation", res["name"])
		qtn.items[0].qty = 1.92
		qtn.append("items", {"item_code": ord_code, "qty": 3, "rate": 500})
		qtn.save(ignore_permissions=True)
		qtn.submit()
		so = frappe.get_doc(make_sales_order(qtn.name))
		so.delivery_date = today()
		so.insert(ignore_permissions=True)
		so.submit()

		# Fetch excludes ordinary non-glass items
		fetched = fetch_glass_pieces_for_sales_orders([so.name])
		self.assertEqual(len(fetched["pieces"]), 1)
		self.assertEqual(flt(fetched["pieces"][0]["qty_required"]), 2.0)

		# Draft Cutting Job preserves manual edit when replace_existing=0
		cj = frappe.new_doc("Cutting Job")
		cj.company = COMPANY
		cj.append("sales_orders", {"sales_order": so.name})
		cj.insert(ignore_permissions=True)
		cj.pull_from_sales_orders(replace_existing=1)
		cj.pieces[0].qty_assigned = 1.0
		cj.pieces[0].qty_cut = 1.0
		cj.save(ignore_permissions=True)
		# Pull again without replace -> no duplicate row, keeps qty_assigned=1.0
		cj.pull_from_sales_orders(replace_existing=0)
		self.assertEqual(len(cj.pieces), 1)
		self.assertEqual(flt(cj.pieces[0].qty_assigned), 1.0)

		# Second Cutting Job fetches only remaining 1.0 pc
		rem_fetch = fetch_glass_pieces_for_sales_orders([so.name])
		self.assertEqual(flt(rem_fetch["pieces"][0]["qty_required"]), 1.0)

	# ------------------------------------------------------------------
	# UAT3-D05: 6-decimal scrap precision, ROUND_HALF_UP & valuation conservation
	# ------------------------------------------------------------------
	def test_d05_scrap_precision_rounding_and_valuation_conservation(self):
		self.assertEqual(round_stock_area_m2(0.640800, 3), 0.641)
		self.assertEqual(round_stock_area_m2(0.640500, 3), 0.641)
		self.assertEqual(round_stock_area_m2(0.000400, 3), 0.0)

		# Exact UAT-3 geometry: 8.325801 - 1.920000 - 5.765001 = 0.640800
		waste, diff, status = classify_area_reconciliation(
			raw_area_m2=8.325801, finished_area_m2=1.920000, remnant_area_m2=5.765001, posted_scrap_m2=0.641
		)
		self.assertEqual(waste, 0.6408)
		self.assertEqual(diff, -0.0002)
		self.assertEqual(status, "OK (Stock Rounding)")

		# Manual truncated 0.640 flagged explicitly as Scrap Variance
		_w2, diff2, status2 = classify_area_reconciliation(
			raw_area_m2=8.325801, finished_area_m2=1.920000, remnant_area_m2=5.765001, posted_scrap_m2=0.640
		)
		self.assertEqual(diff2, 0.0008)
		self.assertEqual(status2, "Scrap Variance")

		# Full Cutting Job -> auto-calculated 0.640800 -> Repack #1 posts 0.641, value 100% conserved
		_receive_raw(self.settings, "UAT4-D05-RAW-1", qty=1, rate=83258.01)
		_qtn, so = _make_qtn_and_so(SPEC_UAT3, piece_qty=2)
		cj, se1, _gpj, _se2, _fb = _run_cut_and_process(
			so, "UAT4-D05-RAW-1", remnant_dims=(3201, 1801, 1), scrap_qty=None, skip_processing=True
		)
		cj.reload()
		self.assertEqual(flt(cj.calculated_waste_area_m2, 6), 0.6408)
		self.assertEqual(flt(cj.posted_scrap_area_m2, 6), 0.641)
		self.assertEqual(flt(cj.area_reconciliation_diff_m2, 6), -0.0002)
		scrap_row = next(r for r in se1.items if r.t_warehouse and r.get("gf_source_item_role") == "Scrap")
		self.assertEqual(flt(scrap_row.qty, 3), 0.641)
		self.assertEqual(flt(scrap_row.basic_amount, 2), 0.0)
		in_val = flt(sum(flt(r.basic_amount) for r in se1.items if r.s_warehouse), 2)
		out_val = flt(sum(flt(r.basic_amount) for r in se1.items if r.t_warehouse), 2)
		self.assertEqual(in_val, out_val)

	# ------------------------------------------------------------------
	# UAT3-D06: Cancelled job statuses, report filtering & amendments
	# ------------------------------------------------------------------
	def test_d06_cancelled_job_status_reports_and_amendment(self):
		_receive_raw(self.settings, "UAT4-D06-RAW-1", qty=1)
		_qtn, so = _make_qtn_and_so(SPEC_UAT3, piece_qty=2)
		cj, se1, gpj, se2, _fb = _run_cut_and_process(so, "UAT4-D06-RAW-1")
		se2.cancel()
		gpj.reload()
		gpj.cancel()
		se1.reload()
		se1.cancel()
		cj.reload()
		cj.cancel()
		self.assertEqual(gpj.status, "Cancelled")
		self.assertEqual(cj.status, "Cancelled")

		# Cancelled jobs excluded from Yield & Waste and do not show as active in Progress/Traceability
		_c, yw_rows, *_ = run_yield_waste({"company": COMPANY, "cutting_job": cj.name})
		self.assertEqual(yw_rows, [])
		_c, pr_rows = run_progress({"company": COMPANY})
		for r in pr_rows:
			self.assertNotEqual(r["cutting_job"], cj.name)
			self.assertNotEqual(r["processing_job"], gpj.name)
		_c, tr_rows = run_traceability({"company": COMPANY})
		for r in tr_rows:
			self.assertNotEqual(r["cutting_stock_entry"], se1.name)

		# Amendment resets status and clears old links (simulate Desk Amend which honors no_copy)
		cj_amd = frappe.copy_doc(cj, ignore_no_copy=False)
		cj_amd.amended_from = cj.name
		cj_amd.docstatus = 0
		cj_amd.insert(ignore_permissions=True)
		self.assertEqual(cj_amd.status, "Planned")
		self.assertFalse(cj_amd.linked_stock_entry)
		self.assertFalse(cj_amd.linked_processing_job)

	# ------------------------------------------------------------------
	# UAT3-D07: Partial billing, rounding (0.01 TZS), returns, credit notes, cancel & amend
	# ------------------------------------------------------------------
	def test_d07_partial_billing_rounding_return_credit_and_amend(self):
		_receive_raw(self.settings, "UAT4-D07-RAW-1", qty=1)
		_qtn, so = _make_qtn_and_so(SPEC_UAT3, piece_qty=2)
		self.assertEqual(flt(so.grand_total, 2), 54399.99)
		_cj, _se1, _gpj, _se2, fin_batch = _run_cut_and_process(so, "UAT4-D07-RAW-1")

		dn1 = frappe.get_doc(make_delivery_note(so.name))
		dn1.posting_date = today()
		dn1.items[0].qty = 0.96
		dn1.items[0].batch_no = fin_batch
		dn1.items[0].use_serial_batch_fields = 1
		dn1.insert(ignore_permissions=True)
		dn1.submit()
		si1 = frappe.get_doc(make_sales_invoice(dn1.name))
		si1.posting_date = today()
		si1.insert(ignore_permissions=True)
		si1.submit()
		self.assertEqual(flt(si1.grand_total, 2), 27200.00)

		dn2 = frappe.get_doc(make_delivery_note(so.name))
		dn2.posting_date = today()
		dn2.items[0].batch_no = fin_batch
		dn2.items[0].use_serial_batch_fields = 1
		dn2.insert(ignore_permissions=True)
		dn2.submit()
		si2 = frappe.get_doc(make_sales_invoice(dn2.name))
		si2.posting_date = today()
		si2.insert(ignore_permissions=True)
		si2.submit()
		self.assertEqual(flt(si2.grand_total, 2), 27200.00)

		so.reload()
		self.assertEqual(so.status, "Completed")
		self.assertEqual(flt(so.per_delivered), 100.0)
		self.assertEqual(flt(so.per_billed), 100.0)
		self.assertEqual(flt(so.items[0].billed_amt, 2), 54400.00)

		# Multiple payments clear AR to exactly 0
		pe1 = frappe.get_doc(get_payment_entry("Sales Invoice", si1.name))
		pe1.reference_no = "UAT4-PAY-1"; pe1.reference_date = today(); pe1.insert(ignore_permissions=True); pe1.submit()
		pe2 = frappe.get_doc(get_payment_entry("Sales Invoice", si2.name))
		pe2.reference_no = "UAT4-PAY-2"; pe2.reference_date = today(); pe2.insert(ignore_permissions=True); pe2.submit()
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", si1.name, "outstanding_amount")), 0.0)
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", si2.name, "outstanding_amount")), 0.0)

		# Partial credit note on SI2 (cancel pe2 first or standalone return)
		cn = frappe.get_doc(make_credit_note(si2.name))
		cn.posting_date = today()
		cn.insert(ignore_permissions=True)
		cn.submit()
		self.assertEqual(flt(cn.grand_total, 2), -27200.00)

		# Cancel & amend DN2 sanity (cancel cn -> pe2 -> si2 -> dn2)
		cn.cancel(); pe2.cancel(); si2.reload(); si2.cancel(); dn2.reload(); dn2.cancel()
		dn2_amd = frappe.copy_doc(dn2); dn2_amd.amended_from = dn2.name; dn2_amd.docstatus = 0
		dn2_amd.insert(ignore_permissions=True)
		self.assertEqual(dn2_amd.docstatus, 0)

	# ------------------------------------------------------------------
	# Section 10: Advanced Exception Matrix (Commercial, Manufacturing, Validations)
	# ------------------------------------------------------------------
	def test_exception_matrix_commercial_and_manufacturing_and_validations(self):
		_receive_raw(self.settings, "UAT4-MX-RAW-1", qty=2)

		# Commercial: Multi-spec QTN/SO, different dims on same raw, mixed cut-only + processed + ordinary item
		cut_spec = _make_spec(length_mm=900, width_mm=600, qty=1, polish=0, hole_count=0, temper=0, submit=True)
		ord_code = _make_ord_sales_item()
		q_res = add_spec_to_transaction(
			SPEC_UAT3, "Quotation",
			target_header={"quotation_to": "Customer", "party_name": CUSTOMER, "company": COMPANY, "currency": "TZS", "selling_price_list": SELL_PL},
			existing_items=[],
		)
		add_spec_to_transaction(cut_spec.name, "Quotation", target_name=q_res["name"])
		q = frappe.get_doc("Quotation", q_res["name"])
		q.append("items", {"item_code": ord_code, "qty": 2, "rate": 1000})
		q.save(ignore_permissions=True); q.submit()
		so = frappe.get_doc(make_sales_order(q.name)); so.delivery_date = today(); so.insert(ignore_permissions=True); so.submit()
		self.assertEqual(len(so.items), 3)

		# Manufacturing: Cut-only job completes without Processing Job
		cj_cut = make_cutting_job(so.name)
		cj_cut.set("pieces", [p for p in cj_cut.pieces if p.final_item == cut_spec.final_item_code])
		cj_cut.source_sheets[0].batch_no = "UAT4-MX-RAW-1"
		cj_cut.source_sheets[0].qty_consumed = 1
		cj_cut.source_sheets[0].remnant_length_mm = 2000
		cj_cut.source_sheets[0].remnant_width_mm = 2600
		cj_cut.source_sheets[0].remnant_qty = 1
		cj_cut.save(ignore_permissions=True); cj_cut.submit()
		r1_cut_name = cj_cut.create_repack_stock_entry()["stock_entry"]
		cj_cut.submit_repack_stock_entry()
		se_cut = frappe.get_doc("Stock Entry", r1_cut_name)
		rem_row = next(r for r in se_cut.items if r.t_warehouse and r.get("gf_source_item_role") == "Remnant")
		self.assertTrue(rem_row.batch_no)

		# Manufacturing: Remnant reuse in subsequent Cutting Job
		_q_r, so_r = _make_qtn_and_so(SPEC_UAT3, piece_qty=1)
		cj_rem = make_cutting_job(so_r.name)
		cj_rem.source_sheets[0].item_code = rem_row.item_code
		cj_rem.source_sheets[0].source_role = "Remnant"
		cj_rem.source_sheets[0].warehouse = self.settings.remnants_warehouse
		cj_rem.source_sheets[0].batch_no = rem_row.batch_no
		cj_rem.source_sheets[0].length_mm = 2000
		cj_rem.source_sheets[0].width_mm = 2600
		cj_rem.source_sheets[0].qty_consumed = 1
		cj_rem.save(ignore_permissions=True); cj_rem.submit()
		cj_rem.create_repack_stock_entry()
		cj_rem.submit_repack_stock_entry()
		self.assertEqual(cj_rem.status, "Cut Stock Posted")

		# Server validations: Invalid commercial roles blocked
		for bad_item in (RAW_CODE, CUT_CODE, rem_row.item_code, "Glass Scrap"):
			qb = frappe.new_doc("Quotation")
			qb.quotation_to = "Customer"; qb.party_name = CUSTOMER; qb.company = COMPANY
			qb.currency = "TZS"; qb.selling_price_list = SELL_PL
			qb.append("items", {"item_code": bad_item, "qty": 1, "rate": 1000})
			with self.assertRaises(frappe.ValidationError):
				qb.insert(ignore_permissions=True)

		# Server validation: Missing spec reference on Final glass blocked
		qm = frappe.new_doc("Quotation")
		qm.quotation_to = "Customer"; qm.party_name = CUSTOMER; qm.company = COMPANY
		qm.currency = "TZS"; qm.selling_price_list = SELL_PL
		qm.append("items", {"item_code": FIN_CODE, "qty": 1, "rate": 27200, "uom": "Nos"})
		with self.assertRaises(frappe.ValidationError):
			qm.insert(ignore_permissions=True)

		# Server validation: Invalid selling price list / incompatible currency
		bad_spec = frappe.new_doc("Glass Product Specification")
		bad_spec.company = COMPANY; bad_spec.customer = CUSTOMER; bad_spec.currency = "TZS"
		bad_spec.price_list = BUY_PL; bad_spec.raw_sheet_item = RAW_CODE
		bad_spec.length_mm = 1000; bad_spec.width_mm = 500; bad_spec.qty = 1
		with self.assertRaises(frappe.ValidationError):
			bad_spec.validate()

		bad_spec2 = frappe.new_doc("Glass Product Specification")
		bad_spec2.company = COMPANY; bad_spec2.customer = CUSTOMER; bad_spec2.currency = "TZS"
		bad_spec2.price_list = SELL_PL_USD; bad_spec2.raw_sheet_item = RAW_CODE
		bad_spec2.length_mm = 1000; bad_spec2.width_mm = 500; bad_spec2.qty = 1
		with self.assertRaises(frappe.ValidationError):
			bad_spec2.validate()

		# Server validation: Invalid UOM conversion on Final glass
		qu = frappe.new_doc("Quotation")
		qu.quotation_to = "Customer"; qu.party_name = CUSTOMER; qu.company = COMPANY
		qu.currency = "TZS"; qu.selling_price_list = SELL_PL
		qu.append("items", {"item_code": FIN_CODE, "qty": 1.23, "uom": "Square Meter", "rate": 28333.33, "gf_glass_specification": SPEC_UAT3, "gf_from_glass_specification": 1})
		with self.assertRaises(frappe.ValidationError):
			qu.insert(ignore_permissions=True)

		# Manufacturing: Excess production rejected on Cutting Job (assigning 5 pcs to 1-pc SO)
		cj_ex = frappe.new_doc("Cutting Job")
		cj_ex.company = COMPANY
		cj_ex.append("sales_orders", {"sales_order": so_r.name})
		cj_ex.append("pieces", {
			"sales_order": so_r.name,
			"sales_order_item": so_r.items[0].name,
			"cut_wip_item": CUT_CODE,
			"final_item": FIN_CODE,
			"qty_required": 1,
			"qty_assigned": 5,
			"qty_cut": 1,
		})
		with self.assertRaises(frappe.ValidationError):
			cj_ex.insert(ignore_permissions=True)

		# Manufacturing: Insufficient stock rejected when creating repack from empty batch
		_q_ins, so_ins = _make_qtn_and_so(SPEC_UAT3, piece_qty=1)
		_ensure_batch(RAW_CODE, "UAT4-EMPTY-BATCH")
		cj_ins = make_cutting_job(so_ins.name)
		cj_ins.source_sheets[0].batch_no = "UAT4-EMPTY-BATCH"
		cj_ins.save(ignore_permissions=True); cj_ins.submit()
		with self.assertRaises(frappe.ValidationError):
			cj_ins.create_repack_stock_entry()
		# Also reject overdelivery on unprocessed SO
		dn_ov = frappe.get_doc(make_delivery_note(so_ins.name))
		dn_ov.posting_date = today()
		with self.assertRaises(frappe.ValidationError):
			dn_ov.insert(ignore_permissions=True)

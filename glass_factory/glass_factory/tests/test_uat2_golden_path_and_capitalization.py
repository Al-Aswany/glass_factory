"""UAT-2 Golden Path, Capitalization Comparison & High-Priority Regressions (Phases G, H, I).

Executes real ERPNext submitted documents (zero mocking of business logic) matching the
exact Eagle Glass UAT scenario:
  - Raw sheet: GLS-CLEAR-8MM-3201X2601 (3201 x 2601 x 8 mm CLEAR = 8.325801 m²)
  - Buying: TZS 83,258.01 / sheet
  - Selling: TZS 15,000 / m²
  - Finished: 1200 x 800 mm, qty 2 pieces (1.92 m²)
  - Operations per piece: Polish (1000/500 edge m), Hole x2 (2000/1000 unit), Temper (5000/2500 m²)

Expected Spec figures:
  - Per piece: raw cost 9,600, proc cost 6,400, total cost 16,000
               raw selling 14,400, proc selling 12,800, total selling 27,200, profit 11,200
  - Two pieces: 1.92 m², selling ~TZS 54,400, est. cost 32,000, est. profit 22,400

Run standalone evidence capture via:
  PYTHONPATH=... env/bin/python -m frappe.utils.bench_helper frappe --site glass-factory-validation.local execute glass_factory.glass_factory.tests.test_uat2_golden_path_and_capitalization.capture_evidence
"""

from __future__ import annotations

import json
from pathlib import Path

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from erpnext.selling.doctype.quotation.quotation import make_sales_order
from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice
from frappe.tests import IntegrationTestCase
from frappe.utils import flt, getdate, today

from glass_factory.glass_factory.doctype.cutting_job.cutting_job import make_cutting_job
from glass_factory.glass_factory.spec_transaction import add_spec_to_transaction

COMPANY = "Other Glass Co"
ABBR = "OGC"
RAW_CODE = "GLS-CLEAR-8MM-3201X2601"
BUY_PL = "UAT2-GP-BUY-TZS"
SELL_PL = "UAT2-GP-SELL-TZS"
SELL_PL_USD = "UAT2-GP-SELL-USD"
BUY_PL_USD = "UAT2-GP-BUY-USD"
CUSTOMER = "UAT2-GLASS-CUST"
ACCESSORY = "UAT2-GP-ACCESSORY"


def _ensure_customer(name: str) -> str:
	if not frappe.db.exists("Customer", name):
		c = frappe.new_doc("Customer")
		c.customer_name = name
		c.customer_group = frappe.db.get_value("Customer Group", {"is_group": 0}, "name") or "All Customer Groups"
		c.territory = frappe.db.get_value("Territory", {"is_group": 0}, "name") or "All Territories"
		c.insert(ignore_permissions=True)
	return name


def _ensure_price_list(name: str, *, currency: str, buying: int = 0, selling: int = 0) -> str:
	if not frappe.db.exists("Price List", name):
		pl = frappe.new_doc("Price List")
		pl.price_list_name = name
		pl.currency = currency
		pl.buying = buying
		pl.selling = selling
		pl.enabled = 1
		pl.insert(ignore_permissions=True)
	return name


def _ensure_item_price(item_code: str, price_list: str, currency: str, rate: float, *, uom: str, buying: int = 0, selling: int = 0):
	existing = frappe.db.get_value(
		"Item Price", {"item_code": item_code, "price_list": price_list, "uom": uom}, "name"
	)
	if existing:
		frappe.db.set_value("Item Price", existing, "price_list_rate", rate, update_modified=False)
		return existing
	ip = frappe.new_doc("Item Price")
	ip.item_code = item_code
	ip.price_list = price_list
	ip.currency = currency
	ip.price_list_rate = rate
	ip.uom = uom
	ip.buying = buying
	ip.selling = selling
	ip.insert(ignore_permissions=True)
	return ip.name


def _ensure_batch(item_code: str, batch_id: str) -> str:
	if not frappe.db.exists("Batch", batch_id):
		b = frappe.new_doc("Batch")
		b.batch_id = batch_id
		b.item = item_code
		b.insert(ignore_permissions=True)
	return batch_id


def _gl_by_account(vouchers: list[tuple[str, str]]) -> dict[str, dict[str, float]]:
	out: dict[str, dict[str, float]] = {}
	for vtype, vno in vouchers:
		if not vno:
			continue
		rows = frappe.db.sql(
			"""select account, round(sum(debit), 2) as debit, round(sum(credit), 2) as credit
			from `tabGL Entry`
			where voucher_type=%s and voucher_no=%s and is_cancelled=0
			group by account order by account""",
			(vtype, vno),
			as_dict=True,
		)
		if rows:
			out[f"{vtype}:{vno}"] = {
				r.account: {"debit": flt(r.debit), "credit": flt(r.credit), "net": flt(r.debit - r.credit, 2)}
				for r in rows
			}
	return out


def _gl_totals(vouchers: list[tuple[str, str]]) -> dict[str, float]:
	totals: dict[str, float] = {}
	for _vkey, acct_map in _gl_by_account(vouchers).items():
		for acct, vals in acct_map.items():
			totals[acct] = flt(totals.get(acct, 0.0) + vals["net"], 2)
	return {k: v for k, v in sorted(totals.items()) if abs(v) > 0.004}


def _sle_summary(vouchers: list[tuple[str, str]]) -> list[dict]:
	out = []
	for vtype, vno in vouchers:
		if not vno:
			continue
		rows = frappe.db.sql(
			"""select voucher_type, voucher_no, item_code, warehouse, batch_no,
			round(actual_qty, 6) as qty, round(incoming_rate, 4) as incoming_rate,
			round(valuation_rate, 4) as valuation_rate, round(stock_value_difference, 2) as value_diff
			from `tabStock Ledger Entry`
			where voucher_type=%s and voucher_no=%s and is_cancelled=0
			order by creation, name""",
			(vtype, vno),
			as_dict=True,
		)
		out.extend(rows)
	return out


def _setup_gp_fixtures(*, capitalize: int, prefix: str):
	_ensure_customer(CUSTOMER)
	_ensure_price_list(BUY_PL, currency="TZS", buying=1)
	_ensure_price_list(SELL_PL, currency="TZS", selling=1)
	_ensure_price_list(BUY_PL_USD, currency="USD", buying=1)
	_ensure_price_list(SELL_PL_USD, currency="USD", selling=1)

	settings = frappe.get_single("Glass Factory Settings")
	if "CLEAR" not in (settings.allowed_glass_types or ""):
		settings.allowed_glass_types = "CLEAR\nBRONZE\nTINTED"
	settings.set("currency_price_lists", [
		{"currency": "TZS", "buying_price_list": BUY_PL, "selling_price_list": SELL_PL, "enabled": 1},
		{"currency": "USD", "buying_price_list": BUY_PL_USD, "selling_price_list": SELL_PL_USD, "enabled": 1},
	])
	target_rates = [
		("Polish", "TZS", "Per Edge Meter", 1000.0, 500.0),
		("Hole", "TZS", "Per Unit", 2000.0, 1000.0),
		("Temper", "TZS", "Per Square Meter", 5000.0, 2500.0),
		("Bevel", "TZS", "Per Edge Meter", 1500.0, 750.0),
		("Special Hole", "TZS", "Per Unit", 3000.0, 1500.0),
		("Slot", "TZS", "Per Unit", 2500.0, 1250.0),
		("Special Slot", "TZS", "Per Unit", 4000.0, 2000.0),
		("Sandblast", "TZS", "Per Square Meter", 4000.0, 2000.0),
		("Laminate", "TZS", "Per Square Meter", 8000.0, 4000.0),
	]
	settings.set("operation_rates", [])
	for op, cur, basis, rate, cost in target_rates:
		settings.append("operation_rates", {
			"operation": op,
			"currency": cur,
			"pricing_basis": basis,
			"rate": rate,
			"cost_rate": cost,
			"cost_rate_set": 1,
			"enabled": 1,
		})
	exp_inc_val = frappe.db.get_value(
		"Account", {"company": COMPANY, "account_type": "Expenses Included In Valuation", "is_group": 0}, "name"
	)
	settings.capitalize_processing_costs = 1 if capitalize else 0
	if exp_inc_val:
		settings.processing_cost_expense_account = exp_inc_val
	settings.save(ignore_permissions=True)

	if not frappe.db.exists("Item", RAW_CODE):
		item = frappe.new_doc("Item")
		item.item_code = RAW_CODE
		item.item_name = "UAT2 CLEAR 8mm 3201x2601"
		item.item_group = settings.raw_item_group or "Glass Raw"
		item.stock_uom = "Nos"
		item.is_stock_item = 1
		item.is_purchase_item = 1
		item.is_sales_item = 0
		item.has_batch_no = 1
		item.gf_glass_item_role = "Raw Sheet"
		item.append("item_defaults", {"company": COMPANY, "default_warehouse": settings.raw_warehouse})
		item.insert(ignore_permissions=True)

	if not frappe.db.exists("Item", ACCESSORY):
		acc = frappe.new_doc("Item")
		acc.item_code = ACCESSORY
		acc.item_name = "UAT2 Ordinary Handle"
		acc.item_group = "All Item Groups"
		acc.stock_uom = "Nos"
		acc.is_stock_item = 1
		acc.is_sales_item = 1
		acc.is_purchase_item = 1
		acc.insert(ignore_permissions=True)

	_ensure_item_price(RAW_CODE, BUY_PL, "TZS", 83258.01, uom="Nos", buying=1)
	_ensure_item_price(RAW_CODE, SELL_PL, "TZS", 15000.0, uom="Square Meter", selling=1)
	_ensure_item_price(ACCESSORY, SELL_PL, "TZS", 5000.0, uom="Nos", selling=1)
	return settings


def _run_golden_path_scenario(*, capitalize: int, prefix: str) -> dict:
	"""Execute all 16 real submitted steps of the UAT-2 Golden Path and reverse-cancel."""
	settings = _setup_gp_fixtures(capitalize=capitalize, prefix=prefix)
	raw_batch = _ensure_batch(RAW_CODE, f"{prefix}-RAW-01")

	# 1. Material Receipt (1 sheet @ TZS 83,258.01)
	mr = frappe.new_doc("Stock Entry")
	mr.stock_entry_type = "Material Receipt"
	mr.purpose = "Material Receipt"
	mr.company = COMPANY
	mr.posting_date = today()
	mr.append("items", {
		"item_code": RAW_CODE,
		"t_warehouse": settings.raw_warehouse,
		"qty": 1,
		"basic_rate": 83258.01,
		"batch_no": raw_batch,
		"use_serial_batch_fields": 1,
	})
	mr.insert(ignore_permissions=True)
	mr.submit()

	# 2. Glass Product Specification + Refresh Pricing
	spec = frappe.new_doc("Glass Product Specification")
	spec.company = COMPANY
	spec.customer = CUSTOMER
	spec.currency = "TZS"
	spec.price_list = SELL_PL
	spec.raw_sheet_item = RAW_CODE
	spec.length_mm = 1200
	spec.width_mm = 800
	spec.qty = 2
	spec.polish = 1
	spec.hole_count = 2
	spec.temper = 1
	spec.insert(ignore_permissions=True)
	spec.refresh_pricing()
	spec.reload()

	# 3. Generate Items
	gen = spec.generate_items()
	spec.reload()

	# Guard against stale deleted Item Group on shared validation-site items (rolled back via savepoint)
	for code, target_grp in (
		(gen["cut_wip_item_code"], settings.cut_wip_item_group or "Glass Cut WIP"),
		(gen["final_item_code"], settings.final_item_group or "Glass Final"),
	):
		cur_grp = frappe.db.get_value("Item", code, "item_group")
		if cur_grp and not frappe.db.exists("Item Group", cur_grp):
			frappe.db.set_value("Item", code, "item_group", target_grp, update_modified=False)

	# 4. Submit Specification
	spec.submit()
	spec.reload()

	# 5. Quotation -> Submit
	q_res = add_spec_to_transaction(spec.name, "Quotation")
	q = frappe.get_doc("Quotation", q_res["name"])
	q.submit()

	# 6. Sales Order -> Submit
	so = frappe.get_doc(make_sales_order(q.name))
	so.delivery_date = today()
	so.insert(ignore_permissions=True)
	so.submit()

	# 7. Cutting Job -> assign raw batch + remnant (2000x2600 = 5.2 m²) + scrap (1.205801 m²) -> Submit
	cj = make_cutting_job(so.name)
	cj.source_sheets[0].batch_no = raw_batch
	cj.source_sheets[0].qty_consumed = 1
	cj.source_sheets[0].remnant_length_mm = 2000
	cj.source_sheets[0].remnant_width_mm = 2600
	cj.source_sheets[0].remnant_qty = 1
	cj.source_sheets[0].scrap_qty = 1.205801
	cj.save(ignore_permissions=True)
	cj.submit()

	# 8. Repack #1 (Raw -> Cut WIP + Remnant + Scrap)
	r1_res = cj.create_repack_stock_entry()
	r1_name = r1_res["stock_entry"]
	cj.submit_repack_stock_entry()
	r1 = frappe.get_doc("Stock Entry", r1_name)

	# 9. Glass Processing Job -> complete ops -> Submit
	sp_res = cj.start_processing()
	gpj = frappe.get_doc("Glass Processing Job", sp_res["processing_job"])
	for op in gpj.operations:
		op.status = "Completed"
	gpj.save(ignore_permissions=True)
	gpj.submit()

	# 10. Repack #2 (Cut WIP -> Final)
	r2_res = gpj.create_repack_stock_entry()
	r2_name = r2_res["stock_entry"]
	gpj.submit_repack_stock_entry()
	r2 = frappe.get_doc("Stock Entry", r2_name)

	# 11. Delivery Note -> Submit
	final_row = next(r for r in r2.items if r.t_warehouse and r.item_code == spec.final_item_code)
	final_batch = final_row.batch_no
	dn = frappe.get_doc(make_delivery_note(so.name))
	dn.posting_date = today()
	dn.items[0].warehouse = settings.final_goods_warehouse
	dn.items[0].batch_no = final_batch
	dn.items[0].use_serial_batch_fields = 1
	dn.insert(ignore_permissions=True)
	dn.submit()

	# 12. Sales Invoice -> Submit
	si = frappe.get_doc(make_sales_invoice(dn.name))
	si.posting_date = today()
	si.insert(ignore_permissions=True)
	si.submit()

	# 13. Payment Entry -> Submit
	pe = frappe.get_doc(get_payment_entry("Sales Invoice", si.name))
	pe.reference_no = f"{prefix}-PAY-01"
	pe.reference_date = today()
	pe.insert(ignore_permissions=True)
	pe.submit()

	# Capture stock & GL evidence BEFORE cancelling
	vouchers = [
		("Stock Entry", mr.name),
		("Stock Entry", r1.name),
		("Stock Entry", r2.name),
		("Delivery Note", dn.name),
		("Sales Invoice", si.name),
		("Payment Entry", pe.name),
	]
	sle = _sle_summary(vouchers)
	gl_detail = _gl_by_account(vouchers)
	gl_net = _gl_totals(vouchers)

	rem_row = next((r for r in r1.items if r.gf_source_item_role == "Remnant" and r.t_warehouse), None)
	cut_row = next((r for r in r1.items if r.gf_source_item_role == "Cut WIP" and r.t_warehouse), None)
	scrap_row = next((r for r in r1.items if r.gf_source_item_role == "Scrap" and r.t_warehouse), None)
	fin_out_row = next((r for r in r2.items if r.gf_source_item_role == "Final" and r.t_warehouse), None)

	cogs_acct = frappe.db.get_value("Company", COMPANY, "default_expense_account")
	rev_acct = frappe.db.get_value("Company", COMPANY, "default_income_account")
	ar_acct = frappe.db.get_value("Company", COMPANY, "default_receivable_account")
	inv_acct = frappe.db.get_value("Company", COMPANY, "default_inventory_account")

	cogs_val = flt(gl_net.get(cogs_acct, 0.0), 2)
	rev_val = flt(-gl_net.get(rev_acct, 0.0), 2)

	# 16. Reverse-order cancellations!
	pe.cancel()
	si.reload(); si.cancel()
	dn.reload(); dn.cancel()
	r2.reload(); r2.cancel()
	gpj.reload(); gpj.cancel()
	r1.reload(); r1.cancel()
	cj.reload(); cj.cancel()
	so.reload(); so.cancel()
	q.reload(); q.cancel()
	mr.reload(); mr.cancel()

	post_cancel_gl_net = _gl_totals(vouchers)
	post_cancel_sle = _sle_summary(vouchers)

	return {
		"capitalize_processing_costs": capitalize,
		"prefix": prefix,
		"documents": {
			"material_receipt": mr.name,
			"specification": spec.name,
			"raw_item": spec.raw_item_code,
			"cut_wip_item": gen["cut_wip_item_code"],
			"final_item": gen["final_item_code"],
			"remnant_item": rem_row.item_code if rem_row else None,
			"quotation": q.name,
			"sales_order": so.name,
			"cutting_job": cj.name,
			"repack_1": r1.name,
			"processing_job": gpj.name,
			"repack_2": r2.name,
			"delivery_note": dn.name,
			"sales_invoice": si.name,
			"payment_entry": pe.name,
		},
		"spec_estimates": {
			"raw_sheet_area_m2": flt(spec.raw_sheet_area_m2, 6),
			"piece_area_m2": flt(spec.area_m2, 6),
			"total_area_m2": flt(spec.total_area_m2, 6),
			"raw_cost_per_piece": flt(spec.raw_cost_per_finished_piece, 2),
			"processing_cost_per_piece": flt(spec.processing_cost_per_piece, 2),
			"estimated_cost_per_piece": flt(spec.estimated_cost_per_piece, 2),
			"raw_selling_per_piece": flt(spec.raw_selling_amount_per_finished_piece, 2),
			"processing_selling_per_piece": flt(spec.processing_amount_per_piece, 2),
			"calculated_amount_per_piece": flt(spec.calculated_amount_per_piece, 2),
			"selling_rate_per_m2": flt(spec.selling_rate_per_m2, 2),
			"rate_per_piece": flt(spec.rate_per_piece, 2),
			"amount_2pcs": flt(spec.amount, 2),
			"gross_profit_per_piece": flt(spec.gross_profit_per_piece, 2),
			"total_gross_profit_2pcs": flt(spec.total_gross_profit, 2),
			"gross_profit_percent": flt(spec.gross_profit_percent, 2),
		},
		"stock_valuation": {
			"raw_consumed_value": 83258.01,
			"cut_wip_value": flt(cut_row.basic_amount, 2) if cut_row else 0.0,
			"remnant_value": flt(rem_row.basic_amount, 2) if rem_row else 0.0,
			"scrap_qty_m2": flt(scrap_row.qty, 6) if scrap_row else 0.0,
			"scrap_value": flt(scrap_row.basic_amount, 2) if scrap_row else 0.0,
			"repack2_additional_cost": flt(sum(flt(c.amount) for c in (r2.additional_costs or [])), 2),
			"finished_goods_value": flt(fin_out_row.valuation_rate * fin_out_row.transfer_qty, 2) if fin_out_row else 0.0,
			"finished_goods_unit_rate": flt(fin_out_row.valuation_rate, 4) if fin_out_row else 0.0,
			"finished_goods_batch": final_batch,
		},
		"accounting": {
			"revenue": rev_val,
			"invoice_grand_total": flt(si.grand_total, 2),
			"payment_amount": flt(pe.paid_amount, 2),
			"cogs": cogs_val,
			"accounting_gross_profit": flt(rev_val - cogs_val, 2),
			"ar_net_after_payment": flt(gl_net.get(ar_acct, 0.0), 2),
			"inventory_net_after_delivery": flt(gl_net.get(inv_acct, 0.0), 2),
			"gl_by_voucher": gl_detail,
			"gl_net_totals": gl_net,
			"sle_rows": sle,
		},
		"cancellation_check": {
			"post_cancel_active_gl_totals": post_cancel_gl_net,
			"post_cancel_active_sle_count": len(post_cancel_sle),
		},
	}


def capture_evidence():
	"""Execute Scenarios A and B inside savepoints and dump exact JSON evidence."""
	out = {}
	for label, cap in (("scenario_a_disabled", 0), ("scenario_b_enabled", 1)):
		sp = f"sp_cap_{label}"
		frappe.db.savepoint(sp)
		try:
			out[label] = _run_golden_path_scenario(capitalize=cap, prefix=f"UAT2-{label[:1].upper()}{'B' if cap else 'A'}")
		finally:
			frappe.db.rollback(save_point=sp)

	out_dir = Path("/home/frappe/frappe-preprod-bench/uat2_reports")
	out_dir.mkdir(parents=True, exist_ok=True)
	out_path = out_dir / "golden_path_evidence.json"
	out_path.write_text(json.dumps(out, default=str, indent=2) + "\n", encoding="utf-8")
	print(f"Wrote {out_path}")
	return str(out_path)


class TestUAT2GoldenPathAndCapitalization(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self._sp = f"sp_uat2_gp_{self._testMethodName[:30]}"
		frappe.db.savepoint(self._sp)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point=self._sp)
		super().tearDown()

	def test_golden_path_scenario_a_capitalization_disabled(self):
		ev = _run_golden_path_scenario(capitalize=0, prefix="UAT2-GP-A")
		est = ev["spec_estimates"]
		self.assertAlmostEqual(est["raw_sheet_area_m2"], 8.325801, places=6)
		self.assertAlmostEqual(est["raw_cost_per_piece"], 9600.0, places=2)
		self.assertAlmostEqual(est["processing_cost_per_piece"], 6400.0, places=2)
		self.assertAlmostEqual(est["estimated_cost_per_piece"], 16000.0, places=2)
		self.assertAlmostEqual(est["raw_selling_per_piece"], 14400.0, places=2)
		self.assertAlmostEqual(est["processing_selling_per_piece"], 12800.0, places=2)
		self.assertAlmostEqual(est["calculated_amount_per_piece"], 27200.0, places=2)
		self.assertAlmostEqual(est["total_gross_profit_2pcs"], 22400.0, delta=0.05)

		sv = ev["stock_valuation"]
		self.assertEqual(sv["repack2_additional_cost"], 0.0)
		self.assertEqual(sv["scrap_value"], 0.0)
		self.assertAlmostEqual(sv["cut_wip_value"] + sv["remnant_value"], 83258.01, places=2)
		self.assertAlmostEqual(sv["finished_goods_value"], sv["cut_wip_value"], places=2)

		acc = ev["accounting"]
		self.assertEqual(acc["ar_net_after_payment"], 0.0)
		self.assertAlmostEqual(acc["inventory_net_after_delivery"], sv["remnant_value"], places=2)
		self.assertAlmostEqual(acc["cogs"], sv["finished_goods_value"], places=2)
		self.assertAlmostEqual(acc["revenue"], acc["invoice_grand_total"], places=2)
		self.assertEqual(ev["cancellation_check"]["post_cancel_active_gl_totals"], {})
		self.assertEqual(ev["cancellation_check"]["post_cancel_active_sle_count"], 0)

	def test_golden_path_scenario_b_capitalization_enabled(self):
		ev = _run_golden_path_scenario(capitalize=1, prefix="UAT2-GP-B")
		sv = ev["stock_valuation"]
		self.assertAlmostEqual(sv["repack2_additional_cost"], 12800.0, places=2)
		self.assertAlmostEqual(sv["finished_goods_value"], flt(sv["cut_wip_value"] + 12800.0, 2), places=2)
		self.assertEqual(sv["scrap_value"], 0.0)

		acc = ev["accounting"]
		self.assertEqual(acc["ar_net_after_payment"], 0.0)
		self.assertAlmostEqual(acc["inventory_net_after_delivery"], sv["remnant_value"], places=2)
		self.assertAlmostEqual(acc["cogs"], sv["finished_goods_value"], places=2)
		self.assertEqual(ev["cancellation_check"]["post_cancel_active_gl_totals"], {})
		self.assertEqual(ev["cancellation_check"]["post_cancel_active_sle_count"], 0)

	def test_phase_i_remnant_reuse_and_insufficient_stock_and_duplicate_post(self):
		settings = _setup_gp_fixtures(capitalize=0, prefix="UAT2-I1")
		# Create a reusable remnant item and receive 1 remnant batch into Glass Remnants WH
		rem_code = "GLS-CLEAR-8MM-2000X2600-REM"
		if not frappe.db.exists("Item", rem_code):
			rem = frappe.new_doc("Item")
			rem.item_code = rem_code
			rem.item_name = rem_code
			rem.item_group = settings.remnant_item_group or "Glass Remnants"
			rem.stock_uom = "Nos"
			rem.is_stock_item = 1
			rem.is_purchase_item = 0
			rem.is_sales_item = 0
			rem.has_batch_no = 1
			rem.gf_glass_item_role = "Remnant"
			rem.insert(ignore_permissions=True)

		rem_batch = _ensure_batch(rem_code, "UAT2-I1-REM-01")
		mr = frappe.new_doc("Stock Entry")
		mr.stock_entry_type = "Material Receipt"
		mr.purpose = "Material Receipt"
		mr.company = COMPANY
		mr.append("items", {
			"item_code": rem_code,
			"t_warehouse": settings.remnants_warehouse,
			"qty": 1,
			"basic_rate": 60738.01,
			"batch_no": rem_batch,
			"use_serial_batch_fields": 1,
		})
		mr.insert(ignore_permissions=True)
		mr.submit()

		_ensure_item_price(rem_code, BUY_PL, "TZS", 60738.01, uom="Nos", buying=1)
		_ensure_item_price(rem_code, SELL_PL, "TZS", 15000.0, uom="Square Meter", selling=1)

		spec = frappe.new_doc("Glass Product Specification")
		spec.company = COMPANY
		spec.customer = CUSTOMER
		spec.currency = "TZS"
		spec.price_list = SELL_PL
		spec.raw_sheet_item = rem_code
		spec.length_mm = 1000
		spec.width_mm = 500
		spec.qty = 1
		spec.polish = 1
		spec.insert(ignore_permissions=True)
		spec.refresh_pricing()
		spec.generate_items()
		spec.submit()

		so = frappe.get_doc("Sales Order", add_spec_to_transaction(spec.name, "Sales Order")["name"])
		so.delivery_date = getdate(today())
		so.save(ignore_permissions=True)
		so.submit()

		cj = make_cutting_job(so.name)
		cj.source_sheets[0].item_code = rem_code
		cj.source_sheets[0].source_role = "Remnant"
		cj.source_sheets[0].warehouse = settings.remnants_warehouse
		cj.source_sheets[0].batch_no = rem_batch
		cj.source_sheets[0].qty_consumed = 1
		cj.save(ignore_permissions=True)
		cj.submit()

		r1_res = cj.create_repack_stock_entry()
		# Duplicate creation must reuse existing SE, NOT create a second one!
		r1_res_dup = cj.create_repack_stock_entry()
		self.assertEqual(r1_res["stock_entry"], r1_res_dup["stock_entry"])
		cj.submit_repack_stock_entry()

		# Invalid cancellation order: cannot cancel Cutting Job while Repack #1 is submitted!
		cj.reload()
		with self.assertRaises(frappe.ValidationError):
			cj.cancel()

	def test_phase_i_two_specs_on_one_so_mixed_with_accessory_and_missing_op_rate(self):
		settings = _setup_gp_fixtures(capitalize=0, prefix="UAT2-I2")
		spec1 = frappe.new_doc("Glass Product Specification")
		spec1.company = COMPANY
		spec1.customer = CUSTOMER
		spec1.currency = "TZS"
		spec1.price_list = SELL_PL
		spec1.raw_sheet_item = RAW_CODE
		spec1.length_mm = 1200
		spec1.width_mm = 800
		spec1.qty = 1
		spec1.polish = 1
		spec1.insert(ignore_permissions=True)
		spec1.refresh_pricing()
		spec1.generate_items()
		spec1.submit()

		spec2 = frappe.new_doc("Glass Product Specification")
		spec2.company = COMPANY
		spec2.customer = CUSTOMER
		spec2.currency = "TZS"
		spec2.price_list = SELL_PL
		spec2.raw_sheet_item = RAW_CODE
		spec2.length_mm = 900
		spec2.width_mm = 600
		spec2.qty = 2
		spec2.temper = 1
		spec2.insert(ignore_permissions=True)
		spec2.refresh_pricing()
		spec2.generate_items()
		spec2.submit()

		so_res = add_spec_to_transaction(spec1.name, "Sales Order")
		add_spec_to_transaction(spec2.name, "Sales Order", target_name=so_res["name"])
		so = frappe.get_doc("Sales Order", so_res["name"])
		so.append("items", {"item_code": ACCESSORY, "qty": 4, "rate": 5000, "delivery_date": getdate(today()), "warehouse": settings.final_goods_warehouse})
		so.delivery_date = getdate(today())
		so.save(ignore_permissions=True)
		so.submit()
		self.assertEqual(len(so.items), 3)

		# Post-submit price change on Settings must NOT alter already-submitted spec or SO
		for r in settings.operation_rates:
			if r.operation == "Polish":
				r.rate = 9999
		settings.save(ignore_permissions=True)
		so.reload()
		spec1.reload()
		self.assertAlmostEqual(flt(so.items[0].rate), flt(spec1.selling_rate_per_m2), places=2)

		# Missing operation rate (rate=0) MUST fail refresh_pricing clearly
		for r in settings.operation_rates:
			if r.operation == "Sandblast":
				r.rate = 0
		settings.save(ignore_permissions=True)
		spec_miss = frappe.new_doc("Glass Product Specification")
		spec_miss.company = COMPANY
		spec_miss.customer = CUSTOMER
		spec_miss.currency = "TZS"
		spec_miss.price_list = SELL_PL
		spec_miss.raw_sheet_item = RAW_CODE
		spec_miss.length_mm = 800
		spec_miss.width_mm = 600
		spec_miss.qty = 1
		spec_miss.sandblast = 1
		spec_miss.insert(ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError) as ctx:
			spec_miss.refresh_pricing()
		self.assertIn("missing operation rate", str(ctx.exception).lower())

	def test_phase_i_insufficient_stock_blocked(self):
		settings = _setup_gp_fixtures(capitalize=0, prefix="UAT2-I3")
		empty_batch = _ensure_batch(RAW_CODE, "UAT2-I3-EMPTY-BATCH")
		spec = frappe.new_doc("Glass Product Specification")
		spec.company = COMPANY
		spec.customer = CUSTOMER
		spec.currency = "TZS"
		spec.price_list = SELL_PL
		spec.raw_sheet_item = RAW_CODE
		spec.length_mm = 1000
		spec.width_mm = 500
		spec.qty = 1
		spec.polish = 1
		spec.insert(ignore_permissions=True)
		spec.refresh_pricing()
		spec.generate_items()
		spec.submit()

		so = frappe.get_doc("Sales Order", add_spec_to_transaction(spec.name, "Sales Order")["name"])
		so.delivery_date = getdate(today())
		so.save(ignore_permissions=True)
		so.submit()

		cj = make_cutting_job(so.name)
		cj.source_sheets[0].batch_no = empty_batch
		cj.source_sheets[0].qty_consumed = 1
		cj.save(ignore_permissions=True)
		cj.submit()
		with self.assertRaises(frappe.ValidationError):
			cj.create_repack_stock_entry()

	def test_phase_i_cut_only_flow_observation(self):
		"""Verify end-to-end behavior of a cut-only specification (no processing operations selected)."""
		settings = _setup_gp_fixtures(capitalize=0, prefix="UAT2-I4")
		raw_batch = _ensure_batch(RAW_CODE, "UAT2-I4-RAW-01")
		mr = frappe.new_doc("Stock Entry")
		mr.stock_entry_type = "Material Receipt"
		mr.purpose = "Material Receipt"
		mr.company = COMPANY
		mr.posting_date = today()
		mr.append("items", {
			"item_code": RAW_CODE,
			"t_warehouse": settings.raw_warehouse,
			"qty": 1,
			"basic_rate": 83258.01,
			"batch_no": raw_batch,
			"use_serial_batch_fields": 1,
		})
		mr.insert(ignore_permissions=True)
		mr.submit()

		spec = frappe.new_doc("Glass Product Specification")
		spec.company = COMPANY
		spec.customer = CUSTOMER
		spec.currency = "TZS"
		spec.price_list = SELL_PL
		spec.raw_sheet_item = RAW_CODE
		spec.length_mm = 1000
		spec.width_mm = 500
		spec.qty = 1
		spec.insert(ignore_permissions=True)
		spec.refresh_pricing()
		gen = spec.generate_items()
		# For cut-only spec, final_item_code == GLS-CLEAR-8MM-1000X500 (role == Final when created via spec).
		self.assertEqual(gen["cut_wip_item_code"], "GLS-CLEAR-8MM-1000X500-CUT")
		self.assertEqual(gen["final_item_code"], "GLS-CLEAR-8MM-1000X500")
		spec.submit()

		q = frappe.get_doc("Quotation", add_spec_to_transaction(spec.name, "Quotation")["name"])
		q.submit()
		so = frappe.get_doc(make_sales_order(q.name))
		so.delivery_date = getdate(today())
		so.insert(ignore_permissions=True)
		so.submit()

		cj = make_cutting_job(so.name)
		cj.source_sheets[0].batch_no = raw_batch
		cj.source_sheets[0].qty_consumed = 1
		cj.save(ignore_permissions=True)
		cj.submit()
		cj.create_repack_stock_entry()
		cj.submit_repack_stock_entry()

		# 0-operation Processing Job moves Cut WIP -> Final cleanly so delivery enforces processing.
		sp_res = cj.start_processing()
		gpj = frappe.get_doc("Glass Processing Job", sp_res["processing_job"])
		self.assertEqual(len(gpj.operations), 0)
		gpj.submit()
		r2_res = gpj.create_repack_stock_entry()
		gpj.submit_repack_stock_entry()
		r2 = frappe.get_doc("Stock Entry", r2_res["stock_entry"])
		final_batch = next(r.batch_no for r in r2.items if r.t_warehouse and r.item_code == spec.final_item_code)

		dn = frappe.get_doc(make_delivery_note(so.name))
		dn.posting_date = today()
		dn.items[0].warehouse = settings.final_goods_warehouse
		dn.items[0].batch_no = final_batch
		dn.items[0].use_serial_batch_fields = 1
		dn.insert(ignore_permissions=True)
		dn.submit()
		self.assertEqual(dn.docstatus, 1)

	def test_phase_i_partial_flow_sales_return_and_credit_note(self):
		"""Partial cut/process (1 of 2), delivery cap, partial invoice, sales return & credit note."""
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return as make_si_return
		from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return as make_dn_return

		settings = _setup_gp_fixtures(capitalize=0, prefix="UAT2-I5")
		raw_batch = _ensure_batch(RAW_CODE, "UAT2-I5-RAW-01")
		mr = frappe.new_doc("Stock Entry")
		mr.stock_entry_type = "Material Receipt"
		mr.purpose = "Material Receipt"
		mr.company = COMPANY
		mr.posting_date = today()
		mr.append("items", {
			"item_code": RAW_CODE,
			"t_warehouse": settings.raw_warehouse,
			"qty": 1,
			"basic_rate": 83258.01,
			"batch_no": raw_batch,
			"use_serial_batch_fields": 1,
		})
		mr.insert(ignore_permissions=True)
		mr.submit()

		spec = frappe.new_doc("Glass Product Specification")
		spec.company = COMPANY
		spec.customer = CUSTOMER
		spec.currency = "TZS"
		spec.price_list = SELL_PL
		spec.raw_sheet_item = RAW_CODE
		spec.length_mm = 1200
		spec.width_mm = 800
		spec.qty = 2
		spec.polish = 1
		spec.hole_count = 2
		spec.temper = 1
		spec.insert(ignore_permissions=True)
		spec.refresh_pricing()
		gen = spec.generate_items()
		for code, grp in (
			(gen["cut_wip_item_code"], settings.cut_wip_item_group or "Glass Cut WIP"),
			(gen["final_item_code"], settings.final_item_group or "Glass Final"),
		):
			cur_grp = frappe.db.get_value("Item", code, "item_group")
			if cur_grp and not frappe.db.exists("Item Group", cur_grp):
				frappe.db.set_value("Item", code, "item_group", grp, update_modified=False)
		spec.reload()
		spec.submit()

		so = frappe.get_doc("Sales Order", add_spec_to_transaction(spec.name, "Sales Order")["name"])
		so.delivery_date = getdate(today())
		so.save(ignore_permissions=True)
		so.submit()

		# Partial manufacturing: cut & process ONLY 1 of 2 pieces
		cj = make_cutting_job(so.name)
		cj.pieces[0].qty_assigned = 1
		cj.pieces[0].qty_cut = 1
		cj.source_sheets[0].batch_no = raw_batch
		cj.source_sheets[0].qty_consumed = 1
		cj.save(ignore_permissions=True)
		cj.submit()
		cj.create_repack_stock_entry()
		cj.submit_repack_stock_entry()

		sp_res = cj.start_processing()
		gpj = frappe.get_doc("Glass Processing Job", sp_res["processing_job"])
		for op in gpj.operations:
			op.status = "Completed"
		gpj.save(ignore_permissions=True)
		gpj.submit()
		r2_res = gpj.create_repack_stock_entry()
		gpj.submit_repack_stock_entry()
		r2 = frappe.get_doc("Stock Entry", r2_res["stock_entry"])
		final_batch = next(r.batch_no for r in r2.items if r.t_warehouse and r.item_code == spec.final_item_code)

		# Over-delivery (2 pieces when only 1 processed) MUST be blocked!
		dn_over = frappe.get_doc(make_delivery_note(so.name))
		dn_over.posting_date = today()
		dn_over.items[0].warehouse = settings.final_goods_warehouse
		dn_over.items[0].batch_no = final_batch
		dn_over.items[0].use_serial_batch_fields = 1
		dn_over.items[0].qty = 1.92  # 2 pieces
		with self.assertRaises(frappe.ValidationError) as ctx_over:
			dn_over.insert(ignore_permissions=True)
		self.assertIn("exceed the processed quantity", str(ctx_over.exception).lower())

		# Partial delivery (1 piece = 0.96 m²) -> ALLOWED
		dn = frappe.get_doc(make_delivery_note(so.name))
		dn.posting_date = today()
		dn.items[0].warehouse = settings.final_goods_warehouse
		dn.items[0].batch_no = final_batch
		dn.items[0].use_serial_batch_fields = 1
		dn.items[0].qty = 0.96
		dn.insert(ignore_permissions=True)
		dn.submit()
		so.reload()
		self.assertAlmostEqual(flt(so.items[0].gf_delivered_qty), 1.0, places=3)

		# Partial invoice (1 piece = 0.96 m²) -> ALLOWED
		si = frappe.get_doc(make_sales_invoice(dn.name))
		si.posting_date = today()
		si.insert(ignore_permissions=True)
		si.submit()
		self.assertAlmostEqual(flt(si.items[0].qty), 0.96, places=3)

		# Sales Return (Delivery Note is_return=1) -> ALLOWED, decrements gf_delivered_qty back to 0!
		dn_ret = frappe.get_doc(make_dn_return(dn.name))
		dn_ret.posting_date = today()
		dn_ret.items[0].batch_no = final_batch
		dn_ret.items[0].use_serial_batch_fields = 1
		dn_ret.insert(ignore_permissions=True)
		dn_ret.submit()
		so.reload()
		self.assertAlmostEqual(flt(so.items[0].gf_delivered_qty), 0.0, places=3)

		# Credit Note (Sales Invoice is_return=1, update_stock=0) -> ALLOWED, zero duplicate SLE!
		si_ret = frappe.get_doc(make_si_return(si.name))
		si_ret.posting_date = today()
		si_ret.update_stock = 0
		si_ret.insert(ignore_permissions=True)
		si_ret.submit()
		self.assertEqual(si_ret.docstatus, 1)
		self.assertEqual(
			frappe.db.count("Stock Ledger Entry", {"voucher_type": "Sales Invoice", "voucher_no": si_ret.name, "is_cancelled": 0}),
			0,
		)

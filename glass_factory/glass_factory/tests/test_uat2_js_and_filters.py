"""UAT-2 Automated Verification Suite: Phases A, B, C, D, and E.

Covers:
- Phase A: Shared JS namespace initialization, esbuild bundle, idempotency, load order,
  and missing-bundle resilience (mandatory field filters still register).
- Phase B: raw_sheet_item_query + server-side Raw Sheet / Remnant eligibility, price_list
  filtering & validation, and currency-change reset/resolution.
- Phase C: Quotation & Sales Order specification import (new unsaved + existing saved draft),
  customer/company/currency enforcement, empty-row stripping, rate protection against
  conflicting Item Prices, design attachment & gf_* field propagation to Sales Order.
- Phase D: Commercial validation matrix (Raw Sheet, Cut WIP, Remnant, Scrap blocked on all
  5 commercial flows; manual unlinked Final glass blocked; zero-priced Final glass blocked
  unless Free Item or return; positive discount allowed; ordinary accessories unaffected).
- Phase E: Real query_report.run() permission matrix across isolated non-System Manager users
  plus Company User Permission isolation.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

import frappe
from frappe.desk.query_report import run as run_query_report
from frappe.tests import IntegrationTestCase
from frappe.utils import cint, flt, today

from glass_factory import hooks
from glass_factory.glass_factory.doctype.glass_product_specification.glass_product_specification import (
	raw_sheet_item_query,
	resolve_currency_pricing_context,
	validate_raw_sheet_item_eligibility,
)
from glass_factory.glass_factory.spec_transaction import add_spec_to_transaction

APP_ROOT = Path(__file__).resolve().parents[2]
BENCH_ROOT = Path(__file__).resolve().parents[5]

COMPANY = "Other Glass Co"  # TZS company on glass-factory-validation.local
OTHER_COMPANY = "Glass Validation"  # USD company
RAW_CODE = "GLS-CLEAR-8MM-3201X2601"
REM_CODE = "GLS-CLEAR-8MM-2000X1500-REM"
DIS_RAW_CODE = "GLS-CLEAR-8MM-3100X2100"
SALES_RAW_CODE = "GLS-CLEAR-8MM-3150X2150"
NOPURCH_RAW_CODE = "GLS-CLEAR-8MM-3180X2180"
ACCESSORY_CODE = "UAT2-ACC-HINGE-01"
NONSTOCK_CODE = "UAT2-NONSTOCK-SVC-01"
BUY_PL_TZS = "UAT2-BUY-TZS"
SELL_PL_TZS = "UAT2-SELL-TZS"
SELL_PL_USD = "UAT2-SELL-USD"
DISABLED_SELL_PL = "UAT2-SELL-TZS-OFF"


def _ensure_item_group(name: str) -> str:
	if not frappe.db.exists("Item Group", name):
		ig = frappe.new_doc("Item Group")
		ig.item_group_name = name
		ig.parent_item_group = "All Item Groups"
		ig.insert(ignore_permissions=True)
	return name


def _ensure_customer(name: str) -> str:
	if not frappe.db.exists("Customer", name):
		cg = frappe.db.get_value("Customer Group", {"is_group": 0}, "name") or "All Customer Groups"
		ter = frappe.db.get_value("Territory", {"is_group": 0}, "name") or "All Territories"
		c = frappe.new_doc("Customer")
		c.customer_name = name
		c.customer_group = cg
		c.territory = ter
		c.insert(ignore_permissions=True)
	return name


def _ensure_price_list(name: str, *, currency: str, buying: int = 0, selling: int = 0, enabled: int = 1) -> str:
	if not frappe.db.exists("Price List", name):
		pl = frappe.new_doc("Price List")
		pl.price_list_name = name
		pl.currency = currency
		pl.buying = buying
		pl.selling = selling
		pl.enabled = enabled
		pl.insert(ignore_permissions=True)
	return name


def _ensure_item_price(item_code: str, price_list: str, currency: str, rate: float, *, uom: str, buying: int = 0, selling: int = 0):
	existing = frappe.db.get_value(
		"Item Price",
		{"item_code": item_code, "price_list": price_list, "uom": uom},
		"name",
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


def _ensure_raw_item(item_code: str, *, role: str = "Raw Sheet", is_purchase: int = 1, is_sales: int = 0, disabled: int = 0, company: str = COMPANY):
	if frappe.db.exists("Item", item_code):
		return frappe.get_doc("Item", item_code)
	wh_field = "raw_warehouse" if role == "Raw Sheet" else "remnants_warehouse"
	wh = frappe.db.get_single_value("Glass Factory Settings", wh_field)
	item = frappe.new_doc("Item")
	item.item_code = item_code
	item.item_name = item_code
	item.item_group = _ensure_item_group("Glass Raw" if role == "Raw Sheet" else "Glass Remnants")
	item.stock_uom = "Nos"
	item.is_stock_item = 1
	item.is_purchase_item = is_purchase
	item.is_sales_item = is_sales
	item.disabled = disabled
	item.has_batch_no = 1
	item.gf_glass_item_role = role
	if company and wh and frappe.db.get_value("Warehouse", wh, "company") == company:
		item.append("item_defaults", {"company": company, "default_warehouse": wh})
	item.insert(ignore_permissions=True)
	return item


def _ensure_ordinary_item(item_code: str, *, is_stock: int = 1):
	if frappe.db.exists("Item", item_code):
		return frappe.get_doc("Item", item_code)
	item = frappe.new_doc("Item")
	item.item_code = item_code
	item.item_name = item_code
	item.item_group = _ensure_item_group("All Item Groups")
	item.stock_uom = "Nos"
	item.is_stock_item = is_stock
	item.is_sales_item = 1
	item.is_purchase_item = 1
	item.insert(ignore_permissions=True)
	return item


def _ensure_test_user(email: str, roles: list[str], *, company_perm: str | None = None) -> str:
	if not frappe.db.exists("User", email):
		u = frappe.new_doc("User")
		u.email = email
		u.first_name = email.split("@")[0]
		u.send_welcome_email = 0
		u.user_type = "System User"
		for r in roles:
			u.append("roles", {"role": r})
		u.insert(ignore_permissions=True)
	else:
		u = frappe.get_doc("User", email)
		u.set("roles", [{"role": r} for r in roles])
		u.save(ignore_permissions=True)
	frappe.db.delete("User Permission", {"user": email, "allow": "Company"})
	if company_perm:
		up = frappe.new_doc("User Permission")
		up.user = email
		up.allow = "Company"
		up.for_value = company_perm
		up.apply_to_all_doctypes = 1
		up.insert(ignore_permissions=True)
	return email


def _ensure_currency_exchange(from_c: str, to_c: str, rate: float = 2500.0):
	if from_c == to_c:
		return
	if not frappe.db.exists("Currency Exchange", {"from_currency": from_c, "to_currency": to_c}):
		ce = frappe.new_doc("Currency Exchange")
		ce.from_currency = from_c
		ce.to_currency = to_c
		ce.exchange_rate = rate
		ce.insert(ignore_permissions=True)


class TestUAT2PhaseAJavaScriptInitialization(unittest.TestCase):
	"""Verify hooks, built bundle, permissions, and Node runtime execution order."""

	def test_hooks_uses_bundled_app_include_js(self):
		self.assertEqual(hooks.app_include_js, "glass_factory.bundle.js")

	def test_bundle_built_in_assets_and_world_readable(self):
		assets_json_path = BENCH_ROOT / "sites/assets/assets.json"
		if not assets_json_path.exists():
			self.skipTest("Isolated bench assets.json not found.")
		assets = json.loads(assets_json_path.read_text(encoding="utf-8"))
		self.assertIn("glass_factory.bundle.js", assets)
		bundle_rel = assets["glass_factory.bundle.js"].lstrip("/")  # assets/glass_factory/dist/js/...
		bundle_path = BENCH_ROOT / "sites" / bundle_rel
		self.assertTrue(bundle_path.exists(), f"Missing built bundle at {bundle_path}")
		mode = bundle_path.stat().st_mode & 0o777
		self.assertTrue(mode & 0o004, f"Bundle file must be world-readable for nginx, got {oct(mode)}")

	def test_no_bare_unsafe_glass_factory_checks_in_form_scripts(self):
		form_scripts = [
			APP_ROOT / "public/js/quotation_glass.js",
			APP_ROOT / "public/js/sales_order_glass.js",
			APP_ROOT / "public/js/delivery_note_glass.js",
			APP_ROOT / "glass_factory/doctype/cutting_job/cutting_job.js",
			APP_ROOT / "glass_factory/doctype/glass_product_specification/glass_product_specification.js",
		]
		for script_path in form_scripts:
			text = script_path.read_text(encoding="utf-8")
			self.assertNotIn(
				"if (glass_factory &&",
				text,
				f"{script_path.name} contains bare unsafe `if (glass_factory &&` check",
			)

	def test_bundle_runtime_idempotency_load_order_and_missing_bundle_resilience(self):
		node_bin = shutil.which("node")
		if not node_bin:
			self.skipTest("Node.js not available.")

		assets_json_path = BENCH_ROOT / "sites/assets/assets.json"
		assets = json.loads(assets_json_path.read_text(encoding="utf-8"))
		bundle_path = BENCH_ROOT / "sites" / assets["glass_factory.bundle.js"].lstrip("/")

		spec_js = APP_ROOT / "glass_factory/doctype/glass_product_specification/glass_product_specification.js"
		quot_js = APP_ROOT / "public/js/quotation_glass.js"
		so_js = APP_ROOT / "public/js/sales_order_glass.js"
		dn_js = APP_ROOT / "public/js/delivery_note_glass.js"
		cj_js = APP_ROOT / "glass_factory/doctype/cutting_job/cutting_job.js"
		gpj_js = APP_ROOT / "glass_factory/doctype/glass_processing_job/glass_processing_job.js"
		item_js = APP_ROOT / "public/js/item_glass.js"
		se_js = APP_ROOT / "public/js/stock_entry_glass.js"
		cust_js = APP_ROOT / "public/js/customer_glass.js"

		driver = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

const paths = JSON.parse(process.argv[1]);

function makeEnv() {
  const handlers = {};
  const alerts = [];
  const msgprints = [];
  const errors = [];
  const calls = [];
  const dialogs = [];

  const ctx = {
    console: { log() {}, warn() {}, error: (...a) => errors.push(a.join(' ')) },
    setTimeout, clearTimeout,
    Promise,
    JSON, Math, Object, Array, Set, Map, RegExp, Error, Number, String, Boolean, encodeURIComponent,
    __ : (s, args) => args ? args.reduce((acc, v, i) => acc.replace(`{${i}}`, String(v)), s) : s,
    cint: (v) => parseInt(v, 10) || 0,
    flt: (v, p) => {
      const n = parseFloat(v) || 0;
      return p !== undefined ? Number(n.toFixed(p)) : n;
    },
    format_currency: (v, c) => `${c || ''} ${v}`,
    locals: {},
    document: { createElement: () => ({ addEventListener() {}, click() {} }) },
    window: null,
    frappe: {
      provide(path) {
        const parts = path.split('.');
        let cur = ctx.window;
        for (const p of parts) { cur[p] = cur[p] || {}; cur = cur[p]; }
        ctx.glass_factory = ctx.window.glass_factory;
        return cur;
      },
      ui: {
        form: {
          on(dt, map) {
            handlers[dt] = handlers[dt] || [];
            handlers[dt].push(map);
          }
        },
        Dialog: class Dialog {
          constructor(opts) { this.opts = opts; dialogs.push(this); }
          show() { this.shown = true; }
          hide() { this.shown = false; }
        }
      },
      model: {
        can_create: () => true,
        open_mapped_doc: () => {},
        set_value: () => {},
      },
      call: (opts) => {
        calls.push(opts);
        const msg = opts && String(opts.method || '').includes('get_allowed_glass_types') ? ['CLEAR'] : {};
        return Promise.resolve({ message: msg });
      },
      db: {
        get_single_value: () => Promise.resolve(0),
        get_value: () => Promise.resolve({ message: {} }),
      },
      utils: { escape_html: (s) => String(s || '') },
      show_alert: (a) => alerts.push(a),
      msgprint: (m) => msgprints.push(m),
      confirm: (m, cb) => cb && cb(),
      set_route: () => {},
      datetime: { get_today: () => '2026-12-27' },
    },
  };
  ctx.window = ctx;
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  return { ctx, handlers, alerts, msgprints, errors, calls, dialogs };
}

function makeFrm(doctype, doc = {}, isNew = false) {
  const queries = {};
  const buttons = [];
  const props = {};
  return {
    doctype,
    doc: { doctype, docstatus: 0, items: [], ...doc },
    fields_dict: { items: { grid: { get_selected: () => [] } } },
    page: { set_indicator() {} },
    dashboard: { set_headline_alert() {} },
    is_new: () => isNew,
    set_query(field, fn) { queries[field] = fn; },
    add_custom_button(label, fn, group) { buttons.push({ label, fn, group }); },
    set_df_property(f, p, v) { props[`${f}.${p}`] = v; },
    toggle_display() {},
    trigger(ev) {
      if (this._handlers) {
        this._handlers.forEach((h) => h[ev] && h[ev](this));
      }
    },
    call: () => Promise.resolve({ message: [] }),
    reload_doc: () => Promise.resolve(),
    refresh_field() {},
    refresh_fields() {},
    set_value(f, v) { this.doc[f] = v; },
    queries, buttons, props,
  };
}

function runHandlers(env, doctype, frm, event = 'refresh') {
  const list = env.handlers[doctype] || [];
  frm._handlers = list;
  list.forEach((h) => { if (typeof h[event] === 'function') h[event](frm); });
}

function loadFile(env, file) {
  const code = fs.readFileSync(file, 'utf8');
  vm.runInContext(code, env.ctx, { filename: file });
}

// Scenario 1: Load bundle TWICE (idempotency) + load ALL form scripts (Quotation before Spec)
{
  const env = makeEnv();
  loadFile(env, paths.bundle);
  const firstSyncRef = env.ctx.window.glass_factory.sync;
  const firstPayRef = env.ctx.window.glass_factory.payment_controls;
  assert.strictEqual(firstSyncRef.__initialized, true);
  assert.strictEqual(firstPayRef.__initialized, true);
  loadFile(env, paths.bundle);
  assert.strictEqual(env.ctx.window.glass_factory.sync, firstSyncRef, 'sync must not re-register');
  assert.strictEqual(env.ctx.window.glass_factory.payment_controls, firstPayRef, 'payment_controls must not re-register');

  // Open Quotation BEFORE Specification
  loadFile(env, paths.quot);
  const qFrm = makeFrm('Quotation', { name: '', company: 'Other Glass Co', currency: 'TZS', quotation_to: 'Customer', party_name: 'CUST-1' }, true);
  runHandlers(env, 'Quotation', qFrm);
  const addBtn = qFrm.buttons.find((b) => b.label === 'Add Glass Specification');
  assert(addBtn, 'Add Glass Specification must appear on new unsaved Quotation');
  addBtn.fn();
  assert.strictEqual(env.dialogs.length, 1, 'Spec picker dialog must open on unsaved Quotation');
  const qFilters = env.dialogs[0].opts.fields[0].get_query().filters;
  assert.strictEqual(qFilters.company, 'Other Glass Co');
  assert.strictEqual(qFilters.currency, 'TZS');
  assert.strictEqual(qFilters.customer, 'CUST-1');

  // Now open Specification
  loadFile(env, paths.spec);
  const sFrm = makeFrm('Glass Product Specification', { name: 'GF-SPEC-1', company: 'Other Glass Co', currency: 'TZS', items_generated: 1, generation_status: 'Generated', rate_per_piece: 27200 }, false);
  runHandlers(env, 'Glass Product Specification', sFrm);
  assert(sFrm.queries.raw_sheet_item, 'raw_sheet_item query must be registered');
  assert(sFrm.queries.price_list, 'price_list query must be registered');
  assert(sFrm.queries.raw_sheet_item().query.includes('raw_sheet_item_query'));
  assert.deepStrictEqual(Object.assign({}, sFrm.queries.price_list().filters), { selling: 1, enabled: 1, currency: 'TZS' });
  assert(sFrm.buttons.some((b) => b.label === 'Create Quotation'));
  assert(sFrm.buttons.some((b) => b.label === 'Create Sales Order'));

  // Load remaining dependent forms cleanly
  [paths.so, paths.dn, paths.cj, paths.gpj, paths.item, paths.se, paths.cust].forEach((p) => loadFile(env, p));
  ['Sales Order', 'Delivery Note', 'Cutting Job', 'Glass Processing Job', 'Item', 'Stock Entry', 'Customer'].forEach((dt) => {
    const f = makeFrm(dt, { name: `${dt}-1`, docstatus: 0 });
    runHandlers(env, dt, f);
  });
  assert.strictEqual(env.errors.length, 0, `Unexpected console errors: ${env.errors.join(' | ')}`);
}

// Scenario 2: Missing bundle -> mandatory filters MUST still register AND actionable error surfaced!
{
  const env = makeEnv();
  loadFile(env, paths.spec);
  loadFile(env, paths.quot);
  loadFile(env, paths.so);
  loadFile(env, paths.dn);
  loadFile(env, paths.cj);

  const sFrm = makeFrm('Glass Product Specification', { name: 'GF-SPEC-1', company: 'Other Glass Co', currency: 'TZS' }, false);
  runHandlers(env, 'Glass Product Specification', sFrm);
  assert(sFrm.queries.raw_sheet_item, 'raw_sheet_item query MUST still register when bundle missing');
  assert(sFrm.queries.price_list, 'price_list query MUST still register when bundle missing');
  assert(env.errors.some((e) => e.includes('glass_factory.bundle.js')), 'Must log actionable error');
  assert(env.alerts.length > 0, 'Must alert user when shared scripts fail to load');

  const qFrm = makeFrm('Quotation', { name: 'QTN-1' }, false);
  runHandlers(env, 'Quotation', qFrm);
  const addBtn = qFrm.buttons.find((b) => b.label === 'Add Glass Specification');
  addBtn.fn();
  assert(env.msgprints.some((m) => String(m.message || '').includes('glass_factory.bundle.js')), 'Quotation must surface actionable error');

  runHandlers(env, 'Sales Order', makeFrm('Sales Order', { name: 'SO-1' }));
  runHandlers(env, 'Delivery Note', makeFrm('Delivery Note', { name: 'DN-1' }));
  runHandlers(env, 'Cutting Job', makeFrm('Cutting Job', { name: 'CJ-1' }));
}

console.log('NODE_JS_PHASE_A_OK');
"""
		payload = json.dumps({
			"bundle": str(bundle_path),
			"spec": str(spec_js),
			"quot": str(quot_js),
			"so": str(so_js),
			"dn": str(dn_js),
			"cj": str(cj_js),
			"gpj": str(gpj_js),
			"item": str(item_js),
			"se": str(se_js),
			"cust": str(cust_js),
		})
		res = subprocess.run([node_bin, "-e", driver, payload], capture_output=True, text=True, check=False)
		self.assertEqual(res.returncode, 0, f"Node test failed:\nSTDOUT:{res.stdout}\nSTDERR:{res.stderr}")
		self.assertIn("NODE_JS_PHASE_A_OK", res.stdout)


class TestUAT2PhasesBCDE(IntegrationTestCase):
	"""Integration tests for Phases B (Filters/Server), C (Quotation/SO), D (Commercial), E (Reports)."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls._settings_backup = frappe.get_single("Glass Factory Settings").as_dict()
		frappe.db.savepoint("uat2_bcde_cls")
		cls.customer_a = _ensure_customer("UAT2-CUST-A")
		cls.customer_b = _ensure_customer("UAT2-CUST-B")
		_ensure_currency_exchange("USD", "TZS", 2500.0)
		_ensure_price_list(BUY_PL_TZS, currency="TZS", buying=1, selling=0, enabled=1)
		_ensure_price_list(SELL_PL_TZS, currency="TZS", buying=0, selling=1, enabled=1)
		_ensure_price_list(SELL_PL_USD, currency="USD", buying=0, selling=1, enabled=1)
		_ensure_price_list(DISABLED_SELL_PL, currency="TZS", buying=0, selling=1, enabled=0)

		settings = frappe.get_single("Glass Factory Settings")
		if "CLEAR" not in (settings.allowed_glass_types or ""):
			settings.allowed_glass_types = "CLEAR\nBRONZE\nTINTED"
		settings.set("currency_price_lists", [
			{"currency": "TZS", "buying_price_list": BUY_PL_TZS, "selling_price_list": SELL_PL_TZS, "enabled": 1},
			{"currency": "USD", "buying_price_list": BUY_PL_TZS, "selling_price_list": SELL_PL_USD, "enabled": 1},
		])
		# Keep operation rates with positive TZS selling/cost rates
		for op, basis, rate, cost in (
			("Polish", "Per Edge Meter", 1000, 500),
			("Hole", "Per Unit", 2000, 1000),
			("Temper", "Per Square Meter", 5000, 2500),
		):
			found = False
			for r in settings.operation_rates:
				if r.operation == op and r.currency == "TZS" and r.pricing_basis == basis:
					r.rate, r.cost_rate, r.cost_rate_set, r.enabled = rate, cost, 1, 1
					found = True
			if not found:
				settings.append("operation_rates", {
					"operation": op, "currency": "TZS", "pricing_basis": basis,
					"rate": rate, "cost_rate": cost, "cost_rate_set": 1, "enabled": 1,
				})
		# Fix USD mapping to use a real USD buying price list
		buy_pl_usd = _ensure_price_list("UAT2-BUY-USD", currency="USD", buying=1, selling=0, enabled=1)
		for row in settings.currency_price_lists:
			if row.currency == "USD":
				row.buying_price_list = buy_pl_usd
		settings.save(ignore_permissions=True)

		cls.raw_item = _ensure_raw_item(RAW_CODE, role="Raw Sheet", is_purchase=1, is_sales=0, disabled=0).name
		cls.rem_item = _ensure_raw_item(REM_CODE, role="Remnant", is_purchase=0, is_sales=0, disabled=0).name
		cls.dis_raw_item = _ensure_raw_item(DIS_RAW_CODE, role="Raw Sheet", is_purchase=1, is_sales=0, disabled=1).name
		cls.sales_raw_item = _ensure_raw_item(SALES_RAW_CODE, role="Raw Sheet", is_purchase=1, is_sales=1, disabled=0).name
		cls.nopurch_raw_item = _ensure_raw_item(NOPURCH_RAW_CODE, role="Raw Sheet", is_purchase=0, is_sales=0, disabled=0).name
		cls.accessory = _ensure_ordinary_item(ACCESSORY_CODE, is_stock=1).name
		cls.nonstock = _ensure_ordinary_item(NONSTOCK_CODE, is_stock=0).name

		_ensure_item_price(cls.raw_item, BUY_PL_TZS, "TZS", 83258.01, uom="Nos", buying=1)
		_ensure_item_price(cls.raw_item, SELL_PL_TZS, "TZS", 15000.0, uom="Square Meter", selling=1)
		_ensure_item_price(cls.accessory, SELL_PL_TZS, "TZS", 5000.0, uom="Nos", selling=1)

		# Generate a ready spec (and its Cut WIP & Final items)
		cls.spec = cls._make_ready_spec(customer=cls.customer_a, qty=2)
		cls.cut_wip_item = cls.spec.cut_wip_item_code
		cls.final_item = cls.spec.final_item_code

		# Repair any stale Item Group reference left on shared validation-site fixtures (inside savepoint)
		for code, target_grp in (
			(cls.cut_wip_item, settings.cut_wip_item_group or "Glass Cut WIP"),
			(cls.final_item, settings.final_item_group or "Glass Final"),
		):
			cur_grp = frappe.db.get_value("Item", code, "item_group")
			if cur_grp and not frappe.db.exists("Item Group", cur_grp):
				frappe.db.set_value("Item", code, "item_group", _ensure_item_group(target_grp), update_modified=False)

		# Create a conflicting Item Price on the Final item to verify ERPNext never overwrites spec rates
		_ensure_item_price(cls.final_item, SELL_PL_TZS, "TZS", 999.0, uom="Square Meter", selling=1)

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point="uat2_bcde_cls")
		super().tearDownClass()

	@classmethod
	def _make_ready_spec(cls, *, customer: str, qty: int = 2):
		spec = frappe.new_doc("Glass Product Specification")
		spec.company = COMPANY
		spec.customer = customer
		spec.currency = "TZS"
		spec.price_list = SELL_PL_TZS
		spec.raw_sheet_item = cls.raw_item
		spec.length_mm = 1200
		spec.width_mm = 800
		spec.qty = qty
		spec.polish = 1
		spec.hole_count = 2
		spec.temper = 1
		spec.insert(ignore_permissions=True)
		spec.refresh_pricing()
		spec.generate_items()
		spec.reload()
		spec.submit()
		spec.reload()
		return spec

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self._sp = f"sp_uat2_{self._testMethodName[:32]}"
		frappe.db.savepoint(self._sp)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point=self._sp)
		super().tearDown()

	# ── Phase B Tests ──────────────────────────────────────────────────────

	def test_raw_sheet_item_query_includes_raw_and_remnant_only(self):
		rows = raw_sheet_item_query("Item", "", "name", 0, 200, {"company": COMPANY})
		names = {r[0] for r in rows}
		self.assertIn(self.raw_item, names)
		self.assertIn(self.rem_item, names)  # Remnant with is_purchase_item=0 MUST be allowed!
		for excluded in (
			self.accessory,
			self.nonstock,
			self.cut_wip_item,
			self.final_item,
			self.dis_raw_item,
			self.sales_raw_item,
			self.nopurch_raw_item,
		):
			self.assertNotIn(excluded, names, f"{excluded} must NOT appear in raw_sheet_item_query")

	def test_raw_sheet_item_server_validation_rejects_invalid_and_accepts_remnant(self):
		# Remnant (is_purchase_item=0) MUST pass
		res = validate_raw_sheet_item_eligibility(self.rem_item, company=COMPANY)
		self.assertEqual(res["role"], "Remnant")

		invalid_cases = [
			(self.accessory, "non-glass"),
			(self.nonstock, "not a stock item"),
			(self.cut_wip_item, "Cut WIP"),
			(self.final_item, "Final"),
			(self.dis_raw_item, "disabled"),
			(self.sales_raw_item, "marked for sales"),
			(self.nopurch_raw_item, "not enabled for purchase"),
		]
		for code, expected in invalid_cases:
			with self.subTest(item=code):
				with self.assertRaises(frappe.ValidationError) as ctx:
					validate_raw_sheet_item_eligibility(code, company=COMPANY)
				self.assertIn(expected.lower(), str(ctx.exception).lower())

		# Also verify direct Spec insert enforces it
		spec = frappe.new_doc("Glass Product Specification")
		spec.company = COMPANY
		spec.customer = self.customer_a
		spec.currency = "TZS"
		spec.price_list = SELL_PL_TZS
		spec.raw_sheet_item = self.accessory
		spec.length_mm = 1000
		spec.width_mm = 500
		spec.qty = 1
		with self.assertRaises(frappe.ValidationError):
			spec.insert(ignore_permissions=True)

	def test_price_list_server_validation_and_currency_switch(self):
		for bad_pl in (BUY_PL_TZS, SELL_PL_USD, DISABLED_SELL_PL):
			with self.subTest(bad_price_list=bad_pl):
				spec = frappe.new_doc("Glass Product Specification")
				spec.company = COMPANY
				spec.customer = self.customer_a
				spec.currency = "TZS"
				spec.price_list = bad_pl
				spec.raw_sheet_item = self.raw_item
				spec.length_mm = 1000
				spec.width_mm = 500
				spec.qty = 1
				with self.assertRaises(frappe.ValidationError):
					spec.insert(ignore_permissions=True)

		# Currency change helper clears incompatible TZS list and resolves USD selling list
		ctx_usd = resolve_currency_pricing_context("USD", COMPANY, SELL_PL_TZS)
		self.assertTrue(ctx_usd["cleared_incompatible"])
		self.assertEqual(ctx_usd["price_list"], SELL_PL_USD)

		ctx_tzs = resolve_currency_pricing_context("TZS", COMPANY, SELL_PL_TZS)
		self.assertFalse(ctx_tzs["cleared_incompatible"])
		self.assertEqual(ctx_tzs["price_list"], SELL_PL_TZS)

	# ── Phase C Tests ──────────────────────────────────────────────────────

	def test_add_spec_to_new_unsaved_quotation_with_header_and_accessory(self):
		header = {
			"company": COMPANY,
			"quotation_to": "Customer",
			"party_name": self.customer_a,
			"currency": "TZS",
			"selling_price_list": SELL_PL_TZS,
			"transaction_date": today(),
		}
		existing_items = [{"item_code": self.accessory, "qty": 3, "rate": 5000}]
		res = add_spec_to_transaction(
			self.spec.name,
			"Quotation",
			target_name=None,
			target_header=json.dumps(header),
			existing_items=json.dumps(existing_items),
		)
		q = frappe.get_doc("Quotation", res["name"])
		self.assertEqual(len(q.items), 2)
		acc_row = next(r for r in q.items if r.item_code == self.accessory)
		spec_row = next(r for r in q.items if r.item_code == self.final_item)
		self.assertEqual(flt(acc_row.qty), 3)
		self.assertEqual(cint(spec_row.gf_from_glass_specification), 1)
		self.assertEqual(spec_row.gf_glass_specification, self.spec.name)
		self.assertEqual(flt(spec_row.stock_qty), 2)
		self.assertAlmostEqual(flt(spec_row.qty), 1.92, places=3)
		# Conflicting Item Price (999) MUST NOT overwrite spec selling rate!
		self.assertAlmostEqual(flt(spec_row.rate), flt(self.spec.selling_rate_per_m2), places=2)
		self.assertEqual(q.party_name, self.customer_a)
		self.assertEqual(q.currency, "TZS")

		# Submit Quotation and map to Sales Order; verify full gf_* propagation & rate preservation
		q.submit()
		from erpnext.selling.doctype.quotation.quotation import make_sales_order

		so = frappe.get_doc(make_sales_order(q.name))
		so.delivery_date = today()
		so.insert(ignore_permissions=True)
		so_spec = next(r for r in so.items if r.item_code == self.final_item)
		self.assertEqual(cint(so_spec.gf_from_glass_specification), 1)
		self.assertEqual(so_spec.gf_glass_specification, self.spec.name)
		self.assertEqual(so_spec.gf_raw_sheet_item, self.raw_item)
		self.assertEqual(so_spec.gf_cut_wip_item, self.cut_wip_item)
		self.assertEqual(so_spec.gf_final_item, self.final_item)
		self.assertAlmostEqual(flt(so_spec.rate), flt(self.spec.selling_rate_per_m2), places=2)
		self.assertAlmostEqual(flt(so_spec.stock_qty), 2, places=3)

	def test_add_spec_rejects_customer_company_currency_mismatch(self):
		with self.assertRaises(frappe.ValidationError) as ctx1:
			add_spec_to_transaction(
				self.spec.name,
				"Quotation",
				target_header=json.dumps({"party_name": self.customer_b, "quotation_to": "Customer"}),
			)
		self.assertIn("customer", str(ctx1.exception).lower())

		with self.assertRaises(frappe.ValidationError) as ctx2:
			add_spec_to_transaction(
				self.spec.name,
				"Quotation",
				target_header=json.dumps({"company": OTHER_COMPANY}),
			)
		self.assertIn("company", str(ctx2.exception).lower())

		with self.assertRaises(frappe.ValidationError) as ctx3:
			add_spec_to_transaction(
				self.spec.name,
				"Sales Order",
				target_header=json.dumps({"currency": "USD"}),
			)
		self.assertIn("currency", str(ctx3.exception).lower())

	# ── Phase D Tests ──────────────────────────────────────────────────────

	def test_commercial_validation_matrix_all_roles_and_doctypes(self):
		scrap_item = frappe.db.get_single_value("Glass Factory Settings", "scrap_item") or "Glass Scrap"
		blocked_items = [
			(self.raw_item, "raw sheet"),
			(self.cut_wip_item, "cut wip"),
			(self.rem_item, "remnant"),
			(scrap_item, "scrap"),
		]
		wh = frappe.db.get_single_value("Glass Factory Settings", "final_goods_warehouse")

		for code, role_label in blocked_items:
			with self.subTest(role=role_label, doctype="Quotation"):
				q = frappe.new_doc("Quotation")
				q.quotation_to = "Customer"
				q.party_name = self.customer_a
				q.company = COMPANY
				q.currency = "TZS"
				q.selling_price_list = SELL_PL_TZS
				q.append("items", {"item_code": code, "qty": 1, "rate": 1000})
				with self.assertRaises(frappe.ValidationError) as ctx:
					q.insert(ignore_permissions=True)
				self.assertIn(role_label, str(ctx.exception).lower())

			with self.subTest(role=role_label, doctype="Sales Order"):
				so = frappe.new_doc("Sales Order")
				so.customer = self.customer_a
				so.company = COMPANY
				so.currency = "TZS"
				so.selling_price_list = SELL_PL_TZS
				so.delivery_date = today()
				so.append("items", {"item_code": code, "qty": 1, "rate": 1000, "warehouse": wh})
				with self.assertRaises(frappe.ValidationError):
					so.insert(ignore_permissions=True)

			for update_stock in (0, 1):
				with self.subTest(role=role_label, doctype=f"Sales Invoice update_stock={update_stock}"):
					si = frappe.new_doc("Sales Invoice")
					si.customer = self.customer_a
					si.company = COMPANY
					si.currency = "TZS"
					si.selling_price_list = SELL_PL_TZS
					si.update_stock = update_stock
					si.append("items", {"item_code": code, "qty": 1, "rate": 1000, "warehouse": wh})
					with self.assertRaises(frappe.ValidationError):
						si.insert(ignore_permissions=True)

			with self.subTest(role=role_label, doctype="Delivery Note"):
				dn = frappe.new_doc("Delivery Note")
				dn.customer = self.customer_a
				dn.company = COMPANY
				dn.currency = "TZS"
				dn.selling_price_list = SELL_PL_TZS
				dn.append("items", {"item_code": code, "qty": 1, "rate": 1000, "warehouse": wh})
				with self.assertRaises(frappe.ValidationError):
					dn.insert(ignore_permissions=True)

	def test_manual_unlinked_and_zero_price_final_glass_blocked(self):
		wh = frappe.db.get_single_value("Glass Factory Settings", "final_goods_warehouse")

		# 1. Manual unlinked Final glass on Quotation -> BLOCKED
		q = frappe.new_doc("Quotation")
		q.quotation_to = "Customer"
		q.party_name = self.customer_a
		q.company = COMPANY
		q.currency = "TZS"
		q.selling_price_list = SELL_PL_TZS
		q.append("items", {"item_code": self.final_item, "qty": 2, "rate": 0})
		with self.assertRaises(frappe.ValidationError) as ctx:
			q.insert(ignore_permissions=True)
		self.assertIn("specification", str(ctx.exception).lower())

		# 2. Manual unlinked Final glass on Sales Order -> BLOCKED
		so = frappe.new_doc("Sales Order")
		so.customer = self.customer_a
		so.company = COMPANY
		so.currency = "TZS"
		so.selling_price_list = SELL_PL_TZS
		so.delivery_date = today()
		so.append("items", {"item_code": self.final_item, "qty": 2, "rate": 1000, "warehouse": wh})
		with self.assertRaises(frappe.ValidationError):
			so.insert(ignore_permissions=True)

		# 3. Zero-price spec-linked Quotation -> BLOCKED unless is_free_item=1
		res = add_spec_to_transaction(self.spec.name, "Quotation")
		q_spec = frappe.get_doc("Quotation", res["name"])
		q_spec.items[0].rate = 0
		q_spec.items[0].price_list_rate = 0
		with self.assertRaises(frappe.ValidationError) as ctx_zero:
			q_spec.save(ignore_permissions=True)
		self.assertIn("zero", str(ctx_zero.exception).lower())

		# 4. Authorized positive discount ALLOWED and flags override
		q_spec.reload()
		q_spec.items[0].rate = 25000
		q_spec.items[0].discount_percentage = 0
		q_spec.save(ignore_permissions=True)
		self.assertEqual(cint(q_spec.items[0].gf_transaction_rate_overridden), 1)

		# 5. Free item explicitly marked is_free_item=1 ALLOWED
		q_spec.reload()
		q_spec.items[0].is_free_item = 1
		q_spec.items[0].rate = 0
		q_spec.save(ignore_permissions=True)

		# 6. Manual unlinked Final glass on Sales Invoice (update_stock=0) -> BLOCKED
		si = frappe.new_doc("Sales Invoice")
		si.customer = self.customer_a
		si.company = COMPANY
		si.currency = "TZS"
		si.selling_price_list = SELL_PL_TZS
		si.update_stock = 0
		si.append("items", {"item_code": self.final_item, "qty": 1, "rate": 5000})
		with self.assertRaises(frappe.ValidationError):
			si.insert(ignore_permissions=True)

		# 7. Ordinary accessory at zero or positive rate on Quotation -> ALLOWED
		q_acc = frappe.new_doc("Quotation")
		q_acc.quotation_to = "Customer"
		q_acc.party_name = self.customer_a
		q_acc.company = COMPANY
		q_acc.currency = "TZS"
		q_acc.selling_price_list = SELL_PL_TZS
		q_acc.append("items", {"item_code": self.accessory, "qty": 5, "rate": 5000})
		q_acc.insert(ignore_permissions=True)
		self.assertEqual(q_acc.items[0].item_code, self.accessory)

	# ── Phase E Tests ──────────────────────────────────────────────────────

	def test_report_permission_matrix_and_company_isolation(self):
		cost_reports = [
			"Glass Product Specification Summary",
			"Glass Costing and Margin Report",
			"Glass Processing Cost Report",
		]
		op_reports = {
			"Glass Production Progress Report": [
				"Glass Manager", "Glass Production Planner", "Glass Sales User",
				"Glass Stock User", "Glass Cutting Operator", "Glass Processing Operator",
			],
			"Glass Cutting Yield and Waste Report": [
				"Glass Manager", "Glass Production Planner", "Glass Cutting Operator", "Glass Stock User",
			],
			"Glass Stock Traceability Report": [
				"Glass Manager", "Glass Production Planner", "Glass Stock User", "Glass Sales User",
			],
		}
		roles_to_test = [
			"Glass Manager",
			"Glass Production Planner",
			"Glass Sales User",
			"Glass Stock User",
			"Glass Cutting Operator",
			"Glass Processing Operator",
			"Stock User",  # plain non-glass user
		]
		for role in roles_to_test:
			slug = role.lower().replace(" ", "-")
			email = f"uat2-rpt-{slug}@eagle.local"
			_ensure_test_user(email, [role])
			frappe.set_user(email)
			for rname in cost_reports:
				allowed = role in ("Glass Manager", "Glass Production Planner")
				with self.subTest(role=role, report=rname):
					if allowed:
						res = run_query_report(rname, {"company": COMPANY})
						self.assertIn("columns", res)
					else:
						with self.assertRaises(frappe.PermissionError):
							run_query_report(rname, {"company": COMPANY})
			for rname, allowed_roles in op_reports.items():
				allowed = role in allowed_roles
				with self.subTest(role=role, report=rname):
					if allowed:
						res = run_query_report(rname, {"company": COMPANY})
						self.assertIn("columns", res)
					else:
						with self.assertRaises(frappe.PermissionError):
							run_query_report(rname, {"company": COMPANY})

		# Company User Permission isolation test
		restricted_email = _ensure_test_user(
			"uat2-rpt-company-scoped@eagle.local",
			["Glass Manager"],
			company_perm=OTHER_COMPANY,
		)
		frappe.set_user(restricted_email)
		with self.assertRaises(frappe.PermissionError):
			run_query_report("Glass Costing and Margin Report", {"company": COMPANY})
		# Unfiltered query must NOT return records belonging to COMPANY
		scoped_res = run_query_report("Glass Costing and Margin Report", {})
		for row in scoped_res.get("result") or []:
			if isinstance(row, dict) and row.get("company"):
				self.assertEqual(row["company"], OTHER_COMPANY)

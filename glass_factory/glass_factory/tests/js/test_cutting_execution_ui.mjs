import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const EXEC_JS_PATH = path.resolve(__dirname, "../../../public/js/gf_cutting_execution.js");
const EXEC_JS_SRC = fs.readFileSync(EXEC_JS_PATH, "utf8");

function makeSandbox({ roles = ["Glass Cutting Operator"], user = "op@example.com" } = {}) {
	const buttons = [];
	const removed = [];
	const readOnlyCalls = [];
	const calls = [];
	const msgprints = [];
	let lastDialog = null;

	function FakeDialog(opts) {
		this.opts = opts;
		this.values = {};
		this.fields_dict = {};
		(opts.fields || []).forEach((f) => {
			this.values[f.fieldname] = f.default ?? "";
			this.fields_dict[f.fieldname] = {
				$wrapper: { html: (h) => { this.fields_dict[f.fieldname]._html = h; } },
				$input: { on: (ev, fn) => { this.fields_dict[f.fieldname]._handler = fn; } },
			};
		});
		this.primaryDisabled = false;
		this.get_primary_btn = () => ({
			prop: (k, v) => { if (k === "disabled") this.primaryDisabled = Boolean(v); },
		});
		this.get_value = (k) => this.values[k];
		this.show = () => { this.shown = true; };
		this.hide = () => { this.hidden = true; };
		lastDialog = this;
	}

	const sandbox = {
		window: { glass_factory: {} },
		__: (s, args) => (args ? s.replace(/\{0\}/g, args[0]) : s),
		frappe: {
			user_roles: roles,
			session: { user },
			call: (opts) => {
				calls.push(opts);
				if (opts.callback && opts._mockResp) opts.callback({ message: opts._mockResp });
			},
			show_alert: () => {},
			msgprint: (m) => msgprints.push(m),
			ui: { Dialog: FakeDialog },
		},
		console,
	};
	sandbox.window.frappe = sandbox.frappe;
	vm.createContext(sandbox);
	vm.runInContext(EXEC_JS_SRC, sandbox);

	const makeFrm = (docOverrides = {}) => ({
		doc: {
			name: "GF-CUT-2026-00010",
			docstatus: 0,
			modified: "2026-12-29 15:00:00",
			execution_status: "Not Started",
			linked_stock_entry: null,
			source_sheets: [{ item_code: "GLS-CLEAR-8MM-3201X2601", qty_consumed: 1 }],
			pieces: [{ name: "P1", length_mm: 1200, width_mm: 800, qty_required: 4, qty_assigned: 4, qty_planned: 4, qty_cut: 0, qty_broken: 0 }],
			optimization_remnants: [],
			...docOverrides,
		},
		is_new: () => false,
		is_dirty: () => false,
		reload_doc: () => {},
		refresh_field: () => {},
		add_custom_button: (label, fn, group) => buttons.push({ label, fn, group }),
		remove_custom_button: (label, group) => removed.push({ label, group }),
		set_df_property: (f, p, v) => readOnlyCalls.push({ f, p, v }),
	});

	return { sandbox, makeFrm, buttons, readOnlyCalls, calls, msgprints, getLastDialog: () => lastDialog };
}

test("Execution buttons respect status and role permissions", () => {
	const op = makeSandbox({ roles: ["Glass Cutting Operator"] });
	const frm1 = op.makeFrm({ execution_status: "Not Started" });
	op.sandbox.window.glass_factory.cutting_execution.render(frm1);
	assert.deepEqual(op.buttons.map((b) => b.label), ["Initialize Actual Execution"]);

	op.buttons.length = 0;
	const frm2 = op.makeFrm({ execution_status: "Confirmed" });
	op.sandbox.window.glass_factory.cutting_execution.render(frm2);
	assert.deepEqual(op.buttons.map((b) => b.label), ["Review Execution Summary"]);
	// Confirmed locks actual_remnants and piece_sheet_allocations read-only
	assert.ok(op.readOnlyCalls.some((c) => c.f === "actual_remnants" && c.p === "read_only" && c.v === 1));

	// Planner CAN see Reopen Execution on Confirmed unposted draft
	const planner = makeSandbox({ roles: ["Glass Production Planner"] });
	const frm3 = planner.makeFrm({ execution_status: "Confirmed" });
	planner.sandbox.window.glass_factory.cutting_execution.render(frm3);
	assert.ok(planner.buttons.some((b) => b.label === "Reopen Execution"));
});

test("buildSummaryHtml renders Scenario B alert, pieces, remnants, and zero cost keys", () => {
	const ctx = makeSandbox();
	const html = ctx.sandbox.window.glass_factory.cutting_execution.buildSummaryHtml({
		ok: true,
		blocking_errors: [],
		warnings: [],
		total_planned_qty: 4,
		total_actual_cut_qty: 0,
		total_broken_qty: 4,
		total_remaining_qty: 4,
		total_unaccounted_qty: 0,
		total_raw_area_m2: 8.325801,
		total_actual_cut_area_m2: 0,
		total_actual_remnant_area_m2: 0,
		total_broken_area_m2: 3.84,
		total_kerf_trim_waste_m2: 0.142601,
		total_lost_remnant_area_m2: 4.3432,
		total_irrecoverable_waste_m2: 8.325801,
		total_loss_scenario: "total_material_loss",
		equation_balanced: true,
		pieces: [{ piece_row_ref: "P1", length_mm: 1200, width_mm: 800, qty_planned: 4, qty_cut: 0, qty_broken: 4, qty_remaining: 4, broken_reason: "Dropped" }],
		remnants: [{ source_sheet_ref: "SHEET-001", planned_length_mm: 2403, planned_width_mm: 975, recovery_status: "Damaged / Lost", variance_reason: "Destroyed" }],
	});
	assert.match(html, /Scenario B/);
	assert.match(html, /Damaged \/ Lost/);
	assert.match(html, /Dropped/);
	assert.doesNotMatch(html, /valuation_rate|profit|cost_amount|basic_rate/i);
});

test("Initialize dialog defaults use_planned_as_actual to unchecked (0)", () => {
	const ctx = makeSandbox();
	const frm = ctx.makeFrm({ execution_status: "Not Started" });
	ctx.sandbox.window.glass_factory.cutting_execution.openInitializeDialog(frm);
	const dlg = ctx.getLastDialog();
	assert.ok(dlg);
	assert.equal(dlg.get_value("use_planned_as_actual"), 0);
});

test("refreshLocalExecutionTotals preserves explicit zero and computes remaining/unaccounted", () => {
	const ctx = makeSandbox();
	const frm = ctx.makeFrm({
		pieces: [{ qty_required: 20, qty_assigned: 20, qty_planned: 20, qty_cut: 0, qty_broken: 2 }],
	});
	ctx.sandbox.window.glass_factory.cutting_execution.refreshLocalExecutionTotals(frm);
	assert.equal(frm.doc.pieces[0].qty_remaining, 20);
	assert.equal(frm.doc.pieces[0].qty_unaccounted, 18);
	assert.equal(frm.doc.total_actual_cut_qty, 0);
	assert.equal(frm.doc.total_broken_qty, 2);
});

test("confirm dialog awaits reload_doc before hiding and blocks duplicate clicks", async () => {
	const ctx = makeSandbox({ roles: ["Glass Cutting Operator"] });
	let resolveReload;
	const events = [];
	const reloadPromise = new Promise((res) => {
		resolveReload = () => {
			events.push("reloaded");
			res();
		};
	});
	const frm = ctx.makeFrm({ execution_status: "In Progress" });
	frm.reload_doc = () => {
		events.push("reload_start");
		return reloadPromise;
	};
	let confirmCallCount = 0;
	let confirmCallback = null;
	ctx.sandbox.frappe.call = (opts) => {
		if (opts.method.endsWith(".get_execution_summary")) {
			opts.callback({
				message: {
					ok: true,
					modified: "2026-12-29 15:05:00.123456",
					execution_status: "In Progress",
					pieces: [],
					remnants: [],
					blocking_errors: [],
					warnings: [],
				},
			});
		} else if (opts.method.endsWith(".confirm_cutting_execution")) {
			confirmCallCount += 1;
			assert.equal(opts.args.expected_modified, "2026-12-29 15:05:00.123456");
			confirmCallback = opts.callback;
		}
	};
	ctx.sandbox.window.glass_factory.cutting_execution.openConfirmDialog(frm);
	const dlg = ctx.getLastDialog();
	const origHide = dlg.hide;
	dlg.hide = () => {
		events.push("hidden");
		origHide.call(dlg);
	};
	dlg.values.confirm_check = 1;
	dlg.opts.primary_action(dlg.values);
	// Second rapid click while in-flight must be ignored
	dlg.opts.primary_action(dlg.values);
	assert.equal(confirmCallCount, 1);
	assert.equal(dlg.primaryDisabled, true);

	confirmCallback({ message: { ok: true, message: "Confirmed" } });
	assert.equal(events.includes("hidden"), false);
	resolveReload();
	await new Promise((r) => setTimeout(r, 20));
	assert.deepEqual(events, ["reload_start", "reloaded", "hidden"]);
});

test("confirm dialog preserves dirty form edits instead of calling reload_doc", async () => {
	const ctx = makeSandbox({ roles: ["Glass Cutting Operator"] });
	let reloaded = 0;
	const alerts = [];
	ctx.sandbox.frappe.show_alert = (a) => alerts.push(a);
	const frm = ctx.makeFrm({ execution_status: "In Progress" });
	frm.reload_doc = () => { reloaded += 1; };
	ctx.sandbox.frappe.call = (opts) => {
		if (opts.method.endsWith(".get_execution_summary")) {
			opts.callback({
				message: { ok: true, modified: "2026-12-29 15:05:00", pieces: [], remnants: [], blocking_errors: [], warnings: [] },
			});
		} else if (opts.method.endsWith(".confirm_cutting_execution")) {
			// User edited an unrelated field while dialog was open
			frm.is_dirty = () => true;
			opts.callback({ message: { ok: true, message: "Confirmed" } });
		}
	};
	ctx.sandbox.window.glass_factory.cutting_execution.openConfirmDialog(frm);
	const dlg = ctx.getLastDialog();
	dlg.values.confirm_check = 1;
	dlg.opts.primary_action(dlg.values);
	await new Promise((r) => setTimeout(r, 10));
	assert.equal(reloaded, 0);
	assert.equal(dlg.hidden, true);
	assert.equal(alerts.length, 1);
	assert.match(alerts[0].message, /preserved/i);
});

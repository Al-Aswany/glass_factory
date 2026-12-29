import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const OPT_JS_PATH = path.resolve(__dirname, "../../../public/js/gf_cutting_optimization.js");
const OPT_JS_SRC = fs.readFileSync(OPT_JS_PATH, "utf8");

function makeSandbox({ dirty = false, isNew = false, docstatus = 0, statusResp = null } = {}) {
	const buttons = [];
	const alerts = [];
	const msgprints = [];
	const calls = [];
	const realtimeHandlers = {};

	const frm = {
		doc: { name: "GF-CUT-2026-00001", docstatus, modified: "2026-12-28 10:00:00", source_sheets: [] },
		is_new: () => isNew,
		is_dirty: () => dirty,
		reload_doc: () => {
			frm.reloaded = (frm.reloaded || 0) + 1;
		},
		add_custom_button: (label, fn, group) => buttons.push({ label, fn, group }),
	};

	const sandbox = {
		window: { glass_factory: {} },
		__: (s, args) => (args ? s.replace(/\{0\}/g, args[0]) : s),
		frappe: {
			realtime: {
				on: (ev, fn) => {
					realtimeHandlers[ev] = fn;
				},
			},
			call: (opts) => {
				calls.push(opts);
				if (opts.method.endsWith(".get_optimization_status") && opts.callback && statusResp) {
					opts.callback({ message: statusResp });
				}
			},
			show_alert: (a) => alerts.push(a),
			msgprint: (m) => msgprints.push(m),
			confirm: (_html, yes) => yes(),
			set_route: () => {},
			route_options: {},
			ui: { Dialog: function () {} },
		},
		setInterval: () => 1,
		clearInterval: () => {},
		console,
	};
	sandbox.window.frappe = sandbox.frappe;
	vm.createContext(sandbox);
	vm.runInContext(OPT_JS_SRC, sandbox);
	return { sandbox, frm, buttons, alerts, msgprints, calls, realtimeHandlers };
}

test("hides optimization buttons on new or submitted Cutting Jobs", () => {
	const s1 = makeSandbox({ isNew: true });
	s1.sandbox.window.glass_factory.cutting_optimization.render(s1.frm);
	assert.equal(s1.calls.length, 0);

	const s2 = makeSandbox({ docstatus: 1 });
	s2.sandbox.window.glass_factory.cutting_optimization.render(s2.frm);
	assert.equal(s2.calls.length, 0);
});

test("shows only permitted actions for planner vs operator", () => {
	const planner = makeSandbox({
		statusResp: {
			can_manage: true,
			enable_builtin_optimization: 1,
			active_plan: "GF-CPLAN-1",
			applied_plan: null,
			plan_status: "Candidate",
			current_run: null,
			plans: [{ name: "GF-CPLAN-1", plan_status: "Candidate", shop_floor_ready: 1, revision_number: 1 }],
		},
	});
	planner.sandbox.window.glass_factory.cutting_optimization.render(planner.frm);
	const pLabels = planner.buttons.map((b) => b.label);
	assert.ok(pLabels.includes("Select Sources"));
	assert.ok(pLabels.includes("Approve Plan"));
	assert.ok(pLabels.includes("Preview Draft Cut Maps"));
	assert.ok(pLabels.includes("Clear Plan"));

	const operator = makeSandbox({
		statusResp: {
			can_manage: false,
			enable_builtin_optimization: 1,
			active_plan: "GF-CPLAN-1",
			applied_plan: "GF-CPLAN-1",
			plan_status: "Applied",
			current_run: null,
			plans: [{ name: "GF-CPLAN-1", plan_status: "Applied", shop_floor_ready: 1, revision_number: 1 }],
		},
	});
	operator.sandbox.window.glass_factory.cutting_optimization.render(operator.frm);
	const oLabels = operator.buttons.map((b) => b.label);
	assert.ok(!oLabels.includes("Select Sources"));
	assert.ok(!oLabels.includes("Approve Plan"));
	assert.ok(!oLabels.includes("Clear Plan"));
	assert.ok(oLabels.includes("Print Cut Maps"));
	assert.ok(oLabels.includes("Print Piece Labels"));
});

test("realtime completion preserves unsaved local edits instead of reloading", () => {
	const ctx = makeSandbox({ dirty: true });
	ctx.sandbox.window.glass_factory.cutting_optimization.render(ctx.frm);
	const handler = ctx.realtimeHandlers["glass_cutting_optimization_progress"];
	assert.equal(typeof handler, "function");
	handler({ cutting_job: "GF-CUT-2026-00001", run: "GF-OPTRUN-1", run_status: "Completed" });
	assert.equal(ctx.frm.reloaded || 0, 0);
	assert.equal(ctx.alerts.length, 1);
	assert.match(ctx.alerts[0].message, /preserved/i);
});

test("dirty form blocks Approve Plan with save prompt", () => {
	const ctx = makeSandbox({
		dirty: true,
		statusResp: {
			can_manage: true,
			enable_builtin_optimization: 1,
			active_plan: "GF-CPLAN-1",
			applied_plan: null,
			plan_status: "Candidate",
			current_run: null,
			plans: [{ name: "GF-CPLAN-1", plan_status: "Candidate", shop_floor_ready: 1, revision_number: 1 }],
		},
	});
	ctx.sandbox.window.glass_factory.cutting_optimization.render(ctx.frm);
	const approveBtn = ctx.buttons.find((b) => b.label === "Approve Plan");
	approveBtn.fn();
	assert.equal(ctx.msgprints.length, 1);
	assert.equal(ctx.msgprints[0].title, "Save Required");
});

test("live settings toggle on refresh hides/shows run actions and removes stale buttons", () => {
	let currentResp = {
		can_manage: true,
		enable_builtin_optimization: 1,
		active_plan: null,
		applied_plan: null,
		plan_status: "None",
		current_run: null,
		plans: [],
	};
	const removed = [];
	const buttons = [];
	const frm = {
		doc: { name: "GF-CUT-2026-00006", docstatus: 0, modified: "2026-12-28 10:00:00", source_sheets: [] },
		is_new: () => false,
		is_dirty: () => false,
		reload_doc: () => {},
		add_custom_button: (label, fn, group) => buttons.push({ label, fn, group }),
		remove_custom_button: (label, group) => {
			removed.push({ label, group });
			const idx = buttons.findIndex((b) => b.label === label && b.group === group);
			if (idx >= 0) buttons.splice(idx, 1);
		},
	};
	const sandbox = {
		window: { glass_factory: {} },
		__: (s, args) => (args ? s.replace(/\{0\}/g, args[0]) : s),
		frappe: {
			realtime: { on: () => {} },
			call: (opts) => {
				if (opts.method.endsWith(".get_optimization_status") && opts.callback) {
					opts.callback({ message: currentResp });
				}
			},
			show_alert: () => {},
			msgprint: () => {},
			confirm: () => {},
			set_route: () => {},
			route_options: {},
			ui: { Dialog: function () {} },
		},
		setInterval: () => 1,
		clearInterval: () => {},
		console,
	};
	sandbox.window.frappe = sandbox.frappe;
	vm.createContext(sandbox);
	vm.runInContext(OPT_JS_SRC, sandbox);

	sandbox.window.glass_factory.cutting_optimization.render(frm);
	assert.ok(buttons.some((b) => b.label === "Select Sources"));
	assert.ok(buttons.some((b) => b.label === "Run Optimization"));

	// Disable built-in optimization live without page reload, keep an existing plan
	currentResp = {
		can_manage: true,
		enable_builtin_optimization: 0,
		active_plan: "GF-CPLAN-1",
		applied_plan: null,
		plan_status: "Candidate",
		current_run: null,
		plans: [{ name: "GF-CPLAN-1", plan_status: "Candidate", shop_floor_ready: 1, revision_number: 1 }],
	};
	sandbox.window.glass_factory.cutting_optimization.render(frm);
	assert.ok(!buttons.some((b) => b.label === "Select Sources"));
	assert.ok(!buttons.some((b) => b.label === "Run Optimization"));
	assert.ok(!buttons.some((b) => b.label === "Re-optimize"));
	assert.ok(buttons.some((b) => b.label === "View Layout"));
	assert.ok(buttons.some((b) => b.label === "Clear Plan"));
	assert.ok(removed.some((r) => r.label === "Select Sources"));
});

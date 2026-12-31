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

test("buildApplyPreviewHtml renders reconciliation summary, table, and replacement warning", () => {
	const ctx = makeSandbox();
	const html = ctx.sandbox.window.glass_factory.cutting_optimization.buildApplyPreviewHtml(
		{
			can_apply_directly: false,
			can_apply_with_reconciliation: true,
			requires_confirmation: true,
			blockers: [],
			warnings: ["Manual row will be replaced."],
			summary: {
				required_sources: 1,
				existing_sources: 2,
				exact_matches: 1,
				new_sources: 0,
				sources_requiring_replacement: 1,
				unresolved_conflicts: 0,
			},
			reconciliation_rows: [
				{
					existing_row: "SRC-001",
					item_code: "GLS-CLEAR-8MM-3201X2601",
					batch_no: "Glass-8mm00001",
					dimensions_mm: "3201 × 2601 mm",
					qty: 1,
					planned_sheet: "SHEET-001",
					proposed_action: "adopt_manual",
					proposed_action_label: "Adopt matching manual source",
					reason: "Exact match.",
				},
				{
					existing_row: "SRC-002",
					item_code: "GLS-CLEAR-8MM-3201X2601",
					batch_no: "Glass-8mm00002",
					dimensions_mm: "3201 × 2601 mm",
					qty: 1,
					planned_sheet: "",
					proposed_action: "replace_manual",
					proposed_action_label: "Explicitly replace eligible manual source",
					is_replacement: true,
					reason: "Extra manual row.",
				},
			],
		},
		"GF-CPLAN-2026-00001"
	);
	assert.match(html, /GF-CPLAN-2026-00001/);
	assert.match(html, /Exact Matches/);
	assert.match(html, /Adopt matching manual source/);
	assert.match(html, /Replacement Notice/);
	assert.match(html, /SRC-001/);
	assert.match(html, /SRC-002/);
});

test("buildReconciliationPayload includes only confirmed rows and fingerprints", () => {
	const ctx = makeSandbox();
	const payload = ctx.sandbox.window.glass_factory.cutting_optimization.buildReconciliationPayload(
		{
			revision_number: 2,
			plan_digest: "abc123",
			doc_modified: "2026-12-29 12:00:00",
			source_sheets_fingerprint: "srcfp",
			preview_fingerprint: "prevfp",
			reconciliation_rows: [
				{ existing_row: "SRC-001", planned_sheet: "SHEET-001", proposed_action: "adopt_manual", requires_confirmation: true },
				{ existing_row: "—", planned_sheet: "SHEET-002", proposed_action: "add_new", requires_confirmation: false },
			],
		},
		ctx.frm,
		"GF-CPLAN-2026-00002"
	);
	assert.equal(payload.cutting_job, "GF-CUT-2026-00001");
	assert.equal(payload.plan_name, "GF-CPLAN-2026-00002");
	assert.equal(payload.revision_number, 2);
	assert.equal(payload.plan_digest, "abc123");
	assert.equal(payload.source_sheets_fingerprint, "srcfp");
	assert.equal(payload.preview_fingerprint, "prevfp");
	assert.equal(payload.confirmed_actions.length, 1);
	assert.equal(payload.confirmed_actions[0].existing_row, "SRC-001");
});

test("openApplyPreview disables Apply until confirmation checkbox checked", () => {
	let dialogOpts = null;
	let primaryDisabled = false;
	const applyCalls = [];
	const previewResp = {
		can_apply_directly: false,
		can_apply_with_reconciliation: true,
		requires_confirmation: true,
		revision_number: 1,
		plan_digest: "dig",
		doc_modified: "2026-12-29 12:00:00",
		source_sheets_fingerprint: "sfp",
		preview_fingerprint: "pfp",
		summary: { required_sources: 1, existing_sources: 1, exact_matches: 1, new_sources: 0, sources_requiring_replacement: 0, unresolved_conflicts: 0 },
		reconciliation_rows: [
			{ existing_row: "SRC-001", planned_sheet: "SHEET-001", proposed_action: "adopt_manual", requires_confirmation: true },
		],
	};
	let checkboxVal = 0;
	let changeHandler = null;
	const frm = {
		doc: { name: "GF-CUT-2026-00006", docstatus: 0, modified: "2026-12-29 12:00:00" },
		is_new: () => false,
		is_dirty: () => false,
		reload_doc: () => {},
	};
	const sandbox = {
		window: { glass_factory: {} },
		__: (s, args) => (args ? s.replace(/\{0\}/g, args[0]) : s),
		frappe: {
			realtime: { on: () => {} },
			call: (opts) => {
				if (opts.method.endsWith(".preview_apply_cutting_plan")) {
					opts.callback({ message: previewResp });
				} else if (opts.method.endsWith(".apply_cutting_plan")) {
					applyCalls.push(opts.args);
					opts.callback({ message: { ok: true, message: "Applied" } });
				}
			},
			show_alert: () => {},
			msgprint: () => {},
			ui: {
				Dialog: function (opts) {
					dialogOpts = opts;
					this.fields_dict = {
						html: { $wrapper: { html: () => {} } },
						confirm_reconciliation: { $input: { on: (_ev, fn) => { changeHandler = fn; } } },
					};
					this.get_value = () => checkboxVal;
					this.get_primary_btn = () => ({ prop: (_k, v) => { primaryDisabled = Boolean(v); } });
					this.show = () => {};
					this.hide = () => {};
				},
			},
		},
		console,
	};
	sandbox.window.frappe = sandbox.frappe;
	vm.createContext(sandbox);
	vm.runInContext(OPT_JS_SRC, sandbox);

	sandbox.window.glass_factory.cutting_optimization.openApplyPreview(frm, "GF-CPLAN-2026-00001");
	assert.equal(primaryDisabled, true);
	// Calling primary_action while unchecked must NOT submit!
	dialogOpts.primary_action();
	assert.equal(applyCalls.length, 0);

	// Check box -> enables Apply and sends structured reconciliation payload
	checkboxVal = 1;
	changeHandler();
	assert.equal(primaryDisabled, false);
	dialogOpts.primary_action();
	assert.equal(applyCalls.length, 1);
	assert.equal(applyCalls[0].reconcile_manual_sources, 1);
	assert.ok(applyCalls[0].reconciliation.includes("SHEET-001"));
});

test("openClearDialog awaits reload_doc on both standard confirm and reset_execution branches", async () => {
	for (const needsReset of [false, true]) {
		const events = [];
		let dlgOpts = null;
		let resolveReload;
		const reloadPromise = new Promise((res) => {
			resolveReload = () => {
				events.push("reloaded");
				res();
			};
		});
		const frm = {
			doc: { name: "GF-CUT-2026-00007", docstatus: 0, modified: "2026-12-29 19:00:00" },
			is_new: () => false,
			is_dirty: () => false,
			reload_doc: () => {
				events.push("reload_start");
				return reloadPromise;
			},
		};
		const clearResp = { ok: true, message: "Cleared" };
		const previewResp = {
			can_clear: true,
			rows_to_remove: [],
			rows_to_restore: [],
			rows_preserved: [],
			conflicts: needsReset ? ["Execution reset confirmation required (In Progress)."] : [],
		};
		let clearCb = null;
		const sandbox = {
			window: { glass_factory: {} },
			__: (s, args) => (args ? s.replace(/\{0\}/g, args[0]) : s),
			frappe: {
				realtime: { on: () => {} },
				call: (opts) => {
					if (opts.method.endsWith(".preview_clear_cutting_plan")) {
						opts.callback({ message: previewResp });
					} else if (opts.method.endsWith(".clear_cutting_plan")) {
						clearCb = opts.callback;
					}
				},
				show_alert: () => events.push("alerted"),
				msgprint: () => {},
				confirm: (_html, yes) => yes(),
				ui: {
					Dialog: function (opts) {
						dlgOpts = opts;
						this.fields_dict = { html: { $wrapper: { html: () => {} } } };
						this.show = () => {};
						this.hide = () => events.push("hidden");
					},
				},
			},
			console,
		};
		sandbox.window.frappe = sandbox.frappe;
		vm.createContext(sandbox);
		vm.runInContext(OPT_JS_SRC, sandbox);

		sandbox.window.glass_factory.cutting_optimization.openClearDialog(frm);
		if (needsReset) {
			dlgOpts.primary_action({ confirm_reset: 1 });
		}
		assert.equal(typeof clearCb, "function");
		clearCb({ message: clearResp });
		assert.equal(events.includes("alerted"), false);
		resolveReload();
		await new Promise((r) => setTimeout(r, 20));
		assert.equal(events[0], "reload_start");
		assert.equal(events[1], "reloaded");
		assert.ok(events.includes("alerted"));
		if (needsReset) assert.ok(events.includes("hidden"));
	}
});

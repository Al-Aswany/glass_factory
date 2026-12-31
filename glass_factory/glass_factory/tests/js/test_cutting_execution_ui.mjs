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

// ---------------------------------------------------------------------------
// OPT-2.5.2 Frappe v16 Grid/GridRowForm/ControlSmallText regression harness
// Models exact Frappe v16 behaviors that caused OPT251-LIVE-003:
// - in_grid() disables ControlData's debounced `input` listener
// - `change` only updates locals asynchronously via run_serially
// - `frm.refresh_field("pieces")` triggers layout.refresh(doc), wiping DOM text
// - `close_grid_form()` calls `hide_form()` WITHOUT calling blur() first
// ---------------------------------------------------------------------------

function makeFakeElement(initialVal = "") {
	const handlers = new Map();
	let value = initialVal;
	let disabled = false;
	const el = {
		length: 1,
		val(v) {
			if (arguments.length === 0) return value;
			value = v === null || v === undefined ? "" : String(v);
			return el;
		},
		prop(k, v) {
			if (arguments.length === 1) return k === "disabled" ? disabled : false;
			if (k === "disabled") disabled = Boolean(v);
			return el;
		},
		on(events, selectorOrFn, maybeFn) {
			const fn = typeof selectorOrFn === "function" ? selectorOrFn : maybeFn;
			const selector = typeof selectorOrFn === "string" ? selectorOrFn : null;
			for (const ev of String(events).split(/\s+/).filter(Boolean)) {
				const list = handlers.get(ev) || [];
				list.push({ selector, fn });
				handlers.set(ev, list);
			}
			return el;
		},
		off(events) {
			for (const ev of String(events).split(/\s+/).filter(Boolean)) {
				if (ev.startsWith(".")) {
					const ns = ev;
					for (const [key, list] of handlers.entries()) {
						if (key.endsWith(ns)) handlers.delete(key);
					}
				} else {
					handlers.delete(ev);
				}
			}
			return el;
		},
		trigger(ev, payload = {}, selectorMatch = null) {
			for (const [key, list] of handlers.entries()) {
				const base = key.split(".")[0];
				if (base !== ev) continue;
				for (const h of [...list]) {
					if (!h.selector || h.selector.split(",").map((s) => s.trim()).includes(selectorMatch)) {
						h.fn(payload);
					}
				}
			}
			return el;
		},
		focus() {
			el._focused = true;
		},
	};
	return el;
}

function makeGridHarness({ docOverrides = {}, roles = ["Glass Cutting Operator"] } = {}) {
	const CUTTING_JOB_JS = fs.readFileSync(
		path.resolve(__dirname, "../../doctype/cutting_job/cutting_job.js"),
		"utf8"
	);
	const STOCK_ENTRY_JS = fs.readFileSync(
		path.resolve(__dirname, "../../../public/js/stock_entry_glass.js"),
		"utf8"
	);

	const registered = {};
	const locals = {};
	const refreshFieldCalls = [];
	const thrown = [];
	const calls = [];
	let lastDialog = null;

	function FakeDialog(opts) {
		this.opts = opts;
		this.values = {};
		this.fields_dict = {};
		(opts.fields || []).forEach((f) => {
			this.values[f.fieldname] = f.default ?? "";
			this.fields_dict[f.fieldname] = {
				$wrapper: { html: (h) => { this.fields_dict[f.fieldname]._html = h; } },
				$input: makeFakeElement(""),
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
		window: { glass_factory: {}, locals },
		locals,
		__: (s, args) => (args ? s.replace(/\{(\d+)\}/g, (_m, i) => String(args[i] ?? "")) : s),
		flt: (v, p) => {
			const n = Number(v || 0);
			if (!Number.isFinite(n)) return 0;
			return p !== undefined ? Number(n.toFixed(p)) : n;
		},
		cint: (v) => parseInt(v || 0, 10) || 0,
		frappe: {
			user_roles: roles,
			session: { user: "op@example.com" },
			model: {
				can_cancel: () => true,
				set_value: (cdt, cdn, fn, val) => {
					if (locals[cdt] && locals[cdt][cdn]) {
						locals[cdt][cdn][fn] = val;
					}
					return Promise.resolve();
				},
			},
			ui: {
				Dialog: FakeDialog,
				form: {
					on: (dt, handlers) => {
						registered[dt] = { ...(registered[dt] || {}), ...handlers };
					},
				},
			},
			call: (opts) => {
				calls.push(opts);
				return Promise.resolve({ message: {} });
			},
			show_alert: () => {},
			msgprint: () => {},
			throw: (msg) => {
				thrown.push(msg);
				const e = new Error(msg);
				e.isFrappeThrow = true;
				throw e;
			},
		},
		console,
	};
	sandbox.window.frappe = sandbox.frappe;
	vm.createContext(sandbox);
	vm.runInContext(EXEC_JS_SRC, sandbox);
	vm.runInContext(CUTTING_JOB_JS, sandbox);
	vm.runInContext(STOCK_ENTRY_JS, sandbox);

	const pieces = docOverrides.pieces || [
		{ name: "P1", idx: 1, length_mm: 1200, width_mm: 800, qty_required: 4, qty_assigned: 4, qty_planned: 4, qty_cut: 4, qty_broken: 0, broken_reason: "", execution_notes: "" },
		{ name: "P2", idx: 2, length_mm: 1000, width_mm: 600, qty_required: 2, qty_assigned: 2, qty_planned: 2, qty_cut: 2, qty_broken: 0, broken_reason: "", execution_notes: "" },
	];
	const actual_remnants = docOverrides.actual_remnants || [
		{ name: "R1", idx: 1, source_sheet_ref: "SHEET-001", planned_remnant_ref: "S1:REM-1", recovery_status: "Recovered", planned_length_mm: 1575, planned_width_mm: 2403, planned_qty: 1, planned_area_m2: 3.784725, length_mm: 1575, width_mm: 2403, qty: 1, area_m2: 3.784725, variance_reason: "", notes: "" },
	];
	locals["Cutting Job Piece"] = {};
	locals["Cutting Job Actual Remnant"] = {};
	pieces.forEach((p) => { locals["Cutting Job Piece"][p.name] = p; });
	actual_remnants.forEach((r) => { locals["Cutting Job Actual Remnant"][r.name] = r; });

	function makeGrid(tableField, cdt, rows, textFields) {
		const grid_rows = [];
		const grid_rows_by_docname = {};
		rows.forEach((row) => {
			const formFieldsDict = {};
			textFields.forEach((fn) => {
				formFieldsDict[fn] = {
					df: { fieldname: fn, reqd: 0 },
					value: row[fn] ?? "",
					last_value: row[fn] ?? "",
					$input: makeFakeElement(row[fn] ?? ""),
					set_required() { this._requiredRendered = Boolean(this.df.reqd); },
					set_focus() { this.$input.focus(); },
					refresh() {
						// Exact Frappe BaseInput.refresh_input(): resets DOM from locals!
						this.$input.val(locals[cdt][row.name][fn] ?? "");
					},
				};
			});
			const gr = {
				doc: row,
				grid_form: {
					wrapper: makeFakeElement(""),
					fields_dict: formFieldsDict,
					layout: {
						refresh() {
							Object.values(formFieldsDict).forEach((ctrl) => ctrl.refresh());
						},
					},
				},
				on_grid_fields_dict: {},
				_refreshedFields: [],
				refresh_field(fn) {
					this._refreshedFields.push(fn);
					if (formFieldsDict[fn]) formFieldsDict[fn].refresh();
				},
				toggle_reqd(fn, reqd) {
					if (formFieldsDict[fn]) {
						formFieldsDict[fn].df.reqd = reqd ? 1 : 0;
						// Simulate Frappe calling field.refresh() on toggle_reqd
						formFieldsDict[fn].refresh();
					}
				},
				show_form() {
					this._open = true;
					this.grid_form.layout.refresh();
					registered[cdt]?.form_render?.(frm, cdt, row.name);
				},
				hide_form() {
					// Exact Frappe close_grid_form()/hide_form(): refreshes from locals WITHOUT blur()!
					this.grid_form.layout.refresh();
					this._open = false;
				},
			};
			grid_rows.push(gr);
			grid_rows_by_docname[row.name] = gr;
		});
		return {
			grid_rows,
			grid_rows_by_docname,
			refresh() {
				grid_rows.forEach((gr) => gr.grid_form.layout.refresh());
			},
		};
	}

	const piecesGrid = makeGrid("pieces", "Cutting Job Piece", pieces, ["broken_reason", "execution_notes"]);
	const remGrid = makeGrid("actual_remnants", "Cutting Job Actual Remnant", actual_remnants, ["variance_reason", "notes"]);
	const frmWrapper = makeFakeElement("");
	let dirty = false;

	const frm = {
		doctype: "Cutting Job",
		doc: {
			name: "GF-CUT-2026-00099",
			doctype: "Cutting Job",
			docstatus: 0,
			execution_status: "In Progress",
			pieces,
			actual_remnants,
			source_sheets: [{ item_code: "GLS-CLEAR-8MM-3201X2601", qty_consumed: 1 }],
			...docOverrides,
		},
		$wrapper: frmWrapper,
		fields_dict: {
			pieces: { grid: piecesGrid },
			actual_remnants: { grid: remGrid },
		},
		is_new: () => false,
		is_dirty: () => dirty,
		dirty: () => { dirty = true; },
		set_df_property: () => {},
		add_custom_button: () => {},
		remove_custom_button: () => {},
		refresh_field: (fname) => {
			refreshFieldCalls.push(fname);
			// Exact Frappe behavior: refreshing table field calls grid.refresh() -> wipes uncommitted inputs!
			if (fname === "pieces") piecesGrid.refresh();
			if (fname === "actual_remnants") remGrid.refresh();
		},
	};

	const api = sandbox.window.glass_factory.cutting_execution;
	api.bindFormPersistenceGuards(frm);

	return { sandbox, api, frm, locals, registered, piecesGrid, remGrid, refreshFieldCalls, thrown, calls, getLastDialog: () => lastDialog };
}

test("OPT251-LIVE-003: Broken Reason survives typing, qty recalc, collapse, reopen, and Save without change/blur", () => {
	const h = makeGridHarness();
	const p1Row = h.piecesGrid.grid_rows_by_docname.P1;
	p1Row.show_form();
	assert.equal(h.frm.is_dirty(), false, "untouched form stays clean");

	// Operator changes qty_cut 4->3 and qty_broken 0->1
	p1Row.doc.qty_cut = 3;
	p1Row.doc.qty_broken = 1;
	h.registered["Cutting Job Piece"].qty_cut(h.frm, "Cutting Job Piece", "P1");
	h.registered["Cutting Job Piece"].qty_broken(h.frm, "Cutting Job Piece", "P1");
	// Must NEVER call frm.refresh_field("pieces")!
	assert.equal(h.refreshFieldCalls.includes("pieces"), false);
	assert.equal(p1Row.grid_form.fields_dict.broken_reason.df.reqd, 1);

	// Operator types reason into textarea (no change/blur event yet — Frappe in_grid suppresses input!)
	const reasonInput = p1Row.grid_form.fields_dict.broken_reason.$input;
	reasonInput.val("Corner chipped while lifting from table");
	reasonInput.trigger("input");
	assert.equal(h.locals["Cutting Job Piece"].P1.broken_reason, "Corner chipped while lifting from table");
	assert.equal(h.frm.is_dirty(), true);

	// Also edit execution_notes and replace broken_reason text
	const notesInput = p1Row.grid_form.fields_dict.execution_notes.$input;
	notesInput.val("Quarantined fragment");
	notesInput.trigger("input");
	reasonInput.val("Edge crack during breakout");
	reasonInput.trigger("input");

	// Trigger qty recalculation while textarea is still edited -> reason MUST survive!
	h.registered["Cutting Job Piece"].qty_broken(h.frm, "Cutting Job Piece", "P1");
	assert.equal(reasonInput.val(), "Edge crack during breakout");
	assert.equal(notesInput.val(), "Quarantined fragment");

	// Collapse via header mousedown + hide_form(), then reopen row
	p1Row.grid_form.wrapper.trigger("mousedown", {}, ".grid-collapse-row");
	p1Row.hide_form();
	p1Row.show_form();
	assert.equal(p1Row.grid_form.fields_dict.broken_reason.$input.val(), "Edge crack during breakout");
	assert.equal(p1Row.grid_form.fields_dict.execution_notes.$input.val(), "Quarantined fragment");

	// Direct first-click Save while textarea is focused (no blur fired!)
	reasonInput.val("Final edited breakage explanation");
	h.frm.$wrapper.trigger("mousedown", {}, ".primary-action");
	p1Row.hide_form();
	assert.equal(h.frm.doc.pieces[0].broken_reason, "Final edited breakage explanation");
	assert.equal(h.api.validateExecutionReasonsBeforeSave(h.frm), true);
});

test("OPT251-LIVE-003: switching rows preserves distinct reasons and missing reason focuses offending row", () => {
	const h = makeGridHarness();
	const p1 = h.piecesGrid.grid_rows_by_docname.P1;
	const p2 = h.piecesGrid.grid_rows_by_docname.P2;

	p1.show_form();
	p1.doc.qty_cut = 3;
	p1.doc.qty_broken = 1;
	p1.grid_form.fields_dict.broken_reason.$input.val("Row 1 crack").trigger("input");
	p1.hide_form();

	p2.show_form();
	p2.doc.qty_cut = 1;
	p2.doc.qty_broken = 1;
	p2.grid_form.fields_dict.broken_reason.$input.val("Row 2 chip").trigger("input");
	p2.hide_form();

	assert.equal(h.frm.doc.pieces[0].broken_reason, "Row 1 crack");
	assert.equal(h.frm.doc.pieces[1].broken_reason, "Row 2 chip");

	// Clearing row 2 reason triggers validation error naming row 2 and reopens/focuses it
	p2.show_form();
	p2.grid_form.fields_dict.broken_reason.$input.val("").trigger("input");
	assert.throws(() => h.api.validateExecutionReasonsBeforeSave(h.frm), /Piece row 2: breakage reason is required/);
	assert.equal(p2.grid_form.fields_dict.broken_reason.$input._focused, true);
});

test("OPT251-LIVE-003: remnant resize and Damaged/Lost status preserve variance_reason and notes", () => {
	const h = makeGridHarness();
	const r1 = h.remGrid.grid_rows_by_docname.R1;
	r1.show_form();
	r1.grid_form.fields_dict.variance_reason.$input.val("Trimmed 203mm damaged edge").trigger("input");
	r1.grid_form.fields_dict.notes.$input.val("Stored on rack B2").trigger("input");

	// Resize remnant -> variance_reason and notes preserved
	r1.doc.width_mm = 2200;
	h.registered["Cutting Job Actual Remnant"].width_mm(h.frm, "Cutting Job Actual Remnant", "R1");
	assert.equal(r1.grid_form.fields_dict.variance_reason.$input.val(), "Trimmed 203mm damaged edge");
	assert.equal(r1.grid_form.fields_dict.notes.$input.val(), "Stored on rack B2");

	// Change status to Damaged / Lost -> mandatory enabled and text preserved
	r1.doc.recovery_status = "Damaged / Lost";
	h.registered["Cutting Job Actual Remnant"].recovery_status(h.frm, "Cutting Job Actual Remnant", "R1");
	assert.equal(r1.grid_form.fields_dict.variance_reason.df.reqd, 1);
	assert.equal(r1.grid_form.fields_dict.variance_reason.$input.val(), "Trimmed 203mm damaged edge");
	assert.equal(r1.grid_form.fields_dict.notes.$input.val(), "Stored on rack B2");
});

test("OPT-2.5.2: stale async get_execution_summary callback is ignored", () => {
	const ctx = makeSandbox();
	const frm = ctx.makeFrm({ execution_status: "In Progress" });
	const pending = [];
	ctx.sandbox.frappe.call = (opts) => pending.push(opts);
	ctx.sandbox.window.glass_factory.cutting_execution.openConfirmDialog(frm);
	ctx.sandbox.window.glass_factory.cutting_execution.openConfirmDialog(frm);
	// Out-of-order: second response arrives first, stale first response arrives last
	pending[1].callback({ message: { ok: true, modified: "NEW", pieces: [], remnants: [], blocking_errors: [], warnings: [] } });
	const dlgAfterSecond = ctx.getLastDialog();
	assert.ok(dlgAfterSecond);
	pending[0].callback({ message: { ok: true, modified: "STALE", pieces: [], remnants: [], blocking_errors: [], warnings: [] } });
	assert.equal(ctx.getLastDialog(), dlgAfterSecond);
});

test("OPT-2.5.2: cancellation ignore lists apply only to Glass repacks and cancel dialog blocks duplicates", () => {
	const h = makeGridHarness();
	const seHandler = h.registered["Stock Entry"].refresh;

	// Ordinary unrelated Stock Entry MUST NOT have ignore_doctypes_on_cancel_all altered
	const plainFrm = {
		doc: { name: "MAT-STE-PLAIN", docstatus: 1, gf_created_by_glass_factory: 0, gf_glass_stock_flow: "" },
		ignore_doctypes_on_cancel_all: ["Serial and Batch Bundle"],
		add_custom_button: () => {},
	};
	seHandler(plainFrm);
	assert.deepEqual(plainFrm.ignore_doctypes_on_cancel_all, ["Serial and Batch Bundle"]);

	// Glass Repack #2 excludes upstream docs
	const repack2Frm = {
		doc: { name: "MAT-STE-R2", docstatus: 1, gf_created_by_glass_factory: 1, gf_glass_stock_flow: "Cut WIP to Final" },
		ignore_doctypes_on_cancel_all: ["Serial and Batch Bundle"],
		add_custom_button: () => {},
	};
	seHandler(repack2Frm);
	assert.deepEqual([...repack2Frm.ignore_doctypes_on_cancel_all], [
		"Serial and Batch Bundle",
		"Glass Processing Job",
		"Cutting Job",
		"Sales Order",
	]);

	// Cancel-with-Reason blocks duplicate clicks while request is in flight
	h.api.openCancelWithReasonDialog(repack2Frm);
	const dlg = h.getLastDialog();
	assert.ok(dlg);
	const beforeCount = h.calls.length;
	dlg.values.reason = "Operator reversal";
	dlg.opts.primary_action(dlg.values);
	dlg.opts.primary_action(dlg.values);
	assert.equal(h.calls.length - beforeCount, 1);
	assert.equal(dlg.primaryDisabled, true);
});

// ---------------------------------------------------------------------------
// OPT-2.5.3 — A1.4 cancellation dialog recovery & OPT252-OBS-002 guard check
// ---------------------------------------------------------------------------

test("OPT-2.5.3 A1.4: cancel dialog recovers via always() when error() is skipped", () => {
	const ctx = makeSandbox({ roles: ["System Manager"] });
	const frm = ctx.makeFrm({ doctype: "Stock Entry", name: "MAT-STE-R1", docstatus: 1 });
	let capturedOpts = null;
	ctx.sandbox.frappe.call = (opts) => {
		capturedOpts = opts;
	};
	ctx.sandbox.window.glass_factory.cutting_execution.openCancelWithReasonDialog(frm);
	const dlg = ctx.getLastDialog();
	dlg.values.reason = "Deadlock retry test";
	dlg.opts.primary_action(dlg.values);
	assert.equal(dlg.primaryDisabled, true);

	// Simulate Frappe request.js returning early without calling error() (e.g. deadlock/401/403)
	assert.equal(typeof capturedOpts.always, "function");
	capturedOpts.always();
	assert.equal(dlg.primaryDisabled, false);

	// Retry MUST succeed without duplicate lock
	capturedOpts = null;
	dlg.opts.primary_action(dlg.values);
	assert.ok(capturedOpts);
	assert.equal(dlg.primaryDisabled, true);
});

test("OPT-2.5.3 A1.4: cancel dialog forces reload_doc even when frm.is_dirty() is true", async () => {
	const ctx = makeSandbox({ roles: ["System Manager"] });
	let reloaded = 0;
	const frm = ctx.makeFrm({ doctype: "Stock Entry", name: "MAT-STE-R1", docstatus: 1 });
	frm.is_dirty = () => true;
	frm.reload_doc = () => {
		reloaded += 1;
		return Promise.resolve();
	};
	ctx.sandbox.frappe.call = (opts) => {
		opts.callback({ message: { ok: true, message: "Cancelled." } });
	};
	ctx.sandbox.window.glass_factory.cutting_execution.openCancelWithReasonDialog(frm);
	const dlg = ctx.getLastDialog();
	dlg.values.reason = "Valid reversal";
	dlg.opts.primary_action(dlg.values);
	await new Promise((r) => setTimeout(r, 15));
	assert.equal(reloaded, 1);
	assert.equal(dlg.hidden, true);
});

test("OPT-2.5.3 A1.4: cancel dialog shows msgprint on non-ok response and allows retry", () => {
	const ctx = makeSandbox({ roles: ["System Manager"] });
	const frm = ctx.makeFrm({ doctype: "Stock Entry", name: "MAT-STE-R1", docstatus: 1 });
	let calls = 0;
	ctx.sandbox.frappe.call = (opts) => {
		calls += 1;
		opts.callback({ message: { ok: false, message: "Blocked by dependency." } });
	};
	ctx.sandbox.window.glass_factory.cutting_execution.openCancelWithReasonDialog(frm);
	const dlg = ctx.getLastDialog();
	dlg.values.reason = "Attempt 1";
	dlg.opts.primary_action(dlg.values);
	assert.equal(dlg.primaryDisabled, false);
	assert.equal(ctx.msgprints.length, 1);
	assert.match(ctx.msgprints[0].message, /Blocked by dependency/);
	assert.equal(dlg.hidden, undefined);

	// Retry is permitted
	dlg.opts.primary_action(dlg.values);
	assert.equal(calls, 2);
});

test("OPT-2.5.3 OBS-002: persistence guards never consume primary-action events and Ctrl+S flushes text", () => {
	const h = makeGridHarness();
	const p1 = h.piecesGrid.grid_rows_by_docname.P1;
	p1.show_form();
	const ta = p1.grid_form.fields_dict.broken_reason.$input;
	ta.val("Edge chip on save");

	const fakeBtn = makeFakeElement();
	let prevented = false;
	let stopped = false;
	const docHandlers = {};
	h.frm.page = {
		wrapper: {
			find: () => fakeBtn,
			on: () => {},
		},
	};
	const origDoc = h.sandbox.document;
	h.sandbox.document = {
		addEventListener: (ev, fn) => { docHandlers[ev] = fn; },
		removeEventListener: () => {},
	};
	try {
		h.frm._gf_persistence_guards_bound = false;
		h.api.bindFormPersistenceGuards(h.frm);
		const ev = {
			key: "s",
			ctrlKey: true,
			preventDefault: () => { prevented = true; },
			stopPropagation: () => { stopped = true; },
		};
		if (docHandlers.keydown) docHandlers.keydown(ev);
		if (fakeBtn._handlers && fakeBtn._handlers.mousedown) {
			fakeBtn._handlers.mousedown.forEach((fn) => fn(ev));
		}
		assert.equal(prevented, false);
		assert.equal(stopped, false);
		assert.equal(h.frm.doc.pieces[0].broken_reason, "Edge chip on save");
	} finally {
		h.sandbox.document = origDoc;
	}
});

import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const APP_ROOT = path.resolve(__dirname, "../../..");
const UX_JS = fs.readFileSync(path.join(APP_ROOT, "public/js/gf_cutting_ux.js"), "utf8");
const EXEC_JS = fs.readFileSync(path.join(APP_ROOT, "public/js/gf_cutting_execution.js"), "utf8");
const OPT_JS = fs.readFileSync(path.join(APP_ROOT, "public/js/gf_cutting_optimization.js"), "utf8");
const SE_JS = fs.readFileSync(path.join(APP_ROOT, "public/js/stock_entry_glass.js"), "utf8");
const CJ_JS = fs.readFileSync(path.join(APP_ROOT, "glass_factory/doctype/cutting_job/cutting_job.js"), "utf8");
const SO_JS = fs.readFileSync(path.join(APP_ROOT, "public/js/sales_order_glass.js"), "utf8");

function decodeHtml(s) {
	return String(s ?? "")
		.replace(/&quot;/g, '"')
		.replace(/&#39;/g, "'")
		.replace(/&lt;/g, "<")
		.replace(/&gt;/g, ">")
		.replace(/&amp;/g, "&");
}

function parseAttrString(attrStr) {
	const attrs = new Map();
	const re = /([a-zA-Z0-9_:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g;
	let m;
	while ((m = re.exec(attrStr)) !== null) {
		const key = m[1];
		const val = m[2] ?? m[3] ?? m[4] ?? "";
		attrs.set(key, decodeHtml(val));
	}
	return attrs;
}

function matchesSimpleSelector(el, sel) {
	let rem = sel.trim();
	if (!rem) return false;
	const attrRe = /\[([a-zA-Z0-9_:-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]+)))?\]/g;
	let m;
	while ((m = attrRe.exec(rem)) !== null) {
		const k = m[1];
		const hasVal = m[2] !== undefined || m[3] !== undefined || m[4] !== undefined;
		const expected = m[2] ?? m[3] ?? m[4] ?? "";
		if (!el._attrs.has(k)) return false;
		if (hasVal && el._attrs.get(k) !== expected) return false;
	}
	rem = rem.replace(attrRe, "");
	const classMatches = [...rem.matchAll(/\.([a-zA-Z0-9_-]+)/g)].map((x) => x[1]);
	for (const c of classMatches) {
		if (!el.classList.contains(c)) return false;
	}
	rem = rem.replace(/\.[a-zA-Z0-9_-]+/g, "");
	const tag = rem.trim().toUpperCase();
	if (tag && el.tagName !== tag) return false;
	return true;
}

function parseHtmlNodes(html) {
	const nodes = [];
	const tagRe = /<(input|button|select|div|span|textarea)\b([^>]*)>/gi;
	let m;
	while ((m = tagRe.exec(String(html ?? ""))) !== null) {
		const tag = m[1];
		const attrs = parseAttrString(m[2] || "");
		const el = makeNode(tag);
		for (const [k, v] of attrs.entries()) {
			el.setAttribute(k, v);
			if (k === "value") el.value = v;
			if (k === "checked") el.checked = true;
			if (k === "disabled") el.disabled = true;
			if (k === "class") el.className = v;
		}
		if (tag.toLowerCase() === "select") {
			const closeIdx = html.indexOf("</select>", m.index);
			if (closeIdx !== -1) {
				const seg = html.slice(m.index, closeIdx);
				const optM = seg.match(/<option[^>]*value="([^"]*)"[^>]*selected[^>]*>/i);
				if (optM) el.value = decodeHtml(optM[1]);
			}
		}
		nodes.push(el);
	}
	return nodes;
}

function makeNode(tag = "div") {
	const listeners = new Map();
	const attrs = new Map();
	const children = [];
	const classes = new Set();
	let inner = "";
	let textContent = "";
	let parsedNodes = [];
	const node = {
		tagName: tag.toUpperCase(),
		value: "",
		checked: false,
		disabled: false,
		style: {},
		_attrs: attrs,
		parentNode: null,
		classList: {
			add: (...cs) => cs.filter(Boolean).forEach((c) => classes.add(c)),
			remove: (...cs) => cs.filter(Boolean).forEach((c) => classes.delete(c)),
			toggle: (c, force) => {
				if (force === undefined) {
					if (classes.has(c)) classes.delete(c);
					else classes.add(c);
				} else if (force) classes.add(c);
				else classes.delete(c);
			},
			contains: (c) => classes.has(c),
		},
		get className() { return [...classes].join(" "); },
		set className(v) { classes.clear(); String(v || "").split(/\s+/).filter(Boolean).forEach((c) => classes.add(c)); },
		set innerHTML(h) {
			inner = String(h ?? "");
			parsedNodes = parseHtmlNodes(inner);
		},
		get innerHTML() { return inner; },
		set textContent(t) { textContent = String(t ?? ""); },
		get textContent() { return textContent; },
		setAttribute: (k, v) => attrs.set(k, String(v)),
		getAttribute: (k) => attrs.get(k) ?? null,
		appendChild: (c) => {
			if (c) c.parentNode = node;
			children.push(c);
			return c;
		},
		prepend: (c) => {
			if (c) c.parentNode = node;
			children.unshift(c);
			return c;
		},
		insertBefore: (c, ref) => {
			if (c) c.parentNode = node;
			const idx = ref ? children.indexOf(ref) : -1;
			if (idx === -1) children.push(c);
			else children.splice(idx, 0, c);
			return c;
		},
		get firstChild() { return children[0] || null; },
		remove: () => {
			if (node.parentNode && Array.isArray(node.parentNode._children)) {
				const idx = node.parentNode._children.indexOf(node);
				if (idx !== -1) node.parentNode._children.splice(idx, 1);
			}
			node.parentNode = null;
		},
		addEventListener: (ev, fn) => {
			const list = listeners.get(ev) || [];
			list.push(fn);
			listeners.set(ev, list);
		},
		dispatch(ev, extra = {}) {
			const list = listeners.get(ev) || [];
			list.forEach((fn) => fn({ type: ev, target: node, ...extra }));
		},
		click() {
			if (!node.disabled) node.dispatch("click");
		},
		querySelector(sel) {
			for (const p of parsedNodes) {
				if (matchesSimpleSelector(p, sel)) return p;
				const sub = p.querySelector(sel);
				if (sub) return sub;
			}
			for (const c of children) {
				if (matchesSimpleSelector(c, sel)) return c;
				const sub = c.querySelector(sel);
				if (sub) return sub;
			}
			return null;
		},
		querySelectorAll(sel) {
			const hits = [];
			for (const p of parsedNodes) {
				if (matchesSimpleSelector(p, sel)) hits.push(p);
				hits.push(...p.querySelectorAll(sel));
			}
			for (const c of children) {
				if (matchesSimpleSelector(c, sel)) hits.push(c);
				hits.push(...c.querySelectorAll(sel));
			}
			return hits;
		},
		_listeners: listeners,
		_children: children,
		_parsed: () => parsedNodes,
	};
	return node;
}

function makeFakeJq(initialVal = "") {
	const handlers = new Map();
	let val = initialVal;
	let txt = "";
	const cssMap = {};
	const el = {
		length: 1,
		val(v) { if (arguments.length === 0) return val; val = String(v ?? ""); return el; },
		text(t) { if (arguments.length === 0) return txt; txt = String(t ?? ""); return el; },
		css(k, v) { if (arguments.length === 1) return cssMap[k]; cssMap[k] = v; return el; },
		prop() { return false; },
		html(h) { if (arguments.length === 0) return el._html || ""; el._html = String(h ?? ""); return el; },
		find() { return el; },
		on(evs, selOrFn, maybeFn) {
			const fn = typeof selOrFn === "function" ? selOrFn : maybeFn;
			String(evs).split(/\s+/).filter(Boolean).forEach((ev) => {
				const list = handlers.get(ev) || [];
				list.push(fn);
				handlers.set(ev, list);
			});
			return el;
		},
		off(evs) {
			String(evs).split(/\s+/).filter(Boolean).forEach((ev) => {
				if (ev.startsWith(".")) {
					for (const k of [...handlers.keys()]) {
						if (k.endsWith(ev)) handlers.delete(k);
					}
				} else handlers.delete(ev);
			});
			return el;
		},
		trigger(ev, payload = {}) {
			for (const [k, list] of handlers.entries()) {
				if (k.split(".")[0] === ev) list.forEach((fn) => fn(payload));
			}
			return el;
		},
		_css: cssMap,
	};
	return el;
}

function createEnv({ roles = ["Glass Cutting Operator"], user = "op@validation.local", callImpl = null } = {}) {
	const buttons = [];
	const alerts = [];
	const msgprints = [];
	const confirms = [];
	const calls = [];
	const routes = [];
	const dialogs = [];
	const registered = {};
	const locals = {};
	const docStyles = [];
	const headlines = [];

	function FakeDialog(opts) {
		this.opts = opts;
		this.fields_dict = {};
		this.shown = false;
		this.hidden = false;
		this.$wrapper = makeFakeJq("");
		(opts.fields || []).forEach((f) => {
			const rootEl = makeNode("div");
			const wrap = makeFakeJq("");
			wrap[0] = rootEl;
			wrap.html = (h) => { rootEl.innerHTML = String(h ?? ""); return wrap; };
			this.fields_dict[f.fieldname] = {
				$wrapper: wrap,
				$input: makeFakeJq(""),
				_root: rootEl,
			};
		});
		this.show = () => { this.shown = true; };
		this.hide = () => { this.hidden = true; };
		this.get_primary_btn = () => ({ prop: () => {} });
		this.get_value = () => "";
		dialogs.push(this);
	}

	const sandbox = {
		window: { glass_factory: {}, locals },
		locals,
		document: {
			head: { appendChild: (el) => docStyles.push(el) },
			getElementById: () => null,
			createElement: (tag) => makeNode(tag),
			addEventListener: () => {},
		},
		__: (s, args) => (args ? s.replace(/\{(\d+)\}/g, (_m, i) => String(args[i] ?? "")) : s),
		cint: (v) => parseInt(v || 0, 10) || 0,
		flt: (v, p) => {
			const n = Number(v || 0);
			if (!Number.isFinite(n)) return 0;
			return p !== undefined ? Number(n.toFixed(p)) : n;
		},
		frappe: {
			user_roles: roles,
			session: { user },
			route_options: {},
			model: {
				can_cancel: () => true,
				can_create: () => true,
				open_mapped_doc: (opts) => routes.push({ mapped: opts }),
				set_value: (cdt, cdn, fn, val) => {
					if (locals[cdt] && locals[cdt][cdn]) locals[cdt][cdn][fn] = val;
					return Promise.resolve();
				},
			},
			db: {
				get_single_value: () => Promise.resolve(0),
				get_value: () => Promise.resolve({}),
			},
			realtime: { on: () => {} },
			set_route: (...args) => routes.push(args),
			show_alert: (a) => alerts.push(a),
			msgprint: (m) => msgprints.push(m),
			confirm: (msg, yes, no) => confirms.push({ msg, yes, no }),
			throw: (m) => { throw new Error(m); },
			ui: {
				Dialog: FakeDialog,
				form: {
					on: (dt, handlers) => { registered[dt] = { ...(registered[dt] || {}), ...handlers }; },
				},
			},
			call: (opts) => {
				calls.push(opts);
				if (callImpl) return callImpl(opts);
				return Promise.resolve({ message: {} });
			},
		},
		setTimeout,
		clearTimeout,
		setInterval: () => 1,
		clearInterval: () => {},
		console,
	};
	sandbox.window.frappe = sandbox.frappe;
	sandbox.$ = (el) => makeFakeJq(el && el.value);
	vm.createContext(sandbox);
	vm.runInContext(EXEC_JS, sandbox);
	vm.runInContext(UX_JS, sandbox);
	vm.runInContext(OPT_JS, sandbox);
	vm.runInContext(SE_JS, sandbox);
	vm.runInContext(CJ_JS, sandbox);
	vm.runInContext(SO_JS, sandbox);

	function makeFakeSection(fieldname, { collapsible = 0, expanded_by_user = false, missing_mandatory = false } = {}) {
		const head = makeNode("div");
		head.className = collapsible ? "section-head collapsible" : "section-head";
		const body = makeNode("div");
		body.className = "section-body";
		const wrapper = makeNode("div");
		wrapper.className = "form-section";
		wrapper.appendChild(head);
		wrapper.appendChild(body);
		return {
			df: { fieldname, fieldtype: "Section Break", collapsible },
			head,
			body,
			wrapper,
			expanded_by_user,
			collapseCalled: 0,
			collapseArgs: [],
			has_missing_mandatory: () => missing_mandatory,
			is_collapsed: () => body.classList.contains("hide"),
			collapse(hide) {
				this.collapseCalled += 1;
				this.collapseArgs.push(hide);
				body.classList.toggle("hide", Boolean(hide));
				head.classList.toggle("collapsed", Boolean(hide));
			},
		};
	}

	function makeFrm(docOverrides = {}) {
		// Model REAL Frappe v16 FormDashboard: `.parent` (`<div class="form-dashboard empty-section">`), NO `.wrapper`!
		const dashRoot = makeNode("div");
		dashRoot.className = "form-dashboard empty-section";
		const dashParentJq = makeFakeJq("");
		dashParentJq[0] = dashRoot;
		dashParentJq.removeClass = (cls) => {
			String(cls || "").split(/\s+/).filter(Boolean).forEach((c) => dashRoot.classList.remove(c));
			return dashParentJq;
		};
		dashParentJq.addClass = (cls) => {
			String(cls || "").split(/\s+/).filter(Boolean).forEach((c) => dashRoot.classList.add(c));
			return dashParentJq;
		};

		let dashShown = 0;
		const fieldDisplays = {};
		const fields_dict = {};
		const derivedNames = sandbox.window.glass_factory.cutting_ux.DERIVED_AREA_FIELDS;
		derivedNames.forEach((fn) => {
			const disp = makeFakeJq("3.840000");
			fieldDisplays[fn] = disp;
			fields_dict[fn] = { $wrapper: disp };
		});

		// Essential sections (non-collapsible in cutting_job.json!)
		const sections = {};
		["section_pieces", "section_source_sheets", "section_area_reconciliation"].forEach((sn) => {
			sections[sn] = makeFakeSection(sn, { collapsible: 0 });
			fields_dict[sn] = sections[sn];
		});
		// Optional advanced sections (collapsible: 1 in cutting_job.json)
		[
			"section_actual_execution",
			"section_actual_material_reconciliation",
			"section_optimization",
			"section_cutting_plan",
			"section_optimization_results",
			"section_cop",
		].forEach((sn) => {
			sections[sn] = makeFakeSection(sn, { collapsible: 1 });
			fields_dict[sn] = sections[sn];
		});

		const pieces = docOverrides.pieces || [
			{ name: "P1", idx: 1, length_mm: 1200, width_mm: 800, qty_required: 4, qty_assigned: 4, qty_planned: 4, qty_cut: 4, qty_broken: 0, broken_reason: "", execution_notes: "" },
		];
		const actual_remnants = docOverrides.actual_remnants || [
			{ name: "R1", idx: 1, source_sheet_ref: "SHEET-001", planned_remnant_ref: "S1:REM-1", recovery_status: "Recovered", planned_length_mm: 1575, planned_width_mm: 2403, planned_qty: 1, length_mm: 1575, width_mm: 2403, qty: 1, variance_reason: "", notes: "" },
			{ name: "R2", idx: 2, source_sheet_ref: "SHEET-001", planned_remnant_ref: "S1:REM-2", recovery_status: "Recovered", planned_length_mm: 3181, planned_width_mm: 175, planned_qty: 1, length_mm: 3181, width_mm: 175, qty: 1, variance_reason: "", notes: "" },
		];
		locals["Cutting Job Piece"] = Object.fromEntries(pieces.map((p) => [p.name, p]));
		locals["Cutting Job Actual Remnant"] = Object.fromEntries(actual_remnants.map((r) => [r.name, r]));

		const primaryBtnState = { label: docOverrides._toolbarStatus || "", cleared: 0 };
		const page = {
			btn_primary: {
				attr: (k) => (k === "data-label" ? primaryBtnState.label : ""),
			},
			clear_primary_action: () => {
				primaryBtnState.cleared += 1;
				primaryBtnState.label = "";
			},
		};
		const toolbar = {
			current_status: docOverrides._toolbarStatus || null,
		};

		return {
			doctype: docOverrides.doctype || "Cutting Job",
			doc: {
				name: "GF-CUT-2026-00999",
				doctype: docOverrides.doctype || "Cutting Job",
				docstatus: 0,
				status: "Planned",
				modified: "2026-12-31 10:00:00.000000",
				execution_status: "In Progress",
				total_raw_area_m2: 8.325801,
				total_produced_area_m2: 3.84,
				total_remnant_area_m2: 4.3414,
				calculated_waste_area_m2: 0.144401,
				total_irrecoverable_waste_m2: 0.144401,
				pieces,
				actual_remnants,
				source_sheets: [{ item_code: "GLS-CLEAR-8MM-3201X2601", qty_consumed: 1 }],
				...docOverrides,
			},
			dashboard: {
				parent: dashParentJq,
				show: () => {
					dashShown += 1;
					dashRoot.classList.remove("empty-section");
					dashRoot.classList.add("visible-section");
				},
				hide: () => {
					dashRoot.classList.remove("visible-section");
					dashRoot.classList.add("empty-section");
				},
				set_headline_alert: (msg, tone) => headlines.push({ msg, tone }),
			},
			page,
			toolbar,
			fields_dict,
			_sections: sections,
			_fieldDisplays: fieldDisplays,
			_dashRoot: dashRoot,
			_dashShown: () => dashShown,
			_primaryBtnState: primaryBtnState,
			is_new: docOverrides.is_new || (() => false),
			is_dirty: docOverrides.is_dirty || (() => false),
			dirty: () => {},
			reload_doc: docOverrides.reload_doc || (() => Promise.resolve()),
			refresh_field: () => {},
			set_df_property: () => {},
			add_custom_button: (label, fn, group) => buttons.push({ label, fn, group }),
			remove_custom_button: () => {},
			call: (method, args) => {
				calls.push({ method, args });
				return Promise.resolve({ message: {} });
			},
		};
	}

	return { sandbox, ux: sandbox.window.glass_factory.cutting_ux, exec: sandbox.window.glass_factory.cutting_execution, opt: sandbox.window.glass_factory.cutting_optimization, registered, makeFrm, buttons, alerts, msgprints, confirms, calls, routes, dialogs, headlines, docStyles };
}

// ---------------------------------------------------------------------------
// 1. Defect 2A — Immediate invalidation, zero mutation, stale responses
// ---------------------------------------------------------------------------

test("Defect 2A: invalidating area summary replaces stale numbers immediately and NEVER mutates frm.doc", () => {
	const env = createEnv();
	const frm = env.makeFrm({
		total_produced_area_m2: 3.84,
		calculated_waste_area_m2: 0.144401,
	});
	// Simulate 4-good -> 4-broken edit BEFORE blur & BEFORE server reply
	frm.doc.pieces[0].qty_cut = 0;
	frm.doc.pieces[0].qty_broken = 4;
	env.exec.refreshLocalExecutionTotals(frm);

	// Persisted derived fields on frm.doc MUST remain untouched!
	assert.equal(frm.doc.total_produced_area_m2, 3.84);
	assert.equal(frm.doc.calculated_waste_area_m2, 0.144401);
	// Displayed read-only fields MUST immediately show Calculating… instead of stale 3.84 / 0.144401
	assert.equal(frm._fieldDisplays.total_produced_area_m2.text(), "Calculating…");
	assert.equal(frm._fieldDisplays.calculated_waste_area_m2.text(), "Calculating…");
});

test("Defect 2A: preview controller discards stale responses for earlier edit, another job, or disposed dialog", () => {
	const pending = [];
	const states = [];
	const ctrl = createEnv().ux.createAreaPreviewController({
		jobName: "CJ-1",
		debounceMs: 0,
		call: (opts) => pending.push(opts),
		onStateChange: (s) => states.push(s),
	});

	// Edit 1
	ctrl.invalidate({ status: "calculating" });
	ctrl.requestPreview({ pieces: [{ name: "P1", qty_cut: 3, qty_broken: 1 }] }, { immediate: true });
	// Edit 2 supersedes Edit 1
	ctrl.invalidate({ status: "calculating" });
	ctrl.requestPreview({ pieces: [{ name: "P1", qty_cut: 0, qty_broken: 4 }] }, { immediate: true });
	assert.equal(pending.length, 2);

	// Response for Edit 2 arrives first -> accepted
	pending[1].callback({
		message: {
			preview_supported: true,
			is_unsaved_preview: true,
			total_actual_cut_area_m2: 0,
			total_irrecoverable_waste_m2: 3.984401,
		},
	});
	assert.equal(ctrl.getState().lastPreview.total_irrecoverable_waste_m2, 3.984401);

	// Stale response for Edit 1 arrives later -> DISCARDED
	pending[0].callback({
		message: {
			preview_supported: true,
			is_unsaved_preview: true,
			total_actual_cut_area_m2: 2.88,
			total_irrecoverable_waste_m2: 1.104401,
		},
	});
	assert.equal(ctrl.getState().lastPreview.total_irrecoverable_waste_m2, 3.984401);

	// Switch job -> previous in-flight discarded
	ctrl.setJobName("CJ-2");
	ctrl.requestPreview({ pieces: [] }, { immediate: true });
	pending[2].callback({
		message: { preview_supported: true, is_unsaved_preview: true, total_irrecoverable_waste_m2: 5.0 },
	});
	assert.equal(ctrl.getState().lastPreview.total_irrecoverable_waste_m2, 5.0);

	// Dispose dialog -> later response ignored
	ctrl.invalidate({ status: "calculating" });
	ctrl.requestPreview({ pieces: [] }, { immediate: true });
	ctrl.dispose();
	pending[3].callback({
		message: { preview_supported: true, is_unsaved_preview: true, total_irrecoverable_waste_m2: 9.99 },
	});
	assert.equal(ctrl.getState().lastPreview, null);
});

test("Defect 2A: fractional or negative input forces 'Save to recalculate areas' without showing stale preview", () => {
	const env = createEnv();
	const frm = env.makeFrm();
	frm.doc.pieces[0].qty_cut = 1.5;
	env.ux.invalidateFormAreaSummary(frm);
	assert.equal(frm._fieldDisplays.total_produced_area_m2.text(), "Save to recalculate areas");
	assert.equal(frm._fieldDisplays.calculated_waste_area_m2.text(), "Save to recalculate areas");
});

// ---------------------------------------------------------------------------
// 2. Defect 2B — Shared Start Processing eligibility on CJ & Stock Entry
// ---------------------------------------------------------------------------

test("Defect 2B: Stock Entry hides Start Processing while unresolved and handles zero WIP, processed, delivered, and eligible", () => {
	const makeSeFrm = (env, overrides = {}) => ({
		doc: {
			name: "MAT-STE-2026-00014",
			docstatus: 1,
			gf_created_by_glass_factory: 1,
			gf_glass_stock_flow: "Raw to Cut WIP",
			gf_cutting_job: "GF-CUT-2026-00014",
			...overrides,
		},
		dashboard: { set_headline_alert: (msg, tone) => env.headlines.push({ msg, tone }) },
		ignore_doctypes_on_cancel_all: ["Serial and Batch Bundle"],
		add_custom_button: function (l, fn, g) { this._btns = this._btns || []; this._btns.push({ l, fn, g }); },
	});

	// 1. Unresolved -> NO Start Processing button yet
	const envPending = createEnv({ callImpl: () => {} });
	const sePending = makeSeFrm(envPending);
	envPending.registered["Stock Entry"].refresh(sePending);
	assert.equal((sePending._btns || []).some((b) => b.l === "Start Processing"), false);
	assert.match(envPending.headlines[0].msg, /Checking processing readiness/);

	// 2. Remnants only (GF-CUT-2026-00014 pattern) -> NO Start Processing, explains zero WIP & 4 needed
	const envRem = createEnv({
		callImpl: (opts) => opts.callback({
			message: {
				applicable: true,
				can_start_now: false,
				state: "remnants_only",
				blocking_reason: "This cutting movement posted 0 cut pieces ready for processing. 4 piece(s) are still needed on the order.",
				active_processing_jobs: [],
			},
		}),
	});
	const seRem = makeSeFrm(envRem);
	envRem.registered["Stock Entry"].refresh(seRem);
	assert.equal((seRem._btns || []).some((b) => b.l === "Start Processing"), false);
	assert.match(envRem.headlines.at(-1).msg, /0 cut pieces.*4 piece/);

	// 3. Processed (GF-CUT-2026-00006 pattern) -> View existing work, NO Start Processing
	const envProc = createEnv({
		callImpl: (opts) => opts.callback({
			message: {
				applicable: true,
				can_start_now: false,
				state: "processed",
				blocking_reason: "All 4 cut piece(s) from this job are already processed.",
				active_processing_jobs: [{ name: "GPJ-006", readable: true }],
			},
		}),
	});
	const seProc = makeSeFrm(envProc, { name: "MAT-STE-00018", gf_cutting_job: "GF-CUT-2026-00006" });
	envProc.registered["Stock Entry"].refresh(seProc);
	assert.equal((seProc._btns || []).some((b) => b.l === "Start Processing"), false);
	assert.equal((seProc._btns || []).some((b) => b.l === "Open Processing Job"), true);

	// 4. Positive eligible -> Start Processing IS added
	const envOk = createEnv({
		callImpl: (opts) => opts.callback({
			message: { applicable: true, can_start_now: true, state: "ready_for_processing", guidance: "4 piece(s) ready." },
		}),
	});
	const seOk = makeSeFrm(envOk, { name: "MAT-STE-READY" });
	envOk.registered["Stock Entry"].refresh(seOk);
	assert.equal((seOk._btns || []).some((b) => b.l === "Start Processing"), true);

	// 5. Network failure -> Refresh button, NO Start Processing
	const envErr = createEnv({ callImpl: (opts) => opts.error() });
	const seErr = makeSeFrm(envErr);
	envErr.registered["Stock Entry"].refresh(seErr);
	assert.equal((seErr._btns || []).some((b) => b.l === "Start Processing"), false);
	assert.equal((seErr._btns || []).some((b) => b.l === "Refresh Processing Readiness"), true);

	// 6. Ordinary Stock Entry -> zero RPC calls, untouched ignore list
	const envPlain = createEnv();
	const plainSe = {
		doc: { name: "MAT-STE-ORD", docstatus: 1, gf_created_by_glass_factory: 0, gf_glass_stock_flow: "" },
		ignore_doctypes_on_cancel_all: ["Serial and Batch Bundle"],
		add_custom_button: () => { throw new Error("ordinary SE must not receive Glass buttons"); },
	};
	envPlain.registered["Stock Entry"].refresh(plainSe);
	assert.equal(envPlain.calls.length, 0);
	assert.deepEqual(plainSe.ignore_doctypes_on_cancel_all, ["Serial and Batch Bundle"]);
});

// ---------------------------------------------------------------------------
// 3. Guided Cutting Job Workspace HTML & Responsive Styles (44px touch targets)
// ---------------------------------------------------------------------------

test("Guided workspace renders 4-domain badges, deduplicated demand, handoff, and 44px touch CSS", () => {
	const env = createEnv();
	const frm = env.makeFrm();
	env.ux.render(frm);
	// CSS injected with 44px touch targets and responsive 768px rule
	const css = env.docStyles.map((s) => s.textContent).join("\n");
	assert.match(css, /min-height:\s*44px/);
	assert.match(css, /@media\s*\(max-width:\s*768px\)/);

	const html = env.ux.buildWorkspaceHtml(
		{
			states: { document: "Submitted", plan: "Applied", execution: "Confirmed", stock: "Remnants Only" },
			orders: [{ sales_order: "SO-1", sales_order_readable: true, customer: "CUST-1", customer_readable: true }],
			pieces: [{ length_mm: 1200, width_mm: 800, thickness_mm: 8, qty_planned: 4 }],
			sources: [{ item_code: "GLS-CLEAR-8MM-3201X2601", batch_no: "B-1", qty_consumed: 1 }],
			total_commercial_area_m2: 3.84,
			remaining_order_demand_qty: 4,
			primary_action: {
				key: "plan_replacement",
				label: "Plan Replacement Cutting Job",
				description: "0 cut pieces posted; 4 piece(s) still needed.",
				indicator: "orange",
				enabled: true,
			},
		},
		{
			status: "saved",
			lastPreview: {
				total_actual_cut_area_m2: 0,
				total_broken_area_m2: 3.84,
				total_actual_remnant_area_m2: 4.3414,
				total_irrecoverable_waste_m2: 3.984401,
				is_posted: true,
				posted_scrap_area_m2: 3.984,
			},
		}
	);
	assert.match(html, /Remnants Only/);
	assert.match(html, /Plan Replacement Cutting Job/);
	assert.match(html, /Pieces Still Needed/);
	assert.match(html, /3\.984 m²/);
	assert.doesNotMatch(html, /valuation_rate|basic_rate|profit/i);
});

// ---------------------------------------------------------------------------
// 4. Record Cutting Results Dialog — Zero side effects on open, explicit init
// ---------------------------------------------------------------------------

test("Record Cutting Results dialog performs zero writes on open and offers explicit Start with All Pieces Good", () => {
	const env = createEnv({
		callImpl: (opts) => {
			if (opts.method.endsWith(".preview_cutting_execution")) {
				opts.callback({
					message: {
						preview_supported: true,
						authoritative_revision: "2026-12-31 10:00:00",
						execution_status: "Not Started",
						pieces: [],
						remnants: [],
					},
				});
			}
		},
	});
	const frm = env.makeFrm({ execution_status: "Not Started" });
	env.ux.openRecordCuttingResultsDialog(frm);
	assert.equal(env.calls.length, 1);
	assert.match(env.calls[0].method, /preview_cutting_execution$/);
	const bodyHtml = env.dialogs[0].fields_dict.body_html._root.innerHTML;
	assert.match(bodyHtml, /Start with All Pieces Good/);
	assert.match(bodyHtml, /Start Blank/);
});

// ---------------------------------------------------------------------------
// 5. Source Selector hides Valuation header/column when can_view_costs=false
// ---------------------------------------------------------------------------

test("Optimization source selector omits Valuation column for non-cost users and prevents duplicate in-flight runs", () => {
	const env = createEnv({
		callImpl: (opts) => {
			if (opts.method.endsWith(".suggest_sources")) {
				opts.callback({
					message: {
						status: "ok",
						can_view_costs: false,
						candidates: [{
							candidate_id: "C1",
							item_code: "GLS-CLEAR-8MM-3201X2601",
							batch_no: "B1",
							source_type: "Raw Sheet",
							warehouse: "Raw - Co",
							length_mm: 3201,
							width_mm: 2601,
							physical_qty: 3,
							available_qty: 3,
							eligible: true,
							physically_suitable: true,
						}],
					},
				});
			} else if (opts.method.endsWith(".get_optimization_status")) {
				opts.callback({
					message: {
						can_manage: true,
						enable_builtin_optimization: 1,
						current_run: { name: "RUN-1", run_status: "Running" },
						plans: [],
					},
				});
			}
		},
	});
	const frm = env.makeFrm();
	env.opt.render(frm);
	assert.equal(env.buttons.some((b) => b.label === "Run Optimization" || b.label === "Re-optimize"), false);

	env.opt.openSourceSelector(frm);
	const dlg = env.dialogs.at(-1);
	dlg.fields_dict.suggest_btn.$input.trigger("click");
	const html = dlg.fields_dict.candidates_html._root.innerHTML;
	assert.doesNotMatch(html, /<th>Valuation<\/th>/);
	assert.doesNotMatch(html, /Restricted/);
});

// ---------------------------------------------------------------------------
// 6. Sales Order display-only Glass hint
// ---------------------------------------------------------------------------

test("Sales Order Glass hint computes reliable pieces & m2 without mutating doc or ordinary items", () => {
	const env = createEnv();
	const doc = {
		doctype: "Sales Order",
		items: [
			{ item_code: "ORDINARY-BOX", qty: 5, stock_qty: 5, rate: 100 },
			{ item_code: "GLASS-1", gf_is_glass_item: 1, qty: 3.84, conversion_factor: 1.041666667, stock_qty: 4, gf_area_m2: 0.96, gf_total_area_m2: 3.84, rate: 50000 },
		],
	};
	const snapshot = JSON.stringify(doc);
	const hint = env.ux.computeSalesOrderGlassHint(doc);
	assert.equal(hint.glassRowCount, 1);
	assert.equal(hint.reliableCount, 1);
	assert.equal(hint.unreliableCount, 0);
	assert.equal(hint.totalPieces, 4);
	assert.equal(hint.totalAreaM2, 3.84);
	assert.equal(hint.stockUom, "Nos");
	assert.equal(hint.rows.length, 1);
	assert.equal(hint.rows[0].label, "4 Nos · 3.84 m²");
	assert.equal(JSON.stringify(doc), snapshot, "Sales Order doc must remain completely untouched");
	assert.equal(env.ux.computeSalesOrderGlassHint({ items: [{ item_code: "ORDINARY-BOX", qty: 2 }] }), null);
});

// ---------------------------------------------------------------------------
// 7. Existing grid pre-blur input, paste & Ctrl+S / Cmd+S flush
// ---------------------------------------------------------------------------

test("Existing grid pre-blur numeric input, paste, and Ctrl+S/Cmd+S flush without losing notes or mutating derived totals", async () => {
	const env = createEnv({
		callImpl: () => Promise.resolve({ message: {} }),
	});
	const frm = env.makeFrm({
		total_produced_area_m2: 3.84,
		calculated_waste_area_m2: 0.144401,
	});
	const qtyCutInput = makeFakeJq("4");
	const brokenReasonInput = makeFakeJq("Existing legacy note");
	const wrapper = makeFakeJq("");
	const gridRow = {
		doc: frm.doc.pieces[0],
		grid_form: {
			fields_dict: {
				qty_cut: { $input: qtyCutInput, df: { reqd: 0 } },
				broken_reason: { $input: brokenReasonInput, df: { reqd: 0 } },
				execution_notes: { $input: makeFakeJq("Keep untouched"), df: { reqd: 0 } },
			},
			wrapper: makeFakeJq(""),
		},
		on_grid_fields_dict: {},
		toggle_reqd: () => {},
	};
	frm.$wrapper = wrapper;
	frm.fields_dict.pieces = { grid: { grid_rows: [gridRow], grid_rows_by_docname: { P1: gridRow } } };

	env.exec.bindFormPersistenceGuards(frm);

	// Type 0 into qty_cut (before blur!)
	qtyCutInput.val("0");
	qtyCutInput.trigger("input");
	assert.equal(frm.doc.pieces[0].qty_cut, "0");
	assert.equal(frm._fieldDisplays.total_produced_area_m2.text(), "Calculating…");
	assert.equal(frm.doc.total_produced_area_m2, 3.84);

	// Paste updates model and invalidates immediately
	qtyCutInput.val("2");
	qtyCutInput.trigger("paste");
	await Promise.resolve();
	assert.equal(frm.doc.pieces[0].qty_cut, "2");
	assert.equal(frm._fieldDisplays.calculated_waste_area_m2.text(), "Calculating…");

	// Ctrl+S flushes uncommitted textarea text before save
	brokenReasonInput.val("Flushed on Ctrl+S");
	wrapper.trigger("keydown", { ctrlKey: true, key: "s" });
	assert.equal(frm.doc.pieces[0].broken_reason, "Flushed on Ctrl+S");
	assert.equal(frm.doc.pieces[0].execution_notes, "Keep untouched");

	// Cmd+S also flushes
	brokenReasonInput.val("Flushed on Cmd+S");
	wrapper.trigger("keydown", { metaKey: true, key: "s" });
	assert.equal(frm.doc.pieces[0].broken_reason, "Flushed on Cmd+S");
});

// ---------------------------------------------------------------------------
// 8. Record Cutting Results dialog interactive workflow (steppers, shortcuts,
//    reasons, off-cut key reconciliation, dirty/discard, conflict, parent dirty)
// ---------------------------------------------------------------------------

function precisionPreview(good = 4, broken = 0, {
	modified = "2026-12-31 10:00:00.000000",
	confirmReady = true,
	confirmBlockingErrors = [],
	rem1 = { name: "R1", source_sheet_ref: "SHEET-001", planned_remnant_ref: "S1:REM-1", recovery_status: "Recovered", planned_length_mm: 1575, planned_width_mm: 2403, planned_qty: 1, length_mm: 1575, width_mm: 2403, qty: 1, variance_reason: "", notes: "Legacy rem note" },
	rem2 = { name: "R2", source_sheet_ref: "SHEET-001", planned_remnant_ref: "S1:REM-2", recovery_status: "Recovered", planned_length_mm: 3181, planned_width_mm: 175, planned_qty: 1, length_mm: 3181, width_mm: 175, qty: 1, variance_reason: "", notes: "" },
} = {}) {
	const goodArea = Number((good * 0.96).toFixed(6));
	const brokenArea = Number((broken * 0.96).toFixed(6));
	const waste = Number((0.144401 + brokenArea).toFixed(6));
	const scrap = Number(waste.toFixed(3));
	return {
		ok: true,
		preview_supported: true,
		confirm_ready: confirmReady,
		confirm_blocking_errors: confirmBlockingErrors,
		is_unsaved_preview: false,
		authoritative_revision: modified,
		execution_status: "In Progress",
		equation_balanced: true,
		total_raw_area_m2: 8.325801,
		total_actual_cut_qty: good,
		total_broken_qty: broken,
		total_unaccounted_qty: Math.max(0, 4 - good - broken),
		total_actual_cut_area_m2: goodArea,
		total_broken_area_m2: brokenArea,
		total_actual_remnant_area_m2: 4.3414,
		total_kerf_trim_waste_m2: 0.144401,
		total_lost_remnant_area_m2: 0,
		total_other_scrap_area_m2: 0,
		total_irrecoverable_waste_m2: waste,
		expected_posted_scrap_m2: scrap,
		is_posted: false,
		posted_scrap_area_m2: 0,
		order_line_demand: [{ sales_order_item: "SOI-1", projected_remaining_qty: 4 - good }],
		pieces: [{
			name: "P1",
			sales_order: "SO-1",
			sales_order_item: "SOI-1",
			glass_specification: "SPEC-1",
			length_mm: 1200,
			width_mm: 800,
			qty_planned: 4,
			planned_area_m2: 3.84,
			qty_cut: good,
			qty_broken: broken,
			has_explicit_qty_cut: true,
			has_explicit_qty_broken: true,
			broken_reason: "Old unfamiliar reason",
			execution_notes: "Untouched operator note",
		}],
		remnants: [rem1, rem2],
	};
}

test("Record Cutting Results dialog: steppers, shortcuts, validation, reason preservation, off-cut key reconciliation, and dismiss warning", () => {
	let saveCalls = [];
	const env = createEnv({
		callImpl: (opts) => {
			if (opts.method.endsWith(".preview_cutting_execution")) {
				const draft = opts.args && opts.args.draft_state ? JSON.parse(opts.args.draft_state) : null;
				const g = draft ? (draft.pieces[0].qty_cut === "" ? 0 : Number(draft.pieces[0].qty_cut)) : 4;
				const b = draft ? (draft.pieces[0].qty_broken === "" ? 0 : Number(draft.pieces[0].qty_broken)) : 0;
				const complete = draft ? (draft.pieces[0].qty_cut !== "" && draft.pieces[0].qty_broken !== "" && g + b === 4) : true;
				opts.callback({
					message: {
						...precisionPreview(g, b, {
							confirmReady: complete && (b === 0 || Boolean(draft.pieces[0].broken_reason)),
							confirmBlockingErrors: complete ? [] : ["Unaccounted pieces remain."],
						}),
						is_unsaved_preview: Boolean(draft),
					},
				});
			} else if (opts.method.endsWith(".save_cutting_execution_results")) {
				saveCalls.push(opts.args);
				const rems = JSON.parse(opts.args.actual_remnants);
				const keyMap = {};
				rems.forEach((r) => {
					if (!r.name && r.client_row_key) keyMap[r.client_row_key] = "REM-SAVED-99";
				});
				opts.callback({
					message: {
						ok: true,
						modified: "2026-12-31 10:05:00.000000",
						remnant_key_map: keyMap,
						preview: precisionPreview(3, 1, { modified: "2026-12-31 10:05:00.000000" }),
						message: "Saved",
					},
				});
			}
		},
	});
	const frm = env.makeFrm({ is_dirty: () => true });
	env.ux.openRecordCuttingResultsDialog(frm, { debounceMs: 0 });
	const root = env.dialogs[0].fields_dict.body_html._root;

	// Parent dirty notice is shown (unrelated parent edits are protected)
	assert.match(root.innerHTML, /Unsaved Main Form Edits/);

	// Close without edits -> NO confirm dialog, zero writes
	root.querySelector("[data-gf-dlg-cancel='1']").click();
	assert.equal(env.confirms.length, 0);
	assert.equal(saveCalls.length, 0);

	// Reopen for interactive edit flow (1 action to open, 0 child-row editors!)
	env.ux.openRecordCuttingResultsDialog(frm, { debounceMs: 0 });
	const root2 = env.dialogs[1].fields_dict.body_html._root;
	const dlg2 = env.dialogs[1];

	// Decrement Good with stepper -> 3; Increment Broken with stepper -> 1
	root2.querySelector("[data-step-field='qty_cut'][data-step-delta='-1']").click();
	root2.querySelector("[data-step-field='qty_broken'][data-step-delta='1']").click();
	assert.equal(root2.querySelector("[data-piece-field='qty_cut']").value, "3");
	assert.equal(root2.querySelector("[data-piece-field='qty_broken']").value, "1");

	// All Broken shortcut preserves explicit zero on qty_cut
	root2.querySelector("[data-piece-all-broken='P1']").click();
	assert.equal(root2.querySelector("[data-piece-field='qty_cut']").value, "0");
	assert.equal(root2.querySelector("[data-piece-field='qty_broken']").value, "4");
	assert.match(root2.querySelector("[data-gf-dlg-balance='1']").innerHTML, /3\.984/);

	// Fractional rejection blocks preview & save
	const gInp = root2.querySelector("[data-piece-field='qty_cut']");
	gInp.value = "1.5";
	gInp.dispatch("input");
	assert.match(root2.querySelector("[data-piece-err='P1']").textContent, /whole non-negative integer/);
	assert.match(root2.querySelector("[data-gf-dlg-balance='1']").innerHTML, /Save to recalculate areas/);
	root2.querySelector("[data-gf-dlg-save='1']").click();
	assert.equal(saveCalls.length, 0);
	assert.equal(env.msgprints.length, 1);

	// Fix back to 3/1 and verify Add Off-Cut uses stable client_row_key reconciled on save
	root2.querySelector("[data-piece-all-good='P1']").click();
	root2.querySelector("[data-step-field='qty_cut'][data-step-delta='-1']").click();
	root2.querySelector("[data-step-field='qty_broken'][data-step-delta='1']").click();
	root2.querySelector("[data-gf-dlg-add-rem='1']").click();
	const addedReason = root2.querySelector("[data-rem-field='variance_reason'][data-row-key='NEW-REM-1']");
	assert.ok(addedReason, "Added off-cut must be keyed by NEW-REM-1");
	addedReason.value = "Salvaged corner";
	addedReason.dispatch("input");

	// Remnant status switch to Damaged / Lost sets dims to 0 & requires reason
	const rem2Sel = root2.querySelector("[data-rem-field='recovery_status'][data-row-key='R2']");
	rem2Sel.value = "Damaged / Lost";
	rem2Sel.dispatch("change");
	const rem2Reason = root2.querySelector("[data-rem-field='variance_reason'][data-row-key='R2']");
	rem2Reason.value = "Cracked during lift";
	rem2Reason.dispatch("input");

	// Attempt to dismiss while dirty -> prompts frappe.confirm warning
	root2.querySelector("[data-gf-dlg-cancel='1']").click();
	assert.equal(env.confirms.length, 1);
	assert.equal(dlg2.hidden, false);

	// Save Progress succeeds, sends NEW-REM-1 and preserves untouched execution_notes
	root2.querySelector("[data-gf-dlg-save='1']").click();
	assert.equal(saveCalls.length, 1);
	const sentPieces = JSON.parse(saveCalls[0].pieces);
	const sentRems = JSON.parse(saveCalls[0].actual_remnants);
	assert.equal(sentPieces[0].execution_notes, "Untouched operator note");
	assert.equal(sentPieces[0].broken_reason, "Old unfamiliar reason");
	const sentR2 = sentRems.find((r) => r.name === "R2");
	assert.equal(sentR2.recovery_status, "Damaged / Lost");
	assert.equal(sentR2.length_mm, "0");
	const sentNew = sentRems.find((r) => r.client_row_key === "NEW-REM-1");
	assert.ok(sentNew);
	// Second save reconciles NEW-REM-1 -> REM-SAVED-99 (never targets by index)
	assert.equal(root2.querySelector("[data-rem-key='REM-SAVED-99']") !== null || root2.innerHTML.includes("REM-SAVED-99"), true);
});

test("Record Cutting Results dialog: incomplete blank save allowed, confirm blocked, conflict retains edits, and further edit invalidates review", () => {
	let failNextSave = true;
	let saveAttempt = 0;
	const env = createEnv({
		callImpl: (opts) => {
			if (opts.method.endsWith(".preview_cutting_execution")) {
				const draft = opts.args && opts.args.draft_state ? JSON.parse(opts.args.draft_state) : null;
				if (draft && draft.pieces[0].qty_cut === "" && draft.pieces[0].qty_broken === "") {
					opts.callback({
						message: {
							...precisionPreview(0, 0, {
								confirmReady: false,
								confirmBlockingErrors: ["Piece row 1: 4 planned piece(s) remain unaccounted."],
							}),
							is_unsaved_preview: true,
							total_unaccounted_qty: 4,
							total_broken_qty: 0,
						},
					});
				} else {
					opts.callback({
						message: {
							...precisionPreview(4, 0, { confirmReady: true }),
							is_unsaved_preview: Boolean(draft),
						},
					});
				}
			} else if (opts.method.endsWith(".save_cutting_execution_results")) {
				saveAttempt += 1;
				if (failNextSave) {
					failNextSave = false;
					opts.error({ responseJSON: { exception: "Document was modified by another user." } });
				} else {
					opts.callback({
						message: {
							ok: true,
							modified: "2026-12-31 10:10:00.000000",
							remnant_key_map: {},
							preview: precisionPreview(4, 0, { modified: "2026-12-31 10:10:00.000000" }),
						},
					});
				}
			} else if (opts.method.endsWith(".confirm_cutting_execution")) {
				opts.callback({ message: { ok: true, message: "Confirmed" } });
			}
		},
	});
	// Parent dirty -> Confirm must NOT reload and discard unrelated parent edits!
	let parentReloaded = 0;
	const frm = env.makeFrm({ is_dirty: () => true, reload_doc: () => { parentReloaded += 1; return Promise.resolve(); } });
	env.ux.openRecordCuttingResultsDialog(frm, { debounceMs: 0 });
	const root = env.dialogs[0].fields_dict.body_html._root;

	// Clear both counts (unreported) -> NEVER classified as broken, Confirm stays disabled
	const gInp = root.querySelector("[data-piece-field='qty_cut']");
	const bInp = root.querySelector("[data-piece-field='qty_broken']");
	gInp.value = "";
	gInp.dispatch("input");
	bInp.value = "";
	bInp.dispatch("input");
	assert.match(root.querySelector("[data-gf-dlg-balance='1']").innerHTML, /4 planned piece\(s\) are still unaccounted/);
	assert.match(root.querySelector("[data-gf-dlg-confirm-errs='1']").innerHTML, /Confirm blocked until resolved/);
	assert.equal(root.querySelector("[data-gf-dlg-confirm='1']").disabled, true);

	// Restore 4/0, trigger save conflict -> edits retained, conflict banner shown, reviewed state cleared
	root.querySelector("[data-piece-all-good='P1']").click();
	root.querySelector("[data-gf-dlg-save='1']").click();
	assert.equal(saveAttempt, 1);
	assert.match(root.innerHTML, /Conflict Detected/);
	assert.equal(root.querySelector("[data-piece-field='qty_cut']").value, "4");
	assert.equal(root.querySelector("[data-gf-dlg-confirm='1']").disabled, true);

	// Successful save after reviewing conflict enables Confirm once checkbox is checked
	root.querySelector("[data-gf-dlg-save='1']").click();
	assert.equal(saveAttempt, 2);
	const chk = root.querySelector("[data-gf-dlg-confirm-chk='1']");
	chk.checked = true;
	chk.dispatch("change");
	assert.equal(root.querySelector("[data-gf-dlg-confirm='1']").disabled, false);

	// Further edit invalidates reviewed checkbox and disables Confirm again
	root.querySelector("[data-step-field='qty_cut'][data-step-delta='-1']").click();
	assert.equal(root.querySelector("[data-gf-dlg-confirm='1']").disabled, true);

	// Re-apply All Good, save, check review, confirm -> parent dirty form is NOT reloaded
	root.querySelector("[data-piece-all-good='P1']").click();
	root.querySelector("[data-gf-dlg-save='1']").click();
	const chk2 = root.querySelector("[data-gf-dlg-confirm-chk='1']");
	chk2.checked = true;
	chk2.dispatch("change");
	root.querySelector("[data-gf-dlg-confirm='1']").click();
	assert.equal(parentReloaded, 0, "Confirm must preserve dirty parent form edits");
	assert.equal(env.alerts.some((a) => /preserved/i.test(a.message)), true);
});

// ---------------------------------------------------------------------------
// 9. Review Cutting Output dialog — cost omission, cost view, separated
//    Create Draft vs Open SE vs Submit Reviewed, stale draft refresh
// ---------------------------------------------------------------------------

test("Review Cutting Output dialog omits valuation for non-cost roles, shows provisional basis for cost roles, and refreshes stale drafts", () => {
	let reviewCalls = 0;
	let submitArgs = null;
	let failStale = true;
	const makeReviewPayload = (withCosts, movementDs = 0, modified = "2026-12-31 11:00:00") => ({
		cutting_job: "GF-CUT-1",
		job_modified: "2026-12-31 10:50:00",
		movement_modified: modified,
		linked_stock_entry: movementDs === null ? null : "MAT-STE-001",
		movement_docstatus: movementDs,
		is_posted: movementDs === 1,
		measured_waste_area_m2: 3.984401,
		projected_stock_scrap_m2: 3.984,
		posted_scrap_area_m2: movementDs === 1 ? 3.984 : 0,
		remaining_order_demand_qty: 4,
		consumed_sheets: [{
			item_code: "GLS-CLEAR-8MM-3201X2601",
			batch_no: "B-1",
			warehouse: "Raw - Co",
			qty: 1,
			area_m2: 8.325801,
			...(withCosts ? { valuation: { rate: 83258.01, currency: "TZS", basis: "Provisional — Batch Incoming Rate", is_provisional: true } } : {}),
		}],
		good_pieces: [],
		recovered_offcuts: [{ source_sheet_ref: "SHEET-001", length_mm: 1575, width_mm: 2403, warehouse: "Remnants - Co", qty: 1, area_m2: 3.784725 }],
		can_view_costs: withCosts,
		valuation_summary: withCosts ? { total_input_value: 83258.01, currency: "TZS", basis: "Provisional Estimate", is_provisional: true } : undefined,
		can_open_stock_entry: movementDs !== null,
		can_create_draft_movement: movementDs === null,
		can_submit_movement: movementDs === 0,
	});

	// Non-cost operator view
	const envOp = createEnv({
		callImpl: (opts) => {
			if (opts.method.endsWith(".get_cutting_output_review")) {
				reviewCalls += 1;
				opts.callback({ message: makeReviewPayload(false, 0, reviewCalls > 1 ? "2026-12-31 11:05:00" : "2026-12-31 11:00:00") });
			} else if (opts.method.endsWith(".submit_reviewed_cutting_stock_movement")) {
				submitArgs = opts.args;
				if (failStale) {
					failStale = false;
					opts.error({ responseJSON: { exception: "Document modified since review." } });
				} else {
					opts.callback({ message: { ok: true, message: "Submitted" } });
				}
			}
		},
	});
	envOp.ux.openCuttingOutputReviewDialog(envOp.makeFrm());
	const opRoot = envOp.dialogs[0].fields_dict.review_html._root;
	assert.doesNotMatch(opRoot.innerHTML, /Valuation|83258|TZS/);
	assert.match(opRoot.innerHTML, /0\.000 m² \(Unposted\)/);
	// UAT-02: clear stock & GL impact disclosure + unchecked checkbox keeps Submit disabled
	assert.match(opRoot.innerHTML, /Inventory & Ledger Impact/i);
	assert.match(opRoot.innerHTML, /general ledger \(GL\)/i);
	assert.ok(opRoot.querySelector("[data-gf-rev-open-se='1']"));
	const opAck = opRoot.querySelector("[data-gf-rev-ack='1']");
	const opSubmit = opRoot.querySelector("[data-gf-rev-submit='1']");
	assert.ok(opAck);
	assert.equal(opAck.checked, false);
	assert.ok(opSubmit);
	assert.equal(opSubmit.disabled, true);
	assert.equal(opRoot.querySelector("[data-gf-rev-create='1']"), null);

	// Checking acknowledgement enables Submit; clicking disabled submit does not invoke API
	opSubmit.click();
	assert.equal(submitArgs, null, "Unacknowledged submit must not call backend");
	opAck.checked = true;
	opAck.dispatch("change");
	assert.equal(opSubmit.disabled, false);

	// Stale submit passes confirmed=1, triggers alert, automatic refreshReview, and resets checkbox/disabled state
	opSubmit.click();
	assert.equal(submitArgs.confirmed, 1);
	assert.equal(submitArgs.expected_stock_entry_modified, "2026-12-31 11:00:00");
	assert.equal(reviewCalls, 2);
	assert.equal(envOp.alerts.some((a) => /changed since your review/i.test(a.message)), true);
	assert.equal(opRoot.querySelector("[data-gf-rev-ack='1']").checked, false);
	assert.equal(opRoot.querySelector("[data-gf-rev-submit='1']").disabled, true);

	// Authorized cost view shows provisional valuation clearly + separated Create Draft button (no ack gate yet)
	const envCost = createEnv({
		callImpl: (opts) => {
			if (opts.method.endsWith(".get_cutting_output_review")) {
				opts.callback({ message: makeReviewPayload(true, null) });
			}
		},
	});
	envCost.ux.openCuttingOutputReviewDialog(envCost.makeFrm());
	const costRoot = envCost.dialogs[0].fields_dict.review_html._root;
	assert.match(costRoot.innerHTML, /Valuation Summary.*Provisional Estimate/);
	assert.match(costRoot.innerHTML, /83258\.01 TZS/);
	assert.ok(costRoot.querySelector("[data-gf-rev-create='1']"));
	assert.equal(costRoot.querySelector("[data-gf-rev-submit='1']"), null);
	assert.equal(costRoot.querySelector("[data-gf-rev-ack='1']"), null);
});

// ---------------------------------------------------------------------------
// 10. UX-1A.1 Regressions — Frappe v16 dashboard.parent, section safety,
//     error/retry, route switch dedup, Submit prominence, SO hint, Clear Plan
// ---------------------------------------------------------------------------

function makeAppliedWorkspaceContext(jobName, { canRecord = true, primaryKey = "record_results" } = {}) {
	return {
		cutting_job: jobName,
		modified: "2026-12-31 17:21:25.000000",
		states: { document: "Draft", plan: "Applied", execution: "Not Started", stock: "Not Posted" },
		orders: [{ sales_order: "SAL-ORD-2026-00007", sales_order_readable: true, customer: "CUST-EML", customer_readable: true }],
		pieces: [{ length_mm: 1200, width_mm: 800, thickness_mm: 8, qty_planned: 4 }],
		sources: [{ item_code: "GLS-CLEAR-8MM-3201X2601", batch_no: "Glass-8mm00002", qty_consumed: 1 }],
		total_commercial_area_m2: 3.84,
		remaining_order_demand_qty: 0,
		capabilities: { can_record_execution: canRecord, can_cancel: false },
		area_preview: {
			preview_supported: true,
			is_unsaved_preview: false,
			is_posted: false,
			total_actual_cut_area_m2: 0,
			total_broken_area_m2: 0,
			total_actual_remnant_area_m2: 0,
			total_irrecoverable_waste_m2: 0,
			expected_posted_scrap_m2: 0,
		},
		primary_action: canRecord
			? {
				key: primaryKey,
				label: primaryKey === "record_results" ? "Record Cutting Results" : "Optimize Cutting",
				description: "Open the guided cutting results dialog to record good pieces, breakage, and reusable off-cuts.",
				indicator: "blue",
				enabled: true,
			}
			: {
				key: "record_results",
				label: "Awaiting Cutting Operator",
				description: "Hand off to a Cutting Operator to record actual results.",
				indicator: "blue",
				enabled: false,
				handoff_message: "Hand off to a Cutting Operator to record actual results.",
			},
	};
}

test("UX-1A.1 P1: mounts on real Frappe v16 dashboard.parent (no .wrapper), reveals dashboard, keeps essential sections open, and opens Record Cutting Results in 1 click without duplicates", () => {
	// Test elevated persona (System Manager, NO Glass roles) AND Glass Cutting Operator
	for (const roleSet of [["System Manager"], ["Glass Cutting Operator"]]) {
		const env = createEnv({
			roles: roleSet,
			callImpl: (opts) => {
				if (opts.method.endsWith(".get_cutting_job_workspace_context")) {
					opts.callback({ message: makeAppliedWorkspaceContext(opts.args.cutting_job_name, { canRecord: true }) });
				} else if (opts.method.endsWith(".preview_cutting_execution")) {
					opts.callback({
						message: {
							preview_supported: true,
							authoritative_revision: "2026-12-31 17:21:25.000000",
							execution_status: "Not Started",
							pieces: [],
							remnants: [],
						},
					});
				}
			},
		});
		const frm = env.makeFrm({
			name: "GF-CUT-2026-00015",
			execution_status: "Not Started",
			cutting_plan_status: "Applied",
			_toolbarStatus: "Submit",
		});
		assert.equal(frm.dashboard.wrapper, undefined, "Real Frappe v16 FormDashboard has no .wrapper");
		assert.equal(frm._dashRoot.classList.contains("empty-section"), true);

		env.ux.render(frm);

		// Dashboard revealed & workspace mounted with all 4 badges
		assert.ok(frm._dashShown() >= 1);
		assert.equal(frm._dashRoot.classList.contains("empty-section"), false);
		assert.equal(frm._dashRoot.classList.contains("visible-section"), true);
		const wsNodes = frm._dashRoot.querySelectorAll(".gf-ux-workspace");
		assert.equal(wsNodes.length, 1);
		const html = wsNodes[0].innerHTML;
		assert.match(html, /Doc:\s*Draft/);
		assert.match(html, /Plan:\s*Applied/);
		assert.match(html, /Execution:\s*Not Started/);
		assert.match(html, /Stock:\s*Not Posted/);

		// Strictly ONE Record Cutting Results button (no duplicate secondary button!)
		const actionBtns = wsNodes[0].querySelectorAll("[data-gf-ux-action]");
		assert.equal(actionBtns.filter((b) => /record_results|open_results_secondary/.test(b.getAttribute("data-gf-ux-action"))).length, 1);

		// Essential non-collapsible sections are NEVER collapsed!
		for (const sn of ["section_pieces", "section_source_sheets", "section_area_reconciliation"]) {
			assert.equal(frm._sections[sn].collapseCalled, 0, `${sn} must never be collapsed`);
			assert.equal(frm._sections[sn].is_collapsed(), false, `${sn} must stay expanded`);
		}
		// Optional collapsible advanced sections collapse AFTER mount
		assert.equal(frm._sections.section_actual_execution.collapseCalled, 1);
		assert.equal(frm._sections.section_actual_execution.is_collapsed(), true);

		// Premature Submit button cleared on unconfirmed clean draft
		assert.equal(frm._primaryBtnState.cleared, 1);
		assert.equal(frm.toolbar.current_status, null);

		// 1-click opens Record Cutting Results dialog
		wsNodes[0].querySelector("[data-gf-ux-action='record_results']").click();
		assert.equal(env.dialogs.length, 1);
		assert.match(env.dialogs[0].opts.title, /Record Cutting Results/);
	}

	// Read-only Stock User sees handoff without Record Cutting Results action
	const envRo = createEnv({
		roles: ["Glass Stock User"],
		callImpl: (opts) => {
			if (opts.method.endsWith(".get_cutting_job_workspace_context")) {
				opts.callback({ message: makeAppliedWorkspaceContext(opts.args.cutting_job_name, { canRecord: false }) });
			}
		},
	});
	const frmRo = envRo.makeFrm({ name: "GF-CUT-2026-00015", execution_status: "Not Started" });
	envRo.ux.render(frmRo);
	assert.match(frmRo._dashRoot.querySelector(".gf-ux-workspace").innerHTML, /Awaiting Cutting Operator/);
	assert.equal(frmRo._dashRoot.querySelector("[data-gf-ux-action='record_results']"), null);
});

test("UX-1A.1 P1: failed/malformed workspace request leaves ALL sections expanded with actionable Retry button, and respects expanded_by_user", () => {
	let attempt = 0;
	const env = createEnv({
		callImpl: (opts) => {
			if (!opts.method.endsWith(".get_cutting_job_workspace_context")) return;
			attempt += 1;
			if (attempt === 1) {
				opts.error({ responseJSON: { exception: "Server unavailable" } });
			} else if (attempt === 2) {
				opts.callback({ message: { incomplete: true } });
			} else {
				opts.callback({ message: makeAppliedWorkspaceContext(opts.args.cutting_job_name) });
			}
		},
	});
	const frm = env.makeFrm({ name: "GF-CUT-ERR", execution_status: "Not Started" });
	frm._sections.section_optimization.expanded_by_user = true;

	// Attempt 1: server error -> error card with Retry, ZERO sections collapsed
	env.ux.render(frm);
	const ws1 = frm._dashRoot.querySelector(".gf-ux-workspace");
	assert.ok(ws1);
	assert.equal(ws1.classList.contains("gf-ux-workspace-error"), true);
	assert.match(ws1.innerHTML, /Server unavailable/);
	Object.values(frm._sections).forEach((sec) => {
		assert.equal(sec.collapseCalled, 0, `${sec.df.fieldname} must not collapse on error`);
	});

	// Attempt 2: click Retry -> malformed payload -> still error card, ZERO sections collapsed
	ws1.querySelector("[data-gf-ux-retry='1']").click();
	const ws2 = frm._dashRoot.querySelector(".gf-ux-workspace");
	assert.equal(ws2.classList.contains("gf-ux-workspace-error"), true);
	assert.match(ws2.innerHTML, /incomplete data/i);
	Object.values(frm._sections).forEach((sec) => {
		assert.equal(sec.collapseCalled, 0);
	});

	// Attempt 3: click Retry -> valid context -> workspace renders, expanded_by_user respected
	ws2.querySelector("[data-gf-ux-retry='1']").click();
	const ws3 = frm._dashRoot.querySelector(".gf-ux-workspace");
	assert.equal(ws3.classList.contains("gf-ux-workspace-error"), false);
	assert.match(ws3.innerHTML, /Plan:\s*Applied/);
	assert.equal(frm._sections.section_optimization.collapseCalled, 0, "Respect expanded_by_user");
	assert.equal(frm._sections.section_actual_execution.collapseCalled, 1);
	assert.equal(frm._dashRoot.querySelectorAll(".gf-ux-workspace").length, 1);
});

test("UX-1A.1 P1: repeat refresh, route switch CJ-1 -> CJ-2 -> New CJ, and stale response discard keep strictly one workspace", () => {
	const pending = [];
	const env = createEnv({
		callImpl: (opts) => {
			if (opts.method.endsWith(".get_cutting_job_workspace_context")) pending.push(opts);
		},
	});
	const frm = env.makeFrm({ name: "CJ-1", execution_status: "Not Started" });

	// Two rapid refreshes on CJ-1
	env.ux.render(frm);
	env.ux.render(frm);
	pending[1].callback({ message: makeAppliedWorkspaceContext("CJ-1") });
	pending[0].callback({ message: makeAppliedWorkspaceContext("CJ-1-STALE") });
	assert.equal(frm._dashRoot.querySelectorAll(".gf-ux-workspace").length, 1);
	assert.equal(frm._gf_ux_context.cutting_job, "CJ-1");

	// Route switch to CJ-2 -> placeholder replaces CJ-1 immediately, stale CJ-1 ignored
	frm.doc.name = "CJ-2";
	env.ux.render(frm);
	assert.equal(frm._dashRoot.querySelectorAll(".gf-ux-workspace").length, 1);
	assert.match(frm._dashRoot.querySelector(".gf-ux-workspace").innerHTML, /Loading/);
	pending[2].callback({ message: makeAppliedWorkspaceContext("CJ-2") });
	assert.equal(frm._gf_ux_context.cutting_job, "CJ-2");

	// Route switch to New unsaved doc -> workspace cleared completely
	frm.is_new = () => true;
	frm.doc.name = "New Cutting Job 1";
	env.ux.render(frm);
	assert.equal(frm._dashRoot.querySelectorAll(".gf-ux-workspace").length, 0);
	assert.equal(frm._gf_ux_context, null);
});

test("UX-1A.1 P1: preserves Save when dirty and legitimate Submit when execution is Confirmed", () => {
	const env = createEnv();

	// Dirty draft with Save primary button -> NOT cleared
	const dirtyFrm = env.makeFrm({
		execution_status: "Not Started",
		is_dirty: () => true,
		_toolbarStatus: "Save",
	});
	assert.equal(env.ux.syncSubmitButtonProminence(dirtyFrm), false);
	assert.equal(dirtyFrm._primaryBtnState.cleared, 0);

	// Clean Confirmed draft with Submit primary button -> PRESERVED!
	const confFrm = env.makeFrm({
		execution_status: "Confirmed",
		_toolbarStatus: "Submit",
	});
	assert.equal(env.ux.syncSubmitButtonProminence(confFrm), false);
	assert.equal(confFrm._primaryBtnState.cleared, 0);
	assert.equal(confFrm.toolbar.current_status, "Submit");
});

test("UX-1A.1 P2: Sales Order hint mounts above Items grid and on Glass rows for SAL-ORD-2026-00007 (submitted & draft), ignores ordinary items, and preserves doc", () => {
	const env = createEnv();
	const itemsWrapRoot = makeNode("div");
	const gridEl = makeNode("div");
	gridEl.className = "form-grid";
	itemsWrapRoot.appendChild(gridEl);
	const itemsWrapJq = makeFakeJq("");
	itemsWrapJq[0] = itemsWrapRoot;

	const glassRowDoc = {
		name: "h077f3re0c",
		idx: 1,
		item_code: "GLS-CLEAR-8MM-1200X800-POL-HOL02-TMP",
		gf_is_glass_item: 1,
		gf_from_glass_specification: 1,
		qty: 3.84,
		uom: "Square Meter",
		stock_uom: "Nos",
		conversion_factor: 1.041666667,
		stock_qty: 4.0,
		gf_area_m2: 0.96,
		gf_total_area_m2: 0.96, // stale single-piece value from live preprod!
		rate: 50000,
	};
	const ordinaryRowDoc = {
		name: "ord0001",
		idx: 2,
		item_code: "ORDINARY-CRATE",
		gf_is_glass_item: 0,
		gf_from_glass_specification: 0,
		qty: 2,
		uom: "Nos",
		stock_uom: "Nos",
		stock_qty: 2,
		rate: 15000,
	};

	function makeGridRow(doc) {
		const rowEl = makeNode("div");
		const qtyCol = makeNode("div");
		const staticArea = makeNode("div");
		staticArea.className = "static-area";
		qtyCol.appendChild(staticArea);
		rowEl.appendChild(qtyCol);
		return { doc, row: rowEl, columns: { qty: qtyCol }, _static: staticArea };
	}

	const gRow = makeGridRow(glassRowDoc);
	const oRow = makeGridRow(ordinaryRowDoc);

	const soFrm = env.makeFrm({
		doctype: "Sales Order",
		name: "SAL-ORD-2026-00007",
		docstatus: 1, // submitted read-only!
		items: [glassRowDoc, ordinaryRowDoc],
	});
	// Connections tab dashboard has NO `.wrapper` AND shouldn't receive the banner!
	soFrm.fields_dict.items = {
		$wrapper: itemsWrapJq,
		grid: { grid_rows: [gRow, oRow] },
	};
	soFrm.$wrapper = makeFakeJq("");

	const snapshot = JSON.stringify(soFrm.doc);
	env.registered["Sales Order"].refresh(soFrm);

	// Form-level banner sits above Items grid on Details tab with exact "4 Nos · 3.84 m²"
	const banner = itemsWrapRoot.querySelector(".gf-ux-so-hint");
	assert.ok(banner, "Banner must mount above Items grid");
	assert.match(banner.innerHTML, /4 Nos · 3\.84 m²/);
	assert.equal(soFrm._dashRoot.querySelector(".gf-ux-so-hint"), null, "Must NOT hide in Connections dashboard tab");

	// Glass row gets display-only pill; ordinary row gets NONE
	const gPill = gRow._static.querySelector(".gf-ux-so-row-hint");
	assert.ok(gPill, "Glass row must display row hint");
	assert.equal(gPill.textContent, "4 Nos · 3.84 m²");
	assert.equal(oRow._static.querySelector(".gf-ux-so-row-hint"), null, "Ordinary row must have NO glass hint");

	// Re-render grid row event does not duplicate pills
	soFrm.$wrapper.trigger("grid-row-render");
	assert.equal(gRow._static.querySelectorAll(".gf-ux-so-row-hint").length, 1);

	// Document untouched byte-for-byte
	assert.equal(JSON.stringify(soFrm.doc), snapshot);

	// Editable draft row update triggers hint refresh cleanly
	soFrm.doc.docstatus = 0;
	glassRowDoc.qty = 4.8;
	glassRowDoc.stock_qty = 5.0;
	env.registered["Sales Order Item"].qty(soFrm);
	assert.match(itemsWrapRoot.querySelector(".gf-ux-so-hint").innerHTML, /5 Nos · 4\.80 m²/);
	assert.equal(gRow._static.querySelector(".gf-ux-so-row-hint").textContent, "5 Nos · 4.80 m²");
});

test("UX-1A.1 P2: Clear Plan dialog explicitly explains retained Qty Assigned and supported draft release path", () => {
	const env = createEnv({
		callImpl: (opts) => {
			if (opts.method.endsWith(".preview_clear_cutting_plan")) {
				opts.callback({
					message: {
						can_clear: true,
						rows_to_remove: [{ row_key: "SHEET-001", reason: "Generated" }],
						rows_to_restore: [],
						rows_preserved: [],
						conflicts: [],
					},
				});
			}
		},
	});
	const frm = env.makeFrm({ execution_status: "Not Started" });
	env.opt.openClearDialog(frm);
	assert.equal(env.confirms.length, 1);
	assert.match(env.confirms[0].msg, /Qty Assigned.*retained/i);
	assert.match(env.confirms[0].msg, /set Qty Assigned to 0/i);
});

test("UAT-04: Re-optimize gives actionable prerequisite guidance instead of silent no-op and blocks duplicate in-flight calls", () => {
	let runCalls = 0;
	const env = createEnv({
		callImpl: (opts) => {
			if (opts.method.endsWith(".run_cutting_optimization")) {
				runCalls += 1;
				// Intentionally leave callback pending on first run to verify duplicate guard
			}
		},
	});

	// 1. Dirty unsaved grid edit -> Save Required guidance
	const dirtyFrm = env.makeFrm({ pieces: [{ qty_required: 4, qty_assigned: 4 }], source_sheets: [] });
	dirtyFrm.is_dirty = () => true;
	env.opt.runOptimization(dirtyFrm);
	assert.equal(runCalls, 0);
	assert.equal(env.msgprints.at(-1).title, "Save Required");

	// 2. Empty pieces -> Fetch Glass Pieces guidance
	const noPiecesFrm = env.makeFrm({ pieces: [], source_sheets: [] });
	env.opt.runOptimization(noPiecesFrm);
	assert.equal(runCalls, 0);
	assert.equal(env.msgprints.at(-1).title, "Glass Pieces Required");
	assert.match(env.msgprints.at(-1).message, /Fetch Glass Pieces/);

	// 3. Zeroed qty_assigned = 0 -> No Assignable Glass Pieces guidance
	const zeroAssignedFrm = env.makeFrm({ pieces: [{ qty_required: 4, qty_assigned: 0 }], source_sheets: [] });
	env.opt.runOptimization(zeroAssignedFrm);
	assert.equal(runCalls, 0);
	assert.equal(env.msgprints.at(-1).title, "No Assignable Glass Pieces");
	assert.match(env.msgprints.at(-1).message, /Qty Assigned/);

	// 4. Restored qty_assigned = 4 but no source sheets -> explicit Select Glass Sheets alert + dialog notice
	const noSourcesFrm = env.makeFrm({ pieces: [{ qty_required: 4, qty_assigned: 4 }], source_sheets: [] });
	env.opt.runOptimization(noSourcesFrm);
	assert.equal(runCalls, 0);
	assert.equal(env.alerts.some((a) => /Select Glass Sheets/i.test(a.message)), true);
	const srcDlg = env.dialogs.at(-1);
	assert.ok(srcDlg, "Source selector dialog must open with guidance");
	assert.match(srcDlg.fields_dict.candidates_html._root.innerHTML, /Select Glass Sheets/i);

	// 5. Valid source sheet + duplicate click guard while in flight
	const readyFrm = env.makeFrm({
		pieces: [{ qty_required: 4, qty_assigned: 4 }],
		source_sheets: [{ item_code: "GLS-RAW-1", warehouse: "Raw - Co", batch_no: "B-1", source_role: "Raw Sheet", qty_consumed: 1 }],
	});
	env.opt.runOptimization(readyFrm);
	env.opt.runOptimization(readyFrm);
	assert.equal(runCalls, 1, "Duplicate click while in-flight must not start a second solver run");
});

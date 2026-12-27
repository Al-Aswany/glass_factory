import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SPEC_JS_PATH = path.resolve(
	__dirname,
	"../../doctype/glass_product_specification/glass_product_specification.js"
);
const SPEC_JS_SOURCE = fs.readFileSync(SPEC_JS_PATH, "utf8");

const PREVIEW_METHOD =
	"glass_factory.glass_factory.doctype.glass_product_specification.glass_product_specification.preview_spec_pricing";

const EDITABLE_FIELDS = [
	"length_mm",
	"width_mm",
	"qty",
	"waste_percent",
	"manual_selling_rate_per_m2",
	"hole_count",
	"special_hole_count",
	"slot_count",
	"special_slot_count",
];

const CALCULATED_FIELDS = [
	"glass_type",
	"thickness_mm",
	"raw_sheet_length_mm",
	"raw_sheet_width_mm",
	"raw_sheet_area_m2",
	"area_m2",
	"total_area_m2",
	"raw_cost_per_finished_piece",
	"adjusted_material_cost_per_piece",
	"processing_amount_per_piece",
	"processing_cost_per_piece",
	"calculated_amount_per_piece",
	"selling_rate_per_m2",
	"rate_per_piece",
	"amount",
	"estimated_cost_per_piece",
	"gross_profit_per_piece",
	"gross_profit_percent",
	"total_gross_profit",
	"status",
];

const INT_FIELDS = new Set([
	"hole_count",
	"special_hole_count",
	"slot_count",
	"special_slot_count",
]);

function makeEventTarget(tagName = "DIV", attrs = {}) {
	const listeners = new Map();
	const el = {
		tagName,
		attrs: { ...attrs },
		value: "",
		disabled: false,
		readOnly: false,
		children: [],
		parentNode: null,
		isConnected: true,
		selectionStart: 0,
		selectionEnd: 0,
		selectCalls: 0,
		getAttribute(name) {
			return Object.prototype.hasOwnProperty.call(el.attrs, name) ? el.attrs[name] : null;
		},
		setAttribute(name, val) {
			el.attrs[name] = String(val);
		},
		closest(selector) {
			let cur = el;
			while (cur) {
				if (selector === ".primary-action" && cur.attrs.class?.includes("primary-action")) {
					return cur;
				}
				if (selector === "[data-name]" && cur.attrs["data-name"]) {
					return cur;
				}
				cur = cur.parentNode;
			}
			return null;
		},
		appendChild(child) {
			child.parentNode = el;
			el.children.push(child);
			return child;
		},
		replaceChildren(newChildren) {
			el.children.forEach((c) => {
				c.parentNode = null;
				c.isConnected = false;
			});
			el.children = [];
			newChildren.forEach((c) => el.appendChild(c));
		},
		addEventListener(type, fn) {
			const list = listeners.get(type) || [];
			list.push(fn);
			listeners.set(type, list);
		},
		removeEventListener(type, fn) {
			const list = listeners.get(type) || [];
			listeners.set(
				type,
				list.filter((f) => f !== fn)
			);
		},
		dispatchEvent(type, eventObj = {}, selectorMatch = null) {
			const ev = { type, target: el, ...eventObj };
			// Bubble from target up to root
			let cur = el;
			while (cur) {
				const list = cur._listeners.get(type) || [];
				for (const entry of [...list]) {
					if (!entry.selector) {
						entry.fn.call(cur, ev);
					} else if (selectorMatch ? selectorMatch(ev.target, entry.selector) : ev.target.closest(entry.selector)) {
						entry.fn.call(ev.target.closest(entry.selector), ev);
					}
				}
				cur = cur.parentNode;
			}
		},
		focus() {
			// Handled by harness.focus(el)
		},
		select() {
			el.selectCalls += 1;
			el.selectionStart = 0;
			el.selectionEnd = String(el.value).length;
		},
		_listeners: listeners,
	};
	// Normalize direct addEventListener entries to { selector: null, fn }
	el.addEventListener = (type, fn) => {
		const list = listeners.get(type) || [];
		list.push({ selector: null, fn });
		listeners.set(type, list);
	};
	el.removeEventListener = (type, fn) => {
		const list = listeners.get(type) || [];
		listeners.set(
			type,
			list.filter((entry) => entry.fn !== fn)
		);
	};
	return el;
}

function makeJQueryWrapper(el) {
	return {
		0: el,
		length: el ? 1 : 0,
		val(next) {
			if (next === undefined) return el.value;
			el.value = next === null || next === undefined ? "" : String(next);
			return this;
		},
		on(events, selectorOrFn, maybeFn) {
			const selector = typeof selectorOrFn === "string" ? selectorOrFn : null;
			const fn = selector ? maybeFn : selectorOrFn;
			String(events)
				.split(/\s+/)
				.filter(Boolean)
				.forEach((rawEv) => {
					const [type, ns = ""] = rawEv.split(".");
					const list = el._listeners.get(type) || [];
					list.push({ selector, fn, ns });
					el._listeners.set(type, list);
				});
			return this;
		},
		off(events) {
			String(events)
				.split(/\s+/)
				.filter(Boolean)
				.forEach((rawEv) => {
					const [type, ns = ""] = rawEv.split(".");
					const list = el._listeners.get(type) || [];
					el._listeners.set(
						type,
						list.filter((entry) => (ns ? entry.ns !== ns : entry.type !== type))
					);
				});
			return this;
		},
		trigger(type) {
			el.dispatchEvent(type);
			return this;
		},
		html(markup) {
			// Simulate Frappe button.dress() -> $el.html(content_html(opts)):
			// destroys and replaces all child <span> nodes.
			const span = makeEventTarget("SPAN", { class: "es-button__label", text: markup });
			el.replaceChildren([span]);
			return this;
		},
	};
}

function createDomHarness() {
	const handlers = {};
	const pendingCalls = [];
	const timers = new Map();
	const microtasks = [];
	let nextTimerId = 1;
	let nowMs = 0;

	const docState = { activeElement: null };
	const saveCalls = [];
	let layoutRefreshCalls = 0;
	let frmRefreshFieldsCalls = 0;
	let primaryButtonHtmlReplaces = 0;
	let dirtyCalls = 0;

	const cint = (v, def) => {
		if (v === true) return 1;
		if (v === false) return 0;
		let s = String(v ?? "").trim();
		if (s !== "0") s = s.replace(/^0+/, "");
		const n = parseInt(s, 10);
		if (Number.isNaN(n)) return def === undefined ? 0 : def;
		return n;
	};
	const flt = (v, p) => {
		const cleaned = typeof v === "string" ? v.replace(/,/g, "").trim() : v;
		const n = parseFloat(cleaned);
		if (!Number.isFinite(n)) return 0;
		if (p === undefined) return n;
		const factor = 10 ** p;
		return Math.round(n * factor) / factor;
	};

	const ctx = {
		console,
		Promise,
		JSON,
		Math,
		Object,
		Array,
		Set,
		Map,
		RegExp,
		Error,
		Number,
		String,
		Boolean,
		parseInt,
		parseFloat,
		document: docState,
		cur_frm: null,
		locals: {},
		window: { glass_factory: { sync: { spec_transaction_buttons_visible: () => false } } },
		$: (target) => (target && target[0] ? target : makeJQueryWrapper(target)),
		__: (str, args) =>
			args ? args.reduce((acc, v, i) => acc.replace(`{${i}}`, String(v)), str) : str,
		cint,
		flt,
		format_currency: (v, c) => `${c} ${v}`,
		setTimeout: (fn, delay = 0) => {
			const id = nextTimerId++;
			timers.set(id, { id, fn, runAt: nowMs + delay });
			return id;
		},
		clearTimeout: (id) => {
			timers.delete(id);
		},
		frappe: {
			ui: {
				form: {
					on(doctype, eventsOrField, maybeHandler) {
						handlers[doctype] = handlers[doctype] || {};
						if (typeof eventsOrField === "string") {
							handlers[doctype][eventsOrField] = maybeHandler;
						} else {
							Object.assign(handlers[doctype], eventsOrField);
						}
					},
				},
			},
			model: {
				set_value(cdt, cdn, field, value) {
					const d = ctx.locals[cdt] && ctx.locals[cdt][cdn];
					if (d) d[field] = value;
				},
			},
			router: { on() {} },
			get_route: () => ["Form", "Glass Product Specification", "new-spec-1"],
			show_alert() {},
			msgprint() {},
			confirm: (_m, yes) => yes && yes(),
			call(opts) {
				const record = {
					method: opts.method,
					args: opts.args || {},
					parsedSpecData:
						opts.args && opts.args.spec_data ? JSON.parse(opts.args.spec_data) : null,
					settled: false,
					resolve(message) {
						if (record.settled) return;
						record.settled = true;
						opts.callback?.({ message });
					},
				};
				pendingCalls.push(record);
				return Promise.resolve({ message: null });
			},
		},
	};

	vm.createContext(ctx);
	vm.runInContext(SPEC_JS_SOURCE, ctx, { filename: "glass_product_specification.js" });

	function advanceTimers(ms) {
		const target = nowMs + ms;
		while (true) {
			let earliest = null;
			for (const entry of timers.values()) {
				if (entry.runAt <= target && (!earliest || entry.runAt < earliest.runAt)) {
					earliest = entry;
				}
			}
			if (!earliest) break;
			timers.delete(earliest.id);
			nowMs = earliest.runAt;
			earliest.fn();
		}
		nowMs = target;
	}

	function flushMicrotasks() {
		while (microtasks.length) {
			const fn = microtasks.shift();
			fn();
		}
	}

	function makeSpecForm(overrides = {}) {
		const doc = {
			doctype: "Glass Product Specification",
			name: "new-spec-1",
			__islocal: 1,
			__unsaved: 0,
			docstatus: 0,
			status: "Draft",
			company: "EAGLE MANUFACTURING LIMITED",
			currency: "TZS",
			price_list: "Standard Selling",
			raw_sheet_item: "GLS-CLEAR-8MM-3201X2601",
			length_mm: 3000,
			width_mm: 2000,
			qty: 1,
			polish: 1,
			bevel: 1,
			temper: 0,
			sandblast: 0,
			laminate: 0,
			hole_count: 0,
			special_hole_count: 0,
			slot_count: 0,
			special_slot_count: 0,
			waste_percent: 4.94,
			manual_selling_rate_per_m2: 0,
			operation_pricing: [],
			...overrides,
		};
		ctx.locals[doc.doctype] = ctx.locals[doc.doctype] || {};
		ctx.locals[doc.doctype][doc.name] = doc;

		// Build page wrapper & primary Save button with real child <span>
		const pageWrapperEl = makeEventTarget("DIV", { class: "page-wrapper" });
		const btnEl = makeEventTarget("BUTTON", { class: "btn btn-primary primary-action" });
		const labelSpan = makeEventTarget("SPAN", { class: "es-button__label", text: "Save" });
		btnEl.appendChild(labelSpan);
		pageWrapperEl.appendChild(btnEl);
		const $pageWrapper = makeJQueryWrapper(pageWrapperEl);
		const $btn = makeJQueryWrapper(btnEl);

		const fields_dict = {};
		const controlRefreshCounts = {};

		function makeControl(fieldname, editable) {
			controlRefreshCounts[fieldname] = 0;
			const inputEl = makeEventTarget("INPUT", {
				type: "text",
				"data-fieldname": fieldname,
			});
			inputEl.value = doc[fieldname] === undefined || doc[fieldname] === null ? "" : String(doc[fieldname]);
			const $input = makeJQueryWrapper(inputEl);

			const ctrl = {
				df: { fieldname, fieldtype: INT_FIELDS.has(fieldname) ? "Int" : "Float" },
				disp_status: editable ? "Write" : "Read",
				input: inputEl,
				$input,
				value: doc[fieldname],
				last_value: doc[fieldname],
				get_input_value: () => inputEl.value,
				parse(raw) {
					const s = String(raw ?? "").trim();
					if (INT_FIELDS.has(fieldname)) {
						return cint(s.replace(/,/g, ""), null);
					}
					const cleaned = s.replace(/,/g, "");
					return Number.isNaN(parseFloat(cleaned)) ? null : flt(cleaned);
				},
				refresh() {
					controlRefreshCounts[fieldname] += 1;
					const v = doc[fieldname];
					ctrl.value = v;
					inputEl.value = v === undefined || v === null ? "" : String(v);
				},
			};

			if (editable) {
				// Exact Frappe v16 ControlInt/ControlFloat behavior:
				// trigger_change_on_input_event = false; commit only on change/blur via run_serially.
				$input.on("change", () => {
					const parsed = ctrl.parse(inputEl.value);
					if (doc[fieldname] === parsed) {
						return; // base_control.js:232 short-circuit!
					}
					microtasks.push(() => {
						doc[fieldname] = parsed;
						ctrl.value = parsed;
						frm.dirty();
						trigger(frm, fieldname);
					});
				});
			}

			return ctrl;
		}

		EDITABLE_FIELDS.forEach((f) => {
			fields_dict[f] = makeControl(f, true);
		});
		CALCULATED_FIELDS.forEach((f) => {
			fields_dict[f] = makeControl(f, false);
		});

		const layout = {
			refresh() {
				layoutRefreshCalls += 1;
				Object.values(fields_dict).forEach((ctrl) => ctrl.refresh());
				if (docState.activeElement && docState.activeElement.tagName === "INPUT") {
					docState.activeElement.select();
				}
			},
		};

		const frm = {
			doctype: doc.doctype,
			doc,
			is_saving: false,
			is_new: () => Boolean(doc.__islocal),
			fields_dict,
			layout,
			page: {
				wrapper: $pageWrapper,
				btn_primary: $btn,
				set_indicator() {},
			},
			set_query() {},
			set_df_property() {},
			add_custom_button() {},
			reload_doc() {},
			refresh_field(fname) {
				fields_dict[fname]?.refresh();
			},
			refresh_fields() {
				// Exact Frappe v16 bug vector: ignores arguments and refreshes entire layout!
				frmRefreshFieldsCalls += 1;
				layout.refresh(doc);
			},
			dirty() {
				dirtyCalls += 1;
				doc.__unsaved = 1;
				// Exact Frappe v16 toolbar.js:889 -> page.js:333 -> button.js:201 behavior:
				// replaces inner <span> via $btn.html(...)!
				primaryButtonHtmlReplaces += 1;
				$btn.html("Save");
			},
			save() {
				trigger(frm, "validate");
				trigger(frm, "before_save");
				saveCalls.push(JSON.parse(JSON.stringify(doc)));
				return Promise.resolve();
			},
			call() {
				throw new Error("frm.call must not be invoked during preview or input edits");
			},
			set_value(field, val) {
				doc[field] = val;
				fields_dict[field]?.refresh();
				if (typeof handlers["Glass Product Specification"][field] === "function") {
					trigger(frm, field);
				}
			},
			__btnEl: btnEl,
			__controlRefreshCounts: controlRefreshCounts,
		};

		ctx.cur_frm = frm;
		trigger(frm, "onload");
		trigger(frm, "refresh");
		return frm;
	}

	function trigger(frm, event, ...args) {
		const fn = handlers["Glass Product Specification"][event];
		if (typeof fn === "function") {
			return fn(frm, ...args);
		}
	}

	function focusField(frm, fieldname) {
		docState.activeElement = frm.fields_dict[fieldname].input;
	}

	function typeInField(frm, fieldname, value) {
		const el = frm.fields_dict[fieldname].input;
		docState.activeElement = el;
		el.value = String(value);
		el.dispatchEvent("input");
	}

	function blurField(frm, fieldname) {
		const el = frm.fields_dict[fieldname].input;
		if (docState.activeElement === el) {
			docState.activeElement = null;
		}
		el.dispatchEvent("blur");
		el.dispatchEvent("change");
	}

	function clickPrimaryButtonWithChromiumSemantics(frm) {
		// Find current inner <span> inside Save button (what user physically presses)
		const pressedSpan = frm.__btnEl.children[0];
		assert.ok(pressedSpan, "Save button must have inner label <span>");
		assert.equal(pressedSpan.isConnected, true);

		// 1. mousedown fires on pressedSpan (bubbles to .primary-action BEFORE blur)
		pressedSpan.dispatchEvent("mousedown");

		// 2. Default action of mousedown blurs currently focused <input> -> change runs
		const active = docState.activeElement;
		if (active && active !== frm.__btnEl) {
			docState.activeElement = null;
			active.dispatchEvent("blur");
			active.dispatchEvent("change");
		}
		flushMicrotasks();

		// 3. mouseup fires; Chromium ONLY fires click if pressedSpan was NOT detached/replaced!
		const targetSurvived = pressedSpan.isConnected && frm.__btnEl.children.includes(pressedSpan);
		if (targetSurvived) {
			frm.save();
		}
		return targetSurvived;
	}

	function previewCalls() {
		return pendingCalls.filter((c) => c.method === PREVIEW_METHOD);
	}

	return {
		ctx,
		docState,
		saveCalls,
		timers,
		previewCalls,
		advanceTimers,
		flushMicrotasks,
		makeSpecForm,
		trigger,
		focusField,
		typeInField,
		blurField,
		clickPrimaryButtonWithChromiumSemantics,
		stats: () => ({
			layoutRefreshCalls,
			frmRefreshFieldsCalls,
			primaryButtonHtmlReplaces,
			dirtyCalls,
		}),
	};
}

test("rapid hole_count -> slot_count (3/2 -> 4/3): preview never calls frm.refresh_fields or wipes focused slot_count", () => {
	const h = createDomHarness();
	const frm = h.makeSpecForm({ hole_count: 3, slot_count: 2, waste_percent: 4.94 });

	// User edits hole_count to 4 and blurs to slot_count
	h.focusField(frm, "hole_count");
	h.typeInField(frm, "hole_count", "4");
	h.blurField(frm, "hole_count");
	h.flushMicrotasks();
	h.advanceTimers(180);

	assert.equal(h.previewCalls().length, 1);
	const req1 = h.previewCalls()[0];
	assert.equal(req1.parsedSpecData.hole_count, 4);
	assert.equal(req1.parsedSpecData.slot_count, 2);

	// User focuses slot_count and types "3" WITHOUT blurring/Tabbing yet
	// (frm.doc.slot_count is STILL 2 — exact Frappe ControlInt behavior!)
	h.typeInField(frm, "slot_count", "3");
	assert.equal(frm.doc.slot_count, 2);
	assert.equal(frm.fields_dict.slot_count.input.value, "3");

	// Stale req1 for (4, 2) arrives while slot_count is still focused with uncommitted "3"
	req1.resolve({
		amount: 138000,
		processing_cost_per_piece: 16900,
		estimated_cost_per_piece: 80018.03,
	});

	assert.equal(frm.fields_dict.slot_count.input.value, "3", "Live DOM slot_count must NOT be wiped back to 2");
	assert.equal(h.stats().frmRefreshFieldsCalls, 0, "frm.refresh_fields() must NEVER be called");
	assert.equal(h.stats().layoutRefreshCalls, 0, "layout.refresh() must NEVER be called");
	assert.equal(frm.__controlRefreshCounts.slot_count, 0, "Editable slot_count must NOT be refreshed");
	assert.equal(frm.__controlRefreshCounts.hole_count, 0, "Editable hole_count must NOT be refreshed");
	assert.equal(frm.doc.amount, undefined, "Stale (4,2) response must be rejected");

	// Latest preview fires with live DOM snapshot (4, 3) even BEFORE blur/Tab!
	h.advanceTimers(180);
	assert.equal(h.previewCalls().length, 2);
	const req2 = h.previewCalls()[1];
	assert.equal(req2.parsedSpecData.hole_count, 4);
	assert.equal(req2.parsedSpecData.slot_count, 3);

	req2.resolve({
		amount: 141499.98,
		processing_cost_per_piece: 18100,
		estimated_cost_per_piece: 81218.03,
	});
	assert.equal(frm.fields_dict.slot_count.input.value, "3");
	assert.equal(frm.doc.amount, 141499.98);
	assert.equal(frm.doc.processing_cost_per_piece, 18100);
	assert.equal(frm.fields_dict.amount.input.value, "141499.98");
	assert.equal(h.stats().frmRefreshFieldsCalls, 0);
	assert.equal(frm.__controlRefreshCounts.slot_count, 0);
});

test("rapid consecutive 0/0 -> 3/2 preserves slot_count=2 and updates only calculated fields", () => {
	const h = createDomHarness();
	const frm = h.makeSpecForm({ hole_count: 0, slot_count: 0, waste_percent: 4.94 });

	h.typeInField(frm, "hole_count", "3");
	h.blurField(frm, "hole_count");
	h.flushMicrotasks();
	h.advanceTimers(180);
	const req1 = h.previewCalls()[0];

	h.typeInField(frm, "slot_count", "2");
	req1.resolve({ amount: 129499.98, processing_cost_per_piece: 14000 });
	assert.equal(frm.fields_dict.slot_count.input.value, "2");
	assert.equal(h.stats().frmRefreshFieldsCalls, 0);

	h.advanceTimers(180);
	const req2 = h.previewCalls()[1];
	assert.equal(req2.parsedSpecData.hole_count, 3);
	assert.equal(req2.parsedSpecData.slot_count, 2);
	req2.resolve({ amount: 136500, processing_cost_per_piece: 16400, estimated_cost_per_piece: 79518.03 });

	assert.equal(frm.fields_dict.slot_count.input.value, "2");
	assert.equal(frm.doc.amount, 136500);
	assert.equal(frm.doc.estimated_cost_per_piece, 79518.03);
	assert.equal(h.saveCalls.length, 0, "Preview must never auto-save");
});

test("immediate first-click Save while slot_count is actively focused saves on Click #1", () => {
	const h = createDomHarness();
	const frm = h.makeSpecForm({ hole_count: 4, slot_count: 2, waste_percent: 4.94 });

	// User types "3" into slot_count and immediately clicks the inner <span> of Save
	h.typeInField(frm, "slot_count", "3");
	assert.equal(h.timers.size, 1);

	const clickedOnFirstTry = h.clickPrimaryButtonWithChromiumSemantics(frm);
	assert.equal(clickedOnFirstTry, true, "Save button <span> must NOT be destroyed between mousedown and mouseup");
	assert.equal(h.stats().primaryButtonHtmlReplaces, 0, "toolbar/button.html() must NOT fire during mousedown->blur");
	assert.equal(h.saveCalls.length, 1, "Save MUST succeed on the very first click");
	assert.equal(h.saveCalls[0].hole_count, 4);
	assert.equal(h.saveCalls[0].slot_count, 3);
	assert.equal(h.saveCalls[0].__unsaved, 1);
	assert.equal(h.timers.size, 0, "Pending preview debounce timer must be cancelled");
});

test("Ctrl+S synchronous blur + save flushes uncommitted slot_count before run_serially microtasks", () => {
	const h = createDomHarness();
	const frm = h.makeSpecForm({ hole_count: 4, slot_count: 2, waste_percent: 4.94 });

	h.typeInField(frm, "slot_count", "3");
	// Exact frappe/ui/keyboard.js:206-208 sequence: blur(), then immediate save()
	h.blurField(frm, "slot_count");
	// NOTE: intentionally NOT calling h.flushMicrotasks() yet!
	frm.save();

	assert.equal(h.saveCalls.length, 1);
	assert.equal(h.saveCalls[0].slot_count, 3, "validate/before_save must flush live DOM input synchronously");
});

test("immediate first-click Save flushes waste_percent, formatted manual_selling_rate_per_m2, and operation rate cell", () => {
	const h = createDomHarness();
	const frm = h.makeSpecForm({
		waste_percent: 0,
		manual_selling_rate_per_m2: 0,
		operation_pricing: [
			{
				doctype: "Glass Spec Operation Pricing",
				name: "op-row-1",
				operation: "Polish",
				quantity: 10,
				default_rate: 1500,
				rate: 1500,
				amount: 15000,
				is_overridden: 1,
				source: "Settings",
			},
		],
	});

	// 1. waste_percent -> "4.94"
	h.typeInField(frm, "waste_percent", "4.94");
	assert.equal(h.clickPrimaryButtonWithChromiumSemantics(frm), true);
	assert.equal(h.saveCalls[0].waste_percent, 4.94);

	// 2. manual_selling_rate_per_m2 -> "25,000" (comma-formatted!)
	h.typeInField(frm, "manual_selling_rate_per_m2", "25,000");
	assert.equal(h.clickPrimaryButtonWithChromiumSemantics(frm), true);
	assert.equal(h.saveCalls[1].manual_selling_rate_per_m2, 25000);

	// 3. child operation_pricing rate input actively focused
	const rowEl = makeEventTarget("DIV", { "data-name": "op-row-1" });
	const rateEl = makeEventTarget("INPUT", { "data-fieldname": "rate" });
	rateEl.value = "2,000";
	rowEl.appendChild(rateEl);
	h.docState.activeElement = rateEl;

	assert.equal(h.clickPrimaryButtonWithChromiumSemantics(frm), true);
	assert.equal(h.saveCalls[2].operation_pricing[0].rate, 2000);
	assert.equal(h.saveCalls[2].operation_pricing[0].amount, 20000);
	assert.equal(h.saveCalls[2].operation_pricing[0].source, "Manual");
});

test("clicking primary action on an untouched clean draft does NOT mark __unsaved=1", () => {
	const h = createDomHarness();
	const frm = h.makeSpecForm({ name: "GF-SPEC-2026-00008", __islocal: 0, __unsaved: 0, hole_count: 3, slot_count: 2 });

	const survived = h.clickPrimaryButtonWithChromiumSemantics(frm);
	assert.equal(survived, true);
	assert.equal(frm.doc.__unsaved, 0, "Untouched clean draft must remain clean");
	assert.equal(h.stats().dirtyCalls, 0);
});

test("mid-typing incomplete decimal '4.' never reformats input or dispatches malformed preview", () => {
	const h = createDomHarness();
	const frm = h.makeSpecForm({ waste_percent: 0 });

	h.typeInField(frm, "waste_percent", "4.");
	h.advanceTimers(300);
	assert.equal(frm.fields_dict.waste_percent.input.value, "4.");
	assert.equal(h.previewCalls().length, 0, "Malformed mid-typing preview must not dispatch");

	h.typeInField(frm, "waste_percent", "4.94");
	h.advanceTimers(180);
	assert.equal(h.previewCalls().length, 1);
	assert.equal(h.previewCalls()[0].parsedSpecData.waste_percent, 4.94);
});

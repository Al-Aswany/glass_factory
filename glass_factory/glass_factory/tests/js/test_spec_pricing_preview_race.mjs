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

function createHarness() {
	const handlers = {};
	const pendingCalls = [];
	const timers = new Map();
	let nextTimerId = 1;
	let nowMs = 0;

	const routerHandlers = {};
	let currentRoute = ["Form", "Glass Product Specification", "new-spec-1"];

	const locals = {};
	const alerts = [];
	const msgprints = [];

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
		cur_frm: null,
		locals,
		window: { glass_factory: { sync: { spec_transaction_buttons_visible: () => false } } },
		__: (str, args) =>
			args ? args.reduce((acc, v, i) => acc.replace(`{${i}}`, String(v)), str) : str,
		cint: (v) => parseInt(v, 10) || 0,
		flt: (v, p) => {
			const n = parseFloat(v);
			if (!Number.isFinite(n)) return 0;
			if (p === undefined) return n;
			const factor = 10 ** p;
			return Math.round(n * factor) / factor;
		},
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
					if (locals[cdt] && locals[cdt][cdn]) {
						locals[cdt][cdn][field] = value;
					}
				},
			},
			router: {
				on(event, fn) {
					routerHandlers[event] = routerHandlers[event] || [];
					routerHandlers[event].push(fn);
				},
			},
			get_route: () => currentRoute,
			show_alert: (a) => alerts.push(a),
			msgprint: (m) => msgprints.push(m),
			confirm: (_m, yes) => yes && yes(),
			call(opts) {
				const record = {
					method: opts.method,
					args: opts.args || {},
					parsedSpecData:
						opts.args && opts.args.spec_data ? JSON.parse(opts.args.spec_data) : null,
					resolve(message) {
						if (record.settled) return;
						record.settled = true;
						if (opts.callback) {
							opts.callback({ message });
						}
					},
					settled: false,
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

	function makeForm(overrides = {}) {
		const doc = {
			doctype: "Glass Product Specification",
			name: "new-spec-1",
			__islocal: 1,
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
		locals[doc.doctype] = locals[doc.doctype] || {};
		locals[doc.doctype][doc.name] = doc;

		const frmCalls = [];
		const refreshedFields = [];
		const refreshFieldsCalls = [];
		const frm = {
			doctype: doc.doctype,
			doc,
			is_saving: false,
			is_new: () => Boolean(doc.__islocal),
			set_query() {},
			set_df_property() {},
			add_custom_button() {},
			page: { set_indicator() {} },
			fields_dict: {},
			refresh_field(field) {
				refreshedFields.push([field]);
			},
			refresh_fields(fields) {
				refreshFieldsCalls.push(fields);
				refreshedFields.push([...(fields || [])]);
			},
			reload_doc() {},
			set_value(field, val) {
				doc[field] = val;
				if (typeof handlers["Glass Product Specification"][field] === "function") {
					trigger(frm, field);
				}
			},
			call(opts) {
				frmCalls.push(opts);
				return {
					then() {
						return this;
					},
				};
			},
			__frmCalls: frmCalls,
			__refreshedFields: refreshedFields,
			__refreshFieldsCalls: refreshFieldsCalls,
		};
		return frm;
	}

	function trigger(frm, event, ...args) {
		const fn = handlers["Glass Product Specification"][event];
		assert.equal(typeof fn, "function", `Missing handler for ${event}`);
		return fn(frm, ...args);
	}

	function triggerChild(frm, event, cdt, cdn) {
		const fn = handlers["Glass Spec Operation Pricing"][event];
		assert.equal(typeof fn, "function", `Missing child handler for ${event}`);
		return fn(frm, cdt, cdn);
	}

	function setRoute(route) {
		currentRoute = route;
		(routerHandlers.change || []).forEach((fn) => fn());
	}

	function previewCalls() {
		return pendingCalls.filter((c) => c.method === PREVIEW_METHOD);
	}

	return {
		ctx,
		locals,
		alerts,
		msgprints,
		timers,
		pendingCalls,
		previewCalls,
		advanceTimers,
		makeForm,
		trigger,
		triggerChild,
		setRoute,
	};
}

test("rapid hole and slot edits (0/0 -> 3/0 -> 3/2) never revert slot_count or totals", () => {
	const h = createHarness();
	const frm = h.makeForm({ hole_count: 0, slot_count: 0, waste_percent: 4.94 });
	h.ctx.cur_frm = frm;

	// User enters 3 holes, waits long enough for request #1 to go in flight
	frm.doc.hole_count = 3;
	h.trigger(frm, "hole_count");
	h.advanceTimers(180);
	assert.equal(h.previewCalls().length, 1);
	const req1 = h.previewCalls()[0];
	assert.equal(req1.parsedSpecData.hole_count, 3);
	assert.equal(req1.parsedSpecData.slot_count, 0);

	// Before req1 returns, user rapidly enters 2 slots
	frm.doc.slot_count = 2;
	h.trigger(frm, "slot_count");

	// Stale req1 returns while req2 is still debouncing -> MUST BE IGNORED
	req1.resolve({
		slot_count: 0,
		hole_count: 3,
		waste_percent: 0,
		amount: 129499.98,
		processing_cost_per_piece: 14000,
	});
	assert.equal(frm.doc.slot_count, 2);
	assert.equal(frm.doc.waste_percent, 4.94);
	assert.equal(frm.doc.amount, undefined);
	assert.equal(frm.__refreshedFields.length, 0);

	// req2 dispatches with latest inputs and resolves
	h.advanceTimers(180);
	assert.equal(h.previewCalls().length, 2);
	const req2 = h.previewCalls()[1];
	assert.equal(req2.parsedSpecData.hole_count, 3);
	assert.equal(req2.parsedSpecData.slot_count, 2);
	req2.resolve({
		amount: 136500,
		processing_cost_per_piece: 16400,
		estimated_cost_per_piece: 79518.03,
	});
	assert.equal(frm.doc.slot_count, 2);
	assert.equal(frm.doc.amount, 136500);
	assert.equal(frm.doc.processing_cost_per_piece, 16400);
	assert.equal(frm.doc.estimated_cost_per_piece, 79518.03);
	assert.equal(frm.__frmCalls.length, 0, "Preview must never call frm.call/runserverobj");
	assert.equal(frm.__refreshFieldsCalls.length, 0, "Preview must never call frm.refresh_fields()");
});

test("out-of-order overlapping responses (3/2 -> 4/2 -> 4/3) always keep latest input and totals", () => {
	const h = createHarness();
	const frm = h.makeForm({ hole_count: 3, slot_count: 2, waste_percent: 4.94 });
	h.ctx.cur_frm = frm;

	frm.doc.hole_count = 4;
	h.trigger(frm, "hole_count");
	h.advanceTimers(180);
	const req1 = h.previewCalls()[0];

	frm.doc.slot_count = 3;
	h.trigger(frm, "slot_count");
	h.advanceTimers(180);
	const req2 = h.previewCalls()[1];

	// req2 resolves FIRST with latest values
	req2.resolve({
		amount: 141499.98,
		processing_cost_per_piece: 18100,
		estimated_cost_per_piece: 81218.03,
	});
	assert.equal(frm.doc.amount, 141499.98);
	assert.equal(frm.doc.processing_cost_per_piece, 18100);

	// Stale req1 resolves AFTER req2 -> MUST BE IGNORED
	req1.resolve({
		slot_count: 2,
		amount: 138000,
		processing_cost_per_piece: 16900,
	});
	assert.equal(frm.doc.slot_count, 3);
	assert.equal(frm.doc.amount, 141499.98);
	assert.equal(frm.doc.processing_cost_per_piece, 18100);
	assert.equal(frm.__refreshFieldsCalls.length, 0, "Preview must never call frm.refresh_fields()");
	assert.deepEqual(
		frm.__refreshedFields.map((f) => f[0]).sort(),
		["amount", "estimated_cost_per_piece", "processing_cost_per_piece"]
	);
});

test("saved draft edits use stateless preview only (no silent refresh_pricing auto-save)", () => {
	const h = createHarness();
	const frm = h.makeForm({ name: "GF-SPEC-2026-00007", __islocal: 0, hole_count: 3, slot_count: 2 });
	h.ctx.cur_frm = frm;

	frm.doc.hole_count = 4;
	h.trigger(frm, "hole_count");
	frm.doc.slot_count = 3;
	h.trigger(frm, "slot_count");
	h.advanceTimers(180);

	assert.equal(frm.__frmCalls.length, 0, "Saved draft edits must NOT call frm.call(refresh_pricing)");
	assert.equal(h.previewCalls().length, 1);
	assert.equal(h.previewCalls()[0].parsedSpecData.hole_count, 4);
	assert.equal(h.previewCalls()[0].parsedSpecData.slot_count, 3);
});

test("rapid dimension changes coalesce and discard stale responses", () => {
	const h = createHarness();
	const frm = h.makeForm({ length_mm: 1000, width_mm: 1000 });
	h.ctx.cur_frm = frm;

	frm.doc.length_mm = 2000;
	h.trigger(frm, "length_mm");
	h.advanceTimers(180);
	const req1 = h.previewCalls()[0];

	frm.doc.length_mm = 3000;
	h.trigger(frm, "length_mm");
	frm.doc.width_mm = 2000;
	h.trigger(frm, "width_mm");
	h.advanceTimers(180);
	const req2 = h.previewCalls()[1];
	assert.equal(req2.parsedSpecData.length_mm, 3000);
	assert.equal(req2.parsedSpecData.width_mm, 2000);

	req1.resolve({ area_m2: 2, amount: 50000, length_mm: 2000 });
	assert.equal(frm.doc.length_mm, 3000);
	assert.equal(frm.doc.area_m2, undefined);

	req2.resolve({ area_m2: 6, amount: 136500 });
	assert.equal(frm.doc.area_m2, 6);
	assert.equal(frm.doc.amount, 136500);
});

test("rapid operation toggles send only latest flags and never overwrite toggled state", () => {
	const h = createHarness();
	const frm = h.makeForm({ polish: 0, bevel: 0, temper: 0, sandblast: 0, laminate: 0 });
	h.ctx.cur_frm = frm;

	frm.doc.polish = 1;
	h.trigger(frm, "polish");
	frm.doc.bevel = 1;
	h.trigger(frm, "bevel");
	frm.doc.temper = 1;
	h.trigger(frm, "temper");
	frm.doc.temper = 0;
	h.trigger(frm, "temper");
	h.advanceTimers(180);

	assert.equal(h.previewCalls().length, 1);
	const req = h.previewCalls()[0];
	assert.equal(req.parsedSpecData.polish, 1);
	assert.equal(req.parsedSpecData.bevel, 1);
	assert.equal(req.parsedSpecData.temper, 0);

	req.resolve({ temper: 1, amount: 120000 });
	assert.equal(frm.doc.temper, 0, "Input flag MUST never be overwritten by response");
	assert.equal(frm.doc.amount, 120000);
});

test("rapid waste_percent edits preserve explicit zero and never revert", () => {
	const h = createHarness();
	const frm = h.makeForm({ waste_percent: 4.94 });
	h.ctx.cur_frm = frm;

	frm.doc.waste_percent = 10;
	h.trigger(frm, "waste_percent");
	h.advanceTimers(180);
	const req1 = h.previewCalls()[0];
	assert.equal(req1.parsedSpecData.waste_percent, 10);

	frm.doc.waste_percent = 0;
	h.trigger(frm, "waste_percent");
	h.advanceTimers(180);
	const req2 = h.previewCalls()[1];
	assert.strictEqual(req2.parsedSpecData.waste_percent, 0);

	req1.resolve({ waste_percent: 10, adjusted_material_cost_per_piece: 66666.67, estimated_cost_per_piece: 83066.67 });
	assert.strictEqual(frm.doc.waste_percent, 0);
	assert.equal(frm.doc.estimated_cost_per_piece, undefined);

	req2.resolve({ waste_percent: 4.94, adjusted_material_cost_per_piece: 60000, estimated_cost_per_piece: 76400 });
	assert.strictEqual(frm.doc.waste_percent, 0, "Explicit 0 waste_percent must never be overwritten");
	assert.equal(frm.doc.adjusted_material_cost_per_piece, 60000);
	assert.equal(frm.doc.estimated_cost_per_piece, 76400);
});

test("manual selling rate and operation row overrides survive pending preview", () => {
	const h = createHarness();
	const frm = h.makeForm({
		manual_selling_rate_per_m2: 0,
		operation_pricing: [
			{
				doctype: "Glass Spec Operation Pricing",
				name: "op-row-1",
				operation: "Polish",
				currency: "TZS",
				quantity: 10,
				default_rate: 1500,
				rate: 1500,
				is_overridden: 0,
				source: "Settings",
			},
		],
	});
	h.locals["Glass Spec Operation Pricing"] = { "op-row-1": frm.doc.operation_pricing[0] };
	h.ctx.cur_frm = frm;

	// Trigger preview #1 before override
	frm.doc.hole_count = 3;
	h.trigger(frm, "hole_count");
	h.advanceTimers(180);
	const req1 = h.previewCalls()[0];

	// User sets manual_selling_rate_per_m2 and overrides Polish row rate while req1 is in flight
	frm.doc.manual_selling_rate_per_m2 = 25000;
	h.trigger(frm, "manual_selling_rate_per_m2");
	frm.doc.operation_pricing[0].is_overridden = 1;
	frm.doc.operation_pricing[0].rate = 2000;
	h.triggerChild(frm, "rate", "Glass Spec Operation Pricing", "op-row-1");

	// req1 resolves -> MUST be discarded because overrides changed snapshot & seq
	req1.resolve({ manual_selling_rate_per_m2: 0, amount: 136500 });
	assert.equal(frm.doc.manual_selling_rate_per_m2, 25000);
	assert.equal(frm.doc.operation_pricing[0].rate, 2000);
	assert.equal(frm.doc.amount, undefined);

	h.advanceTimers(180);
	const req2 = h.previewCalls()[1];
	assert.equal(req2.parsedSpecData.manual_selling_rate_per_m2, 25000);
	assert.equal(req2.parsedSpecData.operation_pricing[0].is_overridden, 1);
	assert.equal(req2.parsedSpecData.operation_pricing[0].rate, 2000);
	assert.equal(req2.parsedSpecData.operation_pricing[0].source, "Manual");
	req2.resolve({ amount: 155000, selling_rate_per_m2: 25000, price_override: 1 });
	assert.equal(frm.doc.manual_selling_rate_per_m2, 25000);
	assert.equal(frm.doc.amount, 155000);
	assert.equal(frm.doc.price_override, 1);
});

test("immediate Save cancels pending debounce timer and ignores in-flight preview response", () => {
	const h = createHarness();
	const frm = h.makeForm({ hole_count: 3, slot_count: 0 });
	h.ctx.cur_frm = frm;

	frm.doc.hole_count = 3;
	h.trigger(frm, "hole_count");
	h.advanceTimers(180);
	const inFlight = h.previewCalls()[0];

	frm.doc.slot_count = 2;
	h.trigger(frm, "slot_count");
	assert.equal(h.timers.size, 1);

	// User hits Save immediately before debounce expires
	h.trigger(frm, "before_save");
	assert.equal(h.timers.size, 0, "before_save must clear pending debounce timer");

	h.advanceTimers(500);
	assert.equal(h.previewCalls().length, 1, "No delayed preview should fire after before_save");

	// Late in-flight response arrives after Save starts
	inFlight.resolve({ slot_count: 0, amount: 129499.98 });
	assert.equal(frm.doc.slot_count, 2);
	assert.equal(frm.doc.amount, undefined);
});

test("first-save docname transition and duplication invalidate stale pre-save preview", () => {
	const h = createHarness();
	const frm = h.makeForm({ name: "new-spec-1", __islocal: 1, hole_count: 3, slot_count: 2 });
	h.ctx.cur_frm = frm;

	frm.doc.slot_count = 2;
	h.trigger(frm, "slot_count");
	h.advanceTimers(180);
	const preSaveReq = h.previewCalls()[0];

	// Simulate first save turning local doc into saved GF-SPEC-2026-00099
	frm.doc.__islocal = 0;
	frm.doc.name = "GF-SPEC-2026-00099";
	h.trigger(frm, "after_save");

	preSaveReq.resolve({ amount: 99999 });
	assert.equal(frm.doc.amount, undefined, "Pre-save response must not apply after docname transition");

	// Duplicate form gets its own distinct doc token
	const dup = h.makeForm({ name: "new-spec-2", __islocal: 1, hole_count: 3, slot_count: 2 });
	h.ctx.cur_frm = dup;
	h.trigger(dup, "refresh");
	dup.doc.slot_count = 3;
	h.trigger(dup, "slot_count");
	h.advanceTimers(180);
	const dupReq = h.previewCalls()[1];
	dupReq.resolve({ amount: 141499.98 });
	assert.equal(dup.doc.amount, 141499.98);
	assert.equal(frm.doc.amount, undefined, "Duplicate preview must never mutate original doc");
});

test("navigation between specifications invalidates pending preview for previous doc", () => {
	const h = createHarness();
	const specA = h.makeForm({ name: "GF-SPEC-2026-00007", __islocal: 0, hole_count: 3, slot_count: 2 });
	const specB = h.makeForm({ name: "GF-SPEC-2026-00004", __islocal: 0, hole_count: 0, slot_count: 0 });
	h.ctx.cur_frm = specA;
	h.trigger(specA, "onload");

	specA.doc.slot_count = 3;
	h.trigger(specA, "slot_count");
	h.advanceTimers(180);
	const reqA = h.previewCalls()[0];

	// Navigate to specB while reqA is in flight
	h.ctx.cur_frm = specB;
	h.setRoute(["Form", "Glass Product Specification", "GF-SPEC-2026-00004"]);

	reqA.resolve({ amount: 141499.98 });
	assert.equal(specA.doc.amount, undefined, "Response after navigation away must be discarded");
	assert.equal(specB.doc.amount, undefined, "Spec A response must never touch Spec B");
});

test("response arriving after input mutated without triggering event is rejected by snapshot guard", () => {
	const h = createHarness();
	const frm = h.makeForm({ hole_count: 3, slot_count: 0 });
	h.ctx.cur_frm = frm;

	frm.doc.hole_count = 3;
	h.trigger(frm, "hole_count");
	h.advanceTimers(180);
	const req1 = h.previewCalls()[0];

	// Direct mutation without event firing (worst-case edge case)
	frm.doc.slot_count = 2;
	req1.resolve({ amount: 129499.98 });
	assert.equal(frm.doc.amount, undefined, "Snapshot guard must reject stale response even without seq bump");
});

test("raw_sheet_item change dispatches immediate stateless preview and clears derived fields when blanked", () => {
	const h = createHarness();
	const frm = h.makeForm({ raw_sheet_item: "GLS-CLEAR-8MM-3201X2601" });
	h.ctx.cur_frm = frm;

	h.trigger(frm, "raw_sheet_item");
	assert.equal(h.previewCalls().length, 1, "raw_sheet_item should dispatch immediate preview");
	assert.equal(h.frmCalls, undefined);
	assert.equal(frm.__frmCalls.length, 0);

	const req = h.previewCalls()[0];
	req.resolve({ glass_type: "CLEAR", thickness_mm: 8, raw_sheet_area_m2: 8.325801, amount: 136500 });
	assert.equal(frm.doc.glass_type, "CLEAR");
	assert.equal(frm.doc.thickness_mm, 8);
	assert.equal(frm.doc.amount, 136500);

	frm.doc.raw_sheet_item = "";
	h.trigger(frm, "raw_sheet_item");
	assert.equal(frm.doc.glass_type, "");
	assert.equal(frm.doc.thickness_mm, 0);
	assert.equal(frm.doc.raw_sheet_area_m2, 0);
});

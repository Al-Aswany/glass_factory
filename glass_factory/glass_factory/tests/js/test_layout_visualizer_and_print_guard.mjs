import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const LV_JS_PATH = path.resolve(__dirname, "../../report/layout_visualizer/layout_visualizer.js");
const GUARD_JS_PATH = path.resolve(__dirname, "../../../public/js/gf_cutting_print_guard.js");
const LV_JS_SRC = fs.readFileSync(LV_JS_PATH, "utf8");
const GUARD_JS_SRC = fs.readFileSync(GUARD_JS_PATH, "utf8");

test("Layout Visualizer zoom helpers clamp bounds and fit cleanly", () => {
	const sandbox = {
		window: { glass_factory: {} },
		__: (s) => s,
		frappe: {
			query_reports: {},
			utils: { get_url_arg: () => "" },
			route_options: {},
		},
		console,
	};
	vm.createContext(sandbox);
	vm.runInContext(LV_JS_SRC, sandbox);

	const ui = sandbox.window.glass_factory.layout_visualizer_ui;
	assert.equal(ui.clampZoom(0.05), ui.MIN_ZOOM);
	assert.equal(ui.clampZoom(10), ui.MAX_ZOOM);
	assert.equal(ui.clampZoom(1.25), 1.25);

	// 1000x500 SVG inside 524x400 viewport -> limited by width (496/1000 = 0.50)
	const fitW = ui.computeFitZoom(524, 400, 1000, 500, 28);
	assert.equal(fitW, 0.5);

	// Very narrow viewport clamps to MIN_ZOOM (0.25)
	const fitMin = ui.computeFitZoom(100, 100, 2000, 2000, 28);
	assert.equal(fitMin, ui.MIN_ZOOM);
});

test("Layout Visualizer bindOpt2Interactions handles zoom, limits, reset, tabs, and cut highlight", () => {
	let zoomLabelText = "100%";
	let zoomOutDisabled = false;
	let zoomInDisabled = false;
	let svgCss = {};
	let handlers = {};
	const classes = { highlighted: false, selected: false };
	let parentHighlightDisplay = "none";
	let scrollLeft = 40;
	let scrollTop = 50;

	const makeFakeJQuery = (selector) => {
		const obj = {
			length: 1,
			_sel: selector,
			attr(name, val) {
				if (val !== undefined) return obj;
				if (selector === ".gf-lv-tab") return "SHEET-001#1";
				if (selector === ".gf-lv-sheet-card") return "SHEET-001#1";
				if (name === "data-base-width") return "960";
				if (name === "data-base-height") return "480";
				if (name === "data-zoom-action") return "in";
				return "";
			},
			text(v) {
				if (selector === "[data-zoom-label]") zoomLabelText = v;
				return obj;
			},
			prop(k, v) {
				if (selector === '[data-zoom-action="out"]' && k === "disabled") zoomOutDisabled = v;
				if (selector === '[data-zoom-action="in"]' && k === "disabled") zoomInDisabled = v;
				return obj;
			},
			css(k, v) {
				if (selector === ".gf-sheet-svg" && typeof k === "object") svgCss = k;
				if (selector === ".gf-cut-parent-highlight" && k === "display") parentHighlightDisplay = v;
				return obj;
			},
			addClass(c) {
				if (c === "is-highlighted") classes.highlighted = true;
				if (c === "is-selected") classes.selected = true;
				return obj;
			},
			removeClass(c) {
				if (c === "is-highlighted") classes.highlighted = false;
				if (c === "is-selected") classes.selected = false;
				return obj;
			},
			hide() { return obj; },
			show() { return obj; },
			filter() { return obj; },
			first() { return obj; },
			each(fn) { fn(0, { _sel: selector, clientWidth: 988, clientHeight: 508, scrollLeft, scrollTop }); return obj; },
			get() { return { clientWidth: 988, clientHeight: 508 }; },
			scrollLeft(v) { if (v !== undefined) scrollLeft = v; return scrollLeft; },
			scrollTop(v) { if (v !== undefined) scrollTop = v; return scrollTop; },
			off() { return obj; },
			on(ev, fn) { handlers[`${selector}:${ev}`] = fn; return obj; },
			find(sub) { return makeFakeJQuery(sub); },
		};
		return obj;
	};

	const sandbox = {
		window: { glass_factory: {}, addEventListener: () => {}, removeEventListener: () => {} },
		$: (sel) => makeFakeJQuery(typeof sel === "string" ? sel : (sel && sel._sel) || ".gf-lv-viewport"),
		__: (s) => s,
		frappe: { query_reports: {}, utils: { get_url_arg: () => "" }, route_options: {} },
		setTimeout,
		clearTimeout,
		console,
	};
	vm.createContext(sandbox);
	vm.runInContext(LV_JS_SRC, sandbox);

	const root = makeFakeJQuery("root");
	const report = { _zoom_scale: 1.0, $report: makeFakeJQuery("$report") };
	const ctrl = sandbox.window.glass_factory.layout_visualizer_ui.bindOpt2Interactions(root, report);

	assert.equal(zoomLabelText, "100%");
	assert.equal(svgCss.transform, "none");
	assert.equal(zoomOutDisabled, false);
	assert.equal(zoomInDisabled, false);

	// Zoom down to MIN_ZOOM disables zoom-out button
	ctrl.applyZoom(0.25);
	assert.equal(zoomLabelText, "25%");
	assert.equal(zoomOutDisabled, true);
	assert.equal(zoomInDisabled, false);

	// Zoom up to MAX_ZOOM disables zoom-in button
	ctrl.applyZoom(4.0);
	assert.equal(zoomLabelText, "400%");
	assert.equal(zoomInDisabled, true);
	assert.equal(zoomOutDisabled, false);

	// Reset restores 100% and scroll (0, 0)
	ctrl.resetView();
	assert.equal(zoomLabelText, "100%");
	assert.equal(scrollLeft, 0);
	assert.equal(scrollTop, 0);

	// Cut highlight turns on both cut row and parent section rect
	ctrl.highlightCut("SHEET-001#1", 4);
	assert.equal(classes.highlighted, true);
	assert.equal(classes.selected, true);
	assert.equal(parentHighlightDisplay, "inline");
});

test("Cutting Job print guard clears stale preview, ignores out-of-order responses, and skips other DocTypes", () => {
	const iframeState = { srcdoc: "<div>OLD STANDARD</div>", src: "/old" };
	const pendingCalls = [];
	const origCalls = [];

	class FakePrintView {
		constructor(doctype, format = "Cutting Job Cut Map Pack") {
			this.frm = { doctype, docname: "GF-CUT-2026-00006", doc: { name: "GF-CUT-2026-00006", doctype } };
			this._format = format;
			this.print_wrapper = {
				find: () => ({
					length: 1,
					removeAttr: (k) => { if (k === "src") iframeState.src = null; },
					prop: (k, v) => { if (k === "srcdoc") iframeState.srcdoc = v; },
				}),
			};
		}
		selected_format() { return this._format; }
		get_print_format() { return { raw_printing: 0 }; }
		refresh_print_format() { this.get_print_html(() => {}); }
		preview() {}
		get_print_html(cb) { origCalls.push({ doctype: this.frm.doctype, cb }); }
	}

	const sandbox = {
		window: { glass_factory: {} },
		frappe: {
			ui: { form: { PrintView: FakePrintView } },
			call: (opts) => {
				const req = { aborted: false, abort() { this.aborted = true; }, opts };
				pendingCalls.push(req);
				return req;
			},
		},
		document: { addEventListener: () => {} },
		console,
	};
	sandbox.window.frappe = sandbox.frappe;
	vm.createContext(sandbox);
	vm.runInContext(GUARD_JS_SRC, sandbox);

	// 1. Non-Cutting-Job DocType passes straight through untouched
	const soView = new FakePrintView("Sales Order", "Standard");
	soView.get_print_html(() => {});
	assert.equal(origCalls.length, 1);
	assert.equal(pendingCalls.length, 0);

	// 2. Cutting Job clears stale preview immediately and ignores out-of-order response
	const cjView = new FakePrintView("Cutting Job", "Cutting Job Cut Map Pack");
	cjView.get_print_html(() => {});
	assert.match(iframeState.srcdoc, /data-gf-print-loading="1"/);
	assert.equal(iframeState.src, null);

	cjView._format = "Cutting Job Piece Labels";
	cjView.get_print_html(() => {});
	assert.equal(pendingCalls[0].aborted, true);

	// Stale error from first request must NOT overwrite newer request state
	pendingCalls[0].opts.callback({ exc: "old failure" });
	assert.equal(cjView._gf_preview_blocked, false);

	// Real failure on active request renders blocked notice (no stale SVG/content!)
	pendingCalls[1].opts.callback({
		exc: "PermissionError",
		responseJSON: { _server_messages: JSON.stringify([JSON.stringify({ message: "No eligible Glass Cutting Plan" })]) },
	});
	assert.equal(cjView._gf_preview_blocked, true);
	assert.match(iframeState.srcdoc, /data-gf-print-blocked="1"/);
	assert.doesNotMatch(iframeState.srcdoc, /OLD STANDARD/);
	assert.doesNotMatch(iframeState.srcdoc, /<svg/i);
});

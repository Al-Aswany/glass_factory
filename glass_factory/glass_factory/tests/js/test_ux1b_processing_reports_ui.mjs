import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "../../../..");
const PROC_UX_JS = fs.readFileSync(path.join(REPO_ROOT, "glass_factory/public/js/gf_processing_ux.js"), "utf8");
const BUNDLE_JS = fs.readFileSync(path.join(REPO_ROOT, "glass_factory/public/js/glass_factory.bundle.js"), "utf8");
const PROC_JOB_JS = fs.readFileSync(path.join(REPO_ROOT, "glass_factory/glass_factory/doctype/glass_processing_job/glass_processing_job.js"), "utf8");
const OPT_JS = fs.readFileSync(path.join(REPO_ROOT, "glass_factory/public/js/gf_cutting_optimization.js"), "utf8");
const REM_JS = fs.readFileSync(path.join(REPO_ROOT, "glass_factory/glass_factory/report/remnant_inventory/remnant_inventory.js"), "utf8");
const TRACE_JS = fs.readFileSync(path.join(REPO_ROOT, "glass_factory/glass_factory/report/glass_stock_traceability_report/glass_stock_traceability_report.js"), "utf8");

function makeDomNode(tag = "div") {
	const classes = new Set();
	const attrs = new Map();
	const listeners = new Map();
	const children = [];
	const node = {
		tagName: tag.toUpperCase(),
		style: {},
		textContent: "",
		innerHTML: "",
		disabled: false,
		checked: false,
		parentElement: null,
		firstChild: null,
		get className() {
			return [...classes].join(" ");
		},
		set className(val) {
			classes.clear();
			String(val || "").split(/\s+/).filter(Boolean).forEach((x) => classes.add(x));
		},
		classList: {
			add: (...c) => c.forEach((x) => classes.add(x)),
			remove: (...c) => c.forEach((x) => classes.delete(x)),
			contains: (x) => classes.has(x),
		},
		setAttribute: (k, v) => attrs.set(k, String(v)),
		getAttribute: (k) => attrs.get(k) ?? null,
		addEventListener: (ev, fn) => {
			if (!listeners.has(ev)) listeners.set(ev, []);
			listeners.get(ev).push(fn);
		},
		dispatch: (ev, payload = {}) => {
			for (const fn of listeners.get(ev) || []) fn(payload);
		},
		appendChild: (child) => {
			child.parentElement = node;
			children.push(child);
			node.firstChild = children[0] || null;
			return child;
		},
		prepend: (child) => {
			child.parentElement = node;
			children.unshift(child);
			node.firstChild = children[0] || null;
			return child;
		},
		insertBefore: (child, _ref) => {
			child.parentElement = node;
			children.unshift(child);
			node.firstChild = children[0] || null;
			return child;
		},
		remove: () => {
			if (!node.parentElement) return;
			const idx = node.parentElement._children.indexOf(node);
			if (idx >= 0) node.parentElement._children.splice(idx, 1);
			node.parentElement.firstChild = node.parentElement._children[0] || null;
			node.parentElement = null;
		},
		querySelector: (sel) => {
			if (sel === ".gf-gp-host") return children.find((c) => c.classList.contains("gf-gp-host")) || null;
			return null;
		},
		querySelectorAll: (sel) => {
			if (sel === ".gf-gp-host") return children.filter((c) => c.classList.contains("gf-gp-host"));
			return [];
		},
		_children: children,
	};
	return node;
}

function loadProcessingUx(overrides = {}) {
	const created = [];
	const context = {
		window: { glass_factory: {} },
		__: (s, args) => {
			let out = String(s);
			if (Array.isArray(args)) {
				args.forEach((a, i) => { out = out.replace(`{${i}}`, String(a)); });
			}
			return out;
		},
		document: {
			head: makeDomNode("head"),
			getElementById: () => null,
			createElement: (tag) => {
				const n = makeDomNode(tag);
				created.push(n);
				return n;
			},
		},
		frappe: {
			call: overrides.frappeCall || (() => {}),
			msgprint: overrides.msgprint || (() => {}),
			show_alert: overrides.showAlert || (() => {}),
			set_route: overrides.setRoute || (() => {}),
			ui: { Dialog: function () { this.show = () => {}; this.hide = () => {}; this.fields_dict = {}; } },
		},
		console,
		setTimeout,
		clearTimeout,
	};
	vm.runInNewContext(PROC_UX_JS, context);
	return { api: context.window.glass_factory.processing_ux, context, created };
}

function sampleContext(overrides = {}) {
	return {
		processing_job: "GF-PROC-TEST-001",
		modified: "2026-12-31 12:00:00",
		docstatus: 1,
		status: "Processing In Progress",
		company: "Glass Validation",
		cutting_job: "GF-CUT-TEST-001",
		cutting_job_label: "GF-CUT-TEST-001",
		cutting_job_readable: true,
		source_movements: [{ name: "MAT-STE-00018", label: "MAT-STE-00018", readable: true }],
		customer: { customer: "CUST-1", label: "Eagle Customer", readable: true, multiple: false },
		inputs: [{
			id: "in-1", cut_wip_item: "GLS-WIP-1", warehouse: "Cut WIP - GV",
			sales_order: "SO-1", sales_order_label: "SO-1", sales_order_readable: true, sales_order_item: "SOI-1",
			length_mm: 1200, width_mm: 800, thickness_mm: 8, glass_type: "CLEAR",
			qty: 4, total_area_m2: 3.84, remaining_wip_qty: 0, blockers: [],
		}],
		outputs: [{ id: "out-1", final_item: "GLS-FIN-1", qty: 4, area_m2: 3.84 }],
		total_input_nos: 4,
		total_input_area_m2: 3.84,
		size_summary: "1200×800 mm",
		thickness_summary: "8 mm",
		glass_type_summary: "CLEAR",
		states: { document: "Submitted", operations: "In Progress", stock: "Unposted" },
		progress: { has_required_operations: true, required_count: 3, completed_count: 1, in_progress_count: 1, pending_count: 1, progress_percent: 33.3, all_completed: false },
		operations: [
			{ id: "op-pol", label: "Polish", operation_count: 1, piece_qty: 4, total_repetitions: 4, status: "Completed", tone: "done", action: null, action_key: "", recommended: false, blocker: "", drawing_ids: [] },
			{ id: "op-hol", label: "Hole × 2", operation_count: 2, piece_qty: 4, total_repetitions: 8, status: "In Progress", tone: "active", action: "complete", action_key: "complete_operation::op-hol", recommended: true, blocker: "", drawing_ids: ["FILE-1"] },
			{ id: "op-tmp", label: "Temper", operation_count: 1, piece_qty: 4, total_repetitions: 4, status: "Pending", tone: "pending", action: null, action_key: "", recommended: false, blocker: "", drawing_ids: [] },
		],
		drawings: [{ id: "FILE-1", file_name: "drawing.pdf", file_url: "/files/drawing.pdf", source_doctype: "Glass Product Specification", source_label: "SPEC-1" }],
		restricted_drawings_count: 0,
		linked_stock_entry: null,
		linked_stock_entry_readable: false,
		job_blockers: [],
		cancellation_blockers: { applicable: false, blocked: false, blockers: [] },
		capabilities: { can_write: true, can_submit: true, can_cancel: true, can_post_processing_stock: true, can_open_stock_entry: false, can_review_output: true, can_recover_cancelled_movement: false, can_complete_job: false },
		...overrides,
	};
}

test("UX-1B bundle registers gf_processing_ux.js and form wires render()", () => {
	assert.match(BUNDLE_JS, /import "\.\/gf_processing_ux\.js";/);
	assert.match(PROC_JOB_JS, /window\.glass_factory\.processing_ux\.render\(frm\)/);
	assert.match(PROC_JOB_JS, /openProcessingOutputReviewDialog\(frm\)/);
});

test("B1 workspace mounts on Frappe v16 dashboard.parent when .wrapper is absent", () => {
	const { api } = loadProcessingUx();
	const dashParent = makeDomNode("div");
	dashParent.classList.add("empty-section", "hide");
	const frm = {
		doc: { name: "GF-PROC-1", docstatus: 1 },
		dashboard: { parent: dashParent, show() { dashParent.classList.remove("hide"); } },
	};
	const el = api.mountHost(frm);
	assert.ok(el);
	assert.equal(dashParent.classList.contains("empty-section"), false);
	assert.equal(dashParent.classList.contains("hide"), false);
	assert.equal(dashParent.querySelectorAll(".gf-gp-host").length, 1);
});

test("B1 workspace falls back to layout.page when dashboard.parent is inside a hidden tab", () => {
	const { api } = loadProcessingUx();
	const hiddenTab = makeDomNode("div");
	hiddenTab.classList.add("tab-pane"); // NOT active
	const dashParent = makeDomNode("div");
	hiddenTab.appendChild(dashParent);
	const formPage = makeDomNode("div");
	const frm = {
		doc: { name: "GF-PROC-1" },
		dashboard: { parent: dashParent },
		layout: { page: formPage },
	};
	const host = api.resolveWorkspaceHost(frm);
	assert.equal(host.rootEl, formPage);
	assert.equal(host.isDashboard, false);
});

test("B1 Hole x 2 on 4 pieces displays 4 Nos (8 total ops), never 8 pieces/8 Nos", () => {
	const { api } = loadProcessingUx();
	const html = api.buildProcessingWorkspaceHtml(sampleContext());
	assert.match(html, /Hole × 2/);
	assert.match(html, /4 Nos \(2\/pc · 8 total ops\)/);
	assert.doesNotMatch(html, /8 Nos/);
	assert.doesNotMatch(html, /8 pieces/);
	assert.match(html, /1 \/ 3 \(33\.3%\)/);
	assert.match(html, /data-gp-key="complete_operation::op-hol"/);
});

test("B1 empty operations list renders sensible 0 required operations state", () => {
	const { api } = loadProcessingUx();
	const ctx = sampleContext({
		operations: [],
		progress: { has_required_operations: false, required_count: 0, completed_count: 0, in_progress_count: 0, pending_count: 0, progress_percent: null, all_completed: true },
		states: { document: "Submitted", operations: "No Operations Required", stock: "Ready for Review" },
	});
	const html = api.buildProcessingWorkspaceHtml(ctx);
	assert.match(html, /0 required operations/);
	assert.match(html, /No operation rows defined/);
});

test("B1 dirty form or job blocker suppresses operation mutation buttons", () => {
	const { api } = loadProcessingUx();
	const dirtyHtml = api.buildProcessingWorkspaceHtml(sampleContext(), { dirty: true });
	assert.doesNotMatch(dirtyHtml, /data-gp-action="run_op"/);
	assert.match(dirtyHtml, /Save or discard edits/);

	const blockedHtml = api.buildProcessingWorkspaceHtml(sampleContext({ job_blockers: ["Zero posted Cut WIP"] }));
	assert.doesNotMatch(blockedHtml, /data-gp-action="run_op"/);
	assert.match(blockedHtml, /Zero posted Cut WIP/);
});

test("B1 escapes untrusted labels and hides restricted drawings filenames", () => {
	const { api } = loadProcessingUx();
	const ctx = sampleContext({
		glass_type_summary: '<img src=x onerror=alert(1)>',
		drawings: [],
		restricted_drawings_count: 2,
	});
	const html = api.buildProcessingWorkspaceHtml(ctx);
	assert.doesNotMatch(html, /<img src=x/);
	assert.match(html, /2 restricted drawing/);
});

test("B2 output review omits valuation completely when can_view_costs is not strictly true and displays resolved warehouses", () => {
	const { api } = loadProcessingUx();
	const sampleInputs = [{ cut_wip_item: "GLS-WIP-1", batch_nos: ["B-WIP-1"], warehouse: "Glass Cut WIP - EML", qty: 4, total_area_m2: 3.84, sales_order_label: "SO-1" }];
	const sampleOutputs = [{ final_item: "GLS-FIN-1", batch_nos: ["B-FIN-1"], warehouse: "Glass Final Goods - EML", qty: 4, area_m2: 3.84, sales_order_label: "SO-1" }];
	for (const flag of [false, undefined, null, "true", 1]) {
		const html = api.buildOutputReviewHtml({
			processing_job: "GF-PROC-1",
			status: "Processing In Progress",
			inputs: sampleInputs,
			outputs: sampleOutputs,
			operations_summary: { completed_count: 3, required_count: 3, all_completed: true },
			can_view_costs: flag,
			valuation: { currency: "TZS", is_provisional: true, basis: "Provisional — Draft Voucher", consumed_wip_value: 33196.24, processing_cost_value: 15264.0, finished_goods_value: 48460.24, finished_goods_unit_rate: 12115.06 },
		});
		assert.match(html, /Glass Cut WIP - EML/);
		assert.match(html, /Glass Final Goods - EML/);
		assert.doesNotMatch(html, /33,196\.24|15,264\.00|48,460\.24|12,115\.06|Consumed WIP Value|Rate \/ Piece/);
	}
	const provHtml = api.buildOutputReviewHtml({
		processing_job: "GF-PROC-2027-00001",
		status: "Processing In Progress",
		movement_docstatus: 0,
		inputs: sampleInputs,
		outputs: sampleOutputs,
		operations_summary: { completed_count: 3, required_count: 3, all_completed: true },
		can_view_costs: true,
		valuation: { currency: "TZS", is_provisional: true, basis: "Provisional — Draft Voucher", consumed_wip_value: 33196.24, processing_cost_value: 15264.0, finished_goods_value: 48460.24, finished_goods_unit_rate: 12115.06 },
	});
	assert.match(provHtml, /Glass Cut WIP - EML/);
	assert.match(provHtml, /Glass Final Goods - EML/);
	assert.match(provHtml, /Provisional Consumed WIP Value/);
	assert.match(provHtml, /33,196\.24/);
	assert.match(provHtml, /15,264\.00/);
	assert.match(provHtml, /Provisional Finished Goods Total/);
	assert.match(provHtml, /48,460\.24/);
	assert.match(provHtml, /Provisional Rate \/ Piece/);
	assert.match(provHtml, /12,115\.06 \/ Nos/);

	const authHtml = api.buildOutputReviewHtml({
		processing_job: "GF-PROC-1",
		status: "Final Stock Posted",
		movement_docstatus: 1,
		is_posted: true,
		inputs: sampleInputs,
		outputs: sampleOutputs,
		operations_summary: { completed_count: 3, required_count: 3, all_completed: true },
		can_view_costs: true,
		valuation: { currency: "TZS", is_provisional: false, basis: "Posted Voucher", consumed_wip_value: 39077.76, processing_cost_value: 20352.0, finished_goods_value: 59429.76, finished_goods_unit_rate: 14857.44 },
	});
	assert.match(authHtml, /Posted Consumed WIP Value/);
	assert.match(authHtml, /39,077\.76/);
	assert.match(authHtml, /20,352\.00/);
	assert.match(authHtml, /Posted Finished Goods Total/);
	assert.match(authHtml, /59,429\.76/);
	assert.match(authHtml, /Posted Rate \/ Piece/);
	assert.match(authHtml, /14,857\.44 \/ Nos/);
});

test("B2 submit button stays disabled until explicit acknowledgement checkbox is checked", () => {
	const { api } = loadProcessingUx();
	const rev = {
		processing_job: "GF-PROC-1",
		status: "Processing In Progress",
		linked_stock_entry: "MAT-STE-DRAFT",
		linked_stock_entry_label: "MAT-STE-DRAFT",
		movement_docstatus: 0,
		can_submit_movement: true,
		inputs: [],
		outputs: [],
		operations_summary: { completed_count: 3, required_count: 3, all_completed: true },
	};
	const unchecked = api.buildOutputReviewHtml(rev, { ackChecked: false });
	assert.match(unchecked, /data-gp-rev-action="submit" disabled/);
	const checked = api.buildOutputReviewHtml(rev, { ackChecked: true });
	assert.match(checked, /data-gp-rev-action="submit">/);
});

test("B1 CSS enforces 44x44px touch targets, visible focus outlines, and responsive breakpoints", () => {
	assert.match(PROC_UX_JS, /min-width:44px;min-height:44px/);
	assert.match(PROC_UX_JS, /:focus-visible\{outline:3px solid #3c87d0/);
	assert.match(PROC_UX_JS, /@media\(max-width:1024px\)/);
	assert.match(PROC_UX_JS, /@media\(max-width:768px\)/);
	assert.match(PROC_UX_JS, /@media\(max-width:510px\)/);
});

test("B3/B4 client modules expose View Batches, historical tooltip, separated sources, and 3 candidate percentages", () => {
	assert.match(REM_JS, /data-rm-view-batches/);
	assert.match(REM_JS, /Stock%20Ledger/);
	assert.match(TRACE_JS, /Historical cutting event posted positive Cut WIP/);
	assert.match(OPT_JS, /Reusable Remnants/);
	assert.match(OPT_JS, /Full Sheets \(Raw Sheets\)/);
	assert.match(OPT_JS, /Planned Finished Yield %/);
	assert.match(OPT_JS, /Reusable Recovery %/);
	assert.match(OPT_JS, /Irrecoverable Waste %/);
	assert.match(OPT_JS, /openCandidatePlansDialog/);
});

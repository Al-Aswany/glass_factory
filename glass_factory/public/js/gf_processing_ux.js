// UX-1B Glass Processing Job Desk workspace & reviewed Finished Goods Output (R2) module.
// Scoped CSS (.gf-gp, .gf-gp-review) adapted from the UX-1B starter reference.
// Strictly read-only by default; stock posting requires explicit review + acknowledgement.

(() => {
	window.glass_factory = window.glass_factory || {};

	const PROC_UX_API = "glass_factory.glass_factory.processing_ux";
	const STYLE_ID = "gf-ux1b-processing-styles";

	function esc(val) {
		return String(val == null ? "" : val)
			.replace(/&/g, "&amp;")
			.replace(/</g, "&lt;")
			.replace(/>/g, "&gt;")
			.replace(/"/g, "&quot;")
			.replace(/'/g, "&#39;");
	}

	function fmtNum(val, decimals = 0) {
		const n = Number(val ?? 0);
		if (!Number.isFinite(n)) return "0";
		return decimals > 0 ? n.toFixed(decimals) : String(n);
	}

	function fmtCurrency(val, currency) {
		if (val === null || val === undefined || val === "") return "—";
		const n = Number(val);
		if (!Number.isFinite(n)) return "—";
		const formatted = n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
		return currency ? `${currency} ${formatted}` : formatted;
	}

	function injectStyles() {
		if (typeof document === "undefined" || !document.head) return;
		if (document.getElementById(STYLE_ID)) return;
		const style = document.createElement("style");
		style.id = STYLE_ID;
		style.textContent = `
.gf-gp,.gf-gp-review{
	--gp-ink:#182b36;--gp-muted:#526675;--gp-line:#dfe6ea;--gp-main:#08665c;
	--gp-warn-bg:#fff4db;--gp-warn-ink:#774a00;--gp-err-bg:#fee2e2;--gp-err-ink:#991b1b;
	background:#fff;color:var(--gp-ink);font:14px/1.45 system-ui,-apple-system,sans-serif;
}
.gf-gp,.gf-gp *,.gf-gp-review,.gf-gp-review *{box-sizing:border-box}
.gf-gp{border:1px solid var(--gp-line);border-radius:12px;margin:8px 0 12px;overflow-wrap:anywhere}
.gf-gp.gf-gp-error{border-color:#fca5a5;background:#fef2f2;padding:16px 20px}
.gf-gp .gf-gp-line,.gf-gp .gf-gp-row{display:flex;align-items:center;gap:12px;justify-content:space-between;flex-wrap:wrap}
.gf-gp .gf-gp-line{padding:16px 20px}
.gf-gp .gf-gp-eyebrow{font-weight:650;color:var(--gp-main);font-size:11px;letter-spacing:.07em;text-transform:uppercase}
.gf-gp h3{margin:4px 0 3px;font:650 20px/1.2 system-ui,sans-serif;letter-spacing:-.02em;color:var(--gp-ink)}
.gf-gp small,.gf-gp-metrics span{display:block;color:var(--gp-muted);font-size:12px;line-height:1.45}
.gf-gp .gf-gp-badges{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}
.gf-gp .gf-gp-badge{
	display:inline-flex;align-items:center;gap:4px;padding:2px 9px;border-radius:999px;
	font-size:11px;font-weight:600;background:#eef2f5;color:#334155;border:1px solid var(--gp-line);
}
.gf-gp .gf-gp-badge.ok{background:#e5f3ef;color:#076454;border-color:#9bd2c4}
.gf-gp .gf-gp-badge.warn{background:var(--gp-warn-bg);color:var(--gp-warn-ink);border-color:#f5d08a}
.gf-gp .gf-gp-badge.danger{background:var(--gp-err-bg);color:var(--gp-err-ink);border-color:#fca5a5}
.gf-gp .gf-gp-badge.info{background:#e0f2fe;color:#075985;border-color:#93c5fd}
.gf-gp .gf-gp-metrics{
	display:grid;grid-template-columns:repeat(4,minmax(0,1fr));
	background:#f5f8fa;border-block:1px solid var(--gp-line);gap:12px;padding:12px 20px;
}
.gf-gp strong{font-size:14px;color:var(--gp-ink);font-weight:630}
.gf-gp .gf-gp-sources{padding:10px 20px;border-bottom:1px solid var(--gp-line);display:grid;gap:8px}
.gf-gp .gf-gp-source-row{
	display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px;
	padding:8px 10px;border:1px solid var(--gp-line);border-radius:8px;background:#fafcfd;font-size:12px;
}
.gf-gp .gf-gp-btn,.gf-gp-review .gf-gp-btn{
	font:600 13px system-ui,sans-serif;color:#fff;border:1px solid var(--gp-main);
	background:var(--gp-main);border-radius:8px;padding:10px 16px;
	min-width:44px;min-height:44px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;gap:6px;
}
.gf-gp .gf-gp-sub,.gf-gp-review .gf-gp-sub{background:#fff;color:var(--gp-main);border-color:#a3c5c1}
.gf-gp .gf-gp-btn:hover,.gf-gp-review .gf-gp-btn:hover{filter:brightness(.94)}
.gf-gp .gf-gp-btn:focus-visible,.gf-gp-review .gf-gp-btn:focus-visible,
.gf-gp a:focus-visible,.gf-gp-review a:focus-visible,
.gf-gp-review input[type="checkbox"]:focus-visible{outline:3px solid #3c87d0;outline-offset:2px}
.gf-gp .gf-gp-btn:disabled,.gf-gp-review .gf-gp-btn:disabled{opacity:.55;cursor:not-allowed}
.gf-gp .gf-gp-progress{padding:10px 20px 0}
.gf-gp .gf-gp-bar-track{height:8px;border-radius:999px;background:#e2e8f0;overflow:hidden;margin-top:4px}
.gf-gp .gf-gp-bar-fill{height:100%;background:var(--gp-main);border-radius:999px;transition:width .2s ease}
.gf-gp .gf-gp-list{margin:0;padding:10px 12px;list-style:none}
.gf-gp .gf-gp-row{padding:12px;border-radius:10px;border:1px solid transparent;margin-bottom:4px}
.gf-gp .gf-gp-info{flex:1;min-width:160px}
.gf-gp .gf-gp-actions{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.gf-gp .gf-gp-active{background:#eaf7f4;border-color:#9bd2c4;box-shadow:inset 3px 0 var(--gp-main)}
.gf-gp .gf-gp-recommended{border-color:var(--gp-main)}
.gf-gp .gf-gp-step{
	display:grid;place-items:center;flex:0 0 36px;height:36px;border-radius:100%;
	background:#eef2f5;color:#4c6374;font-weight:650;font-size:13px;
}
.gf-gp .gf-gp-active .gf-gp-step{background:var(--gp-main);color:#fff}
.gf-gp .gf-gp-done .gf-gp-step{background:#e5f3ef;color:#076454}
.gf-gp footer{border-top:1px solid var(--gp-line)}
.gf-gp .gf-gp-alert,.gf-gp-review .gf-gp-alert{
	background:var(--gp-warn-bg);color:var(--gp-warn-ink);padding:10px 16px;margin:0;font-size:12px;border-bottom:1px solid #f5d08a;
}
.gf-gp .gf-gp-alert.danger,.gf-gp-review .gf-gp-alert.danger{
	background:var(--gp-err-bg);color:var(--gp-err-ink);border-color:#fca5a5;
}
.gf-gp .gf-gp-link{color:var(--gp-main);font-weight:600;text-decoration:none}
.gf-gp .gf-gp-link:hover{text-decoration:underline}
.gf-gp-review-wrap{max-width:100%;overflow-wrap:anywhere}
.gf-gp-review-table-wrap{max-width:100%;overflow-x:auto;margin:6px 0 12px}
.gf-gp-review-dl{margin:0;display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:8px}
.gf-gp-review-dl div{padding:10px 12px;border:1px solid var(--gp-line);border-radius:8px;background:#fafcfd}
.gf-gp-review-dl dt{font-size:11px;color:var(--gp-muted);text-transform:uppercase;letter-spacing:.03em;margin:0}
.gf-gp-review-dl dd{font-size:14px;font-weight:650;color:var(--gp-ink);margin:3px 0 0}
.gf-gp-ack{
	display:flex;gap:10px;align-items:center;padding:12px;margin-top:10px;
	background:#eff6ff;border:1px solid #93c5fd;border-radius:8px;cursor:pointer;font-size:13px;
}
.gf-gp-ack input{width:22px;height:22px;flex:0 0 22px;cursor:pointer}
.gf-gp-footer-btns{display:flex;flex-wrap:wrap;gap:8px;justify-content:flex-end;margin-top:14px}
.gf-gp-hidden-redundant{display:none!important}
@media(max-width:1024px){
	.gf-gp .gf-gp-metrics{grid-template-columns:repeat(2,minmax(0,1fr))}
}
@media(max-width:768px){
	.gf-gp .gf-gp-line{padding:14px}
	.gf-gp .gf-gp-metrics{grid-template-columns:repeat(2,minmax(0,1fr));padding:12px 14px}
	.gf-gp .gf-gp-sources{padding:10px 14px}
	.gf-gp .gf-gp-row{padding:10px}
	.gf-gp h3{font-size:18px}
	.gf-gp .gf-gp-list{padding:8px}
}
@media(max-width:510px){
	.gf-gp .gf-gp-btn,.gf-gp-review .gf-gp-btn{width:100%}
	.gf-gp .gf-gp-actions{width:100%}
	.gf-gp .gf-gp-metrics{grid-template-columns:1fr 1fr}
}
`;
		document.head.appendChild(style);
	}

	function unwrapEl(obj) {
		if (!obj) return null;
		return obj[0] || obj;
	}

	function isInsideHiddenTab(el) {
		// Check only ancestors for inactive tabs or hidden containers; dashboard.parent
		// itself commonly starts with empty-section/hide before dashboard.show() reveals it.
		let cur = el && el.parentElement ? el.parentElement : null;
		while (cur && cur.classList) {
			if (cur.classList.contains("tab-pane") && !cur.classList.contains("active")) {
				return true;
			}
			if (cur.classList.contains("hide") || cur.classList.contains("hidden")) {
				return true;
			}
			if (cur.style && cur.style.display === "none") {
				return true;
			}
			cur = cur.parentElement;
		}
		return false;
	}

	function resolveWorkspaceHost(frm) {
		if (!frm) return null;
		// Prefer visible frm.dashboard.parent (Frappe v16 FormDashboard exposes .parent, NOT .wrapper).
		if (frm.dashboard && frm.dashboard.parent) {
			const dashEl = unwrapEl(frm.dashboard.parent);
			if (dashEl && typeof dashEl.querySelector === "function" && !isInsideHiddenTab(dashEl)) {
				return { rootEl: dashEl, prepend: false, isDashboard: true };
			}
		}
		if (frm.layout && frm.layout.page) {
			const pageEl = unwrapEl(frm.layout.page);
			if (pageEl && typeof pageEl.querySelector === "function") {
				return { rootEl: pageEl, prepend: true, isDashboard: false };
			}
		}
		if (frm.layout && frm.layout.wrapper) {
			const wrapEl = unwrapEl(frm.layout.wrapper);
			if (wrapEl && typeof wrapEl.querySelector === "function") {
				const formPage = wrapEl.querySelector(".form-page");
				return { rootEl: formPage || wrapEl, prepend: true, isDashboard: false };
			}
		}
		if (frm.dashboard && frm.dashboard.wrapper) {
			const el = unwrapEl(frm.dashboard.wrapper);
			if (el && typeof el.querySelector === "function" && !isInsideHiddenTab(el)) {
				return { rootEl: el, prepend: false, isDashboard: true };
			}
		}
		return null;
	}

	function collectWorkspaceNodes(frm) {
		const nodes = [];
		const seen = new Set();
		const add = (n) => {
			if (n && !seen.has(n)) {
				seen.add(n);
				nodes.push(n);
			}
		};
		[
			unwrapEl(frm && frm.dashboard && frm.dashboard.parent),
			unwrapEl(frm && frm.dashboard && frm.dashboard.wrapper),
			unwrapEl(frm && frm.layout && frm.layout.page),
			unwrapEl(frm && frm.layout && frm.layout.wrapper),
			unwrapEl(frm && frm.$wrapper),
			unwrapEl(frm && frm.wrapper),
		].forEach((r) => {
			if (!r || typeof r.querySelectorAll !== "function") return;
			r.querySelectorAll(".gf-gp-host").forEach(add);
		});
		if (frm && frm._gf_proc_ws_el) add(frm._gf_proc_ws_el);
		return nodes;
	}

	function clearWorkspace(frm) {
		if (!frm) return;
		collectWorkspaceNodes(frm).forEach((n) => {
			if (typeof n.remove === "function") n.remove();
		});
		restoreRedundantCustomerFields(frm);
		frm._gf_proc_ws_el = null;
		frm._gf_proc_ws_job = null;
		frm._gf_proc_context = null;
	}

	function mountHost(frm) {
		const host = resolveWorkspaceHost(frm);
		if (!host || !host.rootEl) return null;
		const { rootEl, prepend, isDashboard } = host;
		if (isDashboard) {
			if (frm.dashboard && typeof frm.dashboard.show === "function") frm.dashboard.show();
			if (frm.dashboard && frm.dashboard.parent && typeof frm.dashboard.parent.removeClass === "function") {
				frm.dashboard.parent.removeClass("empty-section hide hidden");
				frm.dashboard.parent.addClass("visible-section");
			}
			if (rootEl.classList && typeof rootEl.classList.remove === "function") {
				rootEl.classList.remove("empty-section", "hide", "hidden");
				rootEl.classList.add("visible-section");
			}
		}
		let el = rootEl.querySelector(".gf-gp-host");
		collectWorkspaceNodes(frm).forEach((existing) => {
			if (existing !== el && typeof existing.remove === "function") existing.remove();
		});
		if (!el && typeof document !== "undefined") {
			el = document.createElement("div");
			el.className = "gf-gp-host";
			if (prepend && typeof rootEl.prepend === "function") {
				rootEl.prepend(el);
			} else if (prepend && typeof rootEl.insertBefore === "function") {
				rootEl.insertBefore(el, rootEl.firstChild || null);
			} else {
				rootEl.appendChild(el);
			}
		}
		frm._gf_proc_ws_el = el;
		return el;
	}

	function suppressRedundantCustomerFields(frm) {
		// Suppress ONLY redundant read-only customer display fields after successful mount;
		// keep customer Link and all editable fields intact.
		["customer_name", "customer_display"].forEach((fn) => {
			const field = frm && frm.fields_dict && frm.fields_dict[fn];
			const el = unwrapEl(field && field.$wrapper);
			if (el && el.classList && typeof el.classList.add === "function") {
				el.classList.add("gf-gp-hidden-redundant");
			}
		});
	}

	function restoreRedundantCustomerFields(frm) {
		["customer_name", "customer_display"].forEach((fn) => {
			const field = frm && frm.fields_dict && frm.fields_dict[fn];
			const el = unwrapEl(field && field.$wrapper);
			if (el && el.classList && typeof el.classList.remove === "function") {
				el.classList.remove("gf-gp-hidden-redundant");
			}
		});
	}

	function badgeTone(domain, val) {
		const v = String(val || "");
		if (domain === "document") {
			if (v === "Submitted") return "ok";
			if (v === "Cancelled") return "danger";
			return "";
		}
		if (domain === "operations") {
			if (v === "All Completed") return "ok";
			if (v === "In Progress" || v === "Partially Completed") return "warn";
			if (v === "No Operations Required") return "info";
			return "";
		}
		if (domain === "stock") {
			if (v === "Posted") return "ok";
			if (v === "Movement Cancelled" || v === "Cancelled") return "danger";
			if (v === "Draft Movement" || v === "Ready for Review") return "warn";
			return "";
		}
		return "";
	}

	function docLinkOrText(doctype, info) {
		if (!info) return "—";
		if (info.readable && info.name) {
			const slug = String(doctype).toLowerCase().replace(/\s+/g, "-");
			return `<a class="gf-gp-link" href="/app/${slug}/${encodeURIComponent(info.name)}">${esc(info.label || info.name)}</a>`;
		}
		return `<span class="text-muted">${esc(info.label || "—")}</span>`;
	}

	function buildProcessingWorkspaceHtml(ctx, { dirty = false } = {}) {
		const st = ctx.states || {};
		const prog = ctx.progress || {};
		const cust = ctx.customer || {};
		const drawings = ctx.drawings || [];
		const restrictedDrawings = Number(ctx.restricted_drawings_count || 0);
		const caps = ctx.capabilities || {};
		const ops = ctx.operations || [];
		const inputs = ctx.inputs || [];

		const cjHtml = ctx.cutting_job_readable && ctx.cutting_job
			? `<a class="gf-gp-link" href="/app/cutting-job/${encodeURIComponent(ctx.cutting_job)}">${esc(ctx.cutting_job_label)}</a>`
			: esc(ctx.cutting_job_label || "—");
		const srcMovesHtml = (ctx.source_movements || []).length
			? ctx.source_movements.map((m) => docLinkOrText("Stock Entry", m)).join(", ")
			: "—";
		const custHtml = cust.readable && cust.customer
			? `<a class="gf-gp-link" href="/app/customer/${encodeURIComponent(cust.customer)}">${esc(cust.label)}</a>`
			: esc(cust.label || "—");

		const progressText = prog.has_required_operations
			? `${fmtNum(prog.completed_count)} / ${fmtNum(prog.required_count)} (${fmtNum(prog.progress_percent, 0)}%)`
			: __("0 required operations");
		const progressBar = prog.has_required_operations
			? `<div class="gf-gp-progress"><div class="gf-gp-line" style="padding:0"><small><strong>${__("Operations Progress")}</strong>: ${esc(progressText)}</small></div><div class="gf-gp-bar-track" role="progressbar" aria-valuenow="${esc(prog.progress_percent)}" aria-valuemin="0" aria-valuemax="100"><div class="gf-gp-bar-fill" style="width:${Math.min(100, Math.max(0, Number(prog.progress_percent || 0)))}%"></div></div></div>`
			: `<div class="gf-gp-progress"><small>${__("No processing operations are required for this job.")}</small></div>`;

		const drawingBtnLabel = drawings.length > 1
			? __("Open Drawing ({0})", [drawings.length])
			: __("Open Drawing");
		const headerDrawingBtn = drawings.length > 0
			? `<button type="button" class="gf-gp-btn gf-gp-sub" data-gp-action="open_drawings" data-gp-op="">${esc(drawingBtnLabel)}</button>`
			: restrictedDrawings > 0
				? `<span class="gf-gp-badge warn">${__("{0} restricted drawing(s)", [restrictedDrawings])}</span>`
				: `<span class="gf-gp-badge">${__("No drawing attached")}</span>`;

		const sourcesHtml = inputs.length
			? `<div class="gf-gp-sources">
				<small><strong>${__("Source Cut WIP Lines")} (${inputs.length})</strong></small>
				${inputs.map((inp) => {
					const soHtml = inp.sales_order_readable && inp.sales_order
						? `<a class="gf-gp-link" href="/app/sales-order/${encodeURIComponent(inp.sales_order)}">${esc(inp.sales_order_label)}</a>`
						: esc(inp.sales_order_label || "—");
					const remHtml = inp.remaining_wip_qty !== null && inp.remaining_wip_qty !== undefined
						? `<span><strong>${__("Remaining WIP")}:</strong> ${fmtNum(inp.remaining_wip_qty)} Nos</span>`
						: "";
					const rowBlk = (inp.blockers || []).length
						? `<div class="text-danger" style="width:100%;font-size:11px">${inp.blockers.map(esc).join(" · ")}</div>`
						: "";
					return `<div class="gf-gp-source-row">
						<div><strong>${esc(inp.cut_wip_item)}</strong> · ${soHtml}${inp.sales_order_item ? ` <span class="text-muted">(${esc(inp.sales_order_item)})</span>` : ""}</div>
						<div style="display:flex;gap:12px;flex-wrap:wrap">
							<span>${fmtNum(inp.length_mm)}×${fmtNum(inp.width_mm)} mm${inp.thickness_mm ? ` · ${fmtNum(inp.thickness_mm)} mm` : ""}</span>
							<span><strong>${fmtNum(inp.qty)} Nos</strong> · ${fmtNum(inp.total_area_m2, 3)} m²</span>
							${remHtml}
						</div>
						${rowBlk}
					</div>`;
				}).join("")}
			</div>`
			: "";

		const dirtyBanner = dirty
			? `<p class="gf-gp-alert" role="status">${__("Save or discard edits before changing operation status.")}</p>`
			: "";
		const blockerBanner = (ctx.job_blockers || []).length
			? `<p class="gf-gp-alert danger" role="alert">${ctx.job_blockers.map(esc).join(" · ")}</p>`
			: "";

		const cancelBanner = ctx.cancellation_blockers && ctx.cancellation_blockers.blocked && caps.can_cancel
			? `<div class="gf-gp-alert" role="status">
				<strong>${__("Cancellation Blockers")}</strong> (${esc(ctx.cancellation_blockers.reversal_order || "")}):
				${(ctx.cancellation_blockers.blockers || []).map((b) => {
					if (b.readable && b.doctype && b.name) {
						const slug = String(b.doctype).toLowerCase().replace(/\s+/g, "-");
						return `<a class="gf-gp-link" href="/app/${slug}/${encodeURIComponent(b.name)}">${esc(b.label)}</a>`;
					}
					return esc(b.label);
				}).join(", ")}
			</div>`
			: "";

		const opsHtml = ops.length
			? ops.map((row, idx) => {
				const tone = ["active", "done", "pending"].includes(row.tone) ? row.tone : "pending";
				const recCls = row.recommended ? " gf-gp-recommended" : "";
				const countSub = row.operation_count > 1
					? `${fmtNum(row.piece_qty)} Nos (${fmtNum(row.operation_count)}/pc · ${fmtNum(row.total_repetitions)} total ops)`
					: `${fmtNum(row.piece_qty)} Nos`;
				const metaParts = [];
				if (row.modified_by) metaParts.push(esc(row.modified_by));
				if (row.modified) metaParts.push(esc(String(row.modified).slice(0, 16)));
				if (row.notes) metaParts.push(esc(row.notes));
				const metaLine = metaParts.length ? `<small>${metaParts.join(" · ")}</small>` : "";
				const opDrawBtn = (row.drawing_ids || []).length > 0
					? `<button type="button" class="gf-gp-btn gf-gp-sub" data-gp-action="open_drawings" data-gp-op="${esc(row.id)}">${__("Drawing")}</button>`
					: "";
				let actionBtn = "";
				if (!dirty && !(ctx.job_blockers || []).length) {
					if (row.action === "start") {
						actionBtn = `<button type="button" class="gf-gp-btn${row.recommended ? "" : " gf-gp-sub"}" data-gp-action="run_op" data-gp-key="${esc(row.action_key)}">${__("Start")}</button>`;
					} else if (row.action === "complete") {
						actionBtn = `<button type="button" class="gf-gp-btn${row.recommended ? "" : " gf-gp-sub"}" data-gp-action="run_op" data-gp-key="${esc(row.action_key)}">${__("Complete")}</button>`;
					}
				}
				return `<li class="gf-gp-row gf-gp-${tone}${recCls}" data-gp-row-id="${esc(row.id)}">
					<span class="gf-gp-step" aria-hidden="true">${tone === "done" ? "✓" : String(idx + 1).padStart(2, "0")}</span>
					<div class="gf-gp-info">
						<strong>${esc(row.label)}${row.recommended ? ` <span class="gf-gp-badge info">${__("Next")}</span>` : ""}</strong>
						<small>${esc(countSub)} · ${esc(row.status)}</small>
						${metaLine}
						${row.blocker ? `<small class="text-danger">${esc(row.blocker)}</small>` : ""}
					</div>
					<div class="gf-gp-actions">${opDrawBtn}${actionBtn}</div>
				</li>`;
			}).join("")
			: `<li class="gf-gp-row"><div class="gf-gp-info"><small>${__("No operation rows defined on this Processing Job.")}</small></div></li>`;

		const footerBtns = [];
		if (caps.can_review_output) {
			footerBtns.push(`<button type="button" class="gf-gp-btn gf-gp-sub" data-gp-action="review_output">${__("Review Finished Goods Output")}</button>`);
		}
		if (caps.can_open_stock_entry && ctx.linked_stock_entry) {
			footerBtns.push(`<button type="button" class="gf-gp-btn gf-gp-sub" data-gp-action="open_se">${__("Open Stock Entry")}</button>`);
		}
		if (caps.can_recover_cancelled_movement && !dirty) {
			footerBtns.push(`<button type="button" class="gf-gp-btn gf-gp-sub" data-gp-action="run_op" data-gp-key="recover_cancelled_movement">${__("Recover Cancelled Movement")}</button>`);
		}
		if (caps.can_complete_job && !dirty) {
			footerBtns.push(`<button type="button" class="gf-gp-btn" data-gp-action="run_op" data-gp-key="complete_job">${__("Complete Job")}</button>`);
		}

		const readinessText = st.stock === "Posted"
			? __("Finished goods movement posted{0}.", [ctx.linked_stock_entry_readable && ctx.linked_stock_entry ? ` (${ctx.linked_stock_entry})` : ""])
			: st.stock === "Draft Movement"
				? __("Draft finished goods movement awaits review and explicit submit.")
				: st.stock === "Ready for Review"
					? __("All operations complete. Review exact output before creating or posting Repack #2.")
					: st.stock === "Movement Cancelled"
						? __("Linked movement is cancelled. Recover it before creating a replacement.")
						: __("Complete all required operations to unlock finished goods posting.");

		return `<section class="gf-gp" aria-label="${__("Processing workspace")}">
			<header class="gf-gp-line">
				<div>
					<span class="gf-gp-eyebrow">${__("Glass Processing Job")} · ${esc(ctx.processing_job)}</span>
					<h3>${esc(ctx.glass_type_summary || "Glass")} · ${esc(ctx.thickness_summary || "—")}</h3>
					<small>${__("Customer")}: ${custHtml} · ${esc(ctx.size_summary || "—")}</small>
					<div class="gf-gp-badges">
						<span class="gf-gp-badge ${badgeTone("document", st.document)}">${__("Doc")}: ${esc(st.document || "Draft")}</span>
						<span class="gf-gp-badge ${badgeTone("operations", st.operations)}">${__("Ops")}: ${esc(st.operations || "Pending")}</span>
						<span class="gf-gp-badge ${badgeTone("stock", st.stock)}">${__("Stock")}: ${esc(st.stock || "Unposted")}</span>
					</div>
				</div>
				<div class="gf-gp-actions">${headerDrawingBtn}</div>
			</header>
			<div class="gf-gp-metrics">
				<div><span>${__("Cutting Job")}</span><strong>${cjHtml}</strong><small>${__("Source Move")}: ${srcMovesHtml}</small></div>
				<div><span>${__("Quantity / Area")}</span><strong>${fmtNum(ctx.total_input_nos)} Nos</strong><small>${fmtNum(ctx.total_input_area_m2, 3)} m²</small></div>
				<div><span>${__("Operations Done")}</span><strong>${esc(progressText)}</strong></div>
				<div><span>${__("Finished Stock")}</span><strong>${esc(st.stock || "Unposted")}</strong></div>
			</div>
			${sourcesHtml}
			${dirtyBanner}
			${blockerBanner}
			${cancelBanner}
			${progressBar}
			<ol class="gf-gp-list">${opsHtml}</ol>
			<footer class="gf-gp-line">
				<div><strong>${__("Finished Goods")}</strong><small>${esc(readinessText)}</small></div>
				<div class="gf-gp-actions">${footerBtns.join("")}</div>
			</footer>
		</section>`;
	}

	function openDrawings(ctx, opId) {
		const allDrawings = ctx.drawings || [];
		const restricted = Number(ctx.restricted_drawings_count || 0);
		let filtered = allDrawings;
		if (opId) {
			const op = (ctx.operations || []).find((o) => o.id === opId);
			if (op && Array.isArray(op.drawing_ids) && op.drawing_ids.length) {
				const allowed = new Set(op.drawing_ids);
				filtered = allDrawings.filter((d) => allowed.has(d.id));
			}
		}
		if (!filtered.length) {
			frappe.msgprint({
				title: __("Design Drawings"),
				indicator: restricted > 0 ? "orange" : "blue",
				message: restricted > 0
					? __("No permitted drawings available. {0} attached file(s) are restricted.", [restricted])
					: __("No design drawing is attached to this job or its readable specification."),
			});
			return;
		}
		if (filtered.length === 1 && restricted === 0 && typeof window !== "undefined" && typeof window.open === "function") {
			window.open(filtered[0].file_url, "_blank", "noopener,noreferrer");
			return;
		}
		const itemsHtml = filtered.map((d) =>
			`<div style="display:flex;justify-content:space-between;align-items:center;gap:10px;padding:10px 0;border-bottom:1px solid #dfe6ea">
				<div><strong>${esc(d.file_name)}</strong><div class="text-muted" style="font-size:12px">${esc(d.source_doctype)}: ${esc(d.source_label)}</div></div>
				<a class="gf-gp-btn gf-gp-sub" style="text-decoration:none" href="${esc(d.file_url)}" target="_blank" rel="noopener noreferrer">${__("Open")}</a>
			</div>`
		).join("");
		const restrictedNote = restricted > 0
			? `<p class="text-muted" style="margin-top:8px;font-size:12px">${__("{0} restricted file(s) hidden.", [restricted])}</p>`
			: "";
		const dlg = new frappe.ui.Dialog({
			title: __("Design Drawings — {0}", [ctx.processing_job]),
			fields: [{ fieldname: "list_html", fieldtype: "HTML" }],
			primary_action_label: __("Close"),
			primary_action() {
				dlg.hide();
			},
		});
		dlg.fields_dict.list_html.$wrapper.html(`<div class="gf-gp-review">${itemsHtml}${restrictedNote}</div>`);
		dlg.show();
	}

	function buildOutputReviewHtml(rev, { ackChecked = false } = {}) {
		const showCost = rev.can_view_costs === true && Boolean(rev.valuation);
		const inputsRows = (rev.inputs || []).map((i) => {
			const batches = (i.batch_nos || []).length ? i.batch_nos.map(esc).join(", ") : "—";
			const so = i.sales_order_readable && i.sales_order ? esc(i.sales_order_label) : esc(i.sales_order_label || "—");
			return `<tr>
				<td>${esc(i.cut_wip_item)}</td>
				<td>${batches}</td>
				<td>${esc(i.warehouse || "—")}</td>
				<td>${fmtNum(i.qty)} Nos</td>
				<td>${fmtNum(i.total_area_m2, 3)} m²</td>
				<td>${so}${i.sales_order_item ? `<div class="text-muted" style="font-size:11px">${esc(i.sales_order_item)}</div>` : ""}</td>
			</tr>`;
		}).join("");
		const outputsRows = (rev.outputs || []).map((o) => {
			const batches = (o.batch_nos || []).length ? o.batch_nos.map(esc).join(", ") : __("Assigned on draft");
			const so = o.sales_order_readable && o.sales_order ? esc(o.sales_order_label) : esc(o.sales_order_label || "—");
			return `<tr>
				<td>${esc(o.final_item)}</td>
				<td>${batches}</td>
				<td>${esc(o.warehouse || "—")}</td>
				<td>${fmtNum(o.qty)} Nos</td>
				<td>${fmtNum(o.area_m2, 3)} m²</td>
				<td>${so}</td>
			</tr>`;
		}).join("");

		const totalOutQty = (rev.outputs || []).reduce((acc, o) => acc + Number(o.qty || 0), 0);
		const isProv = showCost && (rev.valuation.is_provisional !== undefined
			? Boolean(rev.valuation.is_provisional)
			: (rev.movement_docstatus !== 1 && !rev.is_posted));
		const stageLabel = isProv ? __("Provisional") : __("Posted");
		const rawUnitRate = showCost
			? (rev.valuation.finished_goods_unit_rate !== null && rev.valuation.finished_goods_unit_rate !== undefined
				? rev.valuation.finished_goods_unit_rate
				: (rev.valuation.finished_goods_value !== null && rev.valuation.finished_goods_value !== undefined && totalOutQty > 0
					? Number(rev.valuation.finished_goods_value) / totalOutQty
					: null))
			: null;
		const valHtml = showCost
			? `<h5 style="margin:12px 0 6px">${__("Valuation Summary")} <span class="text-muted" style="font-weight:400;font-size:12px">(${esc(stageLabel)} · ${esc(rev.valuation.basis)})</span></h5>
			<dl class="gf-gp-review-dl">
				<div><dt>${esc(stageLabel)} ${__("Consumed WIP Value")}</dt><dd>${esc(fmtCurrency(rev.valuation.consumed_wip_value, rev.valuation.currency))}</dd></div>
				<div><dt>${__("Capitalized Processing Cost")}</dt><dd>${esc(fmtCurrency(rev.valuation.processing_cost_value, rev.valuation.currency))}</dd></div>
				<div><dt>${esc(stageLabel)} ${__("Finished Goods Total")}</dt><dd>${esc(fmtCurrency(rev.valuation.finished_goods_value, rev.valuation.currency))}</dd></div>
				<div><dt>${esc(stageLabel)} ${__("Rate / Piece")}</dt><dd>${rawUnitRate !== null && rawUnitRate !== undefined ? `${esc(fmtCurrency(rawUnitRate, rev.valuation.currency))} / Nos` : "—"}</dd></div>
			</dl>`
			: "";

		const blockersHtml = (rev.blockers || []).length
			? `<div class="gf-gp-alert danger" role="alert" style="margin-bottom:10px;border-radius:8px;border:1px solid #fca5a5">${rev.blockers.map(esc).join("<br>")}</div>`
			: "";
		const handoffHtml = rev.handoff_message
			? `<div class="gf-gp-alert" role="status" style="margin-bottom:10px;border-radius:8px;border:1px solid #f5d08a">${esc(rev.handoff_message)}</div>`
			: "";

		const ops = rev.operations_summary || {};
		const voucherLabel = rev.linked_stock_entry_label
			? `${esc(rev.linked_stock_entry_label)} (${rev.movement_docstatus === 1 ? __("Submitted") : rev.movement_docstatus === 2 ? __("Cancelled") : __("Draft")})`
			: __("No draft created yet");

		const ackHtml = rev.can_submit_movement
			? `<label class="gf-gp-ack">
				<input type="checkbox" data-gp-rev-ack="1"${ackChecked ? " checked" : ""}>
				<span>${__("I have reviewed the cut inputs, finished goods outputs, warehouses, and acknowledge that submitting posts inventory and GL entries.")}</span>
			</label>`
			: "";

		const btns = [];
		if (rev.can_open_stock_entry && rev.linked_stock_entry) {
			btns.push(`<button type="button" class="gf-gp-btn gf-gp-sub" data-gp-rev-action="open_se">${__("Open Stock Entry")}</button>`);
		}
		if (rev.can_recover_cancelled_movement) {
			btns.push(`<button type="button" class="gf-gp-btn gf-gp-sub" data-gp-rev-action="recover">${__("Recover Cancelled Movement")}</button>`);
		}
		if (rev.can_create_draft_movement) {
			btns.push(`<button type="button" class="gf-gp-btn" data-gp-rev-action="create_draft">${__("Create Draft Finished Goods Movement")}</button>`);
		}
		if (rev.can_submit_movement) {
			btns.push(`<button type="button" class="gf-gp-btn" data-gp-rev-action="submit"${ackChecked ? "" : " disabled"}>${__("Submit Finished Goods Movement")}</button>`);
		}
		if (rev.can_complete_job) {
			btns.push(`<button type="button" class="gf-gp-btn" data-gp-rev-action="complete_job">${__("Complete Job")}</button>`);
		}

		return `<div class="gf-gp-review gf-gp-review-wrap">
			${blockersHtml}
			${handoffHtml}
			<dl class="gf-gp-review-dl" style="margin-bottom:12px">
				<div><dt>${__("Processing Job")}</dt><dd>${esc(rev.processing_job)}</dd></div>
				<div><dt>${__("Operations")}</dt><dd>${fmtNum(ops.completed_count)} / ${fmtNum(ops.required_count)} ${ops.all_completed ? __("Complete") : __("Pending")}</dd></div>
				<div><dt>${__("Repack #2 Voucher")}</dt><dd>${voucherLabel}</dd></div>
				<div><dt>${__("Status")}</dt><dd>${esc(rev.status)}</dd></div>
			</dl>
			<h5 style="margin:10px 0 4px">${__("Cut WIP Inputs")}</h5>
			<div class="gf-gp-review-table-wrap">
				<table class="table table-bordered table-condensed" style="font-size:12px;margin:0">
					<thead><tr><th>${__("Item")}</th><th>${__("Batch")}</th><th>${__("From Warehouse")}</th><th>${__("Qty")}</th><th>${__("Area")}</th><th>${__("Sales Order")}</th></tr></thead>
					<tbody>${inputsRows || `<tr><td colspan="6" class="text-muted">—</td></tr>`}</tbody>
				</table>
			</div>
			<h5 style="margin:10px 0 4px">${__("Finished Goods Outputs")}</h5>
			<div class="gf-gp-review-table-wrap">
				<table class="table table-bordered table-condensed" style="font-size:12px;margin:0">
					<thead><tr><th>${__("Final Item")}</th><th>${__("Batch")}</th><th>${__("To Warehouse")}</th><th>${__("Qty")}</th><th>${__("Area")}</th><th>${__("Sales Order")}</th></tr></thead>
					<tbody>${outputsRows || `<tr><td colspan="6" class="text-muted">—</td></tr>`}</tbody>
				</table>
			</div>
			${valHtml}
			${ackHtml}
			<div class="gf-gp-footer-btns">
				<button type="button" class="gf-gp-btn gf-gp-sub" data-gp-rev-action="refresh">${__("Refresh")}</button>
				${btns.join("")}
			</div>
		</div>`;
	}

	function openProcessingOutputReviewDialog(frm) {
		if (!frm || !frm.doc || !frm.doc.name) return null;
		injectStyles();
		const reqSeq = (frm._gf_proc_rev_seq || 0) + 1;
		frm._gf_proc_rev_seq = reqSeq;

		let dlg = null;
		let currentRev = null;
		let inFlight = false;
		let ackChecked = false;

		function renderContent(rev) {
			currentRev = rev;
			const wrap = dlg.fields_dict.review_html.$wrapper;
			wrap.html(buildOutputReviewHtml(rev, { ackChecked }));
			const el = unwrapEl(wrap);
			if (!el || typeof el.querySelector !== "function") return;

			const ackEl = el.querySelector("[data-gp-rev-ack='1']");
			const submitBtn = el.querySelector("[data-gp-rev-action='submit']");
			if (ackEl) {
				ackEl.addEventListener("change", () => {
					ackChecked = Boolean(ackEl.checked);
					if (submitBtn) submitBtn.disabled = !ackChecked || inFlight;
				});
			}

			el.querySelectorAll("[data-gp-rev-action]").forEach((btn) => {
				btn.addEventListener("click", () => {
					const act = btn.getAttribute("data-gp-rev-action");
					if (act === "refresh") {
						ackChecked = false;
						refreshReview();
						return;
					}
					if (act === "open_se" && currentRev && currentRev.linked_stock_entry) {
						dlg.hide();
						frappe.set_route("Form", "Stock Entry", currentRev.linked_stock_entry);
						return;
					}
					if (inFlight || !currentRev) return;
					if (act === "create_draft") {
						inFlight = true;
						btn.disabled = true;
						frm.call("create_repack_stock_entry").then(({ message } = {}) => {
							inFlight = false;
							ackChecked = false;
							frappe.show_alert({ message: (message && message.message) || __("Draft movement created."), indicator: "green" });
							refreshReview();
							if (typeof frm.reload_doc === "function") frm.reload_doc();
						}).catch(() => {
							inFlight = false;
							btn.disabled = false;
						});
						return;
					}
					if (act === "recover") {
						inFlight = true;
						btn.disabled = true;
						frm.call("recover_cancelled_stock_movement").then(() => {
							inFlight = false;
							ackChecked = false;
							refreshReview();
							if (typeof frm.reload_doc === "function") frm.reload_doc();
						}).catch(() => {
							inFlight = false;
							btn.disabled = false;
						});
						return;
					}
					if (act === "complete_job") {
						inFlight = true;
						btn.disabled = true;
						frappe.call({
							method: `${PROC_UX_API}.run_processing_workspace_action`,
							args: {
								processing_job: frm.doc.name,
								action: "complete_job",
								expected_modified: currentRev.job_modified,
							},
							freeze: true,
							callback({ message } = {}) {
								inFlight = false;
								if (message && message.ok) {
									frappe.show_alert({ message: message.message || __("Job completed."), indicator: "green" });
									dlg.hide();
									if (typeof frm.reload_doc === "function") frm.reload_doc();
								} else {
									btn.disabled = false;
								}
							},
							error() {
								inFlight = false;
								btn.disabled = false;
							},
						});
						return;
					}
					if (act === "submit") {
						if (!ackChecked) {
							frappe.msgprint(__("Please acknowledge the inventory and GL impact before submitting."));
							return;
						}
						inFlight = true;
						btn.disabled = true;
						frappe.call({
							method: `${PROC_UX_API}.submit_reviewed_processing_stock_movement`,
							args: {
								processing_job: frm.doc.name,
								stock_entry: currentRev.linked_stock_entry,
								confirmed: 1,
								expected_job_modified: currentRev.job_modified,
								expected_stock_entry_modified: currentRev.movement_modified,
							},
							freeze: true,
							callback({ message } = {}) {
								inFlight = false;
								if (message && message.ok) {
									frappe.show_alert({ message: message.message || __("Finished goods movement submitted."), indicator: "green" });
									dlg.hide();
									if (typeof frm.reload_doc === "function") frm.reload_doc();
								} else {
									btn.disabled = !ackChecked;
								}
							},
							error() {
								// Always resolve current linked movement state before retry (handles timeouts & stale drafts).
								inFlight = false;
								ackChecked = false;
								refreshReview();
							},
						});
					}
				});
			});
		}

		function refreshReview() {
			frappe.call({
				method: `${PROC_UX_API}.get_processing_output_review`,
				args: { processing_job: frm.doc.name },
				callback({ message } = {}) {
					if (frm._gf_proc_rev_seq !== reqSeq || !message) return;
					if (!dlg) {
						dlg = new frappe.ui.Dialog({
							title: __("Review Finished Goods Output — {0}", [frm.doc.name]),
							size: "extra-large",
							fields: [{ fieldname: "review_html", fieldtype: "HTML" }],
							primary_action_label: __("Close"),
							primary_action() {
								dlg.hide();
							},
						});
						dlg.show();
					}
					renderContent(message);
				},
			});
		}

		refreshReview();
		return true;
	}

	function renderError(frm, message) {
		const el = mountHost(frm);
		if (!el) return null;
		el.innerHTML = `<div class="gf-gp gf-gp-error">
			<div class="gf-gp-line" style="padding:0">
				<div>
					<strong>${__("Processing workspace could not load")}</strong>
					<small>${esc(message || __("The core form below remains usable."))}</small>
				</div>
				<button type="button" class="gf-gp-btn gf-gp-sub" data-gp-retry="1">${__("Retry")}</button>
			</div>
		</div>`;
		if (typeof el.querySelector === "function") {
			const retryBtn = el.querySelector("[data-gp-retry='1']");
			if (retryBtn) retryBtn.addEventListener("click", () => render(frm));
		}
		return el;
	}

	function render(frm) {
		if (!frm || !frm.doc || (typeof frm.is_new === "function" && frm.is_new()) || !frm.doc.name) {
			clearWorkspace(frm);
			return;
		}
		injectStyles();
		const seq = (frm._gf_proc_ws_seq || 0) + 1;
		frm._gf_proc_ws_seq = seq;
		const capturedJob = frm.doc.name;

		if (frm._gf_proc_ws_job && frm._gf_proc_ws_job !== capturedJob) {
			restoreRedundantCustomerFields(frm);
			const el = mountHost(frm);
			if (el) {
				el.innerHTML = `<div class="gf-gp"><div class="gf-gp-line"><small>${__("Loading Processing Job workspace…")}</small></div></div>`;
			}
			frm._gf_proc_context = null;
		}
		frm._gf_proc_ws_job = capturedJob;

		frappe.call({
			method: `${PROC_UX_API}.get_processing_job_workspace_context`,
			args: { processing_job: capturedJob },
			callback({ message: ctx } = {}) {
				if (frm._gf_proc_ws_seq !== seq || !frm.doc || frm.doc.name !== capturedJob) return;
				if (!ctx || !ctx.states || !Array.isArray(ctx.operations)) {
					renderError(frm, __("Workspace returned incomplete data. Core form remains usable below."));
					return;
				}
				frm._gf_proc_context = ctx;
				const el = mountHost(frm);
				if (!el) return;
				const isDirty = Boolean(frm.is_dirty && frm.is_dirty());
				el.innerHTML = buildProcessingWorkspaceHtml(ctx, { dirty: isDirty });
				suppressRedundantCustomerFields(frm);

				let busy = false;
				if (typeof el.querySelectorAll === "function") {
					el.querySelectorAll("[data-gp-action]").forEach((btn) => {
						btn.addEventListener("click", () => {
							if (busy || btn.disabled) return;
							const act = btn.getAttribute("data-gp-action");
							if (act === "open_drawings") {
								openDrawings(ctx, btn.getAttribute("data-gp-op") || "");
								return;
							}
							if (act === "review_output") {
								openProcessingOutputReviewDialog(frm);
								return;
							}
							if (act === "open_se" && ctx.linked_stock_entry) {
								frappe.set_route("Form", "Stock Entry", ctx.linked_stock_entry);
								return;
							}
							if (act === "run_op") {
								const opKey = btn.getAttribute("data-gp-key");
								if (!opKey) return;
								busy = true;
								el.querySelectorAll("button.gf-gp-btn").forEach((b) => { b.disabled = true; });
								frappe.call({
									method: `${PROC_UX_API}.run_processing_workspace_action`,
									args: {
										processing_job: capturedJob,
										action: opKey,
										expected_modified: ctx.modified,
									},
									freeze: true,
									callback({ message: res } = {}) {
										busy = false;
										if (frm._gf_proc_ws_seq !== seq || !frm.doc || frm.doc.name !== capturedJob) return;
										if (res && res.ok) {
											frappe.show_alert({ message: res.message || __("Updated."), indicator: "green" });
											if (typeof frm.reload_doc === "function") {
												frm.reload_doc();
											} else {
												render(frm);
											}
										} else {
											el.querySelectorAll("button.gf-gp-btn").forEach((b) => { b.disabled = false; });
										}
									},
									error() {
										busy = false;
										el.querySelectorAll("button.gf-gp-btn").forEach((b) => { b.disabled = false; });
									},
								});
							}
						});
					});
				}
			},
			error(err) {
				if (frm._gf_proc_ws_seq !== seq || !frm.doc || frm.doc.name !== capturedJob) return;
				const detail =
					(err && err.responseJSON && (err.responseJSON.exception || err.responseJSON.exc_type)) ||
					__("Could not load Processing Job workspace. Core form remains usable below.");
				renderError(frm, detail);
			},
		});
	}

	window.glass_factory.processing_ux = {
		resolveWorkspaceHost,
		mountHost,
		clearWorkspace,
		buildProcessingWorkspaceHtml,
		buildOutputReviewHtml,
		openDrawings,
		openProcessingOutputReviewDialog,
		render,
	};
})();

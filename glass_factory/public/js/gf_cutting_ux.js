// UX-1A Operational Simplification Desk module for Glass Factory.
// Native Frappe Desk controls, strictly cost-free except authorized Review Cutting Output valuation.

(() => {
	window.glass_factory = window.glass_factory || {};

	const UX_API = "glass_factory.glass_factory.cutting_ux";
	const EXEC_API = "glass_factory.glass_factory.cutting_execution";

	const DERIVED_AREA_FIELDS = [
		"total_raw_area_m2",
		"total_produced_area_m2",
		"total_remnant_area_m2",
		"calculated_waste_area_m2",
		"area_reconciliation_diff_m2",
		"total_actual_cut_area_m2",
		"total_broken_area_m2",
		"total_actual_remnant_area_m2",
		"total_kerf_trim_waste_m2",
		"total_lost_remnant_area_m2",
		"total_other_scrap_area_m2",
		"total_irrecoverable_waste_m2",
	];

	const ADVANCED_COLLAPSE_SECTIONS = [
		"section_actual_execution",
		"section_actual_material_reconciliation",
		"section_optimization",
		"section_cutting_plan",
		"section_optimization_results",
		"section_cop",
	];

	const AREA_UOM_ALIASES = new Set(["square meter", "sq m", "sqm", "m2", "m²"]);

	const REMNANT_STATUS_LABELS = {
		Pending: "Pending",
		Recovered: "Recovered as Planned",
		Modified: "Resized",
		"Damaged / Lost": "Damaged / Lost",
		"Additional Recovery": "Additional Off-Cut",
	};

	const STYLE_ID = "gf-ux1a-styles";

	function esc(val) {
		return String(val ?? "")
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

	function isMissingQty(val) {
		return val === null || val === undefined || (typeof val === "string" && !val.trim());
	}

	function isWholeNonNegIntString(val) {
		if (isMissingQty(val) || typeof val === "boolean") return false;
		const s = String(val).trim();
		return /^\d+$/.test(s);
	}

	function injectStyles() {
		if (typeof document === "undefined" || !document.head) return;
		if (document.getElementById(STYLE_ID)) return;
		const style = document.createElement("style");
		style.id = STYLE_ID;
		style.textContent = `
			.gf-ux-workspace {
				border: 1px solid #cbd5e1;
				border-radius: 8px;
				background: #f8fafc;
				padding: 12px 14px;
				margin: 8px 0 12px;
				color: #0f172a;
				font-size: 13px;
			}
			.gf-ux-row { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: space-between; }
			.gf-ux-badges { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
			.gf-ux-badge {
				display: inline-flex; align-items: center; gap: 4px;
				padding: 3px 9px; border-radius: 999px; font-size: 11px; font-weight: 600;
				background: #e2e8f0; color: #1e293b; border: 1px solid #cbd5e1;
			}
			.gf-ux-badge.ok { background: #dcfce7; color: #166534; border-color: #86efac; }
			.gf-ux-badge.warn { background: #fef3c7; color: #92400e; border-color: #fcd34d; }
			.gf-ux-badge.danger { background: #fee2e2; color: #991b1b; border-color: #fca5a5; }
			.gf-ux-badge.info { background: #dbeafe; color: #1e40af; border-color: #93c5fd; }
			.gf-ux-primary-card {
				display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between;
				background: #ffffff; border: 1px solid #cbd5e1; border-left: 4px solid #2563eb;
				border-radius: 6px; padding: 10px 12px; margin-top: 10px;
			}
			.gf-ux-primary-card.green { border-left-color: #16a34a; }
			.gf-ux-primary-card.orange { border-left-color: #ea580c; }
			.gf-ux-primary-card.red { border-left-color: #dc2626; }
			.gf-ux-primary-card.gray { border-left-color: #64748b; }
			.gf-ux-grid {
				display: grid; gap: 8px; margin-top: 10px;
				grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
			}
			.gf-ux-stat {
				background: #ffffff; border: 1px solid #e2e8f0; border-radius: 6px; padding: 8px 10px;
			}
			.gf-ux-stat-label { font-size: 11px; color: #475569; font-weight: 600; text-transform: uppercase; letter-spacing: 0.03em; }
			.gf-ux-stat-val { font-size: 14px; font-weight: 600; color: #0f172a; margin-top: 2px; word-break: break-word; }
			.gf-ux-btn, .gf-ux-stepper, .gf-ux-touch-input {
				min-height: 44px; min-width: 44px;
			}
			.gf-ux-dlg-wrap { max-width: 100%; overflow-x: hidden; box-sizing: border-box; }
			.gf-ux-piece-card, .gf-ux-rem-card {
				border: 1px solid #cbd5e1; border-radius: 8px; background: #ffffff;
				padding: 12px; margin-bottom: 10px; max-width: 100%; box-sizing: border-box;
			}
			.gf-ux-piece-card.has-error, .gf-ux-rem-card.has-error { border-color: #dc2626; background: #fef2f2; }
			.gf-ux-count-controls { display: flex; flex-wrap: wrap; gap: 10px; align-items: flex-end; margin-top: 8px; }
			.gf-ux-stepper-group { display: inline-flex; align-items: center; gap: 4px; }
			.gf-ux-stepper-group input { width: 76px; text-align: center; min-height: 44px; font-size: 15px; font-weight: 600; }
			.gf-ux-quick-group { display: flex; flex-wrap: wrap; gap: 6px; }
			.gf-ux-balance-strip {
				display: grid; gap: 8px; margin-top: 10px;
				grid-template-columns: repeat(auto-fit, minmax(135px, 1fr));
				background: #f1f5f9; border: 1px solid #cbd5e1; border-radius: 6px; padding: 10px;
			}
			.gf-ux-inline-err { color: #b91c1c; font-size: 12px; margin-top: 4px; font-weight: 500; }
			.gf-ux-review-box {
				border: 1px solid #93c5fd; background: #eff6ff; border-radius: 6px; padding: 10px 12px; margin-top: 10px;
			}
			.gf-ux-gl-warning {
				border: 1px solid #f5d08a; background: #fff4db; color: #774a00;
				border-radius: 8px; padding: 10px 12px; margin-top: 12px; font-size: 12px; line-height: 1.45;
			}
			.gf-ux-ack {
				display: flex; gap: 10px; align-items: flex-start; padding: 12px; margin-top: 10px;
				min-height: 44px; background: #eff6ff; border: 1px solid #93c5fd; border-radius: 8px;
				cursor: pointer; font-size: 13px; color: #0f172a;
			}
			.gf-ux-ack input[type="checkbox"] {
				width: 22px; height: 22px; flex: 0 0 22px; margin-top: 1px; cursor: pointer;
			}
			.gf-ux-ack input[type="checkbox"]:focus-visible {
				outline: 3px solid #2563eb; outline-offset: 2px;
			}
			.gf-ux-so-hint {
				border: 1px solid #bfdbfe; background: #eff6ff; border-radius: 6px;
				padding: 8px 12px; margin: 6px 0 10px; font-size: 12px; color: #1e3a8a;
			}
			.gf-ux-so-row-hint {
				display: inline-block; margin-left: 6px; padding: 1px 6px; border-radius: 999px;
				font-size: 10px; font-weight: 600; background: #dbeafe; color: #1e40af;
				border: 1px solid #bfdbfe; white-space: nowrap; vertical-align: middle;
			}
			.gf-ux-workspace-error {
				border-color: #fca5a5; background: #fef2f2; color: #7f1d1d;
			}
			@media (max-width: 768px) {
				.gf-ux-primary-card { flex-direction: column; align-items: stretch; }
				.gf-ux-count-controls { flex-direction: column; align-items: stretch; }
				.gf-ux-stepper-group { justify-content: space-between; }
				.gf-ux-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
				.gf-ux-balance-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
			}
		`;
		document.head.appendChild(style);
	}

	function createAreaPreviewController(opts = {}) {
		const debounceMs = typeof opts.debounceMs === "number" ? opts.debounceMs : 150;
		const callFn = opts.call || ((args) => frappe.call(args));
		const setTimeoutFn = opts.setTimeout || ((fn, ms) => setTimeout(fn, ms));
		const clearTimeoutFn = opts.clearTimeout || ((id) => clearTimeout(id));
		const onStateChange = opts.onStateChange || (() => {});

		const state = {
			jobName: opts.jobName || "",
			status: "saved", // "saved" | "calculating" | "preview" | "recalculate_required"
			message: "",
			editVersion: 0,
			requestSeq: 0,
			disposed: false,
			timer: null,
			lastPreview: opts.initialPreview || null,
			reviewedRevision: opts.initialReviewedRevision || null,
		};

		function snapshot() {
			return {
				jobName: state.jobName,
				status: state.status,
				message: state.message,
				editVersion: state.editVersion,
				lastPreview: state.lastPreview,
				reviewedRevision: state.reviewedRevision,
			};
		}

		function clearTimer() {
			if (state.timer !== null) {
				clearTimeoutFn(state.timer);
				state.timer = null;
			}
		}

		function invalidate({ message = "Calculating…", status = "calculating", clearPreview = true } = {}) {
			if (state.disposed) return snapshot();
			clearTimer();
			state.editVersion += 1;
			state.reviewedRevision = null;
			state.status = status;
			state.message = message;
			if (clearPreview) {
				state.lastPreview = null;
			}
			const snap = snapshot();
			onStateChange(snap);
			return snap;
		}

		function requestPreview(draftState, { immediate = false, jobName = null, invalidMessage = null } = {}) {
			if (state.disposed) return;
			if (jobName !== null && jobName !== state.jobName) {
				state.jobName = jobName;
			}
			if (invalidMessage) {
				invalidate({ status: "recalculate_required", message: invalidMessage, clearPreview: true });
				return;
			}
			if (!state.jobName) {
				invalidate({ status: "recalculate_required", message: "Save to recalculate areas", clearPreview: true });
				return;
			}

			clearTimer();
			const capturedVersion = state.editVersion;
			const capturedJob = state.jobName;
			const seq = state.requestSeq + 1;
			state.requestSeq = seq;

			const fire = () => {
				if (state.disposed) return;
				if (state.editVersion !== capturedVersion || state.jobName !== capturedJob || state.requestSeq !== seq) {
					return;
				}
				const args = { cutting_job_name: capturedJob };
				if (draftState !== null && draftState !== undefined) {
					args.draft_state = JSON.stringify(draftState);
				}
				callFn({
					method: `${UX_API}.preview_cutting_execution`,
					args,
					callback({ message } = {}) {
						if (state.disposed) return;
						if (
							state.requestSeq !== seq ||
							state.editVersion !== capturedVersion ||
							state.jobName !== capturedJob
						) {
							return;
						}
						if (!message || !message.preview_supported) {
							state.status = "recalculate_required";
							state.message = "Save to recalculate areas";
							state.lastPreview = null;
							onStateChange(snapshot());
							return;
						}
						state.lastPreview = message;
						state.status = message.is_unsaved_preview ? "preview" : "saved";
						state.message = message.is_unsaved_preview ? "Unsaved preview" : "Saved reconciliation";
						onStateChange(snapshot());
					},
					error() {
						if (state.disposed) return;
						if (
							state.requestSeq !== seq ||
							state.editVersion !== capturedVersion ||
							state.jobName !== capturedJob
						) {
							return;
						}
						state.status = "recalculate_required";
						state.message = "Save to recalculate areas";
						state.lastPreview = null;
						onStateChange(snapshot());
					},
				});
			};

			if (immediate || debounceMs <= 0) {
				fire();
			} else {
				state.timer = setTimeoutFn(fire, debounceMs);
			}
		}

		function markSaved(preview, modified) {
			if (state.disposed) return snapshot();
			clearTimer();
			state.editVersion += 1;
			state.requestSeq += 1;
			state.lastPreview = preview || state.lastPreview;
			state.status = "saved";
			state.message = "Saved reconciliation";
			state.reviewedRevision = modified ? { modified: String(modified), preview: state.lastPreview } : null;
			const snap = snapshot();
			onStateChange(snap);
			return snap;
		}

		function dispose() {
			state.disposed = true;
			clearTimer();
		}

		return {
			invalidate,
			requestPreview,
			markSaved,
			setReviewedRevision(rev) {
				state.reviewedRevision = rev;
			},
			clearReviewedRevision() {
				state.reviewedRevision = null;
			},
			setJobName(jobName) {
				if (state.jobName !== jobName) {
					state.jobName = jobName;
					invalidate({ status: "calculating", message: "Calculating…", clearPreview: true });
				}
			},
			dispose,
			getState: snapshot,
		};
	}

	function setReadOnlyFieldDisplayText(frm, fieldname, text, tone = "muted") {
		const field = frm && frm.fields_dict && frm.fields_dict[fieldname];
		const $wrap = field && field.$wrapper;
		if (!$wrap || typeof $wrap.find !== "function") return;
		const color = tone === "danger" ? "#b91c1c" : tone === "preview" ? "#1d4ed8" : "#64748b";
		const target = $wrap.find(".control-value, .like-disabled-input");
		if (target && typeof target.text === "function") {
			target.text(text);
			if (typeof target.css === "function") {
				target.css("color", color);
			}
		}
	}

	function buildFormDraftOverlay(frm) {
		if (!frm || !frm.doc) return null;
		const pieces = (frm.doc.pieces || [])
			.filter((p) => p && p.name)
			.map((p) => ({
				name: p.name,
				qty_cut: p.qty_cut,
				qty_broken: p.qty_broken,
				broken_reason: p.broken_reason ?? "",
				execution_notes: p.execution_notes ?? "",
			}));
		const actual_remnants = (frm.doc.actual_remnants || [])
			.filter((r) => r && r.name)
			.map((r) => ({
				name: r.name,
				recovery_status: r.recovery_status,
				length_mm: r.length_mm,
				width_mm: r.width_mm,
				qty: r.qty,
				rack_location: r.rack_location ?? "",
				variance_reason: r.variance_reason ?? "",
				notes: r.notes ?? "",
			}));
		const piece_sheet_allocations = (frm.doc.piece_sheet_allocations || [])
			.filter((a) => a && a.name)
			.map((a) => ({
				name: a.name,
				qty_cut: a.qty_cut,
				qty_broken: a.qty_broken,
				broken_reason: a.broken_reason ?? "",
			}));
		return {
			pieces,
			actual_remnants,
			piece_sheet_allocations,
			execution_remarks: frm.doc.execution_remarks ?? "",
		};
	}

	function renderFormAreaPlaceholder(frm, snap) {
		if (!frm || !frm.doc) return;
		const status = snap.status;
		if (status === "calculating" || status === "recalculate_required") {
			const label = status === "calculating" ? __("Calculating…") : __("Save to recalculate areas");
			DERIVED_AREA_FIELDS.forEach((fn) => {
				setReadOnlyFieldDisplayText(frm, fn, label, status === "calculating" ? "muted" : "danger");
			});
		} else if (status === "preview" && snap.lastPreview) {
			const p = snap.lastPreview;
			const map = {
				total_raw_area_m2: p.total_raw_area_m2,
				total_produced_area_m2: p.total_actual_cut_area_m2,
				total_remnant_area_m2: p.total_actual_remnant_area_m2,
				calculated_waste_area_m2: p.total_irrecoverable_waste_m2,
				total_actual_cut_area_m2: p.total_actual_cut_area_m2,
				total_broken_area_m2: p.total_broken_area_m2,
				total_actual_remnant_area_m2: p.total_actual_remnant_area_m2,
				total_kerf_trim_waste_m2: p.total_kerf_trim_waste_m2,
				total_lost_remnant_area_m2: p.total_lost_remnant_area_m2,
				total_other_scrap_area_m2: p.total_other_scrap_area_m2,
				total_irrecoverable_waste_m2: p.total_irrecoverable_waste_m2,
			};
			Object.entries(map).forEach(([fn, val]) => {
				setReadOnlyFieldDisplayText(
					frm,
					fn,
					`${fmtNum(val, 6)} m² (${__("Unsaved preview")})`,
					"preview"
				);
			});
			setReadOnlyFieldDisplayText(
				frm,
				"area_reconciliation_diff_m2",
				p.is_posted
					? `${fmtNum(p.posted_reconciliation_diff_m2, 6)} m²`
					: __("Projected scrap: {0} m² (unposted)", [fmtNum(p.expected_posted_scrap_m2, 3)]),
				"preview"
			);
		}
		if (frm._gf_ux_ws_el && frm._gf_ux_context) {
			renderReconciliationStripIntoWorkspace(frm, snap);
		}
	}

	function ensureFormPreviewController(frm) {
		if (!frm || !frm.doc) return null;
		if (!frm._gf_ux_preview_ctrl) {
			frm._gf_ux_preview_ctrl = createAreaPreviewController({
				jobName: frm.is_new && frm.is_new() ? "" : (frm.doc.name || ""),
				onStateChange(snap) {
					renderFormAreaPlaceholder(frm, snap);
				},
			});
		}
		return frm._gf_ux_preview_ctrl;
	}

	function invalidateFormAreaSummary(frm, opts = {}) {
		if (!frm || !frm.doc) return;
		const ctrl = ensureFormPreviewController(frm);
		if (!ctrl) return;
		const isNew = typeof frm.is_new === "function" ? frm.is_new() : !frm.doc.name;
		if (isNew || opts.unsupported) {
			ctrl.invalidate({ status: "recalculate_required", message: __("Save to recalculate areas") });
			return;
		}
		ctrl.setJobName(frm.doc.name);
		ctrl.invalidate({ status: "calculating", message: __("Calculating…") });
		if (frm.doc.docstatus === 0 && frm.doc.execution_status === "In Progress") {
			const overlay = buildFormDraftOverlay(frm);
			// Client pre-check: if any piece has fractional/negative/excessive count, show Save to recalculate
			let badLocal = false;
			(frm.doc.pieces || []).forEach((p) => {
				if (!isMissingQty(p.qty_cut) && !isWholeNonNegIntString(p.qty_cut)) badLocal = true;
				if (!isMissingQty(p.qty_broken) && !isWholeNonNegIntString(p.qty_broken)) badLocal = true;
			});
			if (badLocal) {
				ctrl.invalidate({ status: "recalculate_required", message: __("Save to recalculate areas") });
				return;
			}
			ctrl.requestPreview(overlay, { jobName: frm.doc.name });
		} else {
			ctrl.invalidate({ status: "recalculate_required", message: __("Save to recalculate areas") });
		}
	}

	function getBadgeTone(domain, value) {
		const v = String(value || "");
		if (domain === "document") {
			if (v === "Submitted") return "ok";
			if (v === "Cancelled") return "danger";
			return "";
		}
		if (domain === "plan") {
			if (v === "Applied") return "ok";
			if (v === "Approved" || v === "Candidate" || v === "Running" || v === "Queued") return "info";
			if (v === "Stale" || v === "Failed" || v === "Infeasible") return "danger";
			return "";
		}
		if (domain === "execution") {
			if (v === "Confirmed" || v === "Legacy") return "ok";
			if (v === "In Progress") return "warn";
			return "";
		}
		if (domain === "stock") {
			if (v === "Posted") return "ok";
			if (v === "Awaiting Finance" || v === "Movement Cancelled") return "danger";
			if (v === "Remnants Only" || v === "Draft Movement" || v === "Awaiting Movement") return "warn";
			return "";
		}
		return "";
	}

	function buildReconciliationHtml(snap) {
		if (!snap || snap.status === "calculating") {
			return `<div class="gf-ux-stat" style="grid-column:1/-1"><div class="gf-ux-stat-label">${__("Material Balance")}</div><div class="gf-ux-stat-val text-muted">${__("Calculating…")}</div></div>`;
		}
		if (snap.status === "recalculate_required" || !snap.lastPreview) {
			return `<div class="gf-ux-stat" style="grid-column:1/-1;border-color:#fca5a5;background:#fef2f2"><div class="gf-ux-stat-label">${__("Material Balance")}</div><div class="gf-ux-stat-val text-danger">${__("Save to recalculate areas")}</div></div>`;
		}
		const p = snap.lastPreview;
		const modeLabel = snap.status === "preview"
			? `<span class="gf-ux-badge info">${__("Unsaved Preview")}</span>`
			: `<span class="gf-ux-badge ok">${__("Saved Reconciliation")}</span>`;
		const scrapCard = p.is_posted
			? `<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Posted Scrap")}</div><div class="gf-ux-stat-val">${fmtNum(p.posted_scrap_area_m2, 3)} m²</div></div>`
			: `<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Projected Scrap (Unposted)")}</div><div class="gf-ux-stat-val">${fmtNum(p.expected_posted_scrap_m2, 3)} m²</div></div>`;
		return `
			<div style="grid-column:1/-1;display:flex;align-items:center;gap:8px;margin-top:4px">${modeLabel}</div>
			<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Good Area")}</div><div class="gf-ux-stat-val">${fmtNum(p.total_actual_cut_area_m2, 6)} m²</div></div>
			<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Broken Area")}</div><div class="gf-ux-stat-val">${fmtNum(p.total_broken_area_m2, 6)} m²</div></div>
			<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Reusable Off-Cuts")}</div><div class="gf-ux-stat-val">${fmtNum(p.total_actual_remnant_area_m2, 6)} m²</div></div>
			<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Measured Waste")}</div><div class="gf-ux-stat-val">${fmtNum(p.total_irrecoverable_waste_m2, 6)} m²</div></div>
			${scrapCard}
		`;
	}

	function renderReconciliationStripIntoWorkspace(frm, snap) {
		const el = frm && frm._gf_ux_ws_el;
		if (!el || typeof el.querySelector !== "function") return;
		const recNode = el.querySelector("[data-gf-ux-rec-strip='1']");
		if (recNode) {
			recNode.innerHTML = buildReconciliationHtml(snap);
		}
	}

	function hasCssClass(el, cls) {
		if (!el) return false;
		const domEl = el[0] || el;
		if (domEl && domEl.classList && typeof domEl.classList.contains === "function") {
			return Boolean(domEl.classList.contains(cls));
		}
		if (typeof el.hasClass === "function") {
			return Boolean(el.hasClass(cls));
		}
		return false;
	}

	function collapseSectionIfExists(frm, fieldname) {
		const f = frm && frm.fields_dict && frm.fields_dict[fieldname];
		if (!f || !f.df || !f.df.collapsible) return false;
		if (!f.head || !f.body || typeof f.collapse !== "function") return false;
		if (!hasCssClass(f.head, "collapsible")) return false;
		if (f.expanded_by_user) return false;
		if (typeof f.has_missing_mandatory === "function" && f.has_missing_mandatory()) return false;
		f.collapse(true);
		return true;
	}

	function collapseAdvancedSections(frm) {
		if (!frm || !frm.doc) return;
		ADVANCED_COLLAPSE_SECTIONS.forEach((fn) => collapseSectionIfExists(frm, fn));
	}

	function syncSubmitButtonProminence(frm) {
		if (!frm || !frm.doc || frm.doc.docstatus !== 0) return false;
		if (typeof frm.is_new === "function" && frm.is_new()) return false;
		if (typeof frm.is_dirty === "function" && frm.is_dirty()) return false;
		if (String(frm.doc.execution_status || "") === "Confirmed") return false;
		const page = frm.page;
		if (!page || typeof page.clear_primary_action !== "function") return false;
		const toolbarStatus = frm.toolbar && frm.toolbar.current_status;
		let btnLabel = "";
		if (page.btn_primary && typeof page.btn_primary.attr === "function") {
			btnLabel = String(page.btn_primary.attr("data-label") || "");
		}
		if (toolbarStatus === "Submit" || btnLabel === "Submit") {
			page.clear_primary_action();
			if (frm.toolbar && frm.toolbar.current_status === "Submit") {
				frm.toolbar.current_status = null;
			}
			return true;
		}
		return false;
	}

	function buildWorkspaceHtml(ctx, snap) {
		const st = ctx.states || {};
		const pa = ctx.primary_action || {};
		const ordersHtml = (ctx.orders || []).length
			? ctx.orders.map((o) => {
				const soLink = o.sales_order_readable && o.sales_order
					? `<a href="/app/sales-order/${encodeURIComponent(o.sales_order)}">${esc(o.sales_order)}</a>`
					: esc(o.sales_order_label || "—");
				const custLink = o.customer_readable && o.customer
					? `<a href="/app/customer/${encodeURIComponent(o.customer)}">${esc(o.customer)}</a>`
					: esc(o.customer_label || "—");
				return `${soLink} <span class="text-muted">(${custLink})</span>`;
			}).join(", ")
			: `<span class="text-muted">${__("No Sales Order linked")}</span>`;

		const srcHtml = (ctx.sources || []).length
			? ctx.sources.map((s) => `${esc(s.item_code)} ${s.batch_no ? `<span class="text-muted">[${esc(s.batch_no)}]</span>` : ""} × ${fmtNum(s.qty_consumed)}`).join("<br>")
			: `<span class="text-muted">${__("No glass sheets selected")}</span>`;

		const pieceCount = (ctx.pieces || []).reduce((acc, p) => acc + Number(p.qty_planned || 0), 0);
		const dimsSummary = (ctx.pieces || []).length
			? ctx.pieces.slice(0, 3).map((p) => `${fmtNum(p.length_mm)}×${fmtNum(p.width_mm)}mm${p.thickness_mm ? ` (${fmtNum(p.thickness_mm)}mm)` : ""} × ${fmtNum(p.qty_planned)}`).join(", ")
			: "—";

		const cancelBlock = ctx.cancellation_blockers && ctx.cancellation_blockers.blocked && ctx.capabilities && ctx.capabilities.can_cancel
			? `<div class="alert alert-warning" style="margin:8px 0 0;font-size:12px">
				<strong>${__("Reversal Order")}:</strong> ${esc(ctx.cancellation_blockers.reversal_order || "")}
				<ul style="margin:4px 0 0;padding-left:18px">
					${(ctx.cancellation_blockers.blockers || []).map((b) => {
						if (b.readable && b.doctype && b.name) {
							const slug = b.doctype.toLowerCase().replace(/\s+/g, "-");
							return `<li><a href="/app/${slug}/${encodeURIComponent(b.name)}">${esc(b.label)}</a> — ${esc(b.reason)}</li>`;
						}
						return `<li>${esc(b.label)} — ${esc(b.reason)}</li>`;
					}).join("")}
				</ul>
			</div>`
			: "";

		const primaryBtnHtml = pa.enabled
			? `<button type="button" class="btn btn-primary btn-sm gf-ux-btn" data-gf-ux-action="${esc(pa.key)}">${esc(pa.label)}</button>`
			: `<span class="gf-ux-badge ${pa.indicator === "red" ? "danger" : pa.indicator === "orange" ? "warn" : ""}">${esc(pa.label || "")}</span>`;

		const handoffHtml = pa.handoff_message
			? `<div class="text-muted" style="font-size:12px;margin-top:4px">${esc(pa.handoff_message)}</div>`
			: "";

		const payHtml = ctx.payment_blocked && ctx.payment_note
			? `<div class="alert alert-warning" style="margin:8px 0 0;font-size:12px">${esc(ctx.payment_note)}</div>`
			: "";

		return `
			<div class="gf-ux-row">
				<div class="gf-ux-badges">
					<span class="gf-ux-badge ${getBadgeTone("document", st.document)}">${__("Doc")}: ${esc(st.document || "Draft")}</span>
					<span class="gf-ux-badge ${getBadgeTone("plan", st.plan)}">${__("Plan")}: ${esc(st.plan || "None")}</span>
					<span class="gf-ux-badge ${getBadgeTone("execution", st.execution)}">${__("Execution")}: ${esc(st.execution || "Not Started")}</span>
					<span class="gf-ux-badge ${getBadgeTone("stock", st.stock)}">${__("Stock")}: ${esc(st.stock || "Not Posted")}</span>
				</div>
				<div style="display:flex;gap:6px;flex-wrap:wrap">
					${ctx.capabilities && ctx.capabilities.can_record_execution && ctx.states.document === "Draft" && ctx.sources && ctx.sources.length && ctx.pieces && ctx.pieces.length && ctx.states.execution !== "Confirmed" && ctx.states.execution !== "Legacy" && pa.key !== "record_results" && pa.key !== "review_and_confirm"
						? `<button type="button" class="btn btn-default btn-xs gf-ux-btn" data-gf-ux-action="open_results_secondary">${__("Record Cutting Results")}</button>`
						: ""}
					${ctx.linked_stock_entry_readable && ctx.linked_stock_entry
						? `<button type="button" class="btn btn-default btn-xs gf-ux-btn" data-gf-ux-action="open_linked_se">${__("Open Stock Entry")}</button>`
						: ""}
				</div>
			</div>
			<div class="gf-ux-primary-card ${esc(pa.indicator || "gray")}">
				<div style="flex:1;min-width:220px">
					<div style="font-weight:700;font-size:14px">${esc(pa.label || __("Status"))}</div>
					<div style="color:#334155;font-size:12px;margin-top:2px">${esc(pa.description || "")}</div>
					${handoffHtml}
				</div>
				<div>${primaryBtnHtml}</div>
			</div>
			${payHtml}
			${cancelBlock}
			<div class="gf-ux-grid">
				<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Order & Customer")}</div><div class="gf-ux-stat-val" style="font-size:12px">${ordersHtml}</div></div>
				<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Pieces & Area")}</div><div class="gf-ux-stat-val">${fmtNum(pieceCount)} pcs · ${fmtNum(ctx.total_commercial_area_m2, 3)} m²</div><div class="text-muted" style="font-size:11px">${esc(dimsSummary)}</div></div>
				<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Pieces Still Needed (Order)")}</div><div class="gf-ux-stat-val">${fmtNum(ctx.remaining_order_demand_qty)} pcs</div></div>
				<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Approved Source & Batch")}</div><div class="gf-ux-stat-val" style="font-size:11px;font-weight:500">${srcHtml}</div></div>
			</div>
			<div class="gf-ux-grid" data-gf-ux-rec-strip="1">
				${buildReconciliationHtml(snap)}
			</div>
		`;
	}

	function executePrimaryAction(frm, ctx, actionKey) {
		if (!actionKey) return;
		if (actionKey === "fetch_pieces") {
			if (typeof window.gf_fetch_cutting_job_pieces === "function") {
				window.gf_fetch_cutting_job_pieces(frm);
			} else {
				frappe.msgprint({
					title: __("Fetch Glass Pieces"),
					indicator: "orange",
					message: __("Use Actions → Fetch Glass Pieces on the Cutting Job form to load order pieces."),
				});
			}
			return;
		}
		if (actionKey === "record_results" || actionKey === "open_results_secondary" || actionKey === "review_and_confirm") {
			openRecordCuttingResultsDialog(frm, { startInReview: actionKey === "review_and_confirm" });
			return;
		}
		if (actionKey === "optimize_cutting" || actionKey === "resolve_stale_plan" || actionKey === "retry_optimization") {
			if (window.glass_factory.cutting_optimization && window.glass_factory.cutting_optimization.openSourceSelector) {
				window.glass_factory.cutting_optimization.openSourceSelector(frm);
			} else {
				frappe.msgprint({
					title: __("Optimization Unavailable"),
					indicator: "orange",
					message: __("Reload the Cutting Job form or use the Optimization menu to select glass sheets and re-optimize."),
				});
			}
			return;
		}
		if (actionKey === "apply_approved_plan" && ctx.plan && ctx.plan.active_plan) {
			if (window.glass_factory.cutting_optimization && window.glass_factory.cutting_optimization.openApplyPreview) {
				window.glass_factory.cutting_optimization.openApplyPreview(frm, ctx.plan.active_plan);
			}
			return;
		}
		if (actionKey === "review_candidate_plan") {
			if (ctx.plan && ctx.plan.active_plan) {
				frappe.route_options = { cutting_job: frm.doc.name, cutting_plan: ctx.plan.active_plan };
				frappe.set_route("query-report", "Layout Visualizer");
			}
			return;
		}
		if (actionKey === "submit_cutting_job") {
			if (typeof frm.savesubmit === "function") {
				frm.savesubmit();
			} else if (typeof frm.save === "function") {
				frm.save("Submit");
			}
			return;
		}
		if (actionKey === "review_cutting_output" || actionKey === "review_draft_movement") {
			openCuttingOutputReviewDialog(frm);
			return;
		}
		if (actionKey === "open_linked_se" && ctx.linked_stock_entry) {
			frappe.set_route("Form", "Stock Entry", ctx.linked_stock_entry);
			return;
		}
		if (actionKey === "recover_cancelled_movement") {
			frm.call("recover_cancelled_stock_movement").then(() => frm.reload_doc());
			return;
		}
		if (actionKey === "start_processing") {
			frm.call("start_processing").then(({ message }) => {
				const route = message?.doctype && message?.name
					? [message.doctype, message.name]
					: message?.processing_job
						? ["Glass Processing Job", message.processing_job]
						: null;
				if (route) {
					frappe.set_route("Form", route[0], route[1]);
				} else {
					frm.reload_doc();
				}
			});
			return;
		}
		if (actionKey === "view_existing_work" || actionKey === "view_history") {
			const pjs = (ctx.processing_eligibility && ctx.processing_eligibility.active_processing_jobs) || [];
			const firstReadable = pjs.find((p) => p && p.readable && p.name);
			if (firstReadable) {
				frappe.set_route("Form", "Glass Processing Job", firstReadable.name);
			} else if (ctx.linked_stock_entry_readable && ctx.linked_stock_entry) {
				frappe.set_route("Form", "Stock Entry", ctx.linked_stock_entry);
			} else {
				frappe.msgprint({
					title: __("Existing Work"),
					message: esc((ctx.processing_eligibility && ctx.processing_eligibility.blocking_reason) || __("No readable downstream document.")),
				});
			}
			return;
		}
		if (actionKey === "plan_replacement") {
			const firstOrder = (ctx.orders || []).find((o) => o && o.sales_order_readable && o.sales_order);
			if (firstOrder) {
				frappe.model.open_mapped_doc({
					method: "glass_factory.glass_factory.doctype.cutting_job.cutting_job.make_cutting_job",
					source_name: firstOrder.sales_order,
				});
			}
		}
	}

	function unwrapEl(obj) {
		if (!obj) return null;
		return obj[0] || obj;
	}

	function revealDashboardParent(dashboard, rootEl) {
		if (dashboard && typeof dashboard.show === "function") {
			dashboard.show();
		}
		if (dashboard && dashboard.parent) {
			if (typeof dashboard.parent.removeClass === "function") {
				dashboard.parent.removeClass("empty-section hide hidden");
			}
			if (typeof dashboard.parent.addClass === "function") {
				dashboard.parent.addClass("visible-section");
			}
		}
		if (rootEl && rootEl.classList && typeof rootEl.classList.remove === "function") {
			rootEl.classList.remove("empty-section", "hide", "hidden");
			rootEl.classList.add("visible-section");
		}
	}

	function resolveWorkspaceHost(frm) {
		if (!frm) return null;
		// Real Frappe v16 FormDashboard exposes `.parent` (`<div class="form-dashboard">`), NOT `.wrapper`.
		if (frm.dashboard && frm.dashboard.parent) {
			const el = unwrapEl(frm.dashboard.parent);
			if (el && typeof el.querySelector === "function") {
				return { rootEl: el, prepend: false, isDashboard: true };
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
			if (el && typeof el.querySelector === "function") {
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
		const searchRoots = [
			unwrapEl(frm && frm.dashboard && frm.dashboard.parent),
			unwrapEl(frm && frm.dashboard && frm.dashboard.wrapper),
			unwrapEl(frm && frm.layout && frm.layout.page),
			unwrapEl(frm && frm.layout && frm.layout.wrapper),
			unwrapEl(frm && frm.$wrapper),
			unwrapEl(frm && frm.wrapper),
		];
		searchRoots.forEach((r) => {
			if (!r || typeof r.querySelectorAll !== "function") return;
			r.querySelectorAll(".gf-ux-workspace").forEach(add);
		});
		if (frm && frm._gf_ux_ws_el) add(frm._gf_ux_ws_el);
		return nodes;
	}

	function clearWorkspaceContainer(frm) {
		if (!frm) return;
		collectWorkspaceNodes(frm).forEach((n) => {
			if (typeof n.remove === "function") n.remove();
		});
		frm._gf_ux_ws_el = null;
		frm._gf_ux_ws_job = null;
		frm._gf_ux_context = null;
	}

	function mountWorkspaceContainer(frm) {
		const host = resolveWorkspaceHost(frm);
		if (!host || !host.rootEl) return null;
		const { rootEl, prepend, isDashboard } = host;
		if (isDashboard) {
			revealDashboardParent(frm.dashboard, rootEl);
		}
		// Keep strictly one workspace node across repeated refreshes and route switches.
		let el = rootEl.querySelector(".gf-ux-workspace");
		collectWorkspaceNodes(frm).forEach((existing) => {
			if (existing !== el && typeof existing.remove === "function") {
				existing.remove();
			}
		});
		if (!el && typeof document !== "undefined") {
			el = document.createElement("div");
			el.className = "gf-ux-workspace";
			if (prepend && typeof rootEl.prepend === "function") {
				rootEl.prepend(el);
			} else if (prepend && typeof rootEl.insertBefore === "function") {
				rootEl.insertBefore(el, rootEl.firstChild || null);
			} else {
				rootEl.appendChild(el);
			}
		}
		frm._gf_ux_ws_el = el;
		return el;
	}

	function renderWorkspaceError(frm, message) {
		const el = mountWorkspaceContainer(frm);
		if (!el) return null;
		el.classList.add("gf-ux-workspace-error");
		el.innerHTML = `
			<div class="gf-ux-row">
				<div>
					<strong>${__("Guided Cutting Job workspace could not load")}</strong>
					<div style="font-size:12px;margin-top:2px">${esc(message || __("The core form below remains usable."))}</div>
				</div>
				<button type="button" class="btn btn-default btn-sm gf-ux-btn" data-gf-ux-retry="1">${__("Retry")}</button>
			</div>
		`;
		if (typeof el.querySelector === "function") {
			const retryBtn = el.querySelector("[data-gf-ux-retry='1']");
			if (retryBtn) {
				retryBtn.addEventListener("click", () => render(frm));
			}
		}
		return el;
	}

	function render(frm) {
		if (!frm || !frm.doc || (typeof frm.is_new === "function" && frm.is_new()) || !frm.doc.name) {
			clearWorkspaceContainer(frm);
			return;
		}
		injectStyles();
		syncSubmitButtonProminence(frm);
		const seq = (frm._gf_ux_ws_seq || 0) + 1;
		frm._gf_ux_ws_seq = seq;
		const capturedJob = frm.doc.name;

		if (frm._gf_ux_ws_job && frm._gf_ux_ws_job !== capturedJob) {
			const staleEl = mountWorkspaceContainer(frm);
			if (staleEl) {
				staleEl.classList.remove("gf-ux-workspace-error");
				staleEl.innerHTML = `<div class="text-muted" style="font-size:12px">${__("Loading Cutting Job workspace…")}</div>`;
			}
			frm._gf_ux_context = null;
		}
		frm._gf_ux_ws_job = capturedJob;

		frappe.call({
			method: `${UX_API}.get_cutting_job_workspace_context`,
			args: { cutting_job_name: capturedJob },
			callback({ message: ctx } = {}) {
				if (frm._gf_ux_ws_seq !== seq || !frm.doc || frm.doc.name !== capturedJob || (typeof frm.is_new === "function" && frm.is_new())) return;
				if (!ctx || !ctx.states || !ctx.primary_action) {
					renderWorkspaceError(frm, __("Workspace returned incomplete data. Core form sections remain open below."));
					return;
				}
				frm._gf_ux_context = ctx;

				const ctrl = ensureFormPreviewController(frm);
				if (ctrl) {
					ctrl.setJobName(capturedJob);
					if (!frm.is_dirty || !frm.is_dirty()) {
						ctrl.markSaved(ctx.area_preview, ctx.modified);
					}
				}

				if (
					window.glass_factory.cutting_execution &&
					typeof window.glass_factory.cutting_execution.syncScrapPostingPresentation === "function"
				) {
					window.glass_factory.cutting_execution.syncScrapPostingPresentation(frm, {
						has_submitted_cutting_repack: Boolean(ctx.area_preview && ctx.area_preview.is_posted),
					});
				}

				syncSubmitButtonProminence(frm);

				const el = mountWorkspaceContainer(frm);
				if (!el) return;
				el.classList.remove("gf-ux-workspace-error");
				el.innerHTML = buildWorkspaceHtml(ctx, ctrl ? ctrl.getState() : { status: "saved", lastPreview: ctx.area_preview });
				if (typeof el.querySelectorAll === "function") {
					el.querySelectorAll("[data-gf-ux-action]").forEach((btn) => {
						btn.addEventListener("click", () => {
							executePrimaryAction(frm, ctx, btn.getAttribute("data-gf-ux-action"));
						});
					});
				}

				// Collapse optional advanced sections ONLY after the guided workspace mounted cleanly.
				collapseAdvancedSections(frm);

				if (typeof frm._gf_ux_on_context === "function") {
					frm._gf_ux_on_context(ctx);
				}
			},
			error(err) {
				if (frm._gf_ux_ws_seq !== seq || !frm.doc || frm.doc.name !== capturedJob || (typeof frm.is_new === "function" && frm.is_new())) return;
				const detail =
					(err && err.responseJSON && (err.responseJSON.exception || err.responseJSON.exc_type)) ||
					__("Could not load Cutting Job workspace. Core form sections remain open below.");
				renderWorkspaceError(frm, detail);
			},
		});
	}

	// -----------------------------------------------------------------------
	// Record Cutting Results Native Dialog (Zero child-row editor needed)
	// -----------------------------------------------------------------------

	function openRecordCuttingResultsDialog(frm, opts = {}) {
		if (!frm || !frm.doc || !frm.doc.name) return null;
		injectStyles();

		if (frm.is_new && frm.is_new()) {
			frappe.msgprint({ title: __("Save Required"), indicator: "orange", message: __("Save the Cutting Job before recording cutting results.") });
			return null;
		}

		let dialogClosed = false;
		let dialogDirty = false;
		let allowClose = false;
		let inFlight = false;
		let localSeq = 0;
		let currentModified = String(frm.doc.modified || "");
		let execStatus = String(frm.doc.execution_status || "Not Started");
		let reviewedConfirmed = false;
		let conflictMessage = "";
		let stateRows = {
			pieces: [],
			actual_remnants: [],
			piece_sheet_allocations: [],
			execution_remarks: String(frm.doc.execution_remarks || ""),
		};
		let sourceOptions = [];
		let lastErrors = {};

		const dlg = new frappe.ui.Dialog({
			title: __("Record Cutting Results — {0}", [frm.doc.name]),
			size: "extra-large",
			fields: [{ fieldname: "body_html", fieldtype: "HTML" }],
			primary_action_label: __("Close"),
			primary_action() {
				attemptClose();
			},
		});

		const previewCtrl = createAreaPreviewController({
			jobName: frm.doc.name,
			debounceMs: typeof opts.debounceMs === "number" ? opts.debounceMs : 150,
			onStateChange(snap) {
				if (dialogClosed) return;
				updateBalanceAndFooter(snap);
			},
		});

		function markDirty() {
			dialogDirty = true;
			reviewedConfirmed = false;
			previewCtrl.clearReviewedRevision();
			const chk = getRootEl()?.querySelector("[data-gf-dlg-confirm-chk='1']");
			if (chk) chk.checked = false;
			syncActionButtons();
		}

		function getRootEl() {
			const w = dlg.fields_dict && dlg.fields_dict.body_html && dlg.fields_dict.body_html.$wrapper;
			return w ? (w[0] || w) : null;
		}

		function buildDraftPayload() {
			return {
				pieces: stateRows.pieces.map((p) => ({
					name: p.name,
					qty_cut: p.qty_cut,
					qty_broken: p.qty_broken,
					broken_reason: p.broken_reason,
					execution_notes: p.execution_notes,
				})),
				actual_remnants: stateRows.actual_remnants.map((r) => {
					const out = {
						recovery_status: r.recovery_status,
						length_mm: r.length_mm,
						width_mm: r.width_mm,
						qty: r.qty,
						rack_location: r.rack_location || "",
						variance_reason: r.variance_reason || "",
						notes: r.notes || "",
					};
					if (r.name) {
						out.name = r.name;
					} else {
						out.client_row_key = r.client_row_key;
						out.source_sheet_ref = r.source_sheet_ref;
						out.source_sheet_instance_uid = r.source_sheet_instance_uid;
					}
					if (r.deleted) out.deleted = 1;
					return out;
				}),
				piece_sheet_allocations: stateRows.piece_sheet_allocations.map((a) => ({
					name: a.name,
					qty_cut: a.qty_cut,
					qty_broken: a.qty_broken,
					broken_reason: a.broken_reason || "",
				})),
				execution_remarks: stateRows.execution_remarks || "",
			};
		}

		function validateLocalRows() {
			const errs = { pieces: {}, remnants: {}, messages: [] };
			stateRows.pieces.forEach((p) => {
				const rowErrs = [];
				const planned = Number(p.qty_planned || 0);
				const gMissing = isMissingQty(p.qty_cut);
				const bMissing = isMissingQty(p.qty_broken);
				if (!gMissing && !isWholeNonNegIntString(p.qty_cut)) {
					rowErrs.push(__("Good Pieces must be a whole non-negative integer."));
				}
				if (!bMissing && !isWholeNonNegIntString(p.qty_broken)) {
					rowErrs.push(__("Broken Pieces must be a whole non-negative integer."));
				}
				const g = !gMissing && isWholeNonNegIntString(p.qty_cut) ? parseInt(String(p.qty_cut), 10) : NaN;
				const b = !bMissing && isWholeNonNegIntString(p.qty_broken) ? parseInt(String(p.qty_broken), 10) : NaN;
				if (!Number.isNaN(g) && g > planned) rowErrs.push(__("Good Pieces ({0}) cannot exceed planned ({1}).", [g, planned]));
				if (!Number.isNaN(b) && b > planned) rowErrs.push(__("Broken Pieces ({0}) cannot exceed planned ({1}).", [b, planned]));
				if (!Number.isNaN(g) && !Number.isNaN(b) && g + b > planned) {
					rowErrs.push(__("Good ({0}) + Broken ({1}) cannot exceed planned ({2}).", [g, b, planned]));
				}
				if (!Number.isNaN(b) && b > 0 && !String(p.broken_reason || "").trim()) {
					rowErrs.push(__("Breakage reason is required when Broken Pieces > 0."));
				}
				if (rowErrs.length) {
					errs.pieces[p.name] = rowErrs;
					rowErrs.forEach((m) => errs.messages.push(m));
				}
			});
			stateRows.actual_remnants.forEach((r) => {
				if (r.deleted) return;
				const key = r.name || r.client_row_key;
				const rowErrs = [];
				if (["Damaged / Lost", "Additional Recovery"].includes(r.recovery_status) && !String(r.variance_reason || "").trim()) {
					rowErrs.push(__("Reason is required for {0} off-cut.", [r.recovery_status]));
				}
				if (["Modified", "Additional Recovery"].includes(r.recovery_status)) {
					if (!isWholeNonNegIntString(r.length_mm) || Number(r.length_mm) <= 0 || !isWholeNonNegIntString(r.width_mm) || Number(r.width_mm) <= 0) {
						rowErrs.push(__("Enter positive whole integer dimensions (mm)."));
					}
					if (!isWholeNonNegIntString(r.qty) || Number(r.qty) <= 0) {
						rowErrs.push(__("Off-cut quantity must be a positive whole integer."));
					}
				}
				if (rowErrs.length) {
					errs.remnants[key] = rowErrs;
					rowErrs.forEach((m) => errs.messages.push(m));
				}
			});
			lastErrors = errs;
			return errs;
		}

		function triggerLivePreview() {
			const errs = validateLocalRows();
			updateInlineErrors(errs);
			const hasInvalidCount = stateRows.pieces.some(
				(p) => (!isMissingQty(p.qty_cut) && !isWholeNonNegIntString(p.qty_cut)) || (!isMissingQty(p.qty_broken) && !isWholeNonNegIntString(p.qty_broken))
			);
			if (errs.messages.length && hasInvalidCount) {
				previewCtrl.invalidate({ status: "recalculate_required", message: __("Save to recalculate areas") });
				return;
			}
			previewCtrl.invalidate({ status: "calculating", message: __("Calculating…") });
			previewCtrl.requestPreview(buildDraftPayload());
		}

		function updateInlineErrors(errs) {
			const root = getRootEl();
			if (!root || typeof root.querySelector !== "function") return;
			stateRows.pieces.forEach((p) => {
				const card = root.querySelector(`[data-piece-key="${p.name}"]`);
				const node = root.querySelector(`[data-piece-err="${p.name}"]`);
				const msg = (errs.pieces[p.name] || []).join(" ");
				if (card) card.classList.toggle("has-error", Boolean(msg));
				if (node) node.textContent = msg;
			});
			stateRows.actual_remnants.forEach((r) => {
				if (r.deleted) return;
				const key = r.name || r.client_row_key;
				const card = root.querySelector(`[data-rem-key="${key}"]`);
				const node = root.querySelector(`[data-rem-err="${key}"]`);
				const msg = (errs.remnants[key] || []).join(" ");
				if (card) card.classList.toggle("has-error", Boolean(msg));
				if (node) node.textContent = msg;
			});
		}

		function updateBalanceAndFooter(snap) {
			const root = getRootEl();
			if (!root || typeof root.querySelector !== "function") return;
			const balNode = root.querySelector("[data-gf-dlg-balance='1']");
			if (balNode) {
				if (snap.status === "calculating") {
					balNode.innerHTML = `<div style="grid-column:1/-1" class="text-muted"><strong>${__("Calculating…")}</strong></div>`;
				} else if (snap.status === "recalculate_required" || !snap.lastPreview) {
					balNode.innerHTML = `<div style="grid-column:1/-1" class="text-danger"><strong>${__("Save to recalculate areas")}</strong></div>`;
				} else {
					const p = snap.lastPreview;
					const badge = snap.status === "preview"
						? `<span class="gf-ux-badge info">${__("Unsaved Preview")}</span>`
						: `<span class="gf-ux-badge ok">${__("Saved Reconciliation")}</span>`;
					const alertHtml = p.total_loss_scenario === "total_material_loss"
						? `<div class="alert alert-danger" style="grid-column:1/-1;margin:4px 0 0;font-size:12px">${__("Total material loss (Scenario B): standard stock posting will be blocked awaiting Finance.")}</div>`
						: "";
					const incHtml = Number(p.total_unaccounted_qty || 0) > 0
						? `<div class="alert alert-warning" style="grid-column:1/-1;margin:4px 0 0;font-size:12px">${__("{0} planned piece(s) are still unaccounted.", [fmtNum(p.total_unaccounted_qty)])}</div>`
						: "";
					const remDemandHtml = (p.order_line_demand || []).some((d) => Number(d.projected_remaining_qty || 0) > 0)
						? `<div class="alert alert-info" style="grid-column:1/-1;margin:4px 0 0;font-size:12px">${__("Replacement demand projected on order line(s): {0} pcs still needed.", [
							fmtNum((p.order_line_demand || []).reduce((a, d) => a + Number(d.projected_remaining_qty || 0), 0)),
						])}</div>`
						: "";
					balNode.innerHTML = `
						<div style="grid-column:1/-1;display:flex;align-items:center;gap:8px">${badge} ${p.equation_balanced ? `<span class="gf-ux-badge ok">${__("Balanced")}</span>` : `<span class="gf-ux-badge warn">${__("Check Balance")}</span>`}</div>
						<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Raw Input")}</div><div class="gf-ux-stat-val">${fmtNum(p.total_raw_area_m2, 6)} m²</div></div>
						<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Good")}</div><div class="gf-ux-stat-val">${fmtNum(p.total_actual_cut_qty)} pcs · ${fmtNum(p.total_actual_cut_area_m2, 6)} m²</div></div>
						<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Broken")}</div><div class="gf-ux-stat-val">${fmtNum(p.total_broken_qty)} pcs · ${fmtNum(p.total_broken_area_m2, 6)} m²</div></div>
						<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Reusable Off-Cuts")}</div><div class="gf-ux-stat-val">${fmtNum(p.total_actual_remnant_area_m2, 6)} m²</div></div>
						<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Kerf / Trim")}</div><div class="gf-ux-stat-val">${fmtNum(p.total_kerf_trim_waste_m2, 6)} m²</div></div>
						<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Lost / Other Scrap")}</div><div class="gf-ux-stat-val">${fmtNum(Number(p.total_lost_remnant_area_m2 || 0) + Number(p.total_other_scrap_area_m2 || 0), 6)} m²</div></div>
						<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Measured Waste")}</div><div class="gf-ux-stat-val">${fmtNum(p.total_irrecoverable_waste_m2, 6)} m²</div></div>
						<div class="gf-ux-stat"><div class="gf-ux-stat-label">${p.is_posted ? __("Posted Scrap") : __("Projected Scrap (Unposted)")}</div><div class="gf-ux-stat-val">${fmtNum(p.is_posted ? p.posted_scrap_area_m2 : p.expected_posted_scrap_m2, 3)} m²</div></div>
						${alertHtml}${incHtml}${remDemandHtml}
					`;
				}
			}
			const confirmErrNode = root.querySelector("[data-gf-dlg-confirm-errs='1']");
			if (confirmErrNode) {
				const cErrs = snap && snap.lastPreview && !snap.lastPreview.confirm_ready
					? (snap.lastPreview.confirm_blocking_errors || [])
					: [];
				if (cErrs.length) {
					confirmErrNode.innerHTML = `<div class="alert alert-warning" style="font-size:12px;margin:8px 0 0"><strong>${__("Confirm blocked until resolved:")}</strong><ul style="margin:4px 0 0;padding-left:18px">${cErrs.map((m) => `<li>${esc(m)}</li>`).join("")}</ul></div>`;
				} else {
					confirmErrNode.innerHTML = "";
				}
			}
			syncActionButtons();
		}

		function syncActionButtons() {
			const root = getRootEl();
			if (!root || typeof root.querySelector !== "function") return;
			const saveBtn = root.querySelector("[data-gf-dlg-save='1']");
			const confirmBtn = root.querySelector("[data-gf-dlg-confirm='1']");
			const snap = previewCtrl.getState();
			const canConfirmNow =
				execStatus === "In Progress" &&
				!dialogDirty &&
				!inFlight &&
				Boolean(snap.reviewedRevision) &&
				Boolean(snap.lastPreview && snap.lastPreview.confirm_ready) &&
				reviewedConfirmed;
			if (saveBtn) saveBtn.disabled = inFlight || execStatus !== "In Progress";
			if (confirmBtn) confirmBtn.disabled = !canConfirmNow;
		}

		function attemptClose() {
			if (allowClose || !dialogDirty) {
				dialogClosed = true;
				previewCtrl.dispose();
				dlg.hide();
				return;
			}
			frappe.confirm(
				__("Discard unsaved cutting results edits in this dialog?"),
				() => {
					allowClose = true;
					dialogClosed = true;
					previewCtrl.dispose();
					dlg.hide();
				}
			);
		}

		if (dlg.$wrapper && typeof dlg.$wrapper.on === "function") {
			dlg.$wrapper.on("hidden.bs.modal", () => {
				dialogClosed = true;
				previewCtrl.dispose();
			});
		}

		function hydrateFromPreview(preview) {
			currentModified = String(preview.authoritative_revision || currentModified);
			execStatus = String(preview.execution_status || execStatus);
			stateRows = {
				pieces: (preview.pieces || []).map((p) => ({
					name: p.name,
					sales_order: p.sales_order,
					sales_order_item: p.sales_order_item,
					glass_specification: p.glass_specification,
					length_mm: p.length_mm,
					width_mm: p.width_mm,
					qty_planned: p.qty_planned,
					planned_area_m2: p.planned_area_m2,
					qty_cut: p.has_explicit_qty_cut === false ? "" : String(p.qty_cut),
					qty_broken: p.has_explicit_qty_broken === false ? "" : String(p.qty_broken),
					broken_reason: p.broken_reason || "",
					execution_notes: p.execution_notes || "",
				})),
				actual_remnants: (preview.remnants || []).map((r) => ({
					name: r.name,
					client_row_key: r.client_row_key || r.name,
					source_sheet_ref: r.source_sheet_ref,
					source_sheet_instance_uid: r.source_sheet_instance_uid,
					source_item_code: r.source_item_code,
					planned_remnant_ref: r.planned_remnant_ref,
					planned_length_mm: r.planned_length_mm,
					planned_width_mm: r.planned_width_mm,
					planned_qty: r.planned_qty,
					recovery_status: r.recovery_status || "Pending",
					length_mm: String(r.length_mm ?? 0),
					width_mm: String(r.width_mm ?? 0),
					qty: String(r.qty ?? 0),
					rack_location: r.rack_location || "",
					variance_reason: r.variance_reason || "",
					notes: r.notes || "",
					deleted: false,
				})),
				piece_sheet_allocations: (frm.doc.piece_sheet_allocations || []).map((a) => ({
					name: a.name,
					piece_row_ref: a.piece_row_ref,
					source_sheet_ref: a.source_sheet_ref,
					qty_planned: a.qty_planned,
					qty_cut: String(a.qty_cut ?? 0),
					qty_broken: String(a.qty_broken ?? 0),
					broken_reason: a.broken_reason || "",
				})),
				execution_remarks: String(frm.doc.execution_remarks || ""),
			};
			sourceOptions = (frm.doc.source_sheets || []).map((s, idx) => ({
				ref: `SHEET-${String(idx + 1).padStart(3, "0")}`,
				item_code: s.item_code,
				batch_no: s.batch_no,
			}));
			dialogDirty = false;
			reviewedConfirmed = false;
			conflictMessage = "";
			previewCtrl.markSaved(preview, currentModified);
			renderDialogBody();
		}

		function doInitialize(usePlannedAsActual) {
			if (inFlight) return;
			inFlight = true;
			frappe.call({
				method: `${EXEC_API}.initialize_actual_execution`,
				args: {
					cutting_job_name: frm.doc.name,
					use_planned_as_actual: usePlannedAsActual ? 1 : 0,
					overwrite_existing: 0,
					expected_modified: currentModified,
				},
				freeze: true,
				callback({ message }) {
					inFlight = false;
					if (dialogClosed) return;
					if (message && message.ok) {
						loadFreshPreview();
					}
				},
				error() {
					inFlight = false;
				},
			});
		}

		function doSaveProgress() {
			if (inFlight || execStatus !== "In Progress") return;
			const errs = validateLocalRows();
			updateInlineErrors(errs);
			if (errs.messages.length) {
				frappe.msgprint({ title: __("Fix Errors Before Saving"), indicator: "red", message: errs.messages.map(esc).join("<br>") });
				return;
			}
			inFlight = true;
			syncActionButtons();
			const payload = buildDraftPayload();
			frappe.call({
				method: `${UX_API}.save_cutting_execution_results`,
				args: {
					cutting_job_name: frm.doc.name,
					expected_modified: currentModified,
					pieces: JSON.stringify(payload.pieces),
					actual_remnants: JSON.stringify(payload.actual_remnants),
					piece_sheet_allocations: JSON.stringify(payload.piece_sheet_allocations),
					execution_remarks: payload.execution_remarks,
				},
				freeze: true,
				callback({ message }) {
					inFlight = false;
					if (dialogClosed) return;
					if (message && message.ok) {
						// Reconcile local client_row_keys -> persisted row names
						const keyMap = message.remnant_key_map || {};
						stateRows.actual_remnants = stateRows.actual_remnants
							.filter((r) => !r.deleted)
							.map((r) => {
								if (!r.name && r.client_row_key && keyMap[r.client_row_key]) {
									return { ...r, name: keyMap[r.client_row_key] };
								}
								return r;
							});
						currentModified = String(message.modified || currentModified);
						dialogDirty = false;
						conflictMessage = "";
						reviewedConfirmed = false;
						if (message.preview) {
							previewCtrl.markSaved(message.preview, currentModified);
						}
						frappe.show_alert({ message: message.message || __("Progress saved."), indicator: "green" });
						renderDialogBody();
					} else {
						syncActionButtons();
					}
				},
				error(err) {
					inFlight = false;
					if (dialogClosed) return;
					const errText = (err && err.responseJSON && err.responseJSON.exception) || __("Could not save progress. Your edits are retained locally.");
					if (/modified|stale|conflict|changed/i.test(errText)) {
						conflictMessage = __("This Cutting Job was updated by another session. Your edits have been retained below for comparison. Refresh to inspect the latest server revision before saving or confirming.");
						previewCtrl.clearReviewedRevision();
						renderDialogBody();
					} else {
						frappe.msgprint({ title: __("Save Failed — Edits Retained"), indicator: "red", message: esc(errText) });
					}
					syncActionButtons();
				},
			});
		}

		function doConfirmExecution() {
			if (inFlight || dialogDirty || !reviewedConfirmed) return;
			const rev = previewCtrl.getState().reviewedRevision;
			if (!rev || !rev.modified) return;
			inFlight = true;
			syncActionButtons();
			frappe.call({
				method: `${EXEC_API}.confirm_cutting_execution`,
				args: {
					cutting_job_name: frm.doc.name,
					execution_remarks: stateRows.execution_remarks || "",
					expected_modified: rev.modified,
				},
				freeze: true,
				callback({ message }) {
					inFlight = false;
					if (dialogClosed) return;
					if (message && message.ok) {
						dialogDirty = false;
						allowClose = true;
						const parentIsDirty = Boolean(frm.is_dirty && frm.is_dirty());
						if (!parentIsDirty && typeof frm.reload_doc === "function") {
							frappe.show_alert({ message: message.message || __("Execution confirmed."), indicator: "green" });
							Promise.resolve(frm.reload_doc()).finally(() => {
								dialogClosed = true;
								previewCtrl.dispose();
								dlg.hide();
							});
						} else {
							frappe.show_alert({
								message: parentIsDirty
									? __("Execution confirmed. Unrelated edits on the main form were preserved; save or reload the form when ready.")
									: (message.message || __("Execution confirmed.")),
								indicator: parentIsDirty ? "orange" : "green",
							});
							dialogClosed = true;
							previewCtrl.dispose();
							dlg.hide();
						}
					} else {
						syncActionButtons();
					}
				},
				error(err) {
					inFlight = false;
					previewCtrl.clearReviewedRevision();
					reviewedConfirmed = false;
					const errText = (err && err.responseJSON && err.responseJSON.exception) || "";
					if (/modified|stale|conflict|changed/i.test(errText)) {
						conflictMessage = __("This Cutting Job was updated by another session before confirmation. Your edits have been retained below. Reload the latest server revision and review again before confirming.");
						renderDialogBody();
					}
					syncActionButtons();
				},
			});
		}

		function renderDialogBody() {
			const root = getRootEl();
			if (!root) return;

			if (execStatus === "Not Started") {
				root.innerHTML = `
					<div class="gf-ux-dlg-wrap">
						<div class="alert alert-info" style="font-size:13px">
							<strong>${__("Initialize Actual Cutting Results")}</strong><br>
							${__("No side effects occur until you explicitly choose how to start. The approved cutting plan remains locked.")}
						</div>
						<div style="display:flex;flex-wrap:wrap;gap:10px">
							<button type="button" class="btn btn-primary gf-ux-btn" data-gf-dlg-init-good="1">${__("Start with All Pieces Good")}</button>
							<button type="button" class="btn btn-default gf-ux-btn" data-gf-dlg-init-blank="1">${__("Start Blank (Manual Entry)")}</button>
							<button type="button" class="btn btn-default gf-ux-btn" data-gf-dlg-layout="1">${__("View Layout")}</button>
						</div>
					</div>
				`;
				const gBtn = root.querySelector("[data-gf-dlg-init-good='1']");
				const bBtn = root.querySelector("[data-gf-dlg-init-blank='1']");
				const lBtn = root.querySelector("[data-gf-dlg-layout='1']");
				if (gBtn) gBtn.addEventListener("click", () => doInitialize(true));
				if (bBtn) bBtn.addEventListener("click", () => doInitialize(false));
				if (lBtn) lBtn.addEventListener("click", () => {
					frappe.route_options = { cutting_job: frm.doc.name };
					frappe.set_route("query-report", "Layout Visualizer");
				});
				return;
			}

			const piecesHtml = stateRows.pieces.map((p) => {
				const err = (lastErrors.pieces && lastErrors.pieces[p.name] || []).join(" ");
				return `
					<div class="gf-ux-piece-card${err ? " has-error" : ""}" data-piece-key="${esc(p.name)}">
						<div class="gf-ux-row">
							<div>
								<strong>${fmtNum(p.length_mm)} × ${fmtNum(p.width_mm)} mm</strong>
								<span class="text-muted"> · ${__("Planned")}: ${fmtNum(p.qty_planned)} pcs (${fmtNum(p.planned_area_m2, 3)} m²)</span>
								${p.sales_order ? `<div class="text-muted" style="font-size:11px">${esc(p.sales_order)}${p.glass_specification ? ` · ${esc(p.glass_specification)}` : ""}</div>` : ""}
							</div>
							<div class="gf-ux-quick-group">
								<button type="button" class="btn btn-default btn-xs gf-ux-btn" data-piece-all-good="${esc(p.name)}">${__("All Good")}</button>
								<button type="button" class="btn btn-default btn-xs gf-ux-btn" data-piece-all-broken="${esc(p.name)}">${__("All Broken")}</button>
							</div>
						</div>
						<div class="gf-ux-count-controls">
							<div>
								<label style="font-size:11px;font-weight:600;display:block">${__("Good Pieces")}</label>
								<div class="gf-ux-stepper-group">
									<button type="button" class="btn btn-default gf-ux-stepper" data-step-field="qty_cut" data-step-delta="-1" data-row-key="${esc(p.name)}" aria-label="${__("Decrease good pieces")}">−</button>
									<input type="text" inputmode="numeric" class="form-control gf-ux-touch-input" data-piece-field="qty_cut" data-row-key="${esc(p.name)}" value="${esc(p.qty_cut)}">
									<button type="button" class="btn btn-default gf-ux-stepper" data-step-field="qty_cut" data-step-delta="1" data-row-key="${esc(p.name)}" aria-label="${__("Increase good pieces")}">+</button>
								</div>
							</div>
							<div>
								<label style="font-size:11px;font-weight:600;display:block">${__("Broken Pieces")}</label>
								<div class="gf-ux-stepper-group">
									<button type="button" class="btn btn-default gf-ux-stepper" data-step-field="qty_broken" data-step-delta="-1" data-row-key="${esc(p.name)}" aria-label="${__("Decrease broken pieces")}">−</button>
									<input type="text" inputmode="numeric" class="form-control gf-ux-touch-input" data-piece-field="qty_broken" data-row-key="${esc(p.name)}" value="${esc(p.qty_broken)}">
									<button type="button" class="btn btn-default gf-ux-stepper" data-step-field="qty_broken" data-step-delta="1" data-row-key="${esc(p.name)}" aria-label="${__("Increase broken pieces")}">+</button>
								</div>
							</div>
							<div style="flex:1;min-width:180px">
								<label style="font-size:11px;font-weight:600;display:block">${__("Breakage Reason")}</label>
								<input type="text" class="form-control gf-ux-touch-input" data-piece-field="broken_reason" data-row-key="${esc(p.name)}" value="${esc(p.broken_reason)}" placeholder="${__("Required if broken > 0")}">
							</div>
						</div>
						<div class="gf-ux-inline-err" data-piece-err="${esc(p.name)}">${esc(err)}</div>
					</div>
				`;
			}).join("");

			const remsHtml = stateRows.actual_remnants.filter((r) => !r.deleted).map((r) => {
				const key = r.name || r.client_row_key;
				const err = (lastErrors.remnants && lastErrors.remnants[key] || []).join(" ");
				const optsHtml = Object.entries(REMNANT_STATUS_LABELS)
					.filter(([v]) => r.planned_remnant_ref ? v !== "Additional Recovery" : v === "Additional Recovery")
					.map(([v, label]) => `<option value="${esc(v)}"${r.recovery_status === v ? " selected" : ""}>${esc(label)}</option>`)
					.join("");
				const showDims = ["Modified", "Additional Recovery"].includes(r.recovery_status);
				return `
					<div class="gf-ux-rem-card${err ? " has-error" : ""}" data-rem-key="${esc(key)}">
						<div class="gf-ux-row">
							<div>
								<strong>${esc(r.source_sheet_ref || "—")}</strong>
								${r.planned_length_mm > 0 ? `<span class="text-muted"> · ${__("Planned")}: ${fmtNum(r.planned_length_mm)} × ${fmtNum(r.planned_width_mm)} mm</span>` : `<span class="text-muted"> · ${__("Additional Off-Cut")}</span>`}
							</div>
							<select class="form-control gf-ux-touch-input" style="max-width:220px" data-rem-field="recovery_status" data-row-key="${esc(key)}">${optsHtml}</select>
						</div>
						<div class="gf-ux-count-controls" style="margin-top:8px">
							${showDims ? `
								<div><label style="font-size:11px;font-weight:600;display:block">${__("Length (mm)")}</label><input type="text" inputmode="numeric" class="form-control gf-ux-touch-input" style="width:100px" data-rem-field="length_mm" data-row-key="${esc(key)}" value="${esc(r.length_mm)}"></div>
								<div><label style="font-size:11px;font-weight:600;display:block">${__("Width (mm)")}</label><input type="text" inputmode="numeric" class="form-control gf-ux-touch-input" style="width:100px" data-rem-field="width_mm" data-row-key="${esc(key)}" value="${esc(r.width_mm)}"></div>
								<div><label style="font-size:11px;font-weight:600;display:block">${__("Qty")}</label><input type="text" inputmode="numeric" class="form-control gf-ux-touch-input" style="width:70px" data-rem-field="qty" data-row-key="${esc(key)}" value="${esc(r.qty)}"></div>
							` : ""}
							<div style="flex:1;min-width:180px">
								<label style="font-size:11px;font-weight:600;display:block">${__("Variance / Recovery Reason")}</label>
								<input type="text" class="form-control gf-ux-touch-input" data-rem-field="variance_reason" data-row-key="${esc(key)}" value="${esc(r.variance_reason)}" placeholder="${__("Required for resized, lost, or additional off-cuts")}">
							</div>
						</div>
						<div class="gf-ux-inline-err" data-rem-err="${esc(key)}">${esc(err)}</div>
					</div>
				`;
			}).join("");

			const allocsHtml = stateRows.piece_sheet_allocations.length
				? `<h5 style="margin:10px 0 6px">${__("Per-Sheet Piece Breakdown")}</h5>` +
					stateRows.piece_sheet_allocations.map((a) => `
						<div class="gf-ux-piece-card" data-alloc-key="${esc(a.name)}">
							<div class="gf-ux-row">
								<div><strong>${esc(a.piece_row_ref)}</strong> · ${esc(a.source_sheet_ref)} <span class="text-muted">(${__("Planned")}: ${fmtNum(a.qty_planned)})</span></div>
							</div>
							<div class="gf-ux-count-controls">
								<div><label style="font-size:11px;font-weight:600;display:block">${__("Good")}</label><input type="text" inputmode="numeric" class="form-control gf-ux-touch-input" style="width:76px" data-alloc-field="qty_cut" data-row-key="${esc(a.name)}" value="${esc(a.qty_cut)}"></div>
								<div><label style="font-size:11px;font-weight:600;display:block">${__("Broken")}</label><input type="text" inputmode="numeric" class="form-control gf-ux-touch-input" style="width:76px" data-alloc-field="qty_broken" data-row-key="${esc(a.name)}" value="${esc(a.qty_broken)}"></div>
								<div style="flex:1;min-width:160px"><label style="font-size:11px;font-weight:600;display:block">${__("Breakage Reason")}</label><input type="text" class="form-control gf-ux-touch-input" data-alloc-field="broken_reason" data-row-key="${esc(a.name)}" value="${esc(a.broken_reason)}"></div>
							</div>
						</div>
					`).join("")
				: "";

			const conflictHtml = conflictMessage
				? `<div class="alert alert-danger" style="font-size:12px">
					<strong>${__("Conflict Detected")}:</strong> ${esc(conflictMessage)}
					<div style="margin-top:6px"><button type="button" class="btn btn-default btn-xs gf-ux-btn" data-gf-dlg-reload="1">${__("Reload Latest Server Revision")}</button></div>
				</div>`
				: "";

			const parentDirty = Boolean(frm.is_dirty && frm.is_dirty());
			const parentDirtyHtml = parentDirty
				? `<div class="alert alert-warning" style="font-size:12px">
					<strong>${__("Unsaved Main Form Edits")}:</strong> ${__("This dialog saves only cutting results on the server and will not silently save or discard unrelated edits on the main Cutting Job form.")}
				</div>`
				: "";

			const snap = previewCtrl.getState();
			root.innerHTML = `
				<div class="gf-ux-dlg-wrap">
					${conflictHtml}
					${parentDirtyHtml}
					<div class="gf-ux-row" style="margin-bottom:8px">
						<div class="text-muted" style="font-size:12px">
							${__("Revision")}: <code>${esc(currentModified)}</code> ·
							${dialogDirty ? `<strong class="text-warning">${__("Unsaved dialog edits")}</strong>` : `<span class="text-success">${__("Saved")}</span>`}
						</div>
						<button type="button" class="btn btn-default btn-xs gf-ux-btn" data-gf-dlg-layout="1">${__("View Layout")}</button>
					</div>
					<h5 style="margin:6px 0">${__("Pieces")}</h5>
					${piecesHtml}
					${allocsHtml}
					<div class="gf-ux-row" style="margin:10px 0 6px">
						<h5 style="margin:0">${__("Reusable Off-Cuts")}</h5>
						${sourceOptions.length ? `<button type="button" class="btn btn-default btn-xs gf-ux-btn" data-gf-dlg-add-rem="1">+ ${__("Add Off-Cut")}</button>` : ""}
					</div>
					${remsHtml || `<div class="text-muted" style="font-size:12px">${__("No planned off-cuts.")}</div>`}
					<div class="gf-ux-balance-strip" data-gf-dlg-balance="1">${buildReconciliationHtml(snap).replace(/gf-ux-grid/, "")}</div>
					<div data-gf-dlg-confirm-errs="1"></div>
					<div class="gf-ux-review-box">
						<label style="display:flex;gap:8px;align-items:center;margin:0;cursor:pointer;font-size:13px">
							<input type="checkbox" data-gf-dlg-confirm-chk="1"${reviewedConfirmed ? " checked" : ""} style="width:20px;height:20px">
							<span>${__("I have reviewed the saved figures above. Confirming locks execution results; document submit and stock posting remain separate.")}</span>
						</label>
					</div>
					<div style="display:flex;flex-wrap:wrap;gap:8px;justify-content:flex-end;margin-top:12px">
						<button type="button" class="btn btn-default gf-ux-btn" data-gf-dlg-cancel="1">${__("Close")}</button>
						<button type="button" class="btn btn-default gf-ux-btn" data-gf-dlg-save="1">${__("Save Progress")}</button>
						<button type="button" class="btn btn-primary gf-ux-btn" data-gf-dlg-confirm="1">${__("Review & Confirm")}</button>
					</div>
				</div>
			`;

			bindDialogEvents(root);
			updateBalanceAndFooter(snap);
		}

		function bindDialogEvents(root) {
			if (!root || typeof root.querySelectorAll !== "function") return;
			// Piece text/numeric inputs (invalidates immediately on input BEFORE blur!)
			root.querySelectorAll("[data-piece-field]").forEach((el) => {
				const onEdit = () => {
					const key = el.getAttribute("data-row-key");
					const fn = el.getAttribute("data-piece-field");
					const target = stateRows.pieces.find((p) => p.name === key);
					if (!target) return;
					target[fn] = el.value;
					markDirty();
					triggerLivePreview();
				};
				el.addEventListener("input", onEdit);
				el.addEventListener("change", onEdit);
				el.addEventListener("paste", () => Promise.resolve().then(onEdit));
			});
			// Steppers
			root.querySelectorAll("[data-step-field]").forEach((btn) => {
				btn.addEventListener("click", () => {
					const key = btn.getAttribute("data-row-key");
					const fn = btn.getAttribute("data-step-field");
					const delta = parseInt(btn.getAttribute("data-step-delta"), 10) || 0;
					const target = stateRows.pieces.find((p) => p.name === key);
					if (!target) return;
					const cur = isWholeNonNegIntString(target[fn]) ? parseInt(String(target[fn]), 10) : 0;
					const next = Math.max(0, Math.min(Number(target.qty_planned || 0), cur + delta));
					target[fn] = String(next);
					const inp = root.querySelector(`[data-piece-field="${fn}"][data-row-key="${key}"]`);
					if (inp) inp.value = target[fn];
					markDirty();
					triggerLivePreview();
				});
			});
			// All Good / All Broken shortcuts
			root.querySelectorAll("[data-piece-all-good]").forEach((btn) => {
				btn.addEventListener("click", () => {
					const key = btn.getAttribute("data-piece-all-good");
					const target = stateRows.pieces.find((p) => p.name === key);
					if (!target) return;
					target.qty_cut = String(Math.floor(Number(target.qty_planned || 0)));
					target.qty_broken = "0";
					const gInp = root.querySelector(`[data-piece-field="qty_cut"][data-row-key="${key}"]`);
					const bInp = root.querySelector(`[data-piece-field="qty_broken"][data-row-key="${key}"]`);
					if (gInp) gInp.value = target.qty_cut;
					if (bInp) bInp.value = target.qty_broken;
					markDirty();
					triggerLivePreview();
				});
			});
			root.querySelectorAll("[data-piece-all-broken]").forEach((btn) => {
				btn.addEventListener("click", () => {
					const key = btn.getAttribute("data-piece-all-broken");
					const target = stateRows.pieces.find((p) => p.name === key);
					if (!target) return;
					target.qty_cut = "0";
					target.qty_broken = String(Math.floor(Number(target.qty_planned || 0)));
					const gInp = root.querySelector(`[data-piece-field="qty_cut"][data-row-key="${key}"]`);
					const bInp = root.querySelector(`[data-piece-field="qty_broken"][data-row-key="${key}"]`);
					if (gInp) gInp.value = target.qty_cut;
					if (bInp) bInp.value = target.qty_broken;
					markDirty();
					triggerLivePreview();
				});
			});
			// Per-sheet allocation controls
			root.querySelectorAll("[data-alloc-field]").forEach((el) => {
				const onAllocEdit = () => {
					const key = el.getAttribute("data-row-key");
					const fn = el.getAttribute("data-alloc-field");
					const target = stateRows.piece_sheet_allocations.find((a) => a.name === key);
					if (!target) return;
					target[fn] = el.value;
					markDirty();
					triggerLivePreview();
				};
				el.addEventListener("input", onAllocEdit);
				el.addEventListener("change", onAllocEdit);
				el.addEventListener("paste", () => Promise.resolve().then(onAllocEdit));
			});
			// Remnant controls
			root.querySelectorAll("[data-rem-field]").forEach((el) => {
				const onRemEdit = (ev) => {
					const key = el.getAttribute("data-row-key");
					const fn = el.getAttribute("data-rem-field");
					const target = stateRows.actual_remnants.find((r) => (r.name || r.client_row_key) === key);
					if (!target) return;
					target[fn] = el.value;
					markDirty();
					if (fn === "recovery_status" && ev && ev.type === "change") {
						if (target.recovery_status === "Damaged / Lost") {
							target.length_mm = "0";
							target.width_mm = "0";
							target.qty = "0";
						} else if (target.recovery_status === "Recovered" && target.planned_remnant_ref) {
							target.length_mm = String(target.planned_length_mm);
							target.width_mm = String(target.planned_width_mm);
							target.qty = String(target.planned_qty || 1);
						} else if (
							target.recovery_status === "Modified" &&
							Number(target.planned_length_mm || 0) > 0 &&
							(isMissingQty(target.length_mm) || Number(target.length_mm || 0) <= 0 || isMissingQty(target.width_mm) || Number(target.width_mm || 0) <= 0)
						) {
							target.length_mm = String(target.planned_length_mm);
							target.width_mm = String(target.planned_width_mm);
							target.qty = String(target.planned_qty || 1);
						}
						renderDialogBody();
					}
					triggerLivePreview();
				};
				el.addEventListener("input", onRemEdit);
				el.addEventListener("change", onRemEdit);
				el.addEventListener("paste", () => Promise.resolve().then(() => onRemEdit(null)));
			});
			const addRemBtn = root.querySelector("[data-gf-dlg-add-rem='1']");
			if (addRemBtn && sourceOptions.length) {
				addRemBtn.addEventListener("click", () => {
					localSeq += 1;
					stateRows.actual_remnants.push({
						name: "",
						client_row_key: `NEW-REM-${localSeq}`,
						source_sheet_ref: sourceOptions[0].ref,
						source_sheet_instance_uid: "",
						source_item_code: sourceOptions[0].item_code,
						planned_remnant_ref: "",
						planned_length_mm: 0,
						planned_width_mm: 0,
						planned_qty: 0,
						recovery_status: "Additional Recovery",
						length_mm: "500",
						width_mm: "500",
						qty: "1",
						rack_location: "",
						variance_reason: "",
						notes: "",
						deleted: false,
					});
					markDirty();
					renderDialogBody();
					triggerLivePreview();
				});
			}
			const chk = root.querySelector("[data-gf-dlg-confirm-chk='1']");
			if (chk) {
				chk.addEventListener("change", () => {
					reviewedConfirmed = Boolean(chk.checked);
					syncActionButtons();
				});
			}
			const saveBtn = root.querySelector("[data-gf-dlg-save='1']");
			if (saveBtn) saveBtn.addEventListener("click", doSaveProgress);
			const confirmBtn = root.querySelector("[data-gf-dlg-confirm='1']");
			if (confirmBtn) confirmBtn.addEventListener("click", doConfirmExecution);
			const cancelBtn = root.querySelector("[data-gf-dlg-cancel='1']");
			if (cancelBtn) cancelBtn.addEventListener("click", attemptClose);
			const reloadBtn = root.querySelector("[data-gf-dlg-reload='1']");
			if (reloadBtn) reloadBtn.addEventListener("click", loadFreshPreview);
			const layoutBtn = root.querySelector("[data-gf-dlg-layout='1']");
			if (layoutBtn) layoutBtn.addEventListener("click", () => {
				frappe.route_options = { cutting_job: frm.doc.name };
				frappe.set_route("query-report", "Layout Visualizer");
			});
		}

		function loadFreshPreview() {
			const root = getRootEl();
			if (root) root.innerHTML = `<div class="text-muted" style="padding:20px;text-align:center">${__("Calculating…")}</div>`;
			frappe.call({
				method: `${UX_API}.preview_cutting_execution`,
				args: { cutting_job_name: frm.doc.name },
				callback({ message }) {
					if (dialogClosed || !message) return;
					hydrateFromPreview(message);
				},
			});
		}

		dlg.show();
		loadFreshPreview();
		return dlg;
	}

	// -----------------------------------------------------------------------
	// Review Cutting Output Dialog (Read-Only Preview before Explicit Submit)
	// -----------------------------------------------------------------------

	function buildCuttingOutputReviewHtml(rev, { ackChecked = false } = {}) {
		const showCost = rev.can_view_costs === true && Boolean(rev.valuation_summary);
		const sheetRows = (rev.consumed_sheets || []).map((s) => {
			const vCell = showCost
				? `<td>${s.valuation && s.valuation.rate !== null && s.valuation.rate !== undefined ? `${fmtNum(s.valuation.rate, 2)} ${esc(s.valuation.currency || "")} <div class="text-muted" style="font-size:10px">${esc(s.valuation.basis || "")}</div>` : esc((s.valuation && s.valuation.basis) || "—")}</td>`
				: "";
			return `<tr><td>${esc(s.item_code)}</td><td>${esc(s.batch_no || "—")}</td><td>${esc(s.warehouse || "—")}</td><td>${fmtNum(s.qty)}</td><td>${fmtNum(s.area_m2, 6)}</td>${vCell}</tr>`;
		}).join("");
		const goodRows = (rev.good_pieces || []).map((p) =>
			`<tr><td>${esc(p.cut_wip_item)}</td><td>${esc(p.warehouse || "—")}</td><td>${fmtNum(p.qty)}</td><td>${fmtNum(p.area_m2, 6)}</td></tr>`
		).join("");
		const remRows = (rev.recovered_offcuts || []).map((r) =>
			`<tr><td>${esc(r.source_sheet_ref)}</td><td>${fmtNum(r.length_mm)} × ${fmtNum(r.width_mm)}</td><td>${esc(r.warehouse || "—")}</td><td>${fmtNum(r.qty)}</td><td>${fmtNum(r.area_m2, 6)}</td></tr>`
		).join("");

		const valBanner = showCost
			? `<div class="gf-ux-stat" style="grid-column:1/-1"><div class="gf-ux-stat-label">${__("Valuation Summary")} (${esc(rev.valuation_summary.basis || "")})</div><div class="gf-ux-stat-val">${rev.valuation_summary.total_input_value !== null && rev.valuation_summary.total_input_value !== undefined ? `${fmtNum(rev.valuation_summary.total_input_value, 2)} ${esc(rev.valuation_summary.currency || "")}` : __("Unavailable")}</div></div>`
			: "";

		const handoff = rev.handoff_message
			? `<div class="alert alert-warning" style="font-size:12px;margin:8px 0">${esc(rev.handoff_message)}</div>`
			: "";

		const ackSection = rev.can_submit_movement
			? `<div class="gf-ux-gl-warning" role="note">
				<strong>${__("Inventory & Ledger Impact")}:</strong>
				${__("Submitting this draft permanently consumes the listed raw sheets / remnants, posts Cut WIP, recovered off-cut, and scrap stock receipts, and records inventory and general ledger (GL) entries.")}
			</div>
			<label class="gf-ux-ack">
				<input type="checkbox" data-gf-rev-ack="1"${ackChecked ? " checked" : ""}>
				<span>${__("I have reviewed the consumed sheets, good pieces, recovered off-cuts, scrap, and warehouses, and acknowledge that submitting permanently posts inventory and GL entries.")}</span>
			</label>`
			: "";

		return `
			<div class="gf-ux-dlg-wrap">
				${handoff}
				<div class="gf-ux-grid">
					<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Measured Waste")}</div><div class="gf-ux-stat-val">${fmtNum(rev.measured_waste_area_m2, 6)} m²</div></div>
					<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Projected Stock Scrap")}</div><div class="gf-ux-stat-val">${fmtNum(rev.projected_stock_scrap_m2, 3)} m²</div></div>
					<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Posted Scrap")}</div><div class="gf-ux-stat-val">${rev.is_posted ? `${fmtNum(rev.posted_scrap_area_m2, 3)} m²` : `0.000 m² (${__("Unposted")})`}</div></div>
					<div class="gf-ux-stat"><div class="gf-ux-stat-label">${__("Remaining Order Demand")}</div><div class="gf-ux-stat-val">${fmtNum(rev.remaining_order_demand_qty)} pcs</div></div>
					${valBanner}
				</div>
				<h5 style="margin:12px 0 4px">${__("Consumed Sheets")}</h5>
				<table class="table table-bordered table-condensed" style="font-size:12px">
					<thead><tr><th>${__("Item")}</th><th>${__("Batch")}</th><th>${__("Warehouse")}</th><th>${__("Qty")}</th><th>${__("Area (m²)")}</th>${showCost ? `<th>${__("Valuation")}</th>` : ""}</tr></thead>
					<tbody>${sheetRows || `<tr><td colspan="${showCost ? 6 : 5}" class="text-muted">—</td></tr>`}</tbody>
				</table>
				<h5 style="margin:10px 0 4px">${__("Good Pieces Output")}</h5>
				<table class="table table-bordered table-condensed" style="font-size:12px">
					<thead><tr><th>${__("Cut WIP Item")}</th><th>${__("Warehouse")}</th><th>${__("Qty")}</th><th>${__("Area (m²)")}</th></tr></thead>
					<tbody>${goodRows || `<tr><td colspan="4" class="text-muted">${__("0 good pieces")}</td></tr>`}</tbody>
				</table>
				<h5 style="margin:10px 0 4px">${__("Recovered Off-Cuts")}</h5>
				<table class="table table-bordered table-condensed" style="font-size:12px">
					<thead><tr><th>${__("Source")}</th><th>${__("Dimensions (mm)")}</th><th>${__("Warehouse")}</th><th>${__("Qty")}</th><th>${__("Area (m²)")}</th></tr></thead>
					<tbody>${remRows || `<tr><td colspan="5" class="text-muted">${__("0 reusable off-cuts")}</td></tr>`}</tbody>
				</table>
				${ackSection}
				<div style="display:flex;flex-wrap:wrap;gap:8px;justify-content:flex-end;margin-top:12px">
					${rev.can_open_stock_entry && rev.linked_stock_entry ? `<button type="button" class="btn btn-default gf-ux-btn" data-gf-rev-open-se="1">${__("Open Stock Entry")}</button>` : ""}
					${rev.can_recover_cancelled_movement ? `<button type="button" class="btn btn-warning gf-ux-btn" data-gf-rev-recover="1">${__("Recover Cancelled Movement")}</button>` : ""}
					${rev.can_create_draft_movement ? `<button type="button" class="btn btn-primary gf-ux-btn" data-gf-rev-create="1">${__("Create Draft Cutting Output Movement")}</button>` : ""}
					${rev.can_submit_movement ? `<button type="button" class="btn btn-primary gf-ux-btn" data-gf-rev-submit="1"${ackChecked ? "" : " disabled"}>${__("Submit Cutting Stock Movement")}</button>` : ""}
				</div>
			</div>
		`;
	}

	function openCuttingOutputReviewDialog(frm) {
		if (!frm || !frm.doc || !frm.doc.name) return null;
		injectStyles();
		const reqSeq = (frm._gf_ux_review_seq || 0) + 1;
		frm._gf_ux_review_seq = reqSeq;

		let dlg = null;
		let currentReview = null;
		let inFlight = false;
		let ackChecked = false;

		function renderReviewContent(rev) {
			currentReview = rev;
			const root = dlg.fields_dict.review_html.$wrapper;
			root.html(buildCuttingOutputReviewHtml(rev, { ackChecked }));
			const el = root[0] || root;
			if (!el || typeof el.querySelector !== "function") return;
			const ackEl = el.querySelector("[data-gf-rev-ack='1']");
			const submitBtn = el.querySelector("[data-gf-rev-submit='1']");
			if (ackEl) {
				ackEl.addEventListener("change", () => {
					ackChecked = Boolean(ackEl.checked);
					if (submitBtn) submitBtn.disabled = !ackChecked || inFlight;
				});
			}
			const openBtn = el.querySelector("[data-gf-rev-open-se='1']");
			if (openBtn) openBtn.addEventListener("click", () => {
				dlg.hide();
				frappe.set_route("Form", "Stock Entry", rev.linked_stock_entry);
			});
			const createBtn = el.querySelector("[data-gf-rev-create='1']");
			if (createBtn) createBtn.addEventListener("click", () => {
				if (inFlight) return;
				inFlight = true;
				createBtn.disabled = true;
				frm.call("create_repack_stock_entry").then(({ message }) => {
					inFlight = false;
					ackChecked = false;
					frappe.show_alert({ message: (message && message.message) || __("Draft movement created."), indicator: "green" });
					refreshReview();
					if (typeof frm.reload_doc === "function") frm.reload_doc();
				}).catch(() => {
					inFlight = false;
					createBtn.disabled = false;
				});
			});
			if (submitBtn) submitBtn.addEventListener("click", () => {
				if (inFlight || !currentReview) return;
				if (!ackChecked) {
					frappe.msgprint(__("Please acknowledge the inventory and GL impact before submitting."));
					return;
				}
				inFlight = true;
				submitBtn.disabled = true;
				frappe.call({
					method: `${UX_API}.submit_reviewed_cutting_stock_movement`,
					args: {
						cutting_job_name: frm.doc.name,
						stock_entry_name: currentReview.linked_stock_entry,
						confirmed: 1,
						expected_job_modified: currentReview.job_modified,
						expected_stock_entry_modified: currentReview.movement_modified,
					},
					freeze: true,
					callback({ message }) {
						inFlight = false;
						if (message && message.ok) {
							frappe.show_alert({ message: message.message || __("Stock movement submitted."), indicator: "green" });
							dlg.hide();
							if (typeof frm.reload_doc === "function") frm.reload_doc();
						} else {
							submitBtn.disabled = !ackChecked;
						}
					},
					error(err) {
						inFlight = false;
						const errText = (err && err.responseJSON && err.responseJSON.exception) || "";
						if (/modified|stale|conflict|changed/i.test(errText)) {
							ackChecked = false;
							frappe.show_alert({
								message: __("The draft cutting movement changed since your review. Refreshing for a fresh review."),
								indicator: "orange",
							});
							refreshReview();
						} else {
							submitBtn.disabled = !ackChecked;
						}
					},
				});
			});
			const recBtn = el.querySelector("[data-gf-rev-recover='1']");
			if (recBtn) recBtn.addEventListener("click", () => {
				if (inFlight) return;
				inFlight = true;
				recBtn.disabled = true;
				frm.call("recover_cancelled_stock_movement").then(() => {
					inFlight = false;
					ackChecked = false;
					refreshReview();
					if (typeof frm.reload_doc === "function") frm.reload_doc();
				}).catch(() => {
					inFlight = false;
					recBtn.disabled = false;
				});
			});
		}

		function refreshReview() {
			ackChecked = false;
			frappe.call({
				method: `${UX_API}.get_cutting_output_review`,
				args: { cutting_job_name: frm.doc.name },
				callback({ message }) {
					if (frm._gf_ux_review_seq !== reqSeq || !message) return;
					if (!dlg) {
						dlg = new frappe.ui.Dialog({
							title: __("Review Cutting Output — {0}", [frm.doc.name]),
							size: "extra-large",
							fields: [{ fieldname: "review_html", fieldtype: "HTML" }],
							primary_action_label: __("Close"),
							primary_action() {
								dlg.hide();
							},
						});
						dlg.show();
					}
					renderReviewContent(message);
				},
			});
		}

		refreshReview();
		return true;
	}

	// -----------------------------------------------------------------------
	// Shared Stock Entry Processing Readiness (Defect 2B)
	// -----------------------------------------------------------------------

	function renderStockEntryProcessingState(frm) {
		if (!frm || !frm.doc || frm.doc.docstatus !== 1) return;
		if (cint(frm.doc.gf_created_by_glass_factory) !== 1 || frm.doc.gf_glass_stock_flow !== "Raw to Cut WIP" || !frm.doc.gf_cutting_job) {
			return;
		}
		const seq = (frm._gf_ux_se_elig_seq || 0) + 1;
		frm._gf_ux_se_elig_seq = seq;
		const capturedName = frm.doc.name;

		if (frm.dashboard && typeof frm.dashboard.set_headline_alert === "function") {
			frm.dashboard.set_headline_alert(__("Checking processing readiness…"), "blue");
		}

		frappe.call({
			method: `${UX_API}.get_processing_start_eligibility`,
			args: { stock_entry_name: capturedName },
			callback({ message: elig } = {}) {
				if (frm._gf_ux_se_elig_seq !== seq || !frm.doc || frm.doc.name !== capturedName) return;
				if (!elig || !elig.applicable) return;

				if (elig.can_start_now) {
					if (frm.dashboard && typeof frm.dashboard.set_headline_alert === "function") {
						frm.dashboard.set_headline_alert(esc(elig.guidance || __("Ready for processing.")), "green");
					}
					frm.add_custom_button(__("Start Processing"), () => {
						frappe.call({
							method: "glass_factory.glass_factory.stock_entry_hooks.start_processing_from_stock_entry",
							args: { stock_entry_name: frm.doc.name },
						}).then(({ message }) => {
							const processing_job = message?.processing_job;
							if (processing_job) {
								frappe.set_route("Form", "Glass Processing Job", processing_job);
							} else {
								frm.reload_doc();
							}
						});
					}, __("Actions"));
				} else {
					const tone = elig.state === "delivered" ? "green" : elig.state === "remnants_only" || elig.state === "no_cut_wip" ? "orange" : "blue";
					if (frm.dashboard && typeof frm.dashboard.set_headline_alert === "function") {
						frm.dashboard.set_headline_alert(esc(elig.blocking_reason || elig.guidance || __("Processing cannot start right now.")), tone);
					}
					const firstReadable = ((elig.active_processing_jobs) || []).find((p) => p && p.readable && p.name);
					if (firstReadable) {
						frm.add_custom_button(__("Open Processing Job"), () => {
							frappe.set_route("Form", "Glass Processing Job", firstReadable.name);
						}, __("Actions"));
					}
				}
			},
			error() {
				if (frm._gf_ux_se_elig_seq !== seq || !frm.doc || frm.doc.name !== capturedName) return;
				if (frm.dashboard && typeof frm.dashboard.set_headline_alert === "function") {
					frm.dashboard.set_headline_alert(__("Could not verify processing readiness. Refresh to retry."), "orange");
				}
				frm.add_custom_button(__("Refresh Processing Readiness"), () => {
					renderStockEntryProcessingState(frm);
				}, __("Actions"));
			},
		});
	}

	// -----------------------------------------------------------------------
	// Display-Only Sales Order Glass Row Hint (Zero writes, commercial safe)
	// -----------------------------------------------------------------------

	function formatCompactAreaM2(area) {
		const n = Number(area || 0);
		if (!Number.isFinite(n)) return "0.00";
		const rounded3 = Number(n.toFixed(3));
		if (Math.abs(rounded3 - Number(rounded3.toFixed(2))) < 1e-9) {
			return rounded3.toFixed(2);
		}
		return rounded3.toFixed(3);
	}

	function computeSalesOrderGlassRowHint(r) {
		if (!r || !(r.gf_is_glass_item || r.gf_from_glass_specification)) return null;
		const cf = Number(r.conversion_factor || 0);
		const rawStockQty = r.stock_qty !== null && r.stock_qty !== undefined && r.stock_qty !== ""
			? Number(r.stock_qty)
			: (cf > 0 && Number(r.qty || 0) > 0 ? Number(r.qty) * cf : NaN);
		if (!Number.isFinite(rawStockQty) || rawStockQty <= 0 || Math.abs(rawStockQty - Math.round(rawStockQty)) >= 1e-6) {
			return null;
		}
		const pieces = Math.round(rawStockQty);
		const unitArea = Number(r.gf_area_m2 || 0) || (
			Number(r.gf_length_mm || 0) > 0 && Number(r.gf_width_mm || 0) > 0
				? (Number(r.gf_length_mm) * Number(r.gf_width_mm)) / 1_000_000
				: 0
		);
		const uomLower = String(r.uom || "").trim().toLowerCase();
		let lineArea = 0;
		// Prefer reliable unit area × piece count over gf_total_area_m2 (which holds single-piece area on some orders).
		if (unitArea > 0) {
			lineArea = unitArea * pieces;
		} else if (AREA_UOM_ALIASES.has(uomLower) && Number(r.qty || 0) > 0) {
			lineArea = Number(r.qty);
		} else if (Number(r.gf_total_area_m2 || 0) > 0) {
			lineArea = Number(r.gf_total_area_m2);
		}
		if (!Number.isFinite(lineArea) || lineArea <= 0) return null;
		const areaM2 = Number(lineArea.toFixed(6));
		const stockUom = String(r.stock_uom || "Nos").trim() || "Nos";
		return {
			name: r.name || "",
			idx: r.idx || 0,
			pieces,
			stockUom,
			areaM2,
			label: `${fmtNum(pieces)} ${stockUom} · ${formatCompactAreaM2(areaM2)} m²`,
		};
	}

	function computeSalesOrderGlassHint(doc) {
		const items = (doc && doc.items) || [];
		const glassRows = items.filter((r) => r && (r.gf_is_glass_item || r.gf_from_glass_specification));
		if (!glassRows.length) return null;

		let reliableCount = 0;
		let totalPieces = 0;
		let totalAreaM2 = 0;
		let unreliableCount = 0;
		const uoms = new Set();
		const rows = [];

		glassRows.forEach((r) => {
			const rowHint = computeSalesOrderGlassRowHint(r);
			if (rowHint) {
				reliableCount += 1;
				totalPieces += rowHint.pieces;
				totalAreaM2 += rowHint.areaM2;
				uoms.add(rowHint.stockUom);
				rows.push(rowHint);
			} else {
				unreliableCount += 1;
			}
		});

		if (reliableCount === 0) return null;
		const stockUom = uoms.size === 1 ? [...uoms][0] : "Nos";
		return {
			glassRowCount: glassRows.length,
			reliableCount,
			unreliableCount,
			totalPieces,
			totalAreaM2: Number(totalAreaM2.toFixed(3)),
			stockUom,
			rows,
		};
	}

	function resolveSalesOrderHintHost(frm) {
		// Place banner above the Items grid on the Details tab (NOT Connections dashboard tab).
		const itemsWrap = unwrapEl(frm && frm.fields_dict && frm.fields_dict.items && frm.fields_dict.items.$wrapper);
		if (itemsWrap && typeof itemsWrap.querySelector === "function") {
			return { rootEl: itemsWrap, prepend: true };
		}
		const dashParent = unwrapEl(frm && frm.dashboard && frm.dashboard.parent);
		if (dashParent && typeof dashParent.querySelector === "function") {
			return { rootEl: dashParent, prepend: false };
		}
		const dashWrap = unwrapEl(frm && frm.dashboard && frm.dashboard.wrapper);
		if (dashWrap && typeof dashWrap.querySelector === "function") {
			return { rootEl: dashWrap, prepend: false };
		}
		return null;
	}

	function clearSalesOrderRowHints(frm) {
		const grid = frm && frm.fields_dict && frm.fields_dict.items && frm.fields_dict.items.grid;
		if (!grid || !Array.isArray(grid.grid_rows)) return;
		grid.grid_rows.forEach((gr) => {
			const rowEl = unwrapEl(gr && gr.row);
			if (!rowEl || typeof rowEl.querySelectorAll !== "function") return;
			rowEl.querySelectorAll(".gf-ux-so-row-hint").forEach((n) => {
				if (typeof n.remove === "function") n.remove();
			});
		});
	}

	function renderSalesOrderRowHints(frm, hint) {
		clearSalesOrderRowHints(frm);
		if (!hint || !hint.rows || !hint.rows.length) return;
		const grid = frm && frm.fields_dict && frm.fields_dict.items && frm.fields_dict.items.grid;
		if (!grid || !Array.isArray(grid.grid_rows)) return;
		const byName = new Map();
		const byIdx = new Map();
		hint.rows.forEach((rh) => {
			if (rh.name) byName.set(rh.name, rh);
			if (rh.idx) byIdx.set(rh.idx, rh);
		});
		grid.grid_rows.forEach((gr) => {
			if (!gr || !gr.doc) return;
			const rh = (gr.doc.name && byName.get(gr.doc.name)) || (gr.doc.idx && byIdx.get(gr.doc.idx));
			if (!rh) return;
			const cols = gr.columns || {};
			const targetCol = cols.qty || cols.item_code || null;
			const colEl = unwrapEl(targetCol);
			if (!colEl || typeof colEl.querySelector !== "function") return;
			const staticEl = colEl.querySelector(".static-area") || colEl;
			if (!staticEl || typeof staticEl.appendChild !== "function" || typeof document === "undefined") return;
			const badge = document.createElement("span");
			badge.className = "gf-ux-so-row-hint";
			badge.textContent = rh.label;
			staticEl.appendChild(badge);
		});
	}

	function renderSalesOrderGlassHint(frm) {
		if (!frm || !frm.doc || frm.doc.doctype !== "Sales Order") return;
		const hint = computeSalesOrderGlassHint(frm.doc);
		const host = resolveSalesOrderHintHost(frm);
		if (!host || !host.rootEl) {
			clearSalesOrderRowHints(frm);
			return;
		}
		const { rootEl, prepend } = host;
		const existing = rootEl.querySelector(".gf-ux-so-hint");
		if (!hint) {
			if (existing && typeof existing.remove === "function") existing.remove();
			clearSalesOrderRowHints(frm);
			return;
		}
		injectStyles();
		let el = existing;
		if (!el && typeof document !== "undefined") {
			el = document.createElement("div");
			el.className = "gf-ux-so-hint";
			if (prepend && typeof rootEl.prepend === "function") {
				rootEl.prepend(el);
			} else if (prepend && typeof rootEl.insertBefore === "function") {
				rootEl.insertBefore(el, rootEl.firstChild || null);
			} else {
				rootEl.appendChild(el);
			}
		}
		if (el) {
			const partialNote = hint.unreliableCount > 0
				? ` (${__("{0} row(s) omitted due to incomplete dimensions", [hint.unreliableCount])})`
				: "";
			el.innerHTML = `<strong>${__("Glass Summary (display only)")}:</strong> ${fmtNum(hint.totalPieces)} ${esc(hint.stockUom)} · ${formatCompactAreaM2(hint.totalAreaM2)} m² ${__("across")} ${fmtNum(hint.reliableCount)} ${__("glass row(s)")}${esc(partialNote)}`;
		}
		renderSalesOrderRowHints(frm, hint);
	}

	window.glass_factory.cutting_ux = {
		DERIVED_AREA_FIELDS,
		REMNANT_STATUS_LABELS,
		createAreaPreviewController,
		invalidateFormAreaSummary,
		renderFormAreaPlaceholder,
		buildFormDraftOverlay,
		buildWorkspaceHtml,
		mountWorkspaceContainer,
		clearWorkspaceContainer,
		collapseAdvancedSections,
		syncSubmitButtonProminence,
		render,
		openRecordCuttingResultsDialog,
		buildCuttingOutputReviewHtml,
		openCuttingOutputReviewDialog,
		renderStockEntryProcessingState,
		formatCompactAreaM2,
		computeSalesOrderGlassRowHint,
		computeSalesOrderGlassHint,
		renderSalesOrderGlassHint,
	};
})();

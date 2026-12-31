// OPT-2.5 Actual Cutting Execution Desk workflow module.
// Strictly cost-free: never displays internal costs, valuation rates, profits, or margins.

(() => {
	window.glass_factory = window.glass_factory || {};

	const EXEC_API = "glass_factory.glass_factory.cutting_execution";
	const CANCEL_API = "glass_factory.glass_factory.manufacturing_cancellation.cancel_glass_manufacturing_document";

	const OPERATOR_TEXT_FIELDS = {
		"Cutting Job Piece": ["broken_reason", "execution_notes"],
		"Cutting Job Actual Remnant": ["variance_reason", "notes"],
		"Cutting Job Piece Execution Allocation": ["broken_reason"],
	};

	const OPERATOR_NUMERIC_FIELDS = {
		"Cutting Job Piece": ["qty_cut", "qty_broken"],
		"Cutting Job Actual Remnant": ["length_mm", "width_mm", "qty"],
		"Cutting Job Piece Execution Allocation": ["qty_cut", "qty_broken"],
	};

	const EXECUTION_TABLE_META = [
		{ tableField: "pieces", childDoctype: "Cutting Job Piece" },
		{ tableField: "actual_remnants", childDoctype: "Cutting Job Actual Remnant" },
		{ tableField: "piece_sheet_allocations", childDoctype: "Cutting Job Piece Execution Allocation" },
	];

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

	function getGlobalLocals() {
		if (typeof window !== "undefined" && window.locals) return window.locals;
		if (typeof locals !== "undefined" && locals) return locals;
		return null;
	}

	function resolveChildRow(frm, tableField, cdt, cdn) {
		const loc = getGlobalLocals();
		const localRow = loc && loc[cdt] && loc[cdt][cdn];
		const docRows = (frm && frm.doc && frm.doc[tableField]) || [];
		const docRow = docRows.find((r) => r && r.name === cdn);
		return { localRow, docRow, row: localRow || docRow || null };
	}

	function getGridForTable(frm, tableField) {
		return (
			frm &&
			frm.fields_dict &&
			frm.fields_dict[tableField] &&
			frm.fields_dict[tableField].grid
		) || null;
	}

	function getGridRows(grid) {
		if (!grid) return [];
		const seen = new Set();
		const out = [];
		const add = (r) => {
			if (r && !seen.has(r)) {
				seen.add(r);
				out.push(r);
			}
		};
		if (Array.isArray(grid.grid_rows)) {
			grid.grid_rows.forEach(add);
		}
		if (grid.grid_rows_by_docname && typeof grid.grid_rows_by_docname === "object") {
			Object.values(grid.grid_rows_by_docname).forEach(add);
		}
		return out;
	}

	function getGridRowByName(grid, cdn) {
		if (!grid || !cdn) return null;
		if (grid.grid_rows_by_docname && grid.grid_rows_by_docname[cdn]) {
			return grid.grid_rows_by_docname[cdn];
		}
		return getGridRows(grid).find((gr) => gr && gr.doc && gr.doc.name === cdn) || null;
	}

	function isControlEditable($input) {
		if (!$input || typeof $input.val !== "function") return false;
		if ($input.length !== undefined && !$input.length) return false;
		if (typeof $input.prop === "function") {
			if ($input.prop("disabled") || $input.prop("readOnly")) return false;
		}
		return true;
	}

	function commitControlValueToModel(frm, cdt, cdn, fieldname, rawValue, control, tableField) {
		const resolvedTable =
			tableField ||
			(EXECUTION_TABLE_META.find((m) => m.childDoctype === cdt) || {}).tableField;
		const { localRow, docRow, row } = resolveChildRow(frm, resolvedTable, cdt, cdn);
		if (!row) return false;
		const nextVal = rawValue === null || rawValue === undefined ? "" : String(rawValue);
		const prevVal = row[fieldname] === null || row[fieldname] === undefined ? "" : String(row[fieldname]);
		const changed = prevVal !== nextVal;
		if (localRow && localRow[fieldname] !== nextVal) {
			localRow[fieldname] = nextVal;
			if (localRow.__unedited && nextVal) localRow.__unedited = false;
		}
		if (docRow && docRow !== localRow && docRow[fieldname] !== nextVal) {
			docRow[fieldname] = nextVal;
			if (docRow.__unedited && nextVal) docRow.__unedited = false;
		}
		if (control) {
			control.value = nextVal;
			control.last_value = nextVal;
		}
		if (changed && frm && typeof frm.dirty === "function") {
			frm.dirty();
		}
		return changed;
	}

	function flushOpenExecutionInputs(frm) {
		if (!frm || !frm.doc || frm.doc.docstatus !== 0) return false;
		let anyChanged = false;
		for (const meta of EXECUTION_TABLE_META) {
			const grid = getGridForTable(frm, meta.tableField);
			if (!grid) continue;
			const fields = OPERATOR_TEXT_FIELDS[meta.childDoctype] || [];
			for (const gridRow of getGridRows(grid)) {
				const rowDoc = gridRow && gridRow.doc;
				if (!rowDoc || !rowDoc.name) continue;
				const containers = [
					gridRow.grid_form && gridRow.grid_form.fields_dict,
					gridRow.on_grid_fields_dict,
				];
				for (const fieldname of fields) {
					for (const dict of containers) {
						const ctrl = dict && dict[fieldname];
						const $input = ctrl && ctrl.$input;
						if (!isControlEditable($input)) continue;
						const domVal = $input.val();
						if (domVal === undefined) continue;
						const changed = commitControlValueToModel(
							frm,
							meta.childDoctype,
							rowDoc.name,
							fieldname,
							domVal,
							ctrl,
							meta.tableField
						);
						if (changed) anyChanged = true;
					}
				}
			}
		}
		return anyChanged;
	}

	function getDynamicMandatoryState(childDoctype, fieldname, row) {
		if (!row) return false;
		if (childDoctype === "Cutting Job Piece" && fieldname === "broken_reason") {
			return Number(row.qty_broken || 0) > 0;
		}
		if (childDoctype === "Cutting Job Actual Remnant" && fieldname === "variance_reason") {
			return ["Modified", "Damaged / Lost", "Additional Recovery"].includes(row.recovery_status);
		}
		if (childDoctype === "Cutting Job Piece Execution Allocation" && fieldname === "broken_reason") {
			return Number(row.qty_broken || 0) > 0;
		}
		return false;
	}

	function restoreControlDomValue(ctrl, val) {
		const $input = ctrl && ctrl.$input;
		if (!$input || typeof $input.val !== "function") return;
		if ($input.length !== undefined && !$input.length) return;
		const safeVal = val === null || val === undefined ? "" : String(val);
		if (String($input.val() ?? "") !== safeVal) {
			$input.val(safeVal);
		}
	}

	function syncRowDynamicMandatory(frm, tableField, cdt, cdn) {
		if (!frm || !frm.doc) return;
		flushOpenExecutionInputs(frm);
		const grid = getGridForTable(frm, tableField);
		const gridRow = getGridRowByName(grid, cdn);
		const { row } = resolveChildRow(frm, tableField, cdt, cdn);
		if (!gridRow || !row) return;

		const fields =
			cdt === "Cutting Job Actual Remnant"
				? ["variance_reason"]
				: ["broken_reason"];

		for (const fieldname of fields) {
			const desired = getDynamicMandatoryState(cdt, fieldname, row) ? 1 : 0;
			const formCtrl = gridRow.grid_form && gridRow.grid_form.fields_dict && gridRow.grid_form.fields_dict[fieldname];
			const inlineCtrl = gridRow.on_grid_fields_dict && gridRow.on_grid_fields_dict[fieldname];
			const currentFormReqd = formCtrl && formCtrl.df ? Number(formCtrl.df.reqd ? 1 : 0) : null;
			const currentInlineReqd = inlineCtrl && inlineCtrl.df ? Number(inlineCtrl.df.reqd ? 1 : 0) : null;
			const needsToggle =
				(currentFormReqd !== null && currentFormReqd !== desired) ||
				(currentInlineReqd !== null && currentInlineReqd !== desired);

			if (needsToggle && typeof gridRow.toggle_reqd === "function") {
				const preservedVal = row[fieldname] === null || row[fieldname] === undefined ? "" : String(row[fieldname]);
				gridRow.toggle_reqd(fieldname, Boolean(desired));
				if (formCtrl) restoreControlDomValue(formCtrl, preservedVal);
				if (inlineCtrl) restoreControlDomValue(inlineCtrl, preservedVal);
			}
			// Keep label asterisk/highlight in sync without calling layout.refresh
			if (formCtrl && typeof formCtrl.set_required === "function") {
				if (formCtrl.df) formCtrl.df.reqd = desired;
				formCtrl.set_required();
			}
		}
	}

	function bindSingleTextControl(frm, tableField, cdt, cdn, fieldname, ctrl) {
		const $input = ctrl && ctrl.$input;
		if (!$input || typeof $input.on !== "function") return;
		if ($input.length !== undefined && !$input.length) return;
		if (typeof $input.off === "function") {
			$input.off(".gf_exec_sync");
		}
		const syncNow = () => {
			if (!isControlEditable($input)) return;
			const val = $input.val();
			if (val !== undefined) {
				commitControlValueToModel(frm, cdt, cdn, fieldname, val, ctrl, tableField);
			}
		};
		$input.on("input.gf_exec_sync change.gf_exec_sync blur.gf_exec_sync", syncNow);
		$input.on("paste.gf_exec_sync", () => {
			syncNow();
			Promise.resolve().then(syncNow);
		});
	}

	function bindSingleNumericControl(frm, tableField, cdt, cdn, fieldname, ctrl) {
		const $input = ctrl && ctrl.$input;
		if (!$input || typeof $input.on !== "function") return;
		if ($input.length !== undefined && !$input.length) return;
		if (typeof $input.off === "function") {
			$input.off(".gf_exec_num_sync");
		}
		const syncNumericNow = () => {
			if (!isControlEditable($input)) return;
			const val = $input.val();
			if (val !== undefined) {
				commitControlValueToModel(frm, cdt, cdn, fieldname, val, ctrl, tableField);
				if (
					window.glass_factory &&
					window.glass_factory.cutting_ux &&
					typeof window.glass_factory.cutting_ux.invalidateFormAreaSummary === "function"
				) {
					window.glass_factory.cutting_ux.invalidateFormAreaSummary(frm);
				}
			}
		};
		$input.on("input.gf_exec_num_sync change.gf_exec_num_sync", syncNumericNow);
		$input.on("paste.gf_exec_num_sync", () => {
			syncNumericNow();
			Promise.resolve().then(syncNumericNow);
		});
	}

	function bindGridRowTextSync(frm, tableField, cdt, cdn) {
		if (!frm || !frm.doc) return;
		const grid = getGridForTable(frm, tableField);
		const gridRow = getGridRowByName(grid, cdn);
		if (!gridRow) return;

		const fields = OPERATOR_TEXT_FIELDS[cdt] || [];
		for (const fieldname of fields) {
			const formCtrl =
				gridRow.grid_form &&
				gridRow.grid_form.fields_dict &&
				gridRow.grid_form.fields_dict[fieldname];
			const inlineCtrl =
				gridRow.on_grid_fields_dict &&
				gridRow.on_grid_fields_dict[fieldname];
			if (formCtrl) bindSingleTextControl(frm, tableField, cdt, cdn, fieldname, formCtrl);
			if (inlineCtrl) bindSingleTextControl(frm, tableField, cdt, cdn, fieldname, inlineCtrl);
		}

		const numFields = OPERATOR_NUMERIC_FIELDS[cdt] || [];
		for (const fieldname of numFields) {
			const formCtrl =
				gridRow.grid_form &&
				gridRow.grid_form.fields_dict &&
				gridRow.grid_form.fields_dict[fieldname];
			const inlineCtrl =
				gridRow.on_grid_fields_dict &&
				gridRow.on_grid_fields_dict[fieldname];
			if (formCtrl) bindSingleNumericControl(frm, tableField, cdt, cdn, fieldname, formCtrl);
			if (inlineCtrl) bindSingleNumericControl(frm, tableField, cdt, cdn, fieldname, inlineCtrl);
		}

		// Flush synchronously on mousedown BEFORE click triggers toggle_view()/hide_form()
		const formWrapper = gridRow.grid_form && gridRow.grid_form.wrapper;
		if (formWrapper && typeof formWrapper.off === "function" && typeof formWrapper.on === "function") {
			formWrapper
				.off("mousedown.gf_exec_sync")
				.on("mousedown.gf_exec_sync", ".grid-collapse-row, .grid-form-heading, .grid-footer-toolbar", () => {
					flushOpenExecutionInputs(frm);
				});
		}

		syncRowDynamicMandatory(frm, tableField, cdt, cdn);
	}

	function bindFormPersistenceGuards(frm) {
		if (!frm || !frm.doc) return;
		const wrapper = frm.$wrapper || (typeof window !== "undefined" && window.$ && frm.wrapper ? window.$(frm.wrapper) : null);
		if (wrapper && typeof wrapper.off === "function" && typeof wrapper.on === "function") {
			wrapper
				.off("mousedown.gf_exec_sync")
				.on("mousedown.gf_exec_sync", ".primary-action, .btn-primary", () => {
					flushOpenExecutionInputs(frm);
				});
			wrapper
				.off("keydown.gf_exec_sync")
				.on("keydown.gf_exec_sync", (ev) => {
					const key = ev && (ev.key || "");
					const isSave = (ev && (ev.ctrlKey || ev.metaKey)) && String(key).toLowerCase() === "s";
					const isEscape = key === "Escape" || (ev && ev.which === 27);
					if (isSave || isEscape) {
						flushOpenExecutionInputs(frm);
					}
				});
		}

		// Bind inline controls for all currently rendered execution rows
		for (const meta of EXECUTION_TABLE_META) {
			const grid = getGridForTable(frm, meta.tableField);
			if (!grid) continue;
			for (const gridRow of getGridRows(grid)) {
				const cdn = gridRow && gridRow.doc && gridRow.doc.name;
				if (cdn) {
					bindGridRowTextSync(frm, meta.tableField, meta.childDoctype, cdn);
				}
			}
		}
	}

	function openAndFocusRowField(frm, tableField, cdn, fieldname) {
		const grid = getGridForTable(frm, tableField);
		const gridRow = getGridRowByName(grid, cdn);
		if (!gridRow) return false;
		if (typeof gridRow.show_form === "function") {
			gridRow.show_form();
		} else if (typeof gridRow.toggle_view === "function") {
			gridRow.toggle_view(true);
		}
		const formCtrl = gridRow.grid_form && gridRow.grid_form.fields_dict && gridRow.grid_form.fields_dict[fieldname];
		if (formCtrl && typeof formCtrl.set_focus === "function") {
			formCtrl.set_focus();
			return true;
		}
		const $input = formCtrl && formCtrl.$input;
		if ($input && typeof $input.focus === "function") {
			$input.focus();
			return true;
		}
		return false;
	}

	function validateExecutionReasonsBeforeSave(frm) {
		if (!frm || !frm.doc) return true;
		flushOpenExecutionInputs(frm);
		if (frm.doc.docstatus !== 0 || frm.doc.execution_status !== "In Progress") {
			return true;
		}
		const pieces = frm.doc.pieces || [];
		for (let i = 0; i < pieces.length; i += 1) {
			const row = pieces[i];
			if (Number(row.qty_broken || 0) > 0 && !String(row.broken_reason || "").trim()) {
				const rowNum = row.idx || i + 1;
				openAndFocusRowField(frm, "pieces", row.name, "broken_reason");
				if (window.frappe && typeof frappe.throw === "function") {
					frappe.throw(__("Piece row {0}: breakage reason is required when broken quantity is greater than zero.", [rowNum]));
				}
				return false;
			}
		}
		const remnants = frm.doc.actual_remnants || [];
		for (let i = 0; i < remnants.length; i += 1) {
			const row = remnants[i];
			const status = String(row.recovery_status || "");
			const needsReason =
				status === "Damaged / Lost" ||
				status === "Additional Recovery" ||
				(status === "Modified" && (Math.abs(Number(row.area_diff_m2 || 0)) > 1e-4 || !row.planned_remnant_ref));
			if (needsReason && !String(row.variance_reason || "").trim()) {
				const rowNum = row.idx || i + 1;
				openAndFocusRowField(frm, "actual_remnants", row.name, "variance_reason");
				if (window.frappe && typeof frappe.throw === "function") {
					frappe.throw(__("Actual Remnant row {0}: variance reason is required for {1} remnant.", [rowNum, status]));
				}
				return false;
			}
		}
		return true;
	}

	function ensureSaved(frm, actionLabel) {
		flushOpenExecutionInputs(frm);
		if (frm.is_new() || frm.is_dirty()) {
			frappe.msgprint({
				title: __("Save Required"),
				indicator: "orange",
				message: __("Please save the Cutting Job before {0}.", [actionLabel]),
			});
			return false;
		}
		return true;
	}

	function userRoles() {
		return (window.frappe && frappe.user_roles) || [];
	}

	function canRecordExecution() {
		if (window.frappe && frappe.session && frappe.session.user === "Administrator") {
			return true;
		}
		const roles = userRoles();
		return ["System Manager", "Glass Manager", "Glass Production Planner", "Glass Cutting Operator"].some(
			(r) => roles.includes(r)
		);
	}

	function canReopenExecution() {
		if (window.frappe && frappe.session && frappe.session.user === "Administrator") {
			return true;
		}
		const roles = userRoles();
		return ["System Manager", "Glass Manager", "Glass Production Planner"].some(
			(r) => roles.includes(r)
		);
	}

	function clearExecutionButtons(frm, group) {
		const prev = frm._gf_exec_buttons || [];
		if (typeof frm.remove_custom_button === "function") {
			for (const label of prev) {
				frm.remove_custom_button(label, group);
			}
		}
		frm._gf_exec_buttons = [];
	}

	function buildSummaryHtml(summary) {
		const blockers = (summary.blocking_errors || [])
			.map((b) => `<li class="text-danger">${esc(b)}</li>`)
			.join("");
		const warnings = (summary.warnings || [])
			.map((w) => `<li class="text-warning">${esc(w)}</li>`)
			.join("");

		const pieceRows = (summary.pieces || [])
			.map((p) => {
				const broken = Number(p.qty_broken || 0);
				const trCls = broken > 0 ? "warning" : "";
				const dims = `${fmtNum(p.length_mm)} × ${fmtNum(p.width_mm)}`;
				return `<tr class="${trCls}">
					<td>${esc(p.piece_row_ref || `P${p.piece_idx}`)}</td>
					<td>${esc(dims)}</td>
					<td>${fmtNum(p.qty_planned)}</td>
					<td>${fmtNum(p.qty_cut)}</td>
					<td>${fmtNum(broken)}</td>
					<td>${fmtNum(p.qty_remaining)}</td>
					<td>${esc(p.broken_reason || "—")}</td>
				</tr>`;
			})
			.join("");

		const remRows = (summary.remnants || [])
			.map((r) => {
				const plannedSize = r.planned_length_mm > 0 ? `${fmtNum(r.planned_length_mm)} × ${fmtNum(r.planned_width_mm)}` : "—";
				const actualSize = r.recovery_status === "Damaged / Lost"
					? "—"
					: (r.length_mm > 0 ? `${fmtNum(r.length_mm)} × ${fmtNum(r.width_mm)}` : "—");
				const rowCls = r.recovery_status === "Damaged / Lost"
					? "danger"
					: (r.recovery_status === "Modified" || r.recovery_status === "Additional Recovery")
						? "warning"
						: "";
				return `<tr class="${rowCls}">
					<td>${esc(r.source_sheet_ref || "—")}</td>
					<td>${esc(plannedSize)}</td>
					<td>${esc(actualSize)}</td>
					<td>${esc(r.recovery_status)}</td>
					<td>${esc(r.variance_reason || "—")}</td>
				</tr>`;
			})
			.join("");

		let scenarioAlert = "";
		if (summary.total_loss_scenario === "total_material_loss") {
			scenarioAlert = `<div class="alert alert-danger" style="font-size:12px;margin-bottom:10px">
				<strong>${__("Total Material Loss (Scenario B)")}:</strong>
				${__("Zero accepted pieces and zero reusable remnants. Zero-valued Glass Scrap cannot absorb raw sheet valuation; standard Repack #1 posting will be blocked until a finance-approved total-loss workflow is used.")}
			</div>`;
		} else if (summary.total_loss_scenario === "total_breakage_with_remnants") {
			scenarioAlert = `<div class="alert alert-warning" style="font-size:12px;margin-bottom:10px">
				<strong>${__("Total Breakage with Reusable Remnants (Scenario A)")}:</strong>
				${__("No Cut WIP will be created. Recovered remnants remain traceable and will carry the material value.")}
			</div>`;
		}

		const balancedBadge = summary.equation_balanced
			? `<span class="label label-success">${__("Balanced")}</span>`
			: `<span class="label label-danger">${__("Unbalanced")}</span>`;

		const projectedScrapHtml = summary.expected_posted_scrap_m2 !== undefined && summary.expected_posted_scrap_m2 !== null
			? `<div style="padding:8px 10px;background:#eff6ff;border:1px solid #bfdbfe;border-radius:6px;margin-bottom:10px;font-size:12px">
				<strong>${__("Projected Scrap (Unposted)")}:</strong>
				${fmtNum(summary.expected_posted_scrap_m2, 3)} m²
				&nbsp;|&nbsp;
				<strong>${__("Projected Rounding Variance")}:</strong>
				${Number(summary.expected_rounding_diff_m2 || 0) >= 0 ? "+" : ""}${fmtNum(summary.expected_rounding_diff_m2, 6)} m²
				<span class="text-muted"> — ${__("not posted until Repack #1 is submitted")}</span>
			</div>`
			: "";

		return `
			${scenarioAlert}
			${blockers ? `<div class="alert alert-danger" style="font-size:12px"><ul style="margin:0;padding-left:18px">${blockers}</ul></div>` : ""}
			${warnings ? `<div class="alert alert-warning" style="font-size:12px"><ul style="margin:0;padding-left:18px">${warnings}</ul></div>` : ""}
			<div style="display:grid;grid-template-columns:repeat(5,1fr);gap:8px;padding:10px;background:#f8fafc;border:1px solid #cbd5e1;border-radius:6px;margin-bottom:10px;font-size:12px">
				<div><strong>${__("Planned")}</strong><br>${fmtNum(summary.total_planned_qty)}</div>
				<div><strong>${__("Accepted")}</strong><br>${fmtNum(summary.total_actual_cut_qty)}</div>
				<div><strong>${__("Broken")}</strong><br>${fmtNum(summary.total_broken_qty)}</div>
				<div><strong>${__("Remaining Demand")}</strong><br>${fmtNum(summary.total_remaining_qty)}</div>
				<div><strong>${__("Unaccounted")}</strong><br>${fmtNum(summary.total_unaccounted_qty)}</div>
			</div>
			<div style="display:grid;grid-template-columns:repeat(4,1fr);gap:8px;padding:10px;background:#f1f5f9;border:1px solid #cbd5e1;border-radius:6px;margin-bottom:10px;font-size:12px">
				<div><strong>${__("Raw Input (m²)")}</strong><br>${fmtNum(summary.total_raw_area_m2, 6)}</div>
				<div><strong>${__("Accepted Area (m²)")}</strong><br>${fmtNum(summary.total_actual_cut_area_m2, 6)}</div>
				<div><strong>${__("Recovered Remnants (m²)")}</strong><br>${fmtNum(summary.total_actual_remnant_area_m2, 6)}</div>
				<div><strong>${__("Broken Area (m²)")}</strong><br>${fmtNum(summary.total_broken_area_m2, 6)}</div>
				<div><strong>${__("Kerf & Trim (m²)")}</strong><br>${fmtNum(summary.total_kerf_trim_waste_m2, 6)}</div>
				<div><strong>${__("Lost Remnant (m²)")}</strong><br>${fmtNum(summary.total_lost_remnant_area_m2, 6)}</div>
				<div><strong>${__("Irrecoverable Waste (m²)")}</strong><br>${fmtNum(summary.total_irrecoverable_waste_m2, 6)}</div>
				<div><strong>${__("Reconciliation")}</strong><br>${balancedBadge}</div>
			</div>
			${projectedScrapHtml}
			<h5>${__("Pieces")}</h5>
			<table class="table table-bordered table-condensed" style="font-size:12px">
				<thead><tr>
					<th>${__("Piece")}</th><th>${__("Dimensions (mm)")}</th><th>${__("Planned")}</th>
					<th>${__("Accepted")}</th><th>${__("Broken")}</th><th>${__("Remaining")}</th><th>${__("Reason")}</th>
				</tr></thead>
				<tbody>${pieceRows || `<tr><td colspan="7" class="text-muted">${__("No pieces")}</td></tr>`}</tbody>
			</table>
			<h5>${__("Remnant Recovery")}</h5>
			<table class="table table-bordered table-condensed" style="font-size:12px">
				<thead><tr>
					<th>${__("Source")}</th><th>${__("Planned Size (mm)")}</th><th>${__("Actual Size (mm)")}</th>
					<th>${__("Recovery Status")}</th><th>${__("Reason")}</th>
				</tr></thead>
				<tbody>${remRows || `<tr><td colspan="5" class="text-muted">${__("No remnants")}</td></tr>`}</tbody>
			</table>
		`;
	}

	function syncFormAfterServerAction(frm, dlg, actionMessage, indicator = "green", options = {}) {
		flushOpenExecutionInputs(frm);
		const forceReload = Boolean(options && options.forceReload);
		const isDirty = typeof frm.is_dirty === "function" ? frm.is_dirty() : false;
		if (isDirty && !forceReload) {
			if (dlg && typeof dlg.hide === "function") dlg.hide();
			frappe.show_alert({
				message: __("{0} Unsaved local edits were preserved; reload before submitting.", [actionMessage]),
				indicator: "orange",
			});
			return Promise.resolve();
		}
		if (typeof frm.reload_doc === "function") {
			return Promise.resolve(frm.reload_doc()).then(() => {
				if (dlg && typeof dlg.hide === "function") dlg.hide();
				frappe.show_alert({ message: actionMessage, indicator });
			}).catch(() => {
				if (dlg && typeof dlg.hide === "function") dlg.hide();
				frappe.show_alert({
					message: __("{0} Reload the document to refresh state before submitting.", [actionMessage]),
					indicator: "orange",
				});
			});
		}
		if (dlg && typeof dlg.hide === "function") dlg.hide();
		frappe.show_alert({ message: actionMessage, indicator });
		return Promise.resolve();
	}

	function setDialogPrimaryDisabled(dlg, disabled) {
		if (dlg && typeof dlg.get_primary_btn === "function") {
			const btn = dlg.get_primary_btn();
			if (btn && typeof btn.prop === "function") {
				btn.prop("disabled", Boolean(disabled));
			}
		}
	}

	function openInitializeDialog(frm) {
		if (!ensureSaved(frm, __("initializing actual execution"))) return;
		const isInProgress = frm.doc.execution_status === "In Progress";
		const pieces = frm.doc.pieces || [];
		const optRemnants = frm.doc.optimization_remnants || [];
		const piecePreview = pieces
			.map((p, i) => `<tr><td>P${i + 1}</td><td>${fmtNum(p.length_mm)} × ${fmtNum(p.width_mm)}</td><td>${fmtNum(p.qty_planned || p.qty_assigned || p.qty_required)}</td></tr>`)
			.join("");
		const remPreview = optRemnants
			.map((r) => `<tr><td>${esc(r.source_sheet_id || "—")}</td><td>${fmtNum(r.length_mm)} × ${fmtNum(r.width_mm)}</td><td>${fmtNum(r.qty)}</td></tr>`)
			.join("");

		const fields = [
			{
				fieldname: "preview_html",
				fieldtype: "HTML",
			},
			{
				fieldname: "use_planned_as_actual",
				fieldtype: "Check",
				default: 0,
				label: __("Use planned quantities as actual results"),
				description: __("Prefills accepted quantities from planned quantities, broken = 0, and planned remnants as Recovered. Separate confirmation is still required."),
			},
		];
		if (isInProgress) {
			fields.push({
				fieldname: "overwrite_existing",
				fieldtype: "Check",
				default: 0,
				label: __("Overwrite existing in-progress execution entries"),
			});
		}

		let inFlight = false;
		const dlg = new frappe.ui.Dialog({
			title: __("Initialize Actual Cutting Execution"),
			fields,
			primary_action_label: __("Initialize"),
			primary_action(values) {
				if (inFlight) return;
				if (isInProgress && !values.overwrite_existing) {
					frappe.msgprint(__("Confirm overwrite explicitly before resetting in-progress execution entries."));
					return;
				}
				inFlight = true;
				setDialogPrimaryDisabled(dlg, true);
				frappe.call({
					method: `${EXEC_API}.initialize_actual_execution`,
					args: {
						cutting_job_name: frm.doc.name,
						use_planned_as_actual: values.use_planned_as_actual ? 1 : 0,
						overwrite_existing: values.overwrite_existing ? 1 : 0,
						expected_modified: frm.doc.modified,
					},
					freeze: true,
					callback({ message }) {
						if (message && message.ok) {
							syncFormAfterServerAction(frm, dlg, message.message, "green").finally(() => {
								inFlight = false;
							});
						} else {
							inFlight = false;
							setDialogPrimaryDisabled(dlg, false);
						}
					},
					error() {
						inFlight = false;
						setDialogPrimaryDisabled(dlg, false);
					},
				});
			},
		});
		dlg.fields_dict.preview_html.$wrapper.html(`
			<p class="text-muted" style="font-size:12px">${__("Approved cutting plan remains immutable. Execution confirmation is a separate step and never posts stock automatically.")}</p>
			<table class="table table-bordered table-condensed" style="font-size:12px">
				<thead><tr><th>${__("Piece")}</th><th>${__("Dimensions (mm)")}</th><th>${__("Planned Qty")}</th></tr></thead>
				<tbody>${piecePreview}</tbody>
			</table>
			${remPreview ? `<table class="table table-bordered table-condensed" style="font-size:12px">
				<thead><tr><th>${__("Source")}</th><th>${__("Planned Remnant (mm)")}</th><th>${__("Qty")}</th></tr></thead>
				<tbody>${remPreview}</tbody>
			</table>` : ""}
		`);
		dlg.show();
	}

	function openConfirmDialog(frm) {
		if (!ensureSaved(frm, __("confirming cutting execution"))) return;
		const reqSeq = (frm._gf_exec_summary_seq || 0) + 1;
		frm._gf_exec_summary_seq = reqSeq;
		frappe.call({
			method: `${EXEC_API}.get_execution_summary`,
			args: { cutting_job_name: frm.doc.name },
			freeze: true,
			callback({ message: summary }) {
				if (frm._gf_exec_summary_seq !== reqSeq) return;
				if (!summary) return;
				const canConfirm = Boolean(summary.ok);
				const fields = [{ fieldname: "summary_html", fieldtype: "HTML" }];
				if (canConfirm) {
					fields.push(
						{
							fieldname: "execution_remarks",
							fieldtype: "Small Text",
							label: __("Execution Remarks"),
							default: frm.doc.execution_remarks || "",
						},
						{
							fieldname: "confirm_check",
							fieldtype: "Check",
							default: 0,
							label: __("I confirm these physical cutting results are accurate. Inventory remains unchanged until Repack #1 is submitted."),
						}
					);
				}
				let inFlight = false;
				const dlg = new frappe.ui.Dialog({
					title: __("Confirm Cutting Execution — {0}", [frm.doc.name]),
					size: "large",
					fields,
					primary_action_label: canConfirm ? __("Confirm Execution") : __("Close"),
					primary_action(values) {
						if (!canConfirm) {
							dlg.hide();
							return;
						}
						if (inFlight) return;
						if (!values.confirm_check) {
							frappe.msgprint(__("Tick the confirmation checkbox before confirming execution."));
							return;
						}
						inFlight = true;
						setDialogPrimaryDisabled(dlg, true);
						frappe.call({
							method: `${EXEC_API}.confirm_cutting_execution`,
							args: {
								cutting_job_name: frm.doc.name,
								execution_remarks: values.execution_remarks || "",
								expected_modified: summary.modified || frm.doc.modified,
							},
							freeze: true,
							callback({ message: res }) {
								if (res && res.ok) {
									syncFormAfterServerAction(frm, dlg, res.message, "green").finally(() => {
										inFlight = false;
									});
								} else {
									inFlight = false;
									setDialogPrimaryDisabled(dlg, !dlg.get_value("confirm_check"));
								}
							},
							error() {
								inFlight = false;
								setDialogPrimaryDisabled(dlg, !dlg.get_value("confirm_check"));
							},
						});
					},
				});
				dlg.fields_dict.summary_html.$wrapper.html(buildSummaryHtml(summary));
				if (canConfirm && typeof dlg.get_primary_btn === "function") {
					const syncBtn = () => {
						dlg.get_primary_btn().prop("disabled", !dlg.get_value("confirm_check"));
					};
					syncBtn();
					const chk = dlg.fields_dict.confirm_check;
					if (chk && chk.$input && typeof chk.$input.on === "function") {
						chk.$input.on("change", syncBtn);
					}
				}
				dlg.show();
			},
		});
	}

	function openReviewDialog(frm) {
		const reqSeq = (frm._gf_exec_summary_seq || 0) + 1;
		frm._gf_exec_summary_seq = reqSeq;
		frappe.call({
			method: `${EXEC_API}.get_execution_summary`,
			args: { cutting_job_name: frm.doc.name },
			freeze: true,
			callback({ message: summary }) {
				if (frm._gf_exec_summary_seq !== reqSeq) return;
				if (!summary) return;
				const dlg = new frappe.ui.Dialog({
					title: __("Execution Summary — {0} ({1})", [frm.doc.name, summary.execution_status]),
					size: "large",
					fields: [{ fieldname: "summary_html", fieldtype: "HTML" }],
					primary_action_label: __("Close"),
					primary_action() {
						dlg.hide();
					},
				});
				dlg.fields_dict.summary_html.$wrapper.html(buildSummaryHtml(summary));
				dlg.show();
			},
		});
	}

	function openReopenDialog(frm) {
		if (!ensureSaved(frm, __("reopening cutting execution"))) return;
		let inFlight = false;
		const dlg = new frappe.ui.Dialog({
			title: __("Reopen Cutting Execution — {0}", [frm.doc.name]),
			fields: [
				{
					fieldname: "reason",
					fieldtype: "Small Text",
					label: __("Reason for Reopening"),
					reqd: 1,
				},
			],
			primary_action_label: __("Reopen Execution"),
			primary_action(values) {
				if (inFlight) return;
				const reason = String(values.reason || "").trim();
				if (!reason) {
					frappe.msgprint(__("A reason is required to reopen confirmed cutting execution."));
					return;
				}
				inFlight = true;
				setDialogPrimaryDisabled(dlg, true);
				frappe.call({
					method: `${EXEC_API}.reopen_cutting_execution`,
					args: {
						cutting_job_name: frm.doc.name,
						reason,
						expected_modified: frm.doc.modified,
					},
					freeze: true,
					callback({ message: res }) {
						if (res && res.ok) {
							syncFormAfterServerAction(frm, dlg, res.message, "orange").finally(() => {
								inFlight = false;
							});
						} else {
							inFlight = false;
							setDialogPrimaryDisabled(dlg, false);
						}
					},
					error() {
						inFlight = false;
						setDialogPrimaryDisabled(dlg, false);
					},
				});
			},
		});
		dlg.show();
	}

	function openCancelWithReasonDialog(frm) {
		if (!frm || !frm.doc || frm.doc.docstatus !== 1) return;
		const doctype = frm.doc.doctype || frm.doctype;
		const name = frm.doc.name;
		let inFlight = false;
		let completed = false;
		const resetControl = () => {
			if (!completed) {
				inFlight = false;
				setDialogPrimaryDisabled(dlg, false);
			}
		};
		const dlg = new frappe.ui.Dialog({
			title: __("Cancel {0} — {1}", [doctype, name]),
			fields: [
				{
					fieldname: "info_html",
					fieldtype: "HTML",
				},
				{
					fieldname: "reason",
					fieldtype: "Small Text",
					label: __("Cancellation Reason"),
					reqd: 1,
				},
			],
			primary_action_label: __("Cancel Document"),
			primary_action(values) {
				if (inFlight || completed) return;
				const reason = String((values && values.reason) || "").trim();
				if (!reason) {
					frappe.msgprint(__("A cancellation reason is required."));
					return;
				}
				inFlight = true;
				setDialogPrimaryDisabled(dlg, true);
				frappe.call({
					method: CANCEL_API,
					args: {
						doctype,
						name,
						reason,
					},
					freeze: true,
					callback({ message: res } = {}) {
						if (res && res.ok) {
							completed = true;
							syncFormAfterServerAction(
								frm,
								dlg,
								res.message || __("Document cancelled."),
								"orange",
								{ forceReload: true }
							).finally(() => {
								inFlight = false;
							});
						} else {
							resetControl();
							frappe.msgprint({
								title: __("Cancellation Incomplete"),
								indicator: "red",
								message: (res && res.message) || __("The server did not confirm cancellation. Reload the document and retry if still submitted."),
							});
						}
					},
					error() {
						resetControl();
					},
					always() {
						// Frappe request.js can return early on QueryDeadlockError/QueryTimeoutError/401/403
						// without invoking error(); always() prevents permanently disabled controls.
						resetControl();
					},
				});
			},
		});
		if (dlg.fields_dict && dlg.fields_dict.info_html && dlg.fields_dict.info_html.$wrapper) {
			const baseInfo = `<p class="text-muted" style="font-size:12px">${__(
				"Cancels only {0} {1} using standard ERPNext ledger reversal and dependency checks. Upstream Sales Orders remain submitted.",
				[esc(doctype), esc(name)]
			)}</p>`;
			dlg.fields_dict.info_html.$wrapper.html(baseInfo);
			const isGlassRepackSe =
				doctype === "Stock Entry" &&
				Number(frm.doc.gf_created_by_glass_factory || 0) === 1 &&
				["Raw to Cut WIP", "Cut WIP to Final"].includes(frm.doc.gf_glass_stock_flow);
			const shouldFetchBlockers =
				doctype === "Cutting Job" || doctype === "Glass Processing Job" || isGlassRepackSe;
			if (shouldFetchBlockers && window.frappe && typeof frappe.call === "function") {
				frappe.call({
					method: "glass_factory.glass_factory.cutting_ux.get_cancellation_blockers",
					args: { doctype, name },
					callback({ message: res } = {}) {
						if (!res || !res.applicable || !dlg.fields_dict?.info_html?.$wrapper) return;
						if (!res.blocked || !(res.blockers || []).length) {
							dlg.fields_dict.info_html.$wrapper.html(
								baseInfo +
								`<div class="text-muted" style="font-size:11px;margin-bottom:6px"><strong>${__("Reversal Order")}:</strong> ${esc(res.reversal_order || "")}</div>`
							);
							return;
						}
						const itemsHtml = res.blockers.map((b) => {
							if (b.readable && b.doctype && b.name) {
								const slug = String(b.doctype).toLowerCase().replace(/\s+/g, "-");
								return `<li><a href="/app/${slug}/${encodeURIComponent(b.name)}">${esc(b.label)}</a> — ${esc(b.reason)}</li>`;
							}
							return `<li>${esc(b.label)} — ${esc(b.reason)}</li>`;
						}).join("");
						dlg.fields_dict.info_html.$wrapper.html(
							baseInfo +
							`<div class="alert alert-warning" style="font-size:12px;margin:6px 0">
								<strong>${__("Downstream Blockers Detected")}</strong>
								<div style="font-size:11px;margin:2px 0"><strong>${__("Reversal Order")}:</strong> ${esc(res.reversal_order || "")}</div>
								<ul style="margin:4px 0 0;padding-left:18px">${itemsHtml}</ul>
							</div>`
						);
					},
				});
			}
		}
		dlg.show();
	}

	function refreshLocalExecutionTotals(frm, _cdt, _cdn) {
		flushOpenExecutionInputs(frm);
		let totalPlanned = 0;
		let totalAccepted = 0;
		let totalBroken = 0;
		let totalRemaining = 0;
		let totalUnaccounted = 0;
		const pieces = frm.doc.pieces || [];
		const grid = getGridForTable(frm, "pieces");

		pieces.forEach((row) => {
			const assigned = isMissingQty(row.qty_assigned) ? Number(row.qty_required || 0) : Number(row.qty_assigned || 0);
			const planned = !isMissingQty(row.qty_planned) && Number(row.qty_planned) > 0 ? Number(row.qty_planned) : assigned;
			const accepted = isMissingQty(row.qty_cut) ? 0 : Number(row.qty_cut || 0);
			const broken = isMissingQty(row.qty_broken) ? 0 : Number(row.qty_broken || 0);
			const remaining = Math.max(0, assigned - accepted);
			const unaccounted = planned - accepted - broken;
			row.qty_remaining = remaining;
			row.qty_unaccounted = unaccounted;
			totalPlanned += planned;
			totalAccepted += accepted;
			totalBroken += broken;
			totalRemaining += remaining;
			totalUnaccounted += unaccounted;

			// Refresh ONLY derived numeric cells on the child row — NEVER call frm.refresh_field("pieces"),
			// because Frappe Grid.refresh() calls layout.refresh(doc) and wipes uncommitted textarea text!
			if (grid && row.name) {
				const gridRow = getGridRowByName(grid, row.name);
				if (gridRow && typeof gridRow.refresh_field === "function") {
					gridRow.refresh_field("qty_remaining");
					gridRow.refresh_field("qty_unaccounted");
				}
				syncRowDynamicMandatory(frm, "pieces", "Cutting Job Piece", row.name);
			}
		});
		frm.doc.total_planned_qty = totalPlanned;
		frm.doc.total_actual_cut_qty = totalAccepted;
		frm.doc.total_broken_qty = totalBroken;
		frm.doc.total_remaining_qty = totalRemaining;
		frm.doc.total_unaccounted_qty = totalUnaccounted;
		if (typeof frm.refresh_field === "function") {
			["total_planned_qty", "total_actual_cut_qty", "total_broken_qty", "total_remaining_qty", "total_unaccounted_qty"].forEach(
				(f) => frm.refresh_field(f)
			);
		}
		if (
			window.glass_factory &&
			window.glass_factory.cutting_ux &&
			typeof window.glass_factory.cutting_ux.invalidateFormAreaSummary === "function"
		) {
			window.glass_factory.cutting_ux.invalidateFormAreaSummary(frm);
		}
	}

	function syncScrapPostingPresentation(frm, stockOutcome = null) {
		if (!frm || !frm.doc || typeof frm.set_df_property !== "function") return;
		const status = String(frm.doc.status || "");
		const isPosted =
			stockOutcome && stockOutcome.has_submitted_cutting_repack !== undefined
				? Boolean(stockOutcome.has_submitted_cutting_repack)
				: (
					frm.doc.docstatus === 1 &&
					Boolean(frm.doc.linked_stock_entry) &&
					["Cut Stock Posted", "Processing Started", "Completed"].includes(status)
				);
		if (isPosted) {
			frm.set_df_property("posted_scrap_area_m2", "description", __("Posted from submitted Repack #1."));
			frm.set_df_property("area_reconciliation_diff_m2", "description", __("Exact physical waste minus submitted posted scrap."));
		} else {
			const calcWaste = Number(frm.doc.total_irrecoverable_waste_m2 || frm.doc.calculated_waste_area_m2 || 0);
			const projected = calcWaste > 0 ? calcWaste.toFixed(3) : "0.000";
			const label = frm.doc.linked_stock_entry ? __("Unposted — Repack #1 is Draft or Cancelled.") : __("Unposted — awaiting Repack #1 submission.");
			frm.set_df_property(
				"posted_scrap_area_m2",
				"description",
				__("{0} Projected 3-decimal scrap: {1} m².", [label, projected])
			);
			frm.set_df_property(
				"area_reconciliation_diff_m2",
				"description",
				__("Unavailable until Repack #1 is submitted.")
			);
		}
	}

	function applyReadOnlyLocks(frm) {
		const status = frm.doc.execution_status || "Not Started";
		const locked = status === "Confirmed" || status === "Legacy" || frm.doc.docstatus !== 0;
		if (typeof frm.set_df_property === "function") {
			frm.set_df_property("actual_remnants", "read_only", locked ? 1 : 0);
			frm.set_df_property("piece_sheet_allocations", "read_only", locked ? 1 : 0);
		}
	}

	function render(frm) {
		if (!frm || !frm.doc || frm.is_new()) return;
		const group = __("Execution");
		clearExecutionButtons(frm, group);
		applyReadOnlyLocks(frm);
		syncScrapPostingPresentation(frm);
		bindFormPersistenceGuards(frm);

		const trackBtn = (label, fn) => {
			frm.add_custom_button(label, fn, group);
			frm._gf_exec_buttons.push(label);
		};

		const status = frm.doc.execution_status || "Not Started";
		const hasSources = (frm.doc.source_sheets || []).length > 0;
		const hasPieces = (frm.doc.pieces || []).length > 0;

		if (frm.doc.docstatus === 0 && status !== "Legacy") {
			if (canRecordExecution() && hasSources && hasPieces && !frm.doc.linked_stock_entry && status !== "Confirmed") {
				trackBtn(__("Initialize Actual Execution"), () => openInitializeDialog(frm));
			}
			if (canRecordExecution() && status === "In Progress") {
				trackBtn(__("Confirm Cutting Execution"), () => openConfirmDialog(frm));
			}
			if (status === "In Progress" || status === "Confirmed") {
				trackBtn(__("Review Execution Summary"), () => openReviewDialog(frm));
			}
			if (canReopenExecution() && status === "Confirmed" && !frm.doc.linked_stock_entry) {
				trackBtn(__("Reopen Execution"), () => openReopenDialog(frm));
			}
		} else if (frm.doc.docstatus === 1 && (status === "Confirmed" || status === "Legacy")) {
			trackBtn(__("Review Execution Summary"), () => openReviewDialog(frm));
		}
	}

	window.glass_factory.cutting_execution = {
		render,
		buildSummaryHtml,
		openInitializeDialog,
		openConfirmDialog,
		openReviewDialog,
		openReopenDialog,
		openCancelWithReasonDialog,
		refreshLocalExecutionTotals,
		commitControlValueToModel,
		flushOpenExecutionInputs,
		syncRowDynamicMandatory,
		bindGridRowTextSync,
		bindFormPersistenceGuards,
		openAndFocusRowField,
		validateExecutionReasonsBeforeSave,
		syncScrapPostingPresentation,
	};
})();

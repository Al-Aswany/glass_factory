// OPT-2.5 Actual Cutting Execution Desk workflow module.
// Strictly cost-free: never displays internal costs, valuation rates, profits, or margins.

(() => {
	window.glass_factory = window.glass_factory || {};

	const EXEC_API = "glass_factory.glass_factory.cutting_execution";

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

	function ensureSaved(frm, actionLabel) {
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

	function syncFormAfterServerAction(frm, dlg, actionMessage, indicator = "green") {
		const isDirty = typeof frm.is_dirty === "function" ? frm.is_dirty() : false;
		if (isDirty) {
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
		frappe.call({
			method: `${EXEC_API}.get_execution_summary`,
			args: { cutting_job_name: frm.doc.name },
			freeze: true,
			callback({ message: summary }) {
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
		frappe.call({
			method: `${EXEC_API}.get_execution_summary`,
			args: { cutting_job_name: frm.doc.name },
			freeze: true,
			callback({ message: summary }) {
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

	function refreshLocalExecutionTotals(frm) {
		let totalPlanned = 0;
		let totalAccepted = 0;
		let totalBroken = 0;
		let totalRemaining = 0;
		let totalUnaccounted = 0;
		(frm.doc.pieces || []).forEach((row) => {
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
		});
		frm.doc.total_planned_qty = totalPlanned;
		frm.doc.total_actual_cut_qty = totalAccepted;
		frm.doc.total_broken_qty = totalBroken;
		frm.doc.total_remaining_qty = totalRemaining;
		frm.doc.total_unaccounted_qty = totalUnaccounted;
		if (typeof frm.refresh_field === "function") {
			frm.refresh_field("pieces");
			["total_planned_qty", "total_actual_cut_qty", "total_broken_qty", "total_remaining_qty", "total_unaccounted_qty"].forEach(
				(f) => frm.refresh_field(f)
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
		refreshLocalExecutionTotals,
	};
})();

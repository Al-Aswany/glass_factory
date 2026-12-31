// OPT-2 Cutting Job Optimization Desk workflow module.
// Attaches to window.glass_factory.cutting_optimization without modifying global Frappe state.

(() => {
	window.glass_factory = window.glass_factory || {};

	const API_PREFIX = "glass_factory.glass_factory.optimization.api";

	function esc(val) {
		return String(val ?? "")
			.replace(/&/g, "&amp;")
			.replace(/</g, "&lt;")
			.replace(/>/g, "&gt;")
			.replace(/"/g, "&quot;")
			.replace(/'/g, "&#39;");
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

	function startPolling(frm, runName) {
		stopPolling(frm);
		let attempts = 0;
		const maxAttempts = 120;
		frm._gf_opt_poll_timer = setInterval(() => {
			attempts += 1;
			if (attempts > maxAttempts || !frm.doc || frm.doc.name !== frm._gf_opt_poll_job) {
				stopPolling(frm);
				return;
			}
			frappe.call({
				method: `${API_PREFIX}.get_optimization_status`,
				args: { cutting_job_name: frm.doc.name },
				callback({ message }) {
					if (!message || !message.current_run) return;
					const status = message.current_run.run_status;
					if (!["Queued", "Running"].includes(status)) {
						stopPolling(frm);
						if (frm.is_dirty()) {
							frappe.show_alert({
								message: __("Optimization finished ({0}). Save or discard local edits before reloading.", [status]),
								indicator: "blue",
							});
						} else {
							frm.reload_doc();
						}
					}
				},
			});
		}, 3000);
		frm._gf_opt_poll_job = frm.doc.name;
	}

	function stopPolling(frm) {
		if (frm._gf_opt_poll_timer) {
			clearInterval(frm._gf_opt_poll_timer);
			frm._gf_opt_poll_timer = null;
		}
	}

	function subscribeRealtime(frm) {
		if (!window.frappe || !frappe.realtime || frm._gf_opt_realtime_bound) return;
		frm._gf_opt_realtime_bound = true;
		frappe.realtime.on("glass_cutting_optimization_progress", (data) => {
			if (!data || !frm.doc || data.cutting_job !== frm.doc.name) return;
			const status = data.run_status || "";
			if (!["Queued", "Running"].includes(status)) {
				stopPolling(frm);
				if (frm.is_dirty()) {
					frappe.show_alert({
						message: __("Optimization {0} ({1}). Local unsaved edits were preserved.", [data.run || "", status]),
						indicator: "blue",
					});
				} else {
					frm.reload_doc();
				}
			}
		});
	}

	function openSourceSelector(frm) {
		if (!ensureSaved(frm, __("selecting sources"))) return;
		const dlg = new frappe.ui.Dialog({
			title: __("Select Eligible Physical Sheets & Remnants"),
			size: "large",
			fields: [
				{
					fieldname: "include_remnants",
					fieldtype: "Check",
					label: __("Include Remnants"),
					default: 1,
				},
				{
					fieldname: "suggest_btn",
					fieldtype: "Button",
					label: __("Suggest Available Sources"),
				},
				{
					fieldname: "candidates_html",
					fieldtype: "HTML",
				},
			],
			primary_action_label: __("Confirm Selection"),
			primary_action() {
				const selected = [];
				dlg.$wrapper.find("input.gf-src-pick:checked").each((_, el) => {
					const $el = $(el);
					const qty = parseInt(
						dlg.$wrapper.find(`input.gf-src-qty[data-cid="${$el.attr("data-cid")}"]`).val(),
						10
					);
					if (qty > 0) {
						selected.push({
							item_code: $el.attr("data-item"),
							warehouse: $el.attr("data-wh"),
							batch_no: $el.attr("data-batch"),
							source_role: $el.attr("data-role"),
							qty_consumed: qty,
						});
					}
				});
				if (!selected.length) {
					frappe.msgprint(__("Select at least one eligible physical sheet or remnant."));
					return;
				}
				frm._gf_selected_sources = selected;
				frappe.show_alert({
					message: __("Confirmed {0} source batch(es) for optimization.", [selected.length]),
					indicator: "green",
				});
				dlg.hide();
			},
		});

		const loadSuggestions = () => {
			frappe.call({
				method: `${API_PREFIX}.suggest_sources`,
				args: {
					cutting_job_name: frm.doc.name,
					include_remnants: dlg.get_value("include_remnants") ? 1 : 0,
				},
				freeze: true,
				callback({ message }) {
					if (!message || message.status === "error" || ((message.errors || []).length > 0)) {
						const errs = (message && message.errors && message.errors.length)
							? message.errors.map(esc).join("<br>")
							: __("Stock lookup failed. Check ERPNext stock logs or retry.");
						dlg.fields_dict.candidates_html.$wrapper.html(
							`<div class="alert alert-danger" style="margin:8px 0"><strong>${__("Stock Lookup Failed")}:</strong><br>${errs}</div>`
						);
						return;
					}
					const rows = message.candidates || [];
					if (!rows.length || message.status === "no_eligible_sources") {
						dlg.fields_dict.candidates_html.$wrapper.html(
							`<div class="text-muted">${__("No eligible sources found in configured warehouses.")}</div>`
						);
						return;
					}
					const showCosts = Boolean(message.can_view_costs);
					const body = rows
						.map((c) => {
							const disabled = c.eligible ? "" : "disabled";
							const unsuitable = c.physically_suitable === false;
							const rowStyle = unsuitable ? ' style="background:#f8fafc;color:#64748b"' : "";
							const defaultQty = c.eligible && !unsuitable ? Math.min(1, Math.floor(c.available_qty)) : 0;
							const suitBadge = unsuitable
								? `<span class="text-warning" style="font-weight:600">${esc(c.suitability_note || __("Cannot fit any required piece."))}</span>`
								: c.suitability_status === "fits_partial"
									? `<span class="text-info">${esc(c.suitability_note || __("Partial fit"))}</span>`
									: `<span class="text-success">${__("Suitable")}</span>`;
							const conflictTxt = (c.conflicts || [])
								.map((cf) => `${esc(cf.conflict_level)}: ${esc(cf.reference_label)} (${cf.qty_committed})`)
								.join("<br>");
							const valCell = showCosts
								? `<td>${
									c.valuation && c.valuation.source !== "redacted"
										? `${esc(c.valuation.rate_per_sheet ?? "—")} ${esc(c.valuation.currency || "")} (${esc(c.valuation.source)})`
										: "—"
								}</td>`
								: "";
							return `<tr data-candidate-id="${esc(c.candidate_id)}" data-suitable="${unsuitable ? "0" : "1"}"${rowStyle}>
								<td><input type="checkbox" class="gf-src-pick" ${disabled}
									data-cid="${esc(c.candidate_id)}"
									data-item="${esc(c.item_code)}"
									data-wh="${esc(c.warehouse)}"
									data-batch="${esc(c.batch_no)}"
									data-role="${esc(c.source_type)}"></td>
								<td>${esc(c.item_code)}</td>
								<td>${esc(c.batch_no)}</td>
								<td>${esc(c.source_type)}</td>
								<td>${c.length_mm}x${c.width_mm}</td>
								<td>${c.physical_qty}</td>
								<td>${c.available_qty}</td>
								<td><input type="number" min="0" max="${Math.floor(c.available_qty)}" step="1"
									class="form-control input-xs gf-src-qty" style="width:70px"
									data-cid="${esc(c.candidate_id)}" value="${defaultQty}" ${disabled}></td>
								<td>${suitBadge}${conflictTxt || c.ineligible_reason ? `<br>${conflictTxt || esc(c.ineligible_reason)}` : ""}</td>
								${valCell}
							</tr>`;
						})
						.join("");
					dlg.fields_dict.candidates_html.$wrapper.html(`
						<div style="max-height:360px;overflow:auto">
						<table class="table table-bordered table-condensed" style="font-size:12px">
							<thead><tr><th></th><th>${__("Item")}</th><th>${__("Batch")}</th><th>${__("Type")}</th><th>${__("Dims (mm)")}</th><th>${__("Phys")}</th><th>${__("Avail")}</th><th>${__("Use")}</th><th>${__("Suitability / Status")}</th>${showCosts ? `<th>${__("Valuation")}</th>` : ""}</tr></thead>
							<tbody>${body}</tbody>
						</table></div>
					`);
				},
				error() {
					dlg.fields_dict.candidates_html.$wrapper.html(
						`<div class="alert alert-danger" style="margin:8px 0"><strong>${__("Stock Lookup Failed")}:</strong> ${__("Could not retrieve eligible stock from server.")}</div>`
					);
				},
			});
		};

		dlg.fields_dict.suggest_btn.$input.on("click", loadSuggestions);
		dlg.show();
	}

	function runOptimization(frm) {
		if (!ensureSaved(frm, __("running optimization"))) return;
		const sources =
			frm._gf_selected_sources ||
			(frm.doc.source_sheets || [])
				.filter((r) => r.item_code && r.warehouse && r.batch_no)
				.map((r) => ({
					item_code: r.item_code,
					warehouse: r.warehouse,
					batch_no: r.batch_no,
					source_role: r.source_role,
					qty_consumed: r.qty_consumed || 1,
				}));
		if (!sources.length) {
			openSourceSelector(frm);
			return;
		}
		frappe.call({
			method: `${API_PREFIX}.run_cutting_optimization`,
			args: {
				cutting_job_name: frm.doc.name,
				selected_sources: JSON.stringify(sources),
				expected_modified: frm.doc.modified,
			},
			freeze: true,
			freeze_message: __("Submitting optimization run..."),
			callback({ message }) {
				if (!message || !message.ok) {
					frappe.msgprint({
						title: __("Optimization Blocked"),
						indicator: "red",
						message: ((message && message.errors) || [__("Validation failed.")]).map(esc).join("<br>"),
					});
					return;
				}
				frappe.show_alert({
					message: message.deduplicated
						? __("Identical run already in flight: {0}", [message.run])
						: __("Optimization queued: {0}", [message.run]),
					indicator: "blue",
				});
				startPolling(frm, message.run);
			},
		});
	}

	function openCompareDialog(frm, plans) {
		if (!plans || plans.length < 2) {
			frappe.msgprint(__("Generate at least two revisions before comparing."));
			return;
		}
		const opts = plans.map((p) => ({ label: `Rev ${p.revision_number} — ${p.name} (${p.plan_status})`, value: p.name }));
		const dlg = new frappe.ui.Dialog({
			title: __("Compare Cutting Plan Revisions"),
			fields: [
				{ fieldname: "plan_a", fieldtype: "Select", label: __("Plan A"), options: opts, default: plans[1].name, reqd: 1 },
				{ fieldname: "plan_b", fieldtype: "Select", label: __("Plan B"), options: opts, default: plans[0].name, reqd: 1 },
				{ fieldname: "diff_html", fieldtype: "HTML" },
			],
			primary_action_label: __("Compare"),
			primary_action(values) {
				frappe.call({
					method: `${API_PREFIX}.compare_cutting_plans`,
					args: { plan_a_name: values.plan_a, plan_b_name: values.plan_b },
					callback({ message }) {
						if (!message) return;
						const warnHtml = (message.warnings || []).map((w) => `<div class="text-warning">${esc(w)}</div>`).join("");
						const rows = ["sheets_consumed", "total_source_area_m2", "total_reusable_remnant_area_m2", "total_scrap_area_m2", "yield_percent", "utilization_percent", "waste_percent"]
							.map((k) => `<tr><td>${esc(k)}</td><td>${esc(message.plan_a[k])}</td><td>${esc(message.plan_b[k])}</td><td>${esc(message.deltas[k])}</td></tr>`)
							.join("");
						dlg.fields_dict.diff_html.$wrapper.html(
							`${warnHtml}<table class="table table-bordered" style="font-size:12px"><thead><tr><th>Metric</th><th>Rev ${message.plan_a.revision_number}</th><th>Rev ${message.plan_b.revision_number}</th><th>Delta</th></tr></thead><tbody>${rows}</tbody></table>`
						);
					},
				});
			},
		});
		dlg.show();
	}

	function buildApplyPreviewHtml(message, planName) {
		const summary = message.summary || {};
		const recRows = message.reconciliation_rows || [];
		const hardBlockers = (message.can_apply_with_reconciliation ? [] : message.blockers || [])
			.map((b) => `<li class="text-danger">${esc(b)}</li>`)
			.join("");
		const warnings = (message.warnings || [])
			.map((w) => `<li class="text-warning">${esc(w)}</li>`)
			.join("");
		const replacementCount = Number(summary.sources_requiring_replacement || 0);
		const summaryHtml = `
			<div class="gf-apply-summary" style="display:flex;flex-wrap:wrap;gap:10px;padding:10px;background:#f8fafc;border:1px solid #cbd5e1;border-radius:6px;margin-bottom:10px;font-size:12px">
				<span><strong>${__("Approved Plan")}:</strong> ${esc(planName)}</span>
				<span><strong>${__("Required Sources")}:</strong> ${esc(summary.required_sources ?? 0)}</span>
				<span><strong>${__("Existing Sources")}:</strong> ${esc(summary.existing_sources ?? 0)}</span>
				<span><strong>${__("Exact Matches")}:</strong> ${esc(summary.exact_matches ?? 0)}</span>
				<span><strong>${__("New Sources")}:</strong> ${esc(summary.new_sources ?? 0)}</span>
				<span><strong>${__("Sources Requiring Replacement")}:</strong> ${esc(replacementCount)}</span>
				<span><strong>${__("Unresolved Conflicts")}:</strong> ${esc(summary.unresolved_conflicts ?? 0)}</span>
			</div>
		`;
		const replaceWarnHtml = replacementCount > 0
			? `<div class="alert alert-warning" style="font-size:12px;padding:8px 10px;margin-bottom:10px">
				<strong>${__("Replacement Notice")}:</strong>
				${__("One or more existing manual source rows differ from the approved plan and will be replaced. Their original details are backed up and will be restored if you Clear Plan.")}
			</div>`
			: "";
		const tableRows = recRows.length
			? recRows
				.map((r) => {
					const actionLabel = r.proposed_action_label || r.proposed_action || "";
					const rowCls = r.proposed_action === "block_conflict"
						? "danger"
						: r.is_replacement
							? "warning"
							: r.proposed_action === "adopt_manual"
								? "info"
								: "";
					const dims = r.dimensions_mm || r.planned_dimensions_mm || "—";
					const qty = r.qty ?? r.planned_qty ?? "—";
					const item = r.item_code || r.planned_item_code || "—";
					const batch = r.batch_no || r.planned_batch_no || "—";
					return `<tr class="${rowCls}">
						<td>${esc(r.existing_row || "—")}</td>
						<td>${esc(item)}</td>
						<td>${esc(batch)}</td>
						<td>${esc(dims)}</td>
						<td>${esc(qty)}</td>
						<td>${esc(r.planned_sheet || "—")}</td>
						<td><strong>${esc(actionLabel)}</strong>${r.reason ? `<div class="text-muted" style="font-size:11px">${esc(r.reason)}</div>` : ""}</td>
					</tr>`;
				})
				.join("")
			: (message.changes || [])
				.map((c) => `<tr><td>—</td><td>—</td><td>—</td><td>—</td><td>—</td><td>${esc(c.row_key)}</td><td>${esc(c.action)}: ${esc(c.reason)}</td></tr>`)
				.join("");
		return `
			${summaryHtml}
			${hardBlockers ? `<div class="alert alert-danger" style="font-size:12px;padding:8px 10px"><ul style="margin:0;padding-left:18px">${hardBlockers}</ul></div>` : ""}
			${replaceWarnHtml}
			${warnings && !replacementCount ? `<ul style="font-size:12px">${warnings}</ul>` : ""}
			<div style="max-height:320px;overflow:auto">
			<table class="table table-bordered table-condensed" style="font-size:12px">
				<thead><tr>
					<th>${__("Existing Row")}</th>
					<th>${__("Item")}</th>
					<th>${__("Batch")}</th>
					<th>${__("Dimensions")}</th>
					<th>${__("Qty")}</th>
					<th>${__("Planned Sheet")}</th>
					<th>${__("Proposed Action")}</th>
				</tr></thead>
				<tbody>${tableRows}</tbody>
			</table></div>
		`;
	}

	function buildReconciliationPayload(message, frm, planName) {
		const confirmedActions = (message.reconciliation_rows || [])
			.filter((r) => r.requires_confirmation)
			.map((r) => ({
				existing_row: r.existing_row || "",
				planned_sheet: r.planned_sheet || "",
				proposed_action: r.proposed_action || "",
			}));
		return {
			cutting_job: frm.doc.name,
			plan_name: planName,
			revision_number: message.revision_number,
			plan_digest: message.plan_digest || "",
			doc_modified: message.doc_modified || frm.doc.modified || "",
			source_sheets_fingerprint: message.source_sheets_fingerprint || "",
			preview_fingerprint: message.preview_fingerprint || "",
			confirmed_actions: confirmedActions,
		};
	}

	function openApplyPreview(frm, planName) {
		if (!ensureSaved(frm, __("applying a plan"))) return;
		frappe.call({
			method: `${API_PREFIX}.preview_apply_cutting_plan`,
			args: { cutting_job_name: frm.doc.name, plan_name: planName },
			freeze: true,
			callback({ message }) {
				if (!message) return;
				const canProceed = Boolean(message.can_apply_directly || message.can_apply_with_reconciliation);
				const needsConfirm = Boolean(message.requires_confirmation && message.can_apply_with_reconciliation);
				const fields = [{ fieldname: "html", fieldtype: "HTML" }];
				if (needsConfirm) {
					fields.push({
						fieldname: "confirm_reconciliation",
						fieldtype: "Check",
						default: 0,
						label: __("I confirm the listed source-sheet changes and want to apply the approved cutting plan."),
					});
				}
				let applyInFlight = false;
				const dlg = new frappe.ui.Dialog({
					title: __("Apply Plan Preview — {0}", [planName]),
					size: "large",
					fields,
					primary_action_label: canProceed ? __("Apply Plan") : __("Close"),
					primary_action() {
						if (!canProceed) {
							dlg.hide();
							return;
						}
						if (applyInFlight) return;
						if (needsConfirm && !dlg.get_value("confirm_reconciliation")) {
							frappe.msgprint(__("Please confirm the listed source-sheet changes before applying."));
							return;
						}
						applyInFlight = true;
						if (typeof dlg.get_primary_btn === "function") {
							dlg.get_primary_btn().prop("disabled", true);
						}
						const args = {
							cutting_job_name: frm.doc.name,
							plan_name: planName,
							expected_modified: message.doc_modified || frm.doc.modified,
						};
						if (needsConfirm) {
							args.reconcile_manual_sources = 1;
							args.reconciliation = JSON.stringify(buildReconciliationPayload(message, frm, planName));
						}
						frappe.call({
							method: `${API_PREFIX}.apply_cutting_plan`,
							args,
							freeze: true,
							callback({ message: res }) {
								applyInFlight = false;
								if (res && res.ok) {
									frappe.show_alert({ message: res.message, indicator: "green" });
									dlg.hide();
									frm.reload_doc();
								}
							},
							error() {
								applyInFlight = false;
								if (typeof dlg.get_primary_btn === "function") {
									dlg.get_primary_btn().prop("disabled", false);
								}
							},
						});
					},
				});
				dlg.fields_dict.html.$wrapper.html(buildApplyPreviewHtml(message, planName));
				if (needsConfirm && typeof dlg.get_primary_btn === "function") {
					const syncApplyBtn = () => {
						const checked = Boolean(dlg.get_value("confirm_reconciliation"));
						dlg.get_primary_btn().prop("disabled", !checked);
					};
					syncApplyBtn();
					const chk = dlg.fields_dict.confirm_reconciliation;
					if (chk && chk.$input && typeof chk.$input.on === "function") {
						chk.$input.on("change", syncApplyBtn);
					}
				}
				dlg.show();
			},
		});
	}

	function openClearDialog(frm) {
		if (!ensureSaved(frm, __("clearing the plan"))) return;
		frappe.call({
			method: `${API_PREFIX}.preview_clear_cutting_plan`,
			args: { cutting_job_name: frm.doc.name },
			callback({ message }) {
				if (!message) return;
				if (message.can_clear === false) {
					frappe.msgprint({
						title: __("Clear Plan Blocked"),
						indicator: "red",
						message: (message.conflicts || [__("Reopen Execution before clearing the plan.")]).map(esc).join("<br>"),
					});
					return;
				}
				const rm = (message.rows_to_remove || []).map((r) => `<li>Remove ${esc(r.row_key)} (${esc(r.reason)})</li>`).join("");
				const rs = (message.rows_to_restore || []).map((r) => `<li>Restore ${esc(r.row_key)} (${esc(r.reason)})</li>`).join("");
				const kp = (message.rows_preserved || []).map((r) => `<li>Preserve ${esc(r.row_key)} (${esc(r.reason)})</li>`).join("");
				const cf = (message.conflicts || []).map((c) => `<li class="text-warning">${esc(c)}</li>`).join("");
				const needsReset = (message.conflicts || []).some((c) => /in progress|execution reset/i.test(c));
				if (needsReset) {
					const dlg = new frappe.ui.Dialog({
						title: __("Clear Plan & Reset In-Progress Execution"),
						fields: [
							{ fieldname: "html", fieldtype: "HTML" },
							{
								fieldname: "confirm_reset",
								fieldtype: "Check",
								default: 0,
								label: __("I explicitly confirm resetting recorded in-progress execution data."),
							},
						],
						primary_action_label: __("Clear Plan"),
						primary_action(values) {
							if (!values.confirm_reset) {
								frappe.msgprint(__("Confirm resetting in-progress execution data before clearing."));
								return;
							}
							frappe.call({
								method: `${API_PREFIX}.clear_cutting_plan`,
								args: {
									cutting_job_name: frm.doc.name,
									confirmed: 1,
									reset_execution: 1,
									expected_modified: frm.doc.modified,
								},
								freeze: true,
								callback({ message: res }) {
									const finish = () => {
										dlg.hide();
										frappe.show_alert({ message: res.message, indicator: "orange" });
									};
									if (typeof frm.reload_doc === "function") {
										Promise.resolve(frm.reload_doc()).then(finish, finish);
									} else {
										finish();
									}
								},
							});
						},
					});
					dlg.fields_dict.html.$wrapper.html(
						`<div><p>${__(
							"Clear optimization plan and release this job's physical sheet reservations for re-optimization? This draft's piece assignment (Qty Assigned) is retained. To release unstarted demand back to the Sales Order, remove draft source sheets, set Qty Assigned to 0, and save."
						)}</p><ul>${cf}${rm}${rs}${kp}</ul></div>`
					);
					dlg.show();
					return;
				}
				frappe.confirm(
					`<div><p>${__(
						"Clear optimization plan and release this job's physical sheet reservations for re-optimization? This draft's piece assignment (Qty Assigned) is retained. To release unstarted demand back to the Sales Order, remove draft source sheets, set Qty Assigned to 0, and save."
					)}</p><ul>${rm}${rs}${kp}</ul></div>`,
					() => {
						frappe.call({
							method: `${API_PREFIX}.clear_cutting_plan`,
							args: { cutting_job_name: frm.doc.name, confirmed: 1, expected_modified: frm.doc.modified },
							freeze: true,
							callback({ message: res }) {
								const finish = () => {
									frappe.show_alert({ message: res.message, indicator: "orange" });
								};
								if (typeof frm.reload_doc === "function") {
									Promise.resolve(frm.reload_doc()).then(finish, finish);
								} else {
									finish();
								}
							},
						});
					}
				);
			},
		});
	}

	function openPrintWindow(frm, method, planName, previewDraft) {
		frappe.call({
			method: `${API_PREFIX}.${method}`,
			args: {
				cutting_job_name: frm.doc.name,
				plan_name: planName,
				preview_draft: previewDraft ? 1 : 0,
			},
			freeze: true,
			callback({ message }) {
				if (!message || !message.html) return;
				const win = window.open("", "_blank", "width=1100,height=800");
				if (!win) {
					frappe.msgprint(__("Allow pop-ups to open printable workshop documents."));
					return;
				}
				win.document.write(message.html);
				win.document.close();
			},
		});
	}

	function clearOptimizationButtons(frm, group) {
		const prev = frm._gf_opt_buttons || [];
		if (typeof frm.remove_custom_button === "function") {
			for (const label of prev) {
				frm.remove_custom_button(label, group);
			}
		}
		frm._gf_opt_buttons = [];
	}

	window.glass_factory.cutting_optimization = {
		openApplyPreview,
		openSourceSelector,
		openClearDialog,
		buildApplyPreviewHtml,
		buildReconciliationPayload,
		render(frm) {
			if (!frm.doc || frm.is_new() || frm.doc.docstatus !== 0) return;
			subscribeRealtime(frm);
			frappe.call({
				method: `${API_PREFIX}.get_optimization_status`,
				args: { cutting_job_name: frm.doc.name },
				callback({ message }) {
					if (!message || frm.doc.docstatus !== 0) return;
					const group = __("Optimization");
					clearOptimizationButtons(frm, group);
					const trackBtn = (label, fn) => {
						frm.add_custom_button(label, fn, group);
						frm._gf_opt_buttons.push(label);
					};
					const canManage = Boolean(message.can_manage);
					const builtinEnabled = Boolean(message.enable_builtin_optimization);
					const activeRun = message.current_run;
					const activePlan = message.active_plan;
					const appliedPlan = message.applied_plan;
					const plans = message.plans || [];

					const runInFlight = Boolean(activeRun && ["Queued", "Running"].includes(activeRun.run_status));
					if (canManage && builtinEnabled && !runInFlight) {
						trackBtn(__("Select Sources"), () => openSourceSelector(frm));
						trackBtn(
							plans.length ? __("Re-optimize") : __("Run Optimization"),
							() => runOptimization(frm)
						);
					}
					if (activeRun && ["Queued", "Running"].includes(activeRun.run_status) && canManage) {
						trackBtn(__("Cancel Run"), () => {
							frappe.call({
								method: `${API_PREFIX}.cancel_optimization_run`,
								args: { run_name: activeRun.name },
								callback() {
									frm.reload_doc();
								},
							});
						});
						startPolling(frm, activeRun.name);
					}
					if (activePlan || appliedPlan) {
						trackBtn(__("View Layout"), () => {
							frappe.route_options = { cutting_job: frm.doc.name, cutting_plan: appliedPlan || activePlan };
							frappe.set_route("query-report", "Layout Visualizer");
						});
					}
					if (plans.length >= 2) {
						trackBtn(__("Compare Plans"), () => openCompareDialog(frm, plans));
					}
					const activeObj = plans.find((p) => p.name === activePlan);
					if (canManage && activeObj && activeObj.plan_status === "Candidate" && activeObj.shop_floor_ready) {
						trackBtn(__("Approve Plan"), () => {
							if (!ensureSaved(frm, __("approving"))) return;
							frappe.call({
								method: `${API_PREFIX}.approve_cutting_plan`,
								args: { cutting_job_name: frm.doc.name, plan_name: activeObj.name, expected_modified: frm.doc.modified },
								freeze: true,
								callback({ message: res }) {
									frappe.show_alert({ message: res.message, indicator: "green" });
									frm.reload_doc();
								},
							});
						});
					}
					if (canManage && activeObj && activeObj.plan_status === "Approved") {
						trackBtn(__("Apply Plan"), () => openApplyPreview(frm, activeObj.name));
					}
					if (appliedPlan && message.plan_status === "Applied") {
						trackBtn(__("Print Cut Maps"), () => openPrintWindow(frm, "render_cut_map_pack", appliedPlan, false));
						trackBtn(__("Print Piece Labels"), () => openPrintWindow(frm, "render_piece_labels", appliedPlan, false));
					} else if (canManage && activeObj && activeObj.shop_floor_ready) {
						trackBtn(__("Preview Draft Cut Maps"), () => openPrintWindow(frm, "render_cut_map_pack", activeObj.name, true));
					}
					if (canManage && (activePlan || appliedPlan)) {
						trackBtn(__("Clear Plan"), () => openClearDialog(frm));
					}
				},
			});
		},
	};
})();

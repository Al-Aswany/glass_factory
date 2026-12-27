// Delivery Note Glass Factory Payment Controls & Order-Traced Batch Selection UX.

function gf_dn_row_payload(frm) {
	return (frm.doc.items || [])
		.filter((row) => row.item_code && row.so_detail)
		.map((row) => ({
			name: row.name,
			idx: row.idx,
			item_code: row.item_code,
			warehouse: row.warehouse,
			so_detail: row.so_detail,
			qty: row.qty,
			stock_qty: row.stock_qty || flt(row.qty) * (flt(row.conversion_factor) || 1),
			batch_no: row.batch_no,
			serial_and_batch_bundle: row.serial_and_batch_bundle,
		}));
}

function gf_dn_apply_batch_candidates(frm, candidates, { openDialog = true } = {}) {
	let autoFilled = 0;
	const ambiguous = [];
	const missing = [];

	(candidates || []).forEach((cand) => {
		if (cand.status === "single" && cand.sufficient && cand.sufficient.length === 1) {
			const row = (frm.doc.items || []).find((r) => r.name === cand.row_name || r.idx === cand.idx);
			if (row) {
				frappe.model.set_value(row.doctype, row.name, "use_serial_batch_fields", 1);
				frappe.model.set_value(row.doctype, row.name, "batch_no", cand.sufficient[0].batch_no);
				autoFilled += 1;
			}
		} else if (cand.status === "multiple") {
			ambiguous.push(cand);
		} else if (cand.status === "missing") {
			missing.push(cand);
		}
	});

	if (autoFilled > 0) {
		frm.refresh_field("items");
		frappe.show_alert({
			message: __("Auto-selected batch for {0} finished glass row(s).", [autoFilled]),
			indicator: "green",
		});
	}

	if (missing.length) {
		frappe.msgprint({
			title: __("Insufficient Glass Batch Stock"),
			indicator: "red",
			message: missing.map((m) => `<div>${frappe.utils.escape_html(m.message)}</div>`).join(""),
		});
	}

	if (ambiguous.length && openDialog) {
		const fields = ambiguous.map((cand) => ({
			fieldtype: "Select",
			fieldname: `batch_${cand.idx}`,
			label: __("Row {0}: {1} ({2} pcs in {3})", [
				cand.idx,
				cand.item_code,
				flt(cand.required_pieces, 3),
				cand.warehouse || "",
			]),
			options: cand.sufficient.map((b) => b.batch_no).join("\n"),
			reqd: 1,
		}));
		const d = new frappe.ui.Dialog({
			title: __("Select Finished Glass Batch"),
			fields,
			primary_action_label: __("Apply Batches"),
			primary_action(values) {
				ambiguous.forEach((cand) => {
					const chosen = values[`batch_${cand.idx}`];
					const row = (frm.doc.items || []).find((r) => r.name === cand.row_name || r.idx === cand.idx);
					if (row && chosen) {
						frappe.model.set_value(row.doctype, row.name, "use_serial_batch_fields", 1);
						frappe.model.set_value(row.doctype, row.name, "batch_no", chosen);
					}
				});
				frm.refresh_field("items");
				d.hide();
			},
		});
		d.show();
	}

	return { autoFilled, ambiguous, missing };
}

frappe.ui.form.on("Delivery Note", {
	refresh(frm) {
		frm.set_query("batch_no", "items", (doc, cdt, cdn) => {
			const row = locals[cdt][cdn];
			if (!row.item_code || !row.warehouse) {
				return { filters: { name: ["in", []] } };
			}
			if (row.gf_is_glass_item || row.gf_from_glass_specification) {
				return {
					query: "glass_factory.glass_factory.delivery_batch.get_delivery_glass_batch_query",
					filters: {
						item_code: row.item_code,
						warehouse: row.warehouse,
						so_detail: row.so_detail || "",
						posting_date: doc.posting_date || frappe.datetime.get_today(),
					},
				};
			}
			return {
				filters: {
					item: row.item_code,
				},
			};
		});

		if (frm.doc.docstatus === 0 && !cint(frm.doc.is_return)) {
			const hasGlass = (frm.doc.items || []).some(
				(r) => r.gf_is_glass_item || r.gf_from_glass_specification
			);
			if (hasGlass) {
				frm.add_custom_button(
					__("Select Glass Batch"),
					() => {
						frappe.call({
							method: "glass_factory.glass_factory.delivery_batch.get_delivery_note_batch_candidates",
							args: {
								items: gf_dn_row_payload(frm),
								company: frm.doc.company,
								posting_date: frm.doc.posting_date || frappe.datetime.get_today(),
							},
							callback({ message }) {
								const res = gf_dn_apply_batch_candidates(frm, message || [], { openDialog: true });
								if (!res.autoFilled && !res.ambiguous.length && !res.missing.length) {
									frappe.show_alert({
										message: __("All batched glass rows already have batches selected."),
										indicator: "blue",
									});
								}
							},
						});
					},
					__("Glass")
				);
			}
		}

		if (window.glass_factory && window.glass_factory.payment_controls) {
			window.glass_factory.payment_controls.render(frm);
		} else {
			console.error(
				"[glass_factory] Missing window.glass_factory.payment_controls; verify glass_factory.bundle.js."
			);
		}
	},

	before_submit(frm) {
		if (cint(frm.doc.is_return)) return;
		const missingBatchRows = gf_dn_row_payload(frm).filter(
			(r) => !r.batch_no && !r.serial_and_batch_bundle
		);
		if (!missingBatchRows.length) return;

		// Pause submit cleanly so the UI never stays stuck on "Submitting".
		return frappe
			.call({
				method: "glass_factory.glass_factory.delivery_batch.get_delivery_note_batch_candidates",
				args: {
					items: missingBatchRows,
					company: frm.doc.company,
					posting_date: frm.doc.posting_date || frappe.datetime.get_today(),
				},
			})
			.then(({ message }) => {
				const candidates = message || [];
				if (!candidates.length) return;
				const needsInput = candidates.some((c) => c.status === "multiple" || c.status === "missing");
				gf_dn_apply_batch_candidates(frm, candidates, { openDialog: true });
				if (needsInput) {
					frappe.validated = false;
				}
			});
	},
});

frappe.ui.form.on("Stock Entry", {
	refresh(frm) {
		const isGlassRepack =
			cint(frm.doc.gf_created_by_glass_factory) === 1 &&
			["Raw to Cut WIP", "Cut WIP to Final"].includes(frm.doc.gf_glass_stock_flow);

		if (isGlassRepack) {
			if (frm.doc.gf_glass_stock_flow === "Cut WIP to Final") {
				frm.ignore_doctypes_on_cancel_all = [
					"Serial and Batch Bundle",
					"Glass Processing Job",
					"Cutting Job",
					"Sales Order",
				];
			} else if (frm.doc.gf_glass_stock_flow === "Raw to Cut WIP") {
				frm.ignore_doctypes_on_cancel_all = [
					"Serial and Batch Bundle",
					"Cutting Job",
					"Sales Order",
				];
			}
		}

		if (frm.doc.docstatus !== 1 || !isGlassRepack) return;

		if (
			window.frappe &&
			frappe.model &&
			typeof frappe.model.can_cancel === "function" &&
			frappe.model.can_cancel("Stock Entry") &&
			window.glass_factory &&
			window.glass_factory.cutting_execution
		) {
			frm.add_custom_button(__("Cancel with Reason"), () => {
				window.glass_factory.cutting_execution.openCancelWithReasonDialog(frm);
			}, __("Actions"));
		}

		if (frm.doc.gf_glass_stock_flow !== "Raw to Cut WIP" || !frm.doc.gf_cutting_job) return;

		if (
			window.glass_factory &&
			window.glass_factory.cutting_ux &&
			typeof window.glass_factory.cutting_ux.renderStockEntryProcessingState === "function"
		) {
			window.glass_factory.cutting_ux.renderStockEntryProcessingState(frm);
			return;
		}

		// Inline server-eligibility fallback when shared bundle UX helper is absent.
		const seq = (frm._gf_se_elig_seq || 0) + 1;
		frm._gf_se_elig_seq = seq;
		frappe.call({
			method: "glass_factory.glass_factory.cutting_ux.get_processing_start_eligibility",
			args: { stock_entry_name: frm.doc.name },
			callback({ message: elig } = {}) {
				if (frm._gf_se_elig_seq !== seq || !elig || !elig.can_start_now) return;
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
			},
		});
	},
});

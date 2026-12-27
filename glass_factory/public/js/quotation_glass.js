function gf_get_quotation_sync_module() {
	const sync = window.glass_factory && window.glass_factory.sync;
	if (!sync || typeof sync.show_add_spec_to_transaction_dialog !== "function") {
		console.error(
			"[glass_factory] Missing window.glass_factory.sync. Ensure glass_factory.bundle.js is built and readable by nginx."
		);
		frappe.msgprint({
			title: __("Glass Factory Script Not Loaded"),
			indicator: "red",
			message: __(
				"Glass Factory shared scripts (glass_factory.bundle.js) are not loaded. Contact your administrator to rebuild assets and check static file permissions."
			),
		});
		return null;
	}
	return sync;
}

frappe.ui.form.on("Quotation", {
	refresh(frm) {
		if (frm.doc.docstatus !== 0) return;

		frm.add_custom_button(__("Add Glass Specification"), () => {
			const sync = gf_get_quotation_sync_module();
			if (!sync) return;
			glass_factory.sync.show_add_spec_to_transaction_dialog(frm, "Quotation");
		}, __("Glass"));

		const has_spec_rows = (frm.doc.items || []).some(
			(row) => row.gf_from_glass_specification && row.gf_glass_specification
		);
		if (has_spec_rows) {
			frm.add_custom_button(__("Open Glass Specification"), () => {
				const sync = gf_get_quotation_sync_module();
				if (!sync) return;
				glass_factory.sync.open_selected_glass_specification(frm);
			}, __("Glass"));
		}
	},
});

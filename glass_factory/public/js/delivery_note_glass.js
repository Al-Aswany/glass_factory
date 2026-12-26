// Delivery Note Glass Factory Payment Controls UX (Milestone 2C).

frappe.ui.form.on("Delivery Note", {
	refresh(frm) {
		if (glass_factory && glass_factory.payment_controls) {
			glass_factory.payment_controls.render(frm);
		}
	},
});

// Delivery Note Glass Factory Payment Controls UX (Milestone 2C).

frappe.ui.form.on("Delivery Note", {
	refresh(frm) {
		if (window.glass_factory && window.glass_factory.payment_controls) {
			window.glass_factory.payment_controls.render(frm);
		} else {
			console.error(
				"[glass_factory] Missing window.glass_factory.payment_controls; verify glass_factory.bundle.js."
			);
		}
	},
});

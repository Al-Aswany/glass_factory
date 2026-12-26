// Customer Glass Factory Payment Policy UX (Milestone 2C).

frappe.ui.form.on("Customer", {
	gf_payment_policy(frm) {
		if (frm.doc.gf_payment_policy !== "Approved Credit" && frm.doc.gf_allow_credit_delivery_exemption) {
			frm.set_value("gf_allow_credit_delivery_exemption", 0);
		}
	},
});

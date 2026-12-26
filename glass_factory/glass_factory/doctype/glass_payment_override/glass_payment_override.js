// Copyright (c) 2026, Mahmoud Hussein and contributors
// For license information, please see license.txt

const STAGE_DOCTYPES = {
	Production: ["Cutting Job"],
	Delivery: ["Delivery Note", "Sales Invoice"],
};

frappe.ui.form.on("Glass Payment Override", {
	refresh(frm) {
		const color_map = {
			"Pending Approval": "orange",
			Approved: "blue",
			Consumed: "green",
			Cancelled: "red",
			Expired: "gray",
		};
		if (frm.doc.status) {
			frm.page.set_indicator(__(frm.doc.status), color_map[frm.doc.status] || "gray");
		}

		frm.set_query("sales_order", () => ({
			filters: { docstatus: 1 },
		}));

		frm.set_query("reference_document", () => {
			const filters = { docstatus: 0 };
			if (frm.doc.reference_doctype === "Sales Invoice") {
				filters.update_stock = 1;
			}
			return { filters };
		});

		if (frm.doc.sales_order) {
			frm.add_custom_button(__("View Sales Order"), () => {
				frappe.set_route("Form", "Sales Order", frm.doc.sales_order);
			});
		}
		if (frm.doc.reference_doctype && frm.doc.reference_document) {
			frm.add_custom_button(__("View {0}", [frm.doc.reference_doctype]), () => {
				frappe.set_route("Form", frm.doc.reference_doctype, frm.doc.reference_document);
			});
		}
	},

	override_stage(frm) {
		const allowed = STAGE_DOCTYPES[frm.doc.override_stage] || [];
		if (allowed.length === 1) {
			frm.set_value("reference_doctype", allowed[0]);
		} else if (!allowed.includes(frm.doc.reference_doctype)) {
			frm.set_value("reference_doctype", allowed[0] || "");
		}
		frm.set_value("reference_document", "");
	},
});

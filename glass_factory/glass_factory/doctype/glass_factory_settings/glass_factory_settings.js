// Copyright (c) 2026, Mahmoud Hussein and contributors
// For license information, please see license.txt

const OPERATION_PRICING_BASIS = {
	Polish: "Per Edge Meter",
	Bevel: "Per Edge Meter",
	Hole: "Per Unit",
	"Special Hole": "Per Unit",
	Slot: "Per Unit",
	"Special Slot": "Per Unit",
	Temper: "Per Square Meter",
	Sandblast: "Per Square Meter",
	Laminate: "Per Square Meter",
};

function gf_update_default_sheet_area(frm) {
	const length = flt(frm.doc.default_sheet_length_mm);
	const width = flt(frm.doc.default_sheet_width_mm);
	const area = length > 0 && width > 0 ? flt((length * width) / 1000000, 6) : 0;
	if (flt(frm.doc.default_sheet_area_m2, 6) !== area) {
		frm.set_value("default_sheet_area_m2", area);
	}
}

frappe.ui.form.on("Glass Factory Settings", {
	refresh(frm) {
		gf_update_default_sheet_area(frm);

		frm.set_query("buying_price_list", "currency_price_lists", (doc, cdt, cdn) => {
			const row = locals[cdt][cdn] || {};
			const filters = { buying: 1, enabled: 1 };
			if (row.currency) {
				filters.currency = row.currency;
			}
			return { filters };
		});

		frm.set_query("selling_price_list", "currency_price_lists", (doc, cdt, cdn) => {
			const row = locals[cdt][cdn] || {};
			const filters = { selling: 1, enabled: 1 };
			if (row.currency) {
				filters.currency = row.currency;
			}
			return { filters };
		});

		frm.set_query("currency", "currency_price_lists", () => ({
			filters: { enabled: 1 },
		}));
	},

	default_sheet_length_mm(frm) {
		gf_update_default_sheet_area(frm);
	},

	default_sheet_width_mm(frm) {
		gf_update_default_sheet_area(frm);
	},
});

frappe.ui.form.on("Glass Currency Price List", {
	currency(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row) {
			return;
		}
		if (row.buying_price_list) {
			frappe.model.set_value(cdt, cdn, "buying_price_list", "");
		}
		if (row.selling_price_list) {
			frappe.model.set_value(cdt, cdn, "selling_price_list", "");
		}
	},
});

frappe.ui.form.on("Glass Operation Rate", {
	operation(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		const pricing_basis = OPERATION_PRICING_BASIS[row.operation];
		if (pricing_basis) {
			frappe.model.set_value(cdt, cdn, "pricing_basis", pricing_basis);
		}
	},
});

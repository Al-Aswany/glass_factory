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
	const lengthEmpty = frm.doc.default_sheet_length_mm === null || frm.doc.default_sheet_length_mm === undefined || frm.doc.default_sheet_length_mm === "";
	const widthEmpty = frm.doc.default_sheet_width_mm === null || frm.doc.default_sheet_width_mm === undefined || frm.doc.default_sheet_width_mm === "";
	const areaEmpty = frm.doc.default_sheet_area_m2 === null || frm.doc.default_sheet_area_m2 === undefined || frm.doc.default_sheet_area_m2 === "";
	if (lengthEmpty && widthEmpty && areaEmpty) {
		return;
	}
	const length = flt(frm.doc.default_sheet_length_mm);
	const width = flt(frm.doc.default_sheet_width_mm);
	const area = length > 0 && width > 0 ? flt((length * width) / 1000000, 6) : 0;
	if (flt(frm.doc.default_sheet_area_m2, 6) !== area) {
		frm.set_value("default_sheet_area_m2", area);
	}
}

function gf_update_payment_controls_banner(frm) {
	if (cint(frm.doc.enable_payment_controls)) {
		const prod = flt(frm.doc.minimum_production_payment_percent, 2);
		const deliv = flt(frm.doc.minimum_delivery_payment_percent, 2);
		const ovr = cint(frm.doc.allow_payment_overrides)
			? __("Overrides Enabled ({0})", [frm.doc.payment_override_role || __("Role Missing")])
			: __("Overrides Disabled");
		frm.set_intro(
			__("Payment Controls: ACTIVE — Production {0}% / Delivery {1}% ({2}).", [prod, deliv, ovr]),
			prod === 0 && deliv === 0 ? "red" : "blue"
		);
	} else {
		frm.set_intro(
			__("Payment Controls: DISABLED — No payment gating is enforced on production or delivery."),
			"orange"
		);
	}
}

frappe.ui.form.on("Glass Factory Settings", {
	refresh(frm) {
		gf_update_default_sheet_area(frm);
		gf_update_payment_controls_banner(frm);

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

		frm.set_query("payment_override_role", () => ({
			filters: { disabled: 0 },
		}));
	},

	default_sheet_length_mm(frm) {
		gf_update_default_sheet_area(frm);
	},

	default_sheet_width_mm(frm) {
		gf_update_default_sheet_area(frm);
	},

	enable_payment_controls(frm) {
		gf_update_payment_controls_banner(frm);
	},

	minimum_production_payment_percent(frm) {
		gf_update_payment_controls_banner(frm);
	},

	minimum_delivery_payment_percent(frm) {
		gf_update_payment_controls_banner(frm);
	},

	allow_payment_overrides(frm) {
		gf_update_payment_controls_banner(frm);
	},

	payment_override_role(frm) {
		gf_update_payment_controls_banner(frm);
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

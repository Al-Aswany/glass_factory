const GF_ITEM_CODE_HELP = __(
	"Glass items must follow GLS-{TYPE}-{THICKNESS}MM-{LENGTH}X{WIDTH} (example: GLS-CLEAR-8MM-3210X2250)."
);

frappe.ui.form.on("Item", {
	refresh(frm) {
		gf_toggle_glass_dimension_fields(frm);
		gf_set_allowed_glass_types_help(frm);
		gf_add_build_code_button(frm);
		gf_default_raw_sheet_sales_flag(frm);
		if (frm.doc.item_code) {
			gf_sync_glass_fields_from_code(frm, { silent: true });
		}
	},

	item_code(frm) {
		gf_sync_glass_fields_from_code(frm);
	},

	gf_glass_item_role(frm) {
		gf_toggle_glass_dimension_fields(frm);
		gf_add_build_code_button(frm);
		gf_default_raw_sheet_sales_flag(frm);
	},
});

function gf_default_raw_sheet_sales_flag(frm) {
	// Raw sheets are consumed into Cut WIP / Final glass items, not sold directly, so
	// "Allow Sales" should default to unchecked for them. Only applies the default on a
	// brand-new Item; never overrides a value the user has already saved/set explicitly.
	if (!frm.is_new() || frm.doc.gf_glass_item_role !== "Raw Sheet") {
		return;
	}
	if (frm.doc.is_sales_item) {
		frm.set_value("is_sales_item", 0);
	}
}

function gf_toggle_glass_dimension_fields(frm) {
	const is_glass = !!frm.doc.gf_glass_item_role;
	const fields = ["gf_base_glass_type", "gf_thickness_mm", "gf_length_mm", "gf_width_mm"];
	fields.forEach((fieldname) => {
		frm.toggle_display(fieldname, is_glass);
	});
}

function gf_add_build_code_button(frm) {
	const role = frm.doc.gf_glass_item_role;
	if (role && role !== "Raw Sheet") {
		return;
	}

	frm.add_custom_button(__("Build Raw Sheet Item Code"), () => {
		gf_show_build_raw_code_dialog(frm);
	}, __("Glass"));
}

function gf_sync_glass_fields_from_code(frm, opts = {}) {
	if (!frm.doc.item_code) {
		return;
	}

	frappe.call({
		method: "glass_factory.glass_factory.item_resolver.get_item_glass_meta",
		args: { item_code: frm.doc.item_code },
		async: true,
	}).then(({ message }) => {
		if (!message) return;

		frm.set_value("gf_base_glass_type", message.gf_base_glass_type || "");
		frm.set_value("gf_thickness_mm", message.gf_thickness_mm || 0);
		frm.set_value("gf_length_mm", message.gf_length_mm || 0);
		frm.set_value("gf_width_mm", message.gf_width_mm || 0);

		if (!frm.doc.gf_glass_item_role && message.gf_glass_item_role) {
			frm.set_value("gf_glass_item_role", message.gf_glass_item_role);
		}

		if (!opts.silent && frm.doc.gf_glass_item_role && !message.parsed) {
			frappe.msgprint({
				title: __("Invalid Glass Item Code"),
				indicator: "orange",
				message: GF_ITEM_CODE_HELP,
			});
		}
	});
}

function gf_set_allowed_glass_types_help(frm) {
	frappe.call({
		method: "glass_factory.glass_factory.item_resolver.get_allowed_glass_types",
	}).then(({ message }) => {
		const allowed = (message || []).join(", ");
		const description = allowed
			? `${GF_ITEM_CODE_HELP} ${__("Allowed glass types")}: ${allowed}.`
			: GF_ITEM_CODE_HELP;
		frm.set_df_property("gf_base_glass_type", "description", description);
		frm.set_df_property(
			"gf_glass_item_role",
			"description",
			__(
				"Set for glass stock items. Dimensions are auto-filled from the GLS-* item code. Use Build Raw Sheet Code to generate a raw sheet code."
			)
		);
	});
}

function gf_show_build_raw_code_dialog(frm) {
	frappe.call({
		method: "glass_factory.glass_factory.item_resolver.get_raw_sheet_dialog_defaults",
	}).then(({ message: defaults }) => {
		const types = (defaults && defaults.allowed_glass_types) || [];
		if (!types.length) {
			frappe.msgprint({
				title: __("Glass Factory Setup Required"),
				indicator: "orange",
				message: __("Configure Allowed Glass Types in Glass Factory Settings first."),
			});
			return;
		}

		// Preserve existing dimensions already present on the Item; otherwise prefill
		// centralized defaults from Glass Factory Settings when configured.
		const existing_length = gf_clean_number(frm.doc.gf_length_mm);
		const existing_width = gf_clean_number(frm.doc.gf_width_mm);
		const has_existing_dims = Boolean(existing_length && existing_width);
		const initial_length = has_existing_dims
			? existing_length
			: gf_clean_number(defaults && defaults.default_sheet_length_mm);
		const initial_width = has_existing_dims
			? existing_width
			: gf_clean_number(defaults && defaults.default_sheet_width_mm);
		const initial_area =
			initial_length && initial_width
				? flt((flt(initial_length) * flt(initial_width)) / 1000000, 6)
				: 0;

		const d = new frappe.ui.Dialog({
			title: __("Build Raw Sheet Item Code"),
			fields: [
				{
					fieldname: "help",
					fieldtype: "HTML",
					options: `<p class="text-muted small">${GF_ITEM_CODE_HELP}</p>`,
				},
				{
					fieldname: "glass_type",
					fieldtype: "Select",
					label: __("Glass Type"),
					options: types.join("\n"),
					reqd: 1,
					default: frm.doc.gf_base_glass_type || types[0],
				},
				{
					fieldname: "thickness_mm",
					fieldtype: "Float",
					label: __("Thickness (mm)"),
					precision: 2,
					reqd: 1,
					default: gf_clean_number(frm.doc.gf_thickness_mm),
				},
				{
					fieldname: "length_mm",
					fieldtype: "Float",
					label: __("Length (mm)"),
					precision: 0,
					reqd: 1,
					default: initial_length,
				},
				{
					fieldname: "width_mm",
					fieldtype: "Float",
					label: __("Width (mm)"),
					precision: 0,
					reqd: 1,
					default: initial_width,
				},
				{
					fieldname: "column_break_preview",
					fieldtype: "Column Break",
				},
				{
					fieldname: "item_code_preview",
					fieldtype: "Data",
					label: __("Item Code Preview"),
					read_only: 1,
				},
				{
					fieldname: "sheet_area_m2",
					fieldtype: "Float",
					label: __("Sheet Area (m²)"),
					precision: 6,
					read_only: 1,
					default: initial_area,
				},
			],
			primary_action_label: __("Apply to Item"),
			primary_action(values) {
				gf_apply_raw_item_code_preview(frm, d, values);
			},
		});

		let last_preview_key = "";
		const update_preview = () => {
			// Read raw field values instead of d.get_values(), which runs full mandatory-field
			// validation as a side effect while the user is still typing.
			const glass_type = d.get_value("glass_type");
			const thickness_mm = flt(d.get_value("thickness_mm"));
			const length_mm = flt(d.get_value("length_mm"));
			const width_mm = flt(d.get_value("width_mm"));

			// Compute sheet area locally without issuing redundant server requests.
			const local_area =
				length_mm > 0 && width_mm > 0 ? flt((length_mm * width_mm) / 1000000, 6) : 0;
			d.set_value("sheet_area_m2", local_area);

			if (!glass_type || thickness_mm <= 0 || length_mm <= 0 || width_mm <= 0) {
				last_preview_key = "";
				d.set_value("item_code_preview", "");
				return;
			}

			const key = `${glass_type}|${thickness_mm}|${length_mm}|${width_mm}`;
			if (key === last_preview_key) {
				return;
			}
			last_preview_key = key;

			frappe.call({
				method: "glass_factory.glass_factory.item_resolver.preview_raw_item_code",
				args: { glass_type, thickness_mm, length_mm, width_mm },
				async: true,
			}).then(({ message }) => {
				if (key !== last_preview_key) {
					return;
				}
				const valid = message && message.valid;
				d.set_value("item_code_preview", valid ? message.item_code : "");
				if (valid && message.sheet_area_m2) {
					d.set_value("sheet_area_m2", message.sheet_area_m2);
				}
			});
		};

		["glass_type", "thickness_mm", "length_mm", "width_mm"].forEach((fieldname) => {
			d.fields_dict[fieldname].$input.on("change", update_preview);
		});

		d.show();
		update_preview();
	});
}

function gf_apply_raw_item_code_preview(frm, dialog, values) {
	frappe.call({
		method: "glass_factory.glass_factory.item_resolver.preview_raw_item_code",
		args: {
			glass_type: values.glass_type,
			thickness_mm: values.thickness_mm,
			length_mm: values.length_mm,
			width_mm: values.width_mm,
		},
		freeze: true,
		freeze_message: __("Building item code..."),
	}).then(({ message }) => {
		if (!message || !message.valid || !message.item_code) {
			frappe.msgprint({
				title: __("Invalid Dimensions"),
				indicator: "orange",
				message: __("Enter glass type, thickness, length, and width greater than zero."),
			});
			return;
		}

		const apply = () => {
			gf_set_built_item_code(frm, message);
			dialog.hide();
		};

		if (frm.doc.item_code && frm.doc.item_code !== message.item_code) {
			frappe.confirm(
				__("Replace Item Code <b>{0}</b> with <b>{1}</b>?", [frm.doc.item_code, message.item_code]),
				apply
			);
			return;
		}

		apply();
	});
}

function gf_clean_number(value) {
	// Avoid showing 0 / 0.000 placeholders for dimensions that are not yet set.
	const num = flt(value);
	return num > 0 ? num : "";
}

function gf_set_built_item_code(frm, preview) {
	frm.set_value("item_code", preview.item_code);
	if (!frm.doc.item_name || frm.doc.item_name === frm.doc.item_code) {
		frm.set_value("item_name", preview.item_code);
	}
	if (!frm.doc.gf_glass_item_role) {
		frm.set_value("gf_glass_item_role", preview.glass_item_role || "Raw Sheet");
	}
	gf_default_raw_sheet_sales_flag(frm);
	if (frm.is_new() && (frm.doc.gf_glass_item_role || preview.glass_item_role) === "Raw Sheet") {
		if (!frm.doc.has_batch_no) {
			frm.set_value("has_batch_no", 1);
		}
		if (frm.doc.has_serial_no) {
			frm.set_value("has_serial_no", 0);
		}
	}
	if (!frm.doc.item_group && preview.item_group) {
		frm.set_value("item_group", preview.item_group);
	}
	if (!frm.doc.stock_uom && preview.stock_uom) {
		// stock_uom stays the sheet/stock UOM used by the app; only set it when blank
		// (e.g. brand-new Item) and never overwrite an existing value.
		frm.set_value("stock_uom", preview.stock_uom);
	}
	frm.set_value("gf_base_glass_type", preview.gf_base_glass_type || "");
	frm.set_value("gf_thickness_mm", preview.gf_thickness_mm || 0);
	frm.set_value("gf_length_mm", preview.gf_length_mm || 0);
	frm.set_value("gf_width_mm", preview.gf_width_mm || 0);

	if (frm.fields_dict.gf_sheet_area_m2) {
		frm.set_value("gf_sheet_area_m2", preview.sheet_area_m2 || 0);
	}

	gf_apply_raw_sheet_uom_conversion(frm, preview.sheet_area_m2, preview.area_uom);
}

function gf_apply_raw_sheet_uom_conversion(frm, sheet_area_m2, area_uom) {
	// Encode "1 Sheet (stock UOM) = sheet_area_m2 Square Meter". ERPNext's UOM Conversion
	// Detail.conversion_factor means "1 <uom> = conversion_factor <stock_uom>", so the
	// Square Meter row factor is the inverse of the sheet area: 1 m² = (1 / sheet_area_m2) sheets.
	// Idempotent: update the existing row if one already exists for this UOM, never
	// append a duplicate row.
	if (!flt(sheet_area_m2) || !area_uom || !frm.fields_dict.uoms) {
		return;
	}
	if ((frm.doc.stock_uom || "").trim() === area_uom) {
		// Stock UOM is already the area UOM; no conversion row is needed.
		return;
	}

	const conversion_factor = flt(1 / flt(sheet_area_m2), 6);
	const existing = (frm.doc.uoms || []).find((row) => row.uom === area_uom);
	if (existing) {
		if (flt(existing.conversion_factor) !== conversion_factor) {
			frappe.model.set_value(existing.doctype, existing.name, "conversion_factor", conversion_factor);
		}
	} else {
		const row = frm.add_child("uoms");
		frappe.model.set_value(row.doctype, row.name, "uom", area_uom);
		frappe.model.set_value(row.doctype, row.name, "conversion_factor", conversion_factor);
	}
	frm.refresh_field("uoms");
}

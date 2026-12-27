const GF_SPEC_PREVIEW_DEBOUNCE_MS = 180;

const GF_SPEC_INPUT_STRING_FIELDS = ["company", "currency", "price_list", "raw_sheet_item"];
const GF_SPEC_INPUT_FLOAT_FIELDS = ["length_mm", "width_mm", "qty", "manual_selling_rate_per_m2"];
const GF_SPEC_INPUT_INT_FIELDS = [
	"polish",
	"bevel",
	"temper",
	"sandblast",
	"laminate",
	"hole_count",
	"special_hole_count",
	"slot_count",
	"special_slot_count",
];

const GF_SPEC_PREVIEW_FIELDS = [
	"length_mm",
	"width_mm",
	"qty",
	"polish",
	"bevel",
	"temper",
	"sandblast",
	"laminate",
	"hole_count",
	"special_hole_count",
	"slot_count",
	"special_slot_count",
];

const GF_SPEC_PRICING_FIELDS = [
	"manual_selling_rate_per_m2",
	"waste_percent",
	"price_list",
	"qty",
	"polish",
	"bevel",
	"temper",
	"sandblast",
	"laminate",
	"hole_count",
	"special_hole_count",
	"slot_count",
	"special_slot_count",
	"length_mm",
	"width_mm",
];

const GF_SPEC_RAW_SHEET_FIELDS = [
	"glass_type",
	"thickness_mm",
	"raw_sheet_length_mm",
	"raw_sheet_width_mm",
	"raw_sheet_area_m2",
	"raw_sheet_rate_per_piece",
	"raw_sheet_selling_rate_per_piece",
];

// Strictly derived/calculated fields allowed to be applied from stateless preview responses.
// Mutable user input fields (dimensions, flags, counts, waste_percent, manual_selling_rate_per_m2,
// price_list, currency, status) MUST NEVER appear in this list.
const GF_SPEC_CALCULATED_PREVIEW_FIELDS = [
	...GF_SPEC_RAW_SHEET_FIELDS,
	"area_m2",
	"total_area_m2",
	"item_code_preview",
	"operation_code_preview",
	"technical_summary",
	"raw_cost_per_m2",
	"raw_selling_rate_per_m2",
	"raw_cost_per_finished_piece",
	"adjusted_material_cost_per_piece",
	"raw_selling_amount_per_finished_piece",
	"edge_meter",
	"chargeable_area_m2",
	"total_chargeable_area_m2",
	"area_processing_amount_per_piece",
	"edge_processing_amount_per_piece",
	"unit_processing_amount_per_piece",
	"processing_amount_per_piece",
	"processing_cost_per_piece",
	"calculated_amount_per_piece",
	"calculated_rate_per_m2",
	"selling_rate_per_m2",
	"price_override",
	"price_difference_per_m2",
	"rate_per_piece",
	"amount",
	"estimated_cost_per_piece",
	"gross_profit_per_piece",
	"gross_profit_per_m2",
	"gross_profit_percent",
	"total_gross_profit",
];

const GF_SPEC_STATUS_COLORS = {
	Draft: "gray",
	Priced: "orange",
	Ready: "blue",
	"Items Generated": "purple",
	Used: "green",
	Submitted: "darkgrey",
	Cancelled: "red",
};

const GF_SPEC_PRICING_REFRESHED_STATUSES = new Set(["Priced", "Ready", "Items Generated", "Used", "Submitted"]);

const GF_SPEC_PREVIEW_METHOD =
	"glass_factory.glass_factory.doctype.glass_product_specification.glass_product_specification.preview_spec_pricing";

function gf_get_spec_doc_token(frm) {
	const doc = frm && frm.doc;
	const name = doc && doc.name ? String(doc.name) : "";
	const scope = doc && doc.__islocal ? "local" : "saved";
	return `${(frm && frm.doctype) || "Glass Product Specification"}:${name}:${scope}`;
}

function gf_get_spec_preview_state(frm) {
	if (!frm.__gf_preview_state) {
		frm.__gf_preview_state = {
			seq: 0,
			timer: null,
			doc_token: gf_get_spec_doc_token(frm),
		};
	}
	return frm.__gf_preview_state;
}

function gf_invalidate_spec_preview(frm) {
	if (!frm) {
		return;
	}
	const state = gf_get_spec_preview_state(frm);
	if (state.timer !== null && state.timer !== undefined) {
		clearTimeout(state.timer);
		state.timer = null;
	}
	state.seq += 1;
	state.doc_token = gf_get_spec_doc_token(frm);
}

function gf_is_blank_value(value) {
	return value === undefined || value === null || (typeof value === "string" && value.trim() === "");
}

const GF_SPEC_LIVE_INT_FIELDS = [
	"hole_count",
	"special_hole_count",
	"slot_count",
	"special_slot_count",
];
const GF_SPEC_LIVE_FLOAT_FIELDS = [
	"length_mm",
	"width_mm",
	"qty",
	"waste_percent",
	"manual_selling_rate_per_m2",
];
const GF_SPEC_LIVE_NUMERIC_FIELDS = [...GF_SPEC_LIVE_INT_FIELDS, ...GF_SPEC_LIVE_FLOAT_FIELDS];

function gf_get_control_input_el(field) {
	if (!field) {
		return null;
	}
	if (field.input) {
		return field.input;
	}
	if (field.$input && field.$input[0]) {
		return field.$input[0];
	}
	return null;
}

function gf_is_control_focused(field) {
	if (typeof document === "undefined" || !document.activeElement || !field) {
		return false;
	}
	const el = gf_get_control_input_el(field);
	return Boolean(el && document.activeElement === el);
}

function gf_get_control_raw_input(field) {
	if (!field || field.disp_status === "Read" || field.disp_status === "None") {
		return null;
	}
	const el = gf_get_control_input_el(field);
	if (!el || el.disabled || el.readOnly) {
		return null;
	}
	if (typeof field.get_input_value === "function") {
		const v = field.get_input_value();
		return v === undefined ? null : v;
	}
	if (field.$input && typeof field.$input.val === "function") {
		const v = field.$input.val();
		return v === undefined ? null : v;
	}
	return el.value === undefined ? null : el.value;
}

function gf_strip_numeric_separators(raw) {
	return String(raw).replace(/,/g, "");
}

function gf_parse_live_numeric_input(field, fieldname, raw, options = {}) {
	const is_int = GF_SPEC_LIVE_INT_FIELDS.includes(fieldname);
	const str = raw === undefined || raw === null ? "" : String(raw).trim();
	if (str === "") {
		if (options.for_save && field && typeof field.parse === "function") {
			return { ok: true, value: field.parse(str), incomplete: false, blank: true };
		}
		return {
			ok: true,
			value: fieldname === "waste_percent" ? "" : 0,
			incomplete: false,
			blank: true,
		};
	}

	const is_incomplete = str === "-" || str === "." || str === "-." || /[.,]$/.test(str);
	if (is_incomplete && !options.for_save) {
		return { ok: false, value: str, incomplete: true, blank: false };
	}

	let parsed;
	if (field && typeof field.parse === "function") {
		parsed = field.parse(str);
	} else {
		const cleaned = gf_strip_numeric_separators(str);
		const num = parseFloat(cleaned);
		parsed = Number.isNaN(num) ? null : is_int ? cint(cleaned, null) : flt(num);
	}

	if (parsed === null || parsed === undefined || (typeof parsed === "number" && Number.isNaN(parsed))) {
		return { ok: false, value: str, incomplete: true, blank: false };
	}

	return {
		ok: true,
		value: is_int ? cint(parsed) : flt(parsed),
		incomplete: false,
		blank: false,
	};
}

function gf_capture_spec_input_snapshot(doc, frm) {
	const snapshot = {};
	if (!doc) {
		return snapshot;
	}
	GF_SPEC_INPUT_STRING_FIELDS.forEach((fieldname) => {
		snapshot[fieldname] = doc[fieldname] ? String(doc[fieldname]) : "";
	});
	GF_SPEC_INPUT_FLOAT_FIELDS.forEach((fieldname) => {
		snapshot[fieldname] = flt(doc[fieldname]);
	});
	GF_SPEC_INPUT_INT_FIELDS.forEach((fieldname) => {
		snapshot[fieldname] = cint(doc[fieldname]);
	});
	snapshot.waste_percent = gf_is_blank_value(doc.waste_percent) ? "" : flt(doc.waste_percent);

	const fields_dict = frm && frm.fields_dict;
	if (fields_dict) {
		GF_SPEC_LIVE_NUMERIC_FIELDS.forEach((fieldname) => {
			const field = fields_dict[fieldname];
			const raw = gf_get_control_raw_input(field);
			if (raw === null) {
				return;
			}
			const parsed = gf_parse_live_numeric_input(field, fieldname, raw);
			if (parsed.incomplete) {
				snapshot[fieldname] = { __incomplete: parsed.value };
			} else if (parsed.blank) {
				// Preserve explicit blank distinction for waste_percent; only override
				// untouched non-waste fields if model value differs from blank.
				if (fieldname === "waste_percent") {
					snapshot[fieldname] = "";
				} else if (gf_is_control_focused(field) || cint(doc[fieldname]) !== 0 || flt(doc[fieldname]) !== 0) {
					snapshot[fieldname] = 0;
				}
			} else {
				snapshot[fieldname] = parsed.value;
			}
		});
	}

	const rows = Array.isArray(doc.operation_pricing) ? doc.operation_pricing : [];
	snapshot.operation_pricing = rows
		.filter((row) => row && row.operation)
		.map((row) => ({
			operation: String(row.operation),
			currency: row.currency ? String(row.currency) : "",
			is_overridden: cint(row.is_overridden),
			rate: flt(row.rate),
			default_rate: flt(row.default_rate),
			source: row.source ? String(row.source) : "",
			remarks: row.remarks ? String(row.remarks) : "",
		}))
		.sort((a, b) => a.operation.localeCompare(b.operation));

	return snapshot;
}

function gf_snapshot_has_incomplete_inputs(snapshot) {
	if (!snapshot) {
		return false;
	}
	return GF_SPEC_LIVE_NUMERIC_FIELDS.some((fieldname) => {
		const val = snapshot[fieldname];
		return Boolean(val && typeof val === "object" && Object.prototype.hasOwnProperty.call(val, "__incomplete"));
	});
}

function gf_spec_snapshots_equal(a, b) {
	return JSON.stringify(a) === JSON.stringify(b);
}

function gf_is_active_spec_form(frm, expected_token) {
	if (!frm || !frm.doc || gf_spec_is_locked(frm) || frm.is_saving) {
		return false;
	}
	if (gf_get_spec_doc_token(frm) !== expected_token) {
		return false;
	}
	if (typeof cur_frm !== "undefined" && cur_frm && cur_frm !== frm) {
		return false;
	}
	return true;
}

function gf_refresh_calculated_fields_only(frm, fieldnames) {
	// NEVER call frm.refresh_fields() here: in Frappe v16 it ignores its arguments and runs
	// layout.refresh(doc), wiping unfocused/uncommitted editable inputs and calling select().
	if (!frm || !Array.isArray(fieldnames) || !fieldnames.length) {
		return [];
	}
	const refreshed = [];
	const fields_dict = frm.fields_dict || {};
	fieldnames.forEach((fieldname) => {
		const field = fields_dict[fieldname];
		if (field) {
			if (gf_is_control_focused(field)) {
				return;
			}
			if (typeof field.refresh === "function") {
				field.refresh();
				refreshed.push(fieldname);
			}
			return;
		}
		if (typeof frm.refresh_field === "function") {
			frm.refresh_field(fieldname);
			refreshed.push(fieldname);
		}
	});
	return refreshed;
}

function gf_apply_spec_preview_message(frm, message) {
	const applied_fields = [];
	GF_SPEC_CALCULATED_PREVIEW_FIELDS.forEach((fieldname) => {
		if (!Object.prototype.hasOwnProperty.call(message, fieldname)) {
			return;
		}
		if (message[fieldname] === undefined) {
			return;
		}
		frm.doc[fieldname] = message[fieldname];
		applied_fields.push(fieldname);
	});
	if (applied_fields.length) {
		gf_refresh_calculated_fields_only(frm, applied_fields);
	}
	return applied_fields;
}

function gf_flush_active_editable_inputs(frm, options = {}) {
	if (!frm || !frm.doc || gf_spec_is_locked(frm)) {
		return false;
	}
	const for_save = options.for_save !== false;
	let changed = false;
	const fields_dict = frm.fields_dict || {};

	GF_SPEC_LIVE_NUMERIC_FIELDS.forEach((fieldname) => {
		const field = fields_dict[fieldname];
		const raw = gf_get_control_raw_input(field);
		if (raw === null) {
			return;
		}
		const parsed = gf_parse_live_numeric_input(field, fieldname, raw, { for_save });
		if (!parsed.ok) {
			return;
		}
		const next_val = parsed.value;
		const current_val = frm.doc[fieldname];
		if (parsed.blank) {
			const is_focused = gf_is_control_focused(field);
			const model_is_zero_or_blank =
				current_val === undefined || current_val === null || current_val === "" || current_val === 0;
			if (!is_focused && model_is_zero_or_blank) {
				return;
			}
			if (current_val === next_val) {
				return;
			}
			frm.doc[fieldname] = next_val;
			field.value = next_val;
			field.last_value = next_val;
			changed = true;
			return;
		}

		if (current_val === next_val) {
			return;
		}
		frm.doc[fieldname] = next_val;
		field.value = next_val;
		field.last_value = next_val;
		changed = true;
	});

	// Also flush an actively focused child operation_pricing rate cell before blur/change runs.
	if (typeof document !== "undefined" && document.activeElement) {
		const active = document.activeElement;
		const fname = active.getAttribute && active.getAttribute("data-fieldname");
		if (fname === "rate" && !active.disabled && !active.readOnly) {
			const row_el = active.closest ? active.closest("[data-name]") : null;
			const cdn = row_el && row_el.getAttribute ? row_el.getAttribute("data-name") : null;
			const grid = fields_dict.operation_pricing && fields_dict.operation_pricing.grid;
			const rows = Array.isArray(frm.doc.operation_pricing) ? frm.doc.operation_pricing : [];
			const row = cdn ? rows.find((r) => r && r.name === cdn) : null;
			if (row && cint(row.is_overridden)) {
				const cell_field =
					grid &&
					grid.grid_rows_by_docname &&
					grid.grid_rows_by_docname[cdn] &&
					grid.grid_rows_by_docname[cdn].columns &&
					grid.grid_rows_by_docname[cdn].columns.rate &&
					grid.grid_rows_by_docname[cdn].columns.rate.field;
				const parsed_rate = gf_parse_live_numeric_input(cell_field, "rate", active.value, {
					for_save,
				});
				if (parsed_rate.ok && flt(row.rate) !== flt(parsed_rate.value)) {
					const next_rate = flt(parsed_rate.value);
					row.rate = next_rate;
					row.amount = flt(flt(row.quantity) * next_rate, 2);
					row.source = next_rate !== flt(row.default_rate) ? "Manual" : "Settings";
					if (cell_field) {
						cell_field.value = next_rate;
						cell_field.last_value = next_rate;
					}
					changed = true;
				}
			}
		}
	}

	if (changed) {
		// Deliberately set __unsaved directly instead of calling frm.dirty(), which triggers
		// toolbar.set_primary_action(true) -> button.dress() -> $btn.html(...) and destroys
		// the inner <span> receiving mousedown before mouseup can fire click.
		frm.doc.__unsaved = 1;
	}
	return changed;
}

function gf_bind_spec_live_input_listeners(frm) {
	if (!frm || !frm.fields_dict) {
		return;
	}
	GF_SPEC_LIVE_NUMERIC_FIELDS.forEach((fieldname) => {
		const field = frm.fields_dict[fieldname];
		const el = gf_get_control_input_el(field);
		if (!el) {
			return;
		}
		if (el.__gf_live_preview_bound && el.__gf_live_preview_frm === frm) {
			return;
		}
		const handler = () => {
			if (gf_spec_is_locked(frm) || frm.is_saving) {
				return;
			}
			gf_schedule_spec_preview(frm);
		};
		if (field.$input && typeof field.$input.off === "function" && typeof field.$input.on === "function") {
			field.$input.off("input.gf_live_preview").on("input.gf_live_preview", handler);
		} else if (typeof el.addEventListener === "function") {
			if (el.__gf_live_preview_handler && typeof el.removeEventListener === "function") {
				el.removeEventListener("input", el.__gf_live_preview_handler);
			}
			el.addEventListener("input", handler);
			el.__gf_live_preview_handler = handler;
		}
		el.__gf_live_preview_bound = true;
		el.__gf_live_preview_frm = frm;
	});
}

function gf_bind_spec_save_flush(frm) {
	if (!frm || !frm.page) {
		return;
	}
	const on_primary_down = () => {
		if (gf_spec_is_locked(frm) || frm.is_saving) {
			return;
		}
		gf_invalidate_spec_preview(frm);
		gf_flush_active_editable_inputs(frm, { for_save: true });
	};

	const page_wrapper = frm.page.wrapper;
	if (page_wrapper && typeof page_wrapper.off === "function" && typeof page_wrapper.on === "function") {
		page_wrapper
			.off("mousedown.gf_save_flush touchstart.gf_save_flush")
			.on("mousedown.gf_save_flush touchstart.gf_save_flush", ".primary-action", on_primary_down);
		return;
	}

	const btn = frm.page.btn_primary;
	if (btn && typeof btn.off === "function" && typeof btn.on === "function") {
		btn
			.off("mousedown.gf_save_flush touchstart.gf_save_flush")
			.on("mousedown.gf_save_flush touchstart.gf_save_flush", on_primary_down);
		return;
	}

	const raw_btn = btn && (btn[0] || btn);
	if (raw_btn && typeof raw_btn.addEventListener === "function") {
		if (raw_btn.__gf_save_flush_handler && typeof raw_btn.removeEventListener === "function") {
			raw_btn.removeEventListener("mousedown", raw_btn.__gf_save_flush_handler);
			raw_btn.removeEventListener("touchstart", raw_btn.__gf_save_flush_handler);
		}
		raw_btn.addEventListener("mousedown", on_primary_down);
		raw_btn.addEventListener("touchstart", on_primary_down);
		raw_btn.__gf_save_flush_handler = on_primary_down;
	}
}

function gf_bind_spec_route_invalidation(frm) {
	if (frm.__gf_route_hook_bound) {
		return;
	}
	if (typeof frappe === "undefined" || !frappe.router || typeof frappe.router.on !== "function") {
		return;
	}
	frm.__gf_route_hook_bound = true;
	frappe.router.on("change", () => {
		const route = typeof frappe.get_route === "function" ? frappe.get_route() : [];
		const on_this_doc =
			Array.isArray(route) &&
			route[0] === "Form" &&
			route[1] === frm.doctype &&
			route[2] === (frm.doc && frm.doc.name);
		if (!on_this_doc) {
			gf_invalidate_spec_preview(frm);
		}
	});
}

function gf_dispatch_spec_preview(frm, req_seq, req_token) {
	const state = gf_get_spec_preview_state(frm);
	if (req_seq !== state.seq || !gf_is_active_spec_form(frm, req_token)) {
		return;
	}
	if (!frm.doc.raw_sheet_item) {
		return;
	}

	const sent_snapshot = gf_capture_spec_input_snapshot(frm.doc, frm);
	if (gf_snapshot_has_incomplete_inputs(sent_snapshot)) {
		return;
	}
	frappe.call({
		method: GF_SPEC_PREVIEW_METHOD,
		args: {
			spec_data: JSON.stringify(sent_snapshot),
		},
		freeze: false,
		callback: (response) => {
			const message = response && response.message;
			if (!message || message.skipped) {
				return;
			}
			if (req_seq !== state.seq) {
				return;
			}
			if (!gf_is_active_spec_form(frm, req_token)) {
				return;
			}
			const current_snapshot = gf_capture_spec_input_snapshot(frm.doc, frm);
			if (!gf_spec_snapshots_equal(current_snapshot, sent_snapshot)) {
				return;
			}
			gf_apply_spec_preview_message(frm, message);
		},
	});
}

function gf_schedule_spec_preview(frm, options = {}) {
	if (!frm || !frm.doc) {
		return;
	}
	gf_invalidate_spec_preview(frm);
	if (gf_spec_is_locked(frm) || frm.is_saving || !frm.doc.raw_sheet_item) {
		return;
	}

	const state = gf_get_spec_preview_state(frm);
	const req_seq = state.seq;
	const req_token = state.doc_token;
	const debounce_ms =
		options.debounce_ms !== undefined ? options.debounce_ms : GF_SPEC_PREVIEW_DEBOUNCE_MS;

	if (options.immediate) {
		gf_dispatch_spec_preview(frm, req_seq, req_token);
		return;
	}

	state.timer = setTimeout(() => {
		state.timer = null;
		gf_dispatch_spec_preview(frm, req_seq, req_token);
	}, debounce_ms);
}

frappe.ui.form.on("Glass Product Specification", {
	onload(frm) {
		gf_invalidate_spec_preview(frm);
		gf_bind_spec_route_invalidation(frm);
		gf_bind_spec_save_flush(frm);
		if (frm.is_new() && gf_is_blank_value(frm.doc.waste_percent)) {
			const doc_token = gf_get_spec_doc_token(frm);
			frappe.call({
				method: "glass_factory.glass_factory.doctype.glass_product_specification.glass_product_specification.get_default_waste_percent",
				callback: ({ message }) => {
					if (
						frm.is_new() &&
						!gf_spec_is_locked(frm) &&
						gf_get_spec_doc_token(frm) === doc_token &&
						message !== undefined &&
						gf_is_blank_value(frm.doc.waste_percent)
					) {
						frm.set_value("waste_percent", flt(message));
					}
				},
			});
		}
	},

	refresh(frm) {
		const state = gf_get_spec_preview_state(frm);
		if (state.doc_token !== gf_get_spec_doc_token(frm)) {
			gf_invalidate_spec_preview(frm);
		}
		gf_bind_spec_route_invalidation(frm);
		gf_bind_spec_save_flush(frm);
		gf_bind_spec_live_input_listeners(frm);
		// Mandatory field filters MUST register before optional UI buttons so a missing
		// shared bundle can never break raw_sheet_item or price_list restrictions.
		gf_setup_spec_field_queries(frm);
		gf_set_spec_status_indicator(frm);
		gf_apply_spec_form_locks(frm);
		gf_setup_spec_operation_pricing_grid(frm);
		gf_setup_spec_custom_buttons(frm);
	},

	validate(frm) {
		// Synchronous flush for Ctrl+S and programmatic frm.save() before validate/before_save.
		gf_invalidate_spec_preview(frm);
		gf_flush_active_editable_inputs(frm, { for_save: true });
	},

	before_save(frm) {
		// Cancel any pending preview timer and invalidate in-flight preview responses so
		// Save always persists the exact latest user-entered values.
		gf_invalidate_spec_preview(frm);
		gf_flush_active_editable_inputs(frm, { for_save: true });
	},

	after_save(frm) {
		gf_invalidate_spec_preview(frm);
	},

	company(frm) {
		gf_setup_spec_field_queries(frm);
	},

	currency(frm) {
		if (gf_spec_is_locked(frm)) {
			return;
		}
		gf_invalidate_spec_preview(frm);
		gf_setup_spec_field_queries(frm);
		gf_handle_spec_currency_change(frm);
	},

	raw_sheet_item(frm) {
		if (gf_spec_is_locked(frm)) {
			return;
		}
		gf_pull_from_raw_sheet_item(frm);
	},
});

function gf_setup_spec_field_queries(frm) {
	frm.set_query("raw_sheet_item", () => ({
		query: "glass_factory.glass_factory.doctype.glass_product_specification.glass_product_specification.raw_sheet_item_query",
		filters: {
			company: frm.doc.company || "",
		},
	}));

	frm.set_query("price_list", () => {
		const filters = { selling: 1, enabled: 1 };
		if (frm.doc.currency) {
			filters.currency = frm.doc.currency;
		}
		return { filters };
	});
}

function gf_handle_spec_currency_change(frm) {
	if (!frm.doc.currency) {
		gf_invalidate_spec_preview(frm);
		frm.set_value("price_list", "");
		frm.set_value("manual_selling_rate_per_m2", 0);
		frm.set_value("price_override", 0);
		return;
	}

	const state = gf_get_spec_preview_state(frm);
	const req_seq = state.seq;
	const req_token = state.doc_token;
	const sent_currency = String(frm.doc.currency);

	frappe.call({
		method: "glass_factory.glass_factory.doctype.glass_product_specification.glass_product_specification.resolve_currency_pricing_context",
		args: {
			currency: sent_currency,
			company: frm.doc.company || "",
			current_price_list: frm.doc.price_list || "",
		},
		callback: ({ message }) => {
			if (!message) {
				return;
			}
			if (
				req_seq !== state.seq ||
				!gf_is_active_spec_form(frm, req_token) ||
				String(frm.doc.currency || "") !== sent_currency
			) {
				return;
			}
			const next_price_list = message.price_list || "";
			if (frm.doc.manual_selling_rate_per_m2) {
				frm.set_value("manual_selling_rate_per_m2", 0);
			}
			if (frm.doc.price_override) {
				frm.set_value("price_override", 0);
			}
			if ((frm.doc.price_list || "") !== next_price_list) {
				frm.set_value("price_list", next_price_list);
			}
			if (message.cleared_incompatible) {
				frappe.show_alert({
					message: next_price_list
						? __("Incompatible price list cleared. Selected {0} for {1}.", [
								next_price_list,
								sent_currency,
						  ])
						: __("Incompatible price list cleared. Select a selling price list in {0}.", [
								sent_currency,
						  ]),
					indicator: "orange",
				});
			}
			gf_schedule_spec_preview(frm, { immediate: true });
		},
	});
}

GF_SPEC_PRICING_FIELDS.forEach((fieldname) => {
	frappe.ui.form.on("Glass Product Specification", fieldname, (frm) => {
		if (gf_spec_is_locked(frm)) {
			return;
		}
		gf_schedule_spec_preview(frm);
	});
});

frappe.ui.form.on("Glass Spec Operation Pricing", {
	is_overridden(frm, cdt, cdn) {
		gf_sync_operation_pricing_row_rate_state(frm, cdt, cdn);
		if (!gf_spec_is_locked(frm)) {
			gf_schedule_spec_preview(frm);
		}
	},
	rate(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row) {
			return;
		}
		const qty = flt(row.quantity);
		const rate = flt(row.rate);
		const default_rate = flt(row.default_rate);
		frappe.model.set_value(cdt, cdn, "amount", flt(qty * rate, 2));
		if (cint(row.is_overridden)) {
			frappe.model.set_value(cdt, cdn, "source", rate !== default_rate ? "Manual" : "Settings");
		}
		if (!gf_spec_is_locked(frm)) {
			gf_schedule_spec_preview(frm);
		}
	},
});

function gf_spec_is_locked(frm) {
	return frm.doc.docstatus === 1;
}

function gf_spec_is_submitted(frm) {
	return frm.doc.docstatus === 1;
}

function gf_spec_pricing_is_valid(frm) {
	return flt(frm.doc.calculated_amount_per_piece) > 0 && !!frm.doc.item_code_preview;
}

function gf_spec_can_refresh_pricing(frm) {
	if (frm.is_new()) {
		return false;
	}
	if (gf_spec_is_submitted(frm) && !cint(frm.doc.allow_regeneration)) {
		return false;
	}
	return frm.doc.status !== "Cancelled";
}

function gf_spec_can_generate_items(frm) {
	if (frm.is_new() || gf_spec_is_submitted(frm)) {
		return false;
	}
	if (cint(frm.doc.items_generated) && frm.doc.generation_status !== "Regeneration Required") {
		return cint(frm.doc.allow_regeneration);
	}
	return gf_spec_pricing_is_valid(frm);
}

function gf_set_spec_status_indicator(frm) {
	const status = frm.doc.status || "Draft";
	const color = GF_SPEC_STATUS_COLORS[status] || "gray";
	frm.page.set_indicator(status, color);
}

function gf_apply_spec_form_locks(frm) {
	const locked = gf_spec_is_locked(frm);
	const pricing_locked = locked && !cint(frm.doc.allow_regeneration);

	[
		"raw_sheet_item",
		"length_mm",
		"width_mm",
		"qty",
		"polish",
		"bevel",
		"temper",
		"sandblast",
		"laminate",
		"hole_count",
		"special_hole_count",
		"slot_count",
		"special_slot_count",
		"operation_pricing",
		"manual_selling_rate_per_m2",
		"price_override",
		"raw_sheet_rate_per_piece",
		"raw_cost_per_m2",
		"raw_selling_rate_per_m2",
		"raw_cost_per_finished_piece",
		"waste_percent",
		"adjusted_material_cost_per_piece",
	].forEach((fieldname) => {
		frm.set_df_property(fieldname, "read_only", pricing_locked);
	});

	if (locked) {
		frm.set_df_property("allow_regeneration", "read_only", 1);
	}
}

function gf_setup_spec_operation_pricing_grid(frm) {
	const grid = frm.fields_dict.operation_pricing?.grid;
	if (!grid) {
		return;
	}

	const locked = gf_spec_is_locked(frm) && !cint(frm.doc.allow_regeneration);
	grid.toggle_enable("is_overridden", !locked);
	grid.toggle_enable("rate", !locked);

	(frm.doc.operation_pricing || []).forEach((row) => {
		gf_sync_operation_pricing_row_rate_state(frm, row.doctype, row.name);
	});
}

function gf_sync_operation_pricing_row_rate_state(frm, cdt, cdn) {
	const row = locals[cdt][cdn];
	if (!row) {
		return;
	}

	const grid = frm.fields_dict.operation_pricing?.grid;
	const locked = gf_spec_is_locked(frm) && !cint(frm.doc.allow_regeneration);
	const rate_editable = !locked && cint(row.is_overridden);

	if (grid) {
		grid.toggle_enable("rate", rate_editable, cdn);
	}

	if (!cint(row.is_overridden) && flt(row.rate) !== flt(row.default_rate)) {
		frappe.model.set_value(cdt, cdn, "rate", flt(row.default_rate));
		frappe.model.set_value(cdt, cdn, "source", "Settings");
		frappe.model.set_value(cdt, cdn, "amount", flt(flt(row.quantity) * flt(row.default_rate), 2));
	}
}

function gf_setup_spec_custom_buttons(frm) {
	if (gf_spec_can_refresh_pricing(frm)) {
		frm.add_custom_button(__("Refresh Pricing"), () => {
			gf_refresh_spec_pricing(frm);
		});
	}

	frm.add_custom_button(__("Refresh Preview"), () => {
		gf_refresh_spec_preview(frm, { immediate: true });
	});

	if (!frm.is_new() && gf_spec_can_refresh_pricing(frm)) {
		frm.add_custom_button(__("Refresh Operation Rates"), () => {
			gf_refresh_operation_rates(frm);
		}, __("Pricing"));

		frm.add_custom_button(__("Reset Operation Rates to Settings"), () => {
			frappe.confirm(
				__("Reset all operation rates to settings defaults? Manual overrides will be lost."),
				() => gf_reset_operation_rates(frm)
			);
		}, __("Pricing"));
	}

	if (gf_spec_can_generate_items(frm)) {
		const label =
			frm.doc.generation_status === "Regeneration Required"
				? __("Regenerate Items")
				: __("Generate Items");
		frm.add_custom_button(label, () => {
			gf_generate_spec_items(frm);
		});
	}

	if (
		!frm.is_new() &&
		cint(frm.doc.items_generated) &&
		!gf_spec_is_submitted(frm)
	) {
		frm.add_custom_button(__("Reset Generated Links"), () => {
			gf_reset_spec_generated_items(frm);
		});
	}

	const gf_sync = window.glass_factory && window.glass_factory.sync;
	if (!gf_sync || typeof gf_sync.spec_transaction_buttons_visible !== "function") {
		console.error(
			"[glass_factory] Missing window.glass_factory.sync. Ensure glass_factory.bundle.js is built and readable by nginx."
		);
		frappe.show_alert({
			message: __(
				"Glass Factory shared scripts failed to load. Contact your administrator to rebuild assets and check static file permissions."
			),
			indicator: "orange",
		});
	} else if (gf_sync.spec_transaction_buttons_visible(frm)) {
		frm.add_custom_button(__("Create Quotation"), () => {
			gf_sync.show_add_spec_from_spec_dialog(frm, "Quotation");
		}, __("Create"));

		frm.add_custom_button(__("Create Sales Order"), () => {
			gf_sync.show_add_spec_from_spec_dialog(frm, "Sales Order");
		}, __("Create"));
	}

	if (frm.doc.final_item_code || frm.doc.generated_item) {
		frm.add_custom_button(__("Open Final Item"), () => {
			const item_code = frm.doc.final_item_code || frm.doc.generated_item;
			frappe.set_route("Form", "Item", item_code);
		});
	}
}

function gf_pull_from_raw_sheet_item(frm) {
	if (!frm.doc.raw_sheet_item) {
		gf_invalidate_spec_preview(frm);
		frm.set_value("glass_type", "");
		frm.set_value("thickness_mm", 0);
		frm.set_value("raw_sheet_length_mm", 0);
		frm.set_value("raw_sheet_width_mm", 0);
		frm.set_value("raw_sheet_area_m2", 0);
		frm.set_value("raw_sheet_rate_per_piece", 0);
		frm.set_value("raw_sheet_selling_rate_per_piece", 0);
		return;
	}

	gf_schedule_spec_preview(frm, { immediate: true });
}

function gf_refresh_spec_preview(frm, options = {}) {
	if (!frm || !frm.doc || !frm.doc.raw_sheet_item) {
		return;
	}
	gf_schedule_spec_preview(frm, {
		immediate: Boolean(options.immediate),
		debounce_ms: options.debounce_ms,
	});
}

function gf_refresh_spec_pricing(frm, options = {}) {
	if (frm.is_new()) {
		return;
	}

	gf_invalidate_spec_preview(frm);

	frm.call({
		doc: frm.doc,
		method: "refresh_pricing",
		freeze: !options.silent,
		freeze_message: options.silent ? undefined : __("Refreshing pricing..."),
	}).then(({ message }) => {
		if (!message) {
			return;
		}

		if (!options.silent) {
			const currency = message.currency || frm.doc.currency || "";
			const lines = [
				__("Raw Glass Charge: {0}", [
					format_currency(message.raw_selling_amount_per_finished_piece, currency),
				]),
				__("Processing Charge: {0}", [
					format_currency(message.processing_amount_per_piece, currency),
				]),
				__("Calculated Price / Piece: {0}", [
					format_currency(message.calculated_amount_per_piece, currency),
				]),
				__("Selling Rate / m²: {0}", [
					format_currency(message.selling_rate_per_m2, currency),
				]),
				__("Final Price / Piece: {0}", [format_currency(message.rate_per_piece, currency)]),
				__("Total Price: {0}", [format_currency(message.amount, currency)]),
			];

			if (message.gross_profit_per_piece !== undefined) {
				lines.push(
					__("Profit / Piece: {0} ({1}%)", [
						format_currency(message.gross_profit_per_piece, currency),
						flt(message.gross_profit_percent, 1),
					])
				);
			}

			if (message.warnings && message.warnings.length) {
				message.warnings.forEach((w) => lines.push(`<span style="color:orange">${w}</span>`));
			}

			frappe.msgprint({
				title: __("Pricing Updated"),
				message: lines.join("<br>"),
				indicator: message.warnings && message.warnings.length ? "orange" : "green",
			});
			frm.reload_doc();
			return;
		}

		gf_apply_spec_preview_message(frm, message);
		if (Object.prototype.hasOwnProperty.call(message, "status") && message.status !== undefined) {
			frm.doc.status = message.status;
			gf_refresh_calculated_fields_only(frm, ["status"]);
		}
	});
}

function gf_refresh_operation_rates(frm) {
	if (frm.is_new()) {
		frappe.msgprint(__("Save the document first before refreshing operation rates."));
		return;
	}

	gf_invalidate_spec_preview(frm);

	frm.call({
		doc: frm.doc,
		method: "refresh_operation_rates",
		freeze: true,
		freeze_message: __("Refreshing operation rates..."),
	}).then(({ message }) => {
		if (!message) {
			return;
		}
		frappe.show_alert({
			message: __("Operation rates refreshed. Manual overrides preserved."),
			indicator: "green",
		});
		frm.reload_doc();
	});
}

function gf_reset_operation_rates(frm) {
	if (frm.is_new()) {
		return;
	}

	gf_invalidate_spec_preview(frm);

	frm.call({
		doc: frm.doc,
		method: "reset_operation_rates_to_settings",
		freeze: true,
		freeze_message: __("Resetting operation rates..."),
	}).then(() => {
		frappe.show_alert({
			message: __("Operation rates reset to settings defaults."),
			indicator: "green",
		});
		frm.reload_doc();
	});
}

function gf_generate_spec_items(frm) {
	gf_invalidate_spec_preview(frm);

	frm.call({
		doc: frm.doc,
		method: "generate_items",
		freeze: true,
		freeze_message: __("Generating Items..."),
	}).then(({ message }) => {
		if (!message) {
			return;
		}
		frappe.show_alert({
			message: __("Generated Raw {0}, Cut WIP {1}, Final {2}", [
				message.raw_item_code,
				message.cut_wip_item_code,
				message.final_item_code,
			]),
			indicator: "green",
		});
		frm.reload_doc();
	});
}

function gf_reset_spec_generated_items(frm) {
	frappe.confirm(
		__("Clear generated item links on this specification? Item records will not be deleted."),
		() => {
			gf_invalidate_spec_preview(frm);
			frm.call({
				doc: frm.doc,
				method: "reset_generated_items",
				freeze: true,
				freeze_message: __("Resetting generated links..."),
			}).then(() => {
				frappe.show_alert({
					message: __("Generated item links cleared."),
					indicator: "green",
				});
				frm.reload_doc();
			});
		}
	);
}

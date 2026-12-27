// Shared Glass Product Specification & Sales Order sync helpers (Frappe v16).
// Safe against repeated evaluation and independent of form load order.

(function (global) {
	if (typeof frappe !== "undefined" && typeof frappe.provide === "function") {
		frappe.provide("glass_factory.sync");
	}

	const root = (global.glass_factory = global.glass_factory || {});
	if (root.sync && root.sync.__initialized) {
		return;
	}

	const GF_SPEC_TRANSACTION_METHOD =
		"glass_factory.glass_factory.spec_transaction.add_spec_to_transaction";

	const GF_SYNC_HEADER_FIELDS = [
		"company",
		"quotation_to",
		"party_name",
		"customer",
		"currency",
		"selling_price_list",
		"transaction_date",
		"valid_till",
		"delivery_date",
		"set_warehouse",
		"order_type",
		"po_no",
		"terms",
		"tc_name",
	];

	function build_module(existing) {
		root.sync = existing || {};
		const sync = root.sync;

		// -------------------------------------------------------------------
		// Sales Order header -> item row propagation
		// -------------------------------------------------------------------

		sync.apply_sales_order_delivery_dates = function (frm) {
			if (frm.doc.doctype !== "Sales Order" || !frm.doc.delivery_date) return;
			(frm.doc.items || []).forEach((row) => {
				row.delivery_date = frm.doc.delivery_date;
			});
		};

		sync.apply_sales_order_warehouses = function (frm) {
			if (frm.doc.doctype !== "Sales Order" || !frm.doc.set_warehouse) return;
			(frm.doc.items || []).forEach((row) => {
				row.warehouse = frm.doc.set_warehouse;
			});
		};

		// -------------------------------------------------------------------
		// Glass Product Specification -> transaction integration
		// -------------------------------------------------------------------

		sync.get_transaction_customer = function (frm) {
			if (!frm || !frm.doc) return "";
			if (frm.doc.doctype === "Quotation") {
				return frm.doc.quotation_to === "Customer" ? frm.doc.party_name || "" : "";
			}
			return frm.doc.customer || "";
		};

		global.glass_factory.sync.spec_ready_filters = function (frm) {
			const filters = {
				docstatus: ["!=", 2],
				items_generated: 1,
				generation_status: "Generated",
				status: ["in", ["Ready", "Items Generated", "Used", "Submitted"]],
			};
			if (frm && frm.doc) {
				if (frm.doc.company) {
					filters.company = frm.doc.company;
				}
				if (frm.doc.currency) {
					filters.currency = frm.doc.currency;
				}
				const customer = sync.get_transaction_customer(frm);
				if (customer) {
					filters.customer = customer;
				}
			}
			return filters;
		};

		global.glass_factory.sync.add_spec_to_transaction = function (args) {
			return frappe.call({
				method: GF_SPEC_TRANSACTION_METHOD,
				args,
				freeze: true,
				freeze_message: __("Adding Glass Specification..."),
			});
		};

		sync.collect_target_header = function (frm) {
			const header = {};
			if (!frm || !frm.doc) return header;
			GF_SYNC_HEADER_FIELDS.forEach((field) => {
				const value = frm.doc[field];
				if (value !== undefined && value !== null && value !== "") {
					header[field] = value;
				}
			});
			return header;
		};

		sync.collect_existing_ordinary_items = function (frm) {
			if (!frm || !frm.doc) return [];
			return (frm.doc.items || [])
				.filter((row) => row && row.item_code)
				.map((row) => ({
					item_code: row.item_code,
					item_name: row.item_name,
					description: row.description,
					qty: row.qty,
					uom: row.uom,
					stock_uom: row.stock_uom,
					conversion_factor: row.conversion_factor,
					rate: row.rate,
					price_list_rate: row.price_list_rate,
					discount_percentage: row.discount_percentage,
					discount_amount: row.discount_amount,
					warehouse: row.warehouse,
					delivery_date: row.delivery_date,
					is_free_item: row.is_free_item,
					gf_is_glass_item: row.gf_is_glass_item,
					gf_from_glass_specification: row.gf_from_glass_specification,
					gf_glass_specification: row.gf_glass_specification,
				}));
		};

		sync.show_add_spec_from_spec_dialog = function (frm, target_doctype) {
			const d = new frappe.ui.Dialog({
				title: __("Add to {0}", [target_doctype]),
				fields: [
					{
						fieldname: "create_new",
						fieldtype: "Check",
						label: __("Create New"),
						default: 1,
					},
					{
						fieldname: "target_name",
						fieldtype: "Link",
						options: target_doctype,
						label: target_doctype,
						depends_on: "eval:!doc.create_new",
						get_query: () => {
							const filters = { docstatus: 0 };
							if (frm.doc.company) {
								filters.company = frm.doc.company;
							}
							if (frm.doc.currency) {
								filters.currency = frm.doc.currency;
							}
							if (frm.doc.customer) {
								if (target_doctype === "Quotation") {
									filters.quotation_to = "Customer";
									filters.party_name = frm.doc.customer;
								} else {
									filters.customer = frm.doc.customer;
								}
							}
							return { filters };
						},
					},
				],
				primary_action_label: __("Add"),
				primary_action(values) {
					if (!values.create_new && !values.target_name) {
						frappe.msgprint(__("Select an existing draft {0} or keep Create New checked.", [target_doctype]));
						return;
					}
					const payload = {
						spec_name: frm.doc.name,
						target_doctype,
						target_name: values.create_new ? null : values.target_name,
					};
					glass_factory.sync._submit_spec_to_transaction(payload, d, target_doctype);
				},
			});
			d.show();
		};

		sync.show_add_spec_to_transaction_dialog = function (frm, target_doctype) {
			const is_new = typeof frm.is_new === "function" ? frm.is_new() : !frm.doc || !frm.doc.name;
			const d = new frappe.ui.Dialog({
				title: __("Add Glass Specification"),
				fields: [
					{
						fieldname: "spec_name",
						fieldtype: "Link",
						options: "Glass Product Specification",
						label: __("Glass Product Specification"),
						reqd: 1,
						get_query: () => ({ filters: glass_factory.sync.spec_ready_filters(frm) }),
					},
				],
				primary_action_label: __("Add"),
				primary_action(values) {
					if (!values.spec_name) {
						frappe.msgprint(__("Please select a Glass Product Specification."));
						return;
					}
					const payload = {
						spec_name: values.spec_name,
						target_doctype,
						target_name: is_new ? null : frm.doc.name,
					};
					if (is_new) {
						payload.target_header = JSON.stringify(sync.collect_target_header(frm));
						const existing_items = sync.collect_existing_ordinary_items(frm);
						if (existing_items.length) {
							payload.existing_items = JSON.stringify(existing_items);
						}
						glass_factory.sync._submit_spec_to_transaction(payload, d, target_doctype, {
							reload: false,
							alert_message: __("Glass Specification added."),
						});
						return;
					}
					glass_factory.sync._submit_spec_to_transaction(payload, d, target_doctype, {
						reload: true,
						frm,
					});
				},
			});
			d.show();
		};

		sync._submit_spec_to_transaction = function (
			payload,
			dialog,
			target_doctype,
			opts = {}
		) {
			glass_factory.sync
				.add_spec_to_transaction(payload)
				.then(({ message }) => {
					dialog.hide();
					if (opts.reload && opts.frm) {
						opts.frm.reload_doc().then(() => {
							frappe.show_alert({
								message: __("Glass Specification added."),
								indicator: "green",
							});
						});
						return;
					}
					if (opts.alert_message) {
						frappe.show_alert({
							message: opts.alert_message,
							indicator: "green",
						});
					}
					frappe.set_route("Form", message.doctype, message.name);
				})
				.catch((error) => {
					const text = [error?.message, error?.exc_type, error?.exc].filter(Boolean).join(" ");
					if (!/already exists in this transaction/i.test(text)) {
						return;
					}
					frappe.confirm(
						__(
							"This Glass Product Specification already exists in this transaction. Update the existing row?"
						),
						() => {
							glass_factory.sync
								.add_spec_to_transaction({ ...payload, update_existing: 1 })
								.then(({ message }) => {
									dialog.hide();
									if (opts.reload && opts.frm) {
										opts.frm.reload_doc();
										return;
									}
									frappe.set_route("Form", message.doctype, message.name);
								});
						}
					);
				});
		};

		sync.open_selected_glass_specification = function (frm) {
			const grid = frm.fields_dict.items?.grid;
			const selected = grid?.get_selected()?.length
				? grid.get_selected()
				: (frm.doc.items || []).filter(
						(row) => row.gf_from_glass_specification && row.gf_glass_specification
				  );
			if (!selected.length) {
				frappe.msgprint(__("Select an item row linked to a Glass Product Specification."));
				return;
			}
			const row = selected[0];
			if (!row.gf_glass_specification) {
				frappe.msgprint(__("This item row is not linked to a Glass Product Specification."));
				return;
			}
			frappe.set_route("Form", "Glass Product Specification", row.gf_glass_specification);
		};

		sync.spec_transaction_buttons_visible = function (frm) {
			return (
				!frm.is_new() &&
				cint(frm.doc.items_generated) &&
				frm.doc.generation_status === "Generated" &&
				flt(frm.doc.rate_per_piece) > 0
			);
		};

		sync.__initialized = true;
		return sync;
	}

	if (typeof root.register_module === "function") {
		root.register_module("sync", build_module);
	} else {
		root.sync = build_module(root.sync);
	}
})(typeof window !== "undefined" ? window : globalThis);

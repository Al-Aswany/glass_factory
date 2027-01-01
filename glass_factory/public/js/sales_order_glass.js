function gf_get_so_sync_module() {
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

frappe.ui.form.on("Sales Order", {
	refresh(frm) {
		if (frm.doc.docstatus === 0) {
			frm.add_custom_button(__("Add Glass Specification"), () => {
				const sync = gf_get_so_sync_module();
				if (!sync) return;
				glass_factory.sync.show_add_spec_to_transaction_dialog(frm, "Sales Order");
			}, __("Glass"));

			const has_spec_rows = (frm.doc.items || []).some(
				(row) => row.gf_from_glass_specification && row.gf_glass_specification
			);
			if (has_spec_rows) {
				frm.add_custom_button(__("Open Glass Specification"), () => {
					const sync = gf_get_so_sync_module();
					if (!sync) return;
					glass_factory.sync.open_selected_glass_specification(frm);
				}, __("Glass"));
			}
		}

		if (frm.doc.docstatus === 1) {
			if (frappe.model.can_create("Cutting Job") && gf_so_has_glass_items(frm)) {
				frm.add_custom_button(
					__("Cutting Job"),
					() => {
						frappe.model.open_mapped_doc({
							method: "glass_factory.glass_factory.doctype.cutting_job.cutting_job.make_cutting_job",
							frm,
						});
					},
					__("Create")
				);
			}
		}

		if (window.glass_factory && window.glass_factory.payment_controls) {
			window.glass_factory.payment_controls.render(frm);
		} else {
			console.error(
				"[glass_factory] Missing window.glass_factory.payment_controls; verify glass_factory.bundle.js."
			);
		}

		gf_render_so_glass_hint(frm);
		if (frm.$wrapper && typeof frm.$wrapper.off === "function" && typeof frm.$wrapper.on === "function") {
			frm.$wrapper.off("grid-row-render.gf_so_hint").on("grid-row-render.gf_so_hint", () => {
				gf_render_so_glass_hint(frm);
			});
		}
	},

	set_warehouse(frm) {
		const sync = window.glass_factory && window.glass_factory.sync;
		if (!sync) {
			console.error(
				"[glass_factory] Missing window.glass_factory.sync; verify glass_factory.bundle.js."
			);
			return;
		}
		sync.apply_sales_order_warehouses(frm);
		frm.refresh_field("items");
	},

	delivery_date(frm) {
		const sync = window.glass_factory && window.glass_factory.sync;
		if (!sync) {
			console.error(
				"[glass_factory] Missing window.glass_factory.sync; verify glass_factory.bundle.js."
			);
			return;
		}
		sync.apply_sales_order_delivery_dates(frm);
		frm.refresh_field("items");
	},
});

frappe.ui.form.on("Sales Order Item", {
	qty(frm) {
		gf_render_so_glass_hint(frm);
	},
	uom(frm) {
		gf_render_so_glass_hint(frm);
	},
	item_code(frm) {
		gf_render_so_glass_hint(frm);
	},
	items_add(frm) {
		gf_render_so_glass_hint(frm);
	},
	items_remove(frm) {
		gf_render_so_glass_hint(frm);
	},
});

function gf_render_so_glass_hint(frm) {
	if (
		window.glass_factory &&
		window.glass_factory.cutting_ux &&
		typeof window.glass_factory.cutting_ux.renderSalesOrderGlassHint === "function"
	) {
		window.glass_factory.cutting_ux.renderSalesOrderGlassHint(frm);
	}
}

function gf_so_has_glass_items(frm) {
	return (frm.doc.items || []).some(
		(row) => row.gf_is_glass_item || row.gf_from_glass_specification
	);
}

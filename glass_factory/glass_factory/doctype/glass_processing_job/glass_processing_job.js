frappe.ui.form.on("Glass Processing Job", {
	setup(frm) {
		frm.ignore_doctypes_on_cancel_all = [
			"Serial and Batch Bundle",
			"Cutting Job",
			"Sales Order",
			"Stock Entry",
		];
	},

	refresh(frm) {
		frm.ignore_doctypes_on_cancel_all = [
			"Serial and Batch Bundle",
			"Cutting Job",
			"Sales Order",
			"Stock Entry",
		];
		const displayStatus = frm.doc.docstatus === 2 ? "Cancelled" : frm.doc.status;
		const color_map = {
			"Draft": "gray",
			"Ready for Processing": "blue",
			"Processing In Progress": "orange",
			"Final Stock Posted": "green",
			"Completed": "green",
			"Cancelled": "red",
		};
		frm.page.set_indicator(displayStatus, color_map[displayStatus] || "gray");
		if (
			window.glass_factory &&
			window.glass_factory.processing_ux &&
			typeof window.glass_factory.processing_ux.render === "function"
		) {
			window.glass_factory.processing_ux.render(frm);
		}
		frm.trigger("add_spec_buttons");
		frm.trigger("add_dynamic_actions");
		frm.trigger("add_cancel_and_legacy_actions");
	},

	add_cancel_and_legacy_actions(frm) {
		if (
			frm.doc.docstatus === 1 &&
			window.frappe &&
			frappe.model &&
			typeof frappe.model.can_cancel === "function" &&
			frappe.model.can_cancel("Glass Processing Job") &&
			window.glass_factory &&
			window.glass_factory.cutting_execution
		) {
			frm.add_custom_button(__("Cancel with Reason"), () => {
				window.glass_factory.cutting_execution.openCancelWithReasonDialog(frm);
			}, __("Actions"));
		}

		const isEmptyLegacyDraft =
			!frm.is_new() &&
			frm.doc.docstatus === 0 &&
			Boolean(frm.doc.cutting_job) &&
			!(frm.doc.inputs || []).length &&
			!(frm.doc.outputs || []).length &&
			!(frm.doc.operations || []).length &&
			!frm.doc.linked_stock_entry;

		if (isEmptyLegacyDraft) {
			frm.set_intro(
				__(
					"Empty legacy draft linked to Cutting Job {0}. It holds no Cut WIP allocation and does not block cancellation of Repack #1 or the Cutting Job. Use Resolve Empty Legacy Draft to unlink or delete it.",
					[frm.doc.cutting_job]
				),
				"orange"
			);
			frm.add_custom_button(__("Resolve Empty Legacy Draft"), () => {
				const dlg = new frappe.ui.Dialog({
					title: __("Resolve Empty Legacy Draft — {0}", [frm.doc.name]),
					fields: [
						{
							fieldname: "action",
							fieldtype: "Select",
							label: __("Resolution Action"),
							options: "unlink\ndelete",
							default: "unlink",
							reqd: 1,
						},
						{
							fieldname: "reason",
							fieldtype: "Small Text",
							label: __("Reason"),
						},
					],
					primary_action_label: __("Resolve"),
					primary_action(values) {
						frappe.call({
							method: "glass_factory.glass_factory.doctype.glass_processing_job.glass_processing_job.resolve_empty_legacy_processing_draft",
							args: {
								processing_job_name: frm.doc.name,
								action: values.action,
								reason: values.reason || "",
							},
							freeze: true,
							callback({ message }) {
								dlg.hide();
								frappe.show_alert({ message: (message && message.message) || __("Resolved."), indicator: "green" });
								if (values.action === "delete") {
									frappe.set_route("List", "Glass Processing Job");
								} else {
									frm.reload_doc();
								}
							},
						});
					},
				});
				dlg.show();
			}, __("Actions"));
		}
	},

	add_spec_buttons(frm) {
		const specs = [...new Set(
			(frm.doc.inputs || [])
				.map((row) => row.glass_specification)
				.filter(Boolean)
		)];
		specs.forEach((spec_name) => {
			frm.add_custom_button(__("Open Glass Specification"), () => {
				frappe.set_route("Form", "Glass Product Specification", spec_name);
			}, __("Specification"));
		});
	},

	add_dynamic_actions(frm) {
		if (frm.doc.docstatus !== 1) return;

		if (
			window.glass_factory &&
			window.glass_factory.processing_ux &&
			typeof window.glass_factory.processing_ux.openProcessingOutputReviewDialog === "function"
		) {
			frm.add_custom_button(__("Review Finished Goods Output"), () => {
				window.glass_factory.processing_ux.openProcessingOutputReviewDialog(frm);
			}, __("Actions"));
		}

		frm.call("get_valid_actions").then(({ message }) => {
			(message || []).forEach((action) => {
				if (
					(action.action === "create_final_stock_movement" || action.action === "submit_final_stock_movement") &&
					window.glass_factory &&
					window.glass_factory.processing_ux &&
					typeof window.glass_factory.processing_ux.openProcessingOutputReviewDialog === "function"
				) {
					frm.add_custom_button(__(action.label), () => {
						window.glass_factory.processing_ux.openProcessingOutputReviewDialog(frm);
					}, __("Actions"));
					return;
				}
				frm.add_custom_button(__(action.label), () => {
					frm.call("run_action", { action: action.action }).then(({ message: result }) => {
						if (result?.stock_entry) {
							frappe.set_route("Form", "Stock Entry", result.stock_entry);
						} else {
							frm.reload_doc();
						}
					});
				}, __("Actions"));
			});
		});
	},
});

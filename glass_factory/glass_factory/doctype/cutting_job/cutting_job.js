frappe.ui.form.on("Cutting Job", {
	setup(frm) {
		frm.ignore_doctypes_on_cancel_all = [
			"Serial and Batch Bundle",
			"Sales Order",
			"Glass Payment Override",
			"Stock Entry",
			"Glass Processing Job",
		];
	},

	refresh(frm) {
		frm.ignore_doctypes_on_cancel_all = [
			"Serial and Batch Bundle",
			"Sales Order",
			"Glass Payment Override",
			"Stock Entry",
			"Glass Processing Job",
		];
		frm.trigger("set_status_indicator");
		frm.trigger("set_source_sheet_queries");
		frm.trigger("add_custom_buttons");
		if (window.glass_factory && window.glass_factory.payment_controls) {
			window.glass_factory.payment_controls.render(frm);
		} else {
			console.error(
				"[glass_factory] Missing window.glass_factory.payment_controls; verify glass_factory.bundle.js."
			);
		}
		if (window.glass_factory && window.glass_factory.cutting_optimization) {
			window.glass_factory.cutting_optimization.render(frm);
		}
		if (window.glass_factory && window.glass_factory.cutting_execution) {
			window.glass_factory.cutting_execution.render(frm);
		}
		if (window.glass_factory && window.glass_factory.cutting_ux) {
			window.glass_factory.cutting_ux.render(frm);
		}
	},

	before_save(frm) {
		if (window.glass_factory && window.glass_factory.cutting_execution) {
			window.glass_factory.cutting_execution.flushOpenExecutionInputs(frm);
		}
	},

	validate(frm) {
		if (window.glass_factory && window.glass_factory.cutting_execution) {
			window.glass_factory.cutting_execution.validateExecutionReasonsBeforeSave(frm);
		}
	},

	set_source_sheet_queries(frm) {
		frm.set_query("sales_order", "sales_orders", (doc) => {
			const filters = { docstatus: 1 };
			if (doc.company) {
				filters.company = doc.company;
			}
			return { filters };
		});

		frm.set_query("item_code", "source_sheets", () => ({
			filters: {
				gf_glass_item_role: ["in", ["Raw Sheet", "Remnant"]],
				has_batch_no: 1,
				disabled: 0,
			},
		}));

		frm.set_query("batch_no", "source_sheets", (doc, cdt, cdn) => {
			const row = locals[cdt][cdn];
			if (!row.item_code || !row.warehouse) {
				return { filters: { name: ["in", []] } };
			}
			return {
				query: "glass_factory.glass_factory.batch_utils.get_source_sheet_batch_no",
				filters: {
					item_code: row.item_code,
					warehouse: row.warehouse,
					source_role: row.source_role,
					posting_date: frappe.datetime.get_today(),
				},
			};
		});
	},

	set_status_indicator(frm) {
		const displayStatus = frm.doc.docstatus === 2 ? "Cancelled" : frm.doc.status;
		const color_map = {
			"Draft": "gray",
			"Planned": "blue",
			"Ready for Cutting": "orange",
			"Cutting In Progress": "orange",
			"Cut Stock Posted": "green",
			"Processing Started": "green",
			"Completed": "green",
			"Cancelled": "red",
		};
		frm.page.set_indicator(displayStatus, color_map[displayStatus] || "gray");
	},

	add_custom_buttons(frm) {
		if (frm.doc.name && !frm.is_new()) {
			frm.add_custom_button(__("View Layout"), () => {
				frappe.route_options = { cutting_job: frm.doc.name };
				frappe.set_route("query-report", "Layout Visualizer");
			}, __("Layout"));
		}

		if (frm.doc.docstatus === 0) {
			frm.add_custom_button(__("Fetch Glass Pieces"), () => {
				gf_fetch_cutting_job_pieces(frm);
			}, __("Actions"));
			return;
		}

		if (frm.doc.docstatus !== 1) return;

		if (
			window.frappe &&
			frappe.model &&
			typeof frappe.model.can_cancel === "function" &&
			frappe.model.can_cancel("Cutting Job") &&
			window.glass_factory &&
			window.glass_factory.cutting_execution
		) {
			frm.add_custom_button(__("Cancel with Reason"), () => {
				window.glass_factory.cutting_execution.openCancelWithReasonDialog(frm);
			}, __("Actions"));
		}

		const specNames = [...new Set(
			(frm.doc.pieces || [])
				.filter((row) => row.from_glass_specification && row.glass_specification)
				.map((row) => row.glass_specification)
		)];
		if (specNames.length === 1) {
			frm.add_custom_button(__("Open Glass Specification"), () => {
				frappe.set_route("Form", "Glass Product Specification", specNames[0]);
			});
		}

		frappe.db.get_single_value("Glass Factory Settings", "enable_cop").then((enabled) => {
			if (!enabled || frm.doc.docstatus !== 1) return;
			frm.add_custom_button(__("Export Optimization Job"), () => {
				frappe.call({
					method: "glass_factory.glass_factory.glass_optimizer.export_optimization_job",
					args: { cutting_job_name: frm.doc.name },
					freeze: true,
					freeze_message: __("Exporting optimization job..."),
					callback({ message }) {
						frappe.show_alert({ message: message.message, indicator: "green" });
						if (message.file_url) {
							window.open(message.file_url);
						}
						frm.reload_doc();
					},
				});
			}, __("Glass Optimizer"));
			frm.add_custom_button(__("Import Optimization Result"), () => {
				const input = document.createElement("input");
				input.type = "file";
				input.accept = ".json,application/json";
				input.addEventListener("change", () => {
					const file = input.files[0];
					if (!file) return;
					const reader = new FileReader();
					reader.addEventListener("load", () => {
						frappe.call({
							method: "glass_factory.glass_factory.glass_optimizer.import_optimization_result",
							args: {
								cutting_job_name: frm.doc.name,
								json_text: reader.result,
							},
							freeze: true,
							freeze_message: __("Importing optimization result..."),
							callback() {
								frappe.show_alert({
									message: __("Optimization result imported successfully."),
									indicator: "green",
								});
								frm.reload_doc();
							},
							error(err) {
								const detail =
									(err.responseJSON && err.responseJSON.exc_type
										? err.responseJSON.exception || err.responseJSON.exc_type
										: null) ||
									__("Could not import optimization result.");
								frappe.msgprint({
									title: __("Import Failed"),
									message: detail,
									indicator: "red",
								});
								frm.reload_doc();
							},
						});
					});
					reader.readAsText(file);
				});
				input.click();
			}, __("Glass Optimizer"));
			frm.add_custom_button(__("Generate COP Files"), () => {
				frm.call("generate_cop_files").then(() => frm.reload_doc());
			}, __("COP"));
			frm.add_custom_button(__("Process COP Result"), () => {
				frm.call("process_result").then(() => frm.reload_doc());
			}, __("COP"));
		});

		if (!frm.doc.pieces || !frm.doc.pieces.length) {
			frm.add_custom_button(__("Pull Sales Orders"), () => {
				frm.call("pull_from_sales_orders").then(() => frm.reload_doc());
			}, __("Actions"));
			return;
		}

		if (window.glass_factory && window.glass_factory.cutting_ux) {
			frm.add_custom_button(__("Review Cutting Output"), () => {
				window.glass_factory.cutting_ux.openCuttingOutputReviewDialog(frm);
			}, __("Actions"));
		}

		if (!frm.doc.linked_stock_entry) {
			frm.add_custom_button(__("Create Cutting Stock Movement"), () => {
				frm.call("create_repack_stock_entry").then(() => frm.reload_doc());
			}, __("Actions"));
			return;
		}

		if (frm.doc.linked_stock_entry && frm.doc.status !== "Cut Stock Posted" && frm.doc.status !== "Processing Started") {
			frm.add_custom_button(__("Submit Cutting Stock Movement"), () => {
				frm.call("submit_repack_stock_entry").then(() => frm.reload_doc());
			}, __("Actions"));
			frappe.db.get_value("Stock Entry", frm.doc.linked_stock_entry, "docstatus", (row) => {
				if (cint(row && row.docstatus) !== 2 || frm.doc.docstatus !== 1) {
					return;
				}
				frm.add_custom_button(__("Recover Cancelled Movement"), () => {
					frm.call("recover_cancelled_stock_movement").then(() => frm.reload_doc());
				}, __("Actions"));
			});
			return;
		}

		if (frm.doc.status === "Cut Stock Posted" || frm.doc.status === "Processing Started") {
			const seq = (frm._gf_cj_elig_seq || 0) + 1;
			frm._gf_cj_elig_seq = seq;
			frappe.call({
				method: "glass_factory.glass_factory.cutting_ux.get_processing_start_eligibility",
				args: { cutting_job_name: frm.doc.name },
				callback({ message: elig } = {}) {
					if (frm._gf_cj_elig_seq !== seq || frm.doc.docstatus !== 1) return;
					if (!elig || !elig.can_start_now) return;
					frm.add_custom_button(__("Start Processing"), () => {
						frm.call("start_processing").then(({ message }) => {
							const route = message?.doctype && message?.name
								? [message.doctype, message.name]
								: message?.processing_job
									? ["Glass Processing Job", message.processing_job]
									: null;
							if (route) {
								frappe.set_route("Form", route[0], route[1]);
							} else {
								frm.reload_doc();
							}
						});
					}, __("Actions"));
				},
			});
		}
	},
});

frappe.ui.form.on("Cutting Job Sales Order", {
	sales_order(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row.sales_order) return;
		frappe.db.get_value("Sales Order", row.sales_order, ["customer", "delivery_date"]).then(({ message }) => {
			if (!message) return;
			frappe.model.set_value(cdt, cdn, "customer", message.customer);
			frappe.model.set_value(cdt, cdn, "delivery_date", message.delivery_date);
		});
	},
});

frappe.ui.form.on("Cutting Job Piece", {
	form_render(frm, cdt, cdn) {
		if (window.glass_factory && window.glass_factory.cutting_execution) {
			window.glass_factory.cutting_execution.bindGridRowTextSync(frm, "pieces", cdt, cdn);
		}
	},
	qty_cut(frm, cdt, cdn) {
		if (window.glass_factory && window.glass_factory.cutting_execution) {
			window.glass_factory.cutting_execution.refreshLocalExecutionTotals(frm, cdt, cdn);
		}
	},
	qty_broken(frm, cdt, cdn) {
		if (window.glass_factory && window.glass_factory.cutting_execution) {
			window.glass_factory.cutting_execution.refreshLocalExecutionTotals(frm, cdt, cdn);
		}
	},
});

frappe.ui.form.on("Cutting Job Actual Remnant", {
	form_render(frm, cdt, cdn) {
		if (window.glass_factory && window.glass_factory.cutting_execution) {
			window.glass_factory.cutting_execution.bindGridRowTextSync(frm, "actual_remnants", cdt, cdn);
		}
	},
	recovery_status(frm, cdt, cdn) {
		if (window.glass_factory && window.glass_factory.cutting_execution) {
			window.glass_factory.cutting_execution.flushOpenExecutionInputs(frm);
		}
		const row = locals[cdt][cdn];
		if (row.recovery_status === "Damaged / Lost") {
			frappe.model.set_value(cdt, cdn, "length_mm", 0);
			frappe.model.set_value(cdt, cdn, "width_mm", 0);
			frappe.model.set_value(cdt, cdn, "qty", 0);
			frappe.model.set_value(cdt, cdn, "area_m2", 0);
			frappe.model.set_value(cdt, cdn, "lost_area_m2", flt(row.planned_area_m2, 6));
		} else if (row.recovery_status === "Recovered" && flt(row.planned_length_mm) > 0) {
			frappe.model.set_value(cdt, cdn, "length_mm", row.planned_length_mm);
			frappe.model.set_value(cdt, cdn, "width_mm", row.planned_width_mm);
			frappe.model.set_value(cdt, cdn, "qty", row.planned_qty || 1);
			frappe.model.set_value(cdt, cdn, "area_m2", flt(row.planned_area_m2, 6));
			frappe.model.set_value(cdt, cdn, "lost_area_m2", 0);
		}
		if (window.glass_factory && window.glass_factory.cutting_execution) {
			window.glass_factory.cutting_execution.syncRowDynamicMandatory(frm, "actual_remnants", cdt, cdn);
		}
		if (window.glass_factory && window.glass_factory.cutting_ux) {
			window.glass_factory.cutting_ux.invalidateFormAreaSummary(frm);
		}
	},
	length_mm(frm, cdt, cdn) {
		gf_update_actual_remnant_area(frm, cdt, cdn);
	},
	width_mm(frm, cdt, cdn) {
		gf_update_actual_remnant_area(frm, cdt, cdn);
	},
	qty(frm, cdt, cdn) {
		gf_update_actual_remnant_area(frm, cdt, cdn);
	},
});

frappe.ui.form.on("Cutting Job Piece Execution Allocation", {
	form_render(frm, cdt, cdn) {
		if (window.glass_factory && window.glass_factory.cutting_execution) {
			window.glass_factory.cutting_execution.bindGridRowTextSync(frm, "piece_sheet_allocations", cdt, cdn);
		}
	},
	qty_broken(frm, cdt, cdn) {
		if (window.glass_factory && window.glass_factory.cutting_execution) {
			window.glass_factory.cutting_execution.flushOpenExecutionInputs(frm);
			window.glass_factory.cutting_execution.syncRowDynamicMandatory(frm, "piece_sheet_allocations", cdt, cdn);
		}
		if (window.glass_factory && window.glass_factory.cutting_ux) {
			window.glass_factory.cutting_ux.invalidateFormAreaSummary(frm);
		}
	},
	qty_cut(frm) {
		if (window.glass_factory && window.glass_factory.cutting_ux) {
			window.glass_factory.cutting_ux.invalidateFormAreaSummary(frm);
		}
	},
});

function gf_update_actual_remnant_area(frm, cdt, cdn) {
	if (window.glass_factory && window.glass_factory.cutting_execution) {
		window.glass_factory.cutting_execution.flushOpenExecutionInputs(frm);
	}
	const row = locals[cdt][cdn];
	if (row.recovery_status === "Damaged / Lost") return;
	const area = (flt(row.length_mm) * flt(row.width_mm) / 1000000) * flt(row.qty || 0);
	frappe.model.set_value(cdt, cdn, "area_m2", flt(area, 6));
	const planned = flt(row.planned_area_m2, 6);
	frappe.model.set_value(cdt, cdn, "area_diff_m2", flt(area - planned, 6));
	frappe.model.set_value(cdt, cdn, "lost_area_m2", Math.max(0, flt(planned - area, 6)));
	if (window.glass_factory && window.glass_factory.cutting_execution) {
		window.glass_factory.cutting_execution.syncRowDynamicMandatory(frm, "actual_remnants", cdt, cdn);
	}
	if (window.glass_factory && window.glass_factory.cutting_ux) {
		window.glass_factory.cutting_ux.invalidateFormAreaSummary(frm);
	}
}

frappe.ui.form.on("Cutting Job Source Sheet", {
	item_code(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row.item_code) {
			frappe.model.set_value(cdt, cdn, "batch_no", "");
			return;
		}
		frappe.call({
			method: "glass_factory.glass_factory.item_resolver.get_item_glass_meta",
			args: { item_code: row.item_code },
		}).then(({ message }) => {
			if (!message) return;
			frappe.model.set_value(cdt, cdn, "source_role", message.gf_glass_item_role || "Raw Sheet");
			frappe.model.set_value(cdt, cdn, "length_mm", message.gf_length_mm || 0);
			frappe.model.set_value(cdt, cdn, "width_mm", message.gf_width_mm || 0);
			frappe.model.set_value(cdt, cdn, "batch_no", "");
		});
	},

	warehouse(frm, cdt, cdn) {
		frappe.model.set_value(cdt, cdn, "batch_no", "");
	},

	source_role(frm, cdt, cdn) {
		frappe.model.set_value(cdt, cdn, "batch_no", "");
	},
	qty_consumed(frm) {
		if (window.glass_factory && window.glass_factory.cutting_ux) {
			window.glass_factory.cutting_ux.invalidateFormAreaSummary(frm);
		}
	},
});

function gf_fetch_cutting_job_pieces(frm) {
	const salesOrders = (frm.doc.sales_orders || [])
		.map((r) => r.sales_order)
		.filter(Boolean);
	if (!salesOrders.length) {
		frappe.msgprint({
			title: __("Sales Order Required"),
			indicator: "orange",
			message: __("Select at least one submitted Sales Order in the Sales Orders table first."),
		});
		return;
	}

	const executeFetch = (replaceExisting) => {
		if (!frm.is_new() && !frm.is_dirty()) {
			frm.call("pull_from_sales_orders", { replace_existing: replaceExisting ? 1 : 0 }).then(({ message }) => {
				if (message && message.message) {
					frappe.show_alert({ message: message.message, indicator: "green" });
				}
				frm.reload_doc();
			});
			return;
		}
		frappe.call({
			method: "glass_factory.glass_factory.doctype.cutting_job.cutting_job.fetch_glass_pieces_for_sales_orders",
			args: {
				sales_orders: salesOrders,
				cutting_job: frm.is_new() ? null : frm.doc.name,
				company: frm.doc.company || null,
				existing_sales_order_items: (frm.doc.pieces || []).map((r) => r.sales_order_item).filter(Boolean),
				replace_existing: replaceExisting ? 1 : 0,
			},
			callback({ message }) {
				if (!message) return;
				if (message.company && !frm.doc.company) {
					frm.set_value("company", message.company);
				}
				if (replaceExisting) {
					frm.clear_table("pieces");
					frm.clear_table("source_sheets");
				}
				(message.pieces || []).forEach((p) => {
					const row = frm.add_child("pieces");
					Object.assign(row, p);
				});
				if (replaceExisting || !(frm.doc.source_sheets || []).length) {
					(message.source_sheets || []).forEach((s) => {
						const row = frm.add_child("source_sheets");
						Object.assign(row, s);
					});
				}
				frm.set_value("status", "Planned");
				frm.refresh_field("pieces");
				frm.refresh_field("source_sheets");
				frappe.show_alert({ message: message.message, indicator: message.added ? "green" : "blue" });
			},
		});
	};

	if ((frm.doc.pieces || []).length > 0) {
		frappe.confirm(
			__(
				"Existing piece allocations exist. Click Yes to replace them from the linked Sales Orders, or No to cancel and keep your manual edits."
			),
			() => executeFetch(true)
		);
	} else {
		executeFetch(true);
	}
}

// Shared Payment Controls UX for Sales Order, Cutting Job, and Delivery Note (Milestone 2C).

(function (global) {
	if (typeof frappe !== "undefined" && typeof frappe.provide === "function") {
		frappe.provide("glass_factory.payment_controls");
	}

	const root = (global.glass_factory = global.glass_factory || {});
	if (root.payment_controls && root.payment_controls.__initialized) {
		return;
	}

	const payment_controls_api = {
		__initialized: true,
		render(frm) {
		if (!frm || frm.is_new() || !frm.doc || !frm.doc.name) {
			return;
		}
		if (frm.doc.docstatus === 2) {
			return;
		}

		// Single batched API call per form refresh (avoid repeated accounting queries).
		frappe.call({
			method: "glass_factory.glass_factory.payment_controls.get_document_payment_status",
			args: { doctype: frm.doctype, name: frm.doc.name },
			callback: ({ message }) => {
				if (!message || !message.enabled || !message.applicable || !message.orders || !message.orders.length) {
					return;
				}
				this._render_banner(frm, message);
				this._add_actions(frm, message);
			},
		});
	},

	_fmt_amount(amount, currency) {
		if (amount === null || amount === undefined) {
			return __("Restricted");
		}
		return format_currency(amount, currency);
	},

	_badge_html(label) {
		const map = {
			Allowed: "green",
			"Authorized Exception": "blue",
			"Payment Required": "orange",
			Blocked: "red",
			"Not Applicable": "gray",
		};
		const color = map[label] || "gray";
		return `<span class="indicator-pill ${color}">${frappe.utils.escape_html(__(label))}</span>`;
	},

	_render_banner(frm, data) {
		const applicableOrders = (data.orders || []).filter((o) => o.payment_controls_applicable);
		if (!applicableOrders.length) {
			return;
		}

		let html = "";
		if (applicableOrders.length === 1) {
			const s = applicableOrders[0];
			const parts = [];
			if (data.financial_details_visible) {
				parts.push(
					`<strong>${__("Order Total")}:</strong> ${this._fmt_amount(s.order_total, s.currency)}`,
					`<strong>${__("Received")}:</strong> ${this._fmt_amount(s.paid_amount, s.currency)} (${flt(s.paid_percentage, 2)}%)`,
					`<strong>${__("Outstanding")}:</strong> ${this._fmt_amount(s.remaining_amount, s.currency)}`
				);
			}
			parts.push(
				`<strong>${__("Production")}:</strong> ${this._badge_html(s.production_status)}`,
				`<strong>${__("Delivery")}:</strong> ${this._badge_html(s.delivery_status)}`
			);
			html = `<div style="display:flex;flex-wrap:wrap;gap:12px;align-items:center;">${parts.join("")}</div>`;
			if (s.ambiguous_allocation && s.ambiguity_error) {
				html += `<div class="text-danger small" style="margin-top:6px;">${frappe.utils.escape_html(s.ambiguity_error)}</div>`;
			}
		} else {
			// Compact per-order summary for multi-Sales-Order Cutting Jobs / Delivery Notes
			const rows = applicableOrders
				.map((s) => {
					const fin = data.financial_details_visible
						? `${this._fmt_amount(s.paid_amount, s.currency)} / ${this._fmt_amount(s.order_total, s.currency)} (${flt(s.paid_percentage, 2)}%)`
						: `${flt(s.paid_percentage, 2)}%`;
					const stageStatus = data.stage === "Production" ? s.production_status : s.delivery_status;
					return `<tr>
						<td><a href="/app/sales-order/${encodeURIComponent(s.sales_order)}">${frappe.utils.escape_html(s.sales_order)}</a></td>
						<td>${fin}</td>
						<td>${this._badge_html(stageStatus)}</td>
					</tr>`;
				})
				.join("");
			html = `<div><strong>${__("Payment Status")}</strong>
				<table class="table table-condensed table-bordered small" style="margin:6px 0 0 0;">
					<thead><tr><th>${__("Sales Order")}</th><th>${__("Paid")}</th><th>${__("Status")}</th></tr></thead>
					<tbody>${rows}</tbody>
				</table></div>`;
		}

		frm.dashboard.set_headline_alert(html, data.overall_indicator || "orange");
	},

	_add_actions(frm, data) {
		const group = __("Payment Controls");

		frm.add_custom_button(
			__("View Payment Status"),
			() => this._show_status_dialog(data),
			group
		);

		frm.add_custom_button(
			__("View Payment Overrides"),
			() => {
				if (frm.doctype === "Sales Order") {
					frappe.set_route("List", "Glass Payment Override", { sales_order: frm.doc.name });
				} else {
					frappe.set_route("List", "Glass Payment Override", {
						reference_doctype: frm.doctype,
						reference_document: frm.doc.name,
					});
				}
			},
			group
		);

		// Request / Approve contextual override buttons for Draft Cutting Job & Delivery Note
		if (frm.doc.docstatus === 0 && (frm.doctype === "Cutting Job" || frm.doctype === "Delivery Note")) {
			const stage = frm.doctype === "Cutting Job" ? "Production" : "Delivery";
			const blockedOrders = (data.orders || []).filter(
				(s) =>
					s.payment_controls_applicable &&
					!s.ambiguous_allocation &&
					(stage === "Production" ? !s.production_allowed : !s.delivery_allowed)
			);

			if (data.can_request_override && blockedOrders.length) {
				frm.add_custom_button(
					__("Request Payment Override"),
					() => this._show_request_dialog(frm, stage, blockedOrders),
					group
				);
			}

			const pendingOverrides = (data.overrides || []).filter(
				(o) => o.docstatus === 0 && o.status === "Pending Approval" && o.override_stage === stage
			);
			if (data.can_approve_override && pendingOverrides.length) {
				frm.add_custom_button(
					__("Approve Payment Override"),
					() => this._show_approve_dialog(frm, pendingOverrides),
					group
				);
			}
		}
	},

	_show_status_dialog(data) {
		const rows = (data.orders || [])
			.map((s) => {
				const finRows = data.financial_details_visible
					? `<tr><td>${__("Order Total")}</td><td>${this._fmt_amount(s.order_total, s.currency)}</td></tr>
					   <tr><td>${__("Received")}</td><td>${this._fmt_amount(s.paid_amount, s.currency)} (${flt(s.paid_percentage, 2)}%)</td></tr>
					   <tr><td>${__("Outstanding")}</td><td>${this._fmt_amount(s.remaining_amount, s.currency)}</td></tr>
					   <tr><td>${__("Production Required")}</td><td>${this._fmt_amount(s.production_required_amount, s.currency)} (${flt(s.production_required_percentage, 2)}%)</td></tr>
					   <tr><td>${__("Delivery Required")}</td><td>${this._fmt_amount(s.delivery_required_amount, s.currency)} (${flt(s.delivery_required_percentage, 2)}%)</td></tr>`
					: `<tr><td>${__("Paid")}</td><td>${flt(s.paid_percentage, 2)}%</td></tr>`;
				return `<div style="margin-bottom:14px;">
					<h6 style="margin-bottom:6px;">${frappe.utils.escape_html(s.sales_order)} <span class="text-muted">(${frappe.utils.escape_html(s.policy_source || "")})</span></h6>
					<table class="table table-bordered table-condensed small">
						<tbody>
							${finRows}
							<tr><td>${__("Production")}</td><td>${this._badge_html(s.production_status)}</td></tr>
							<tr><td>${__("Delivery")}</td><td>${this._badge_html(s.delivery_status)}</td></tr>
						</tbody>
					</table>
				</div>`;
			})
			.join("");

		frappe.msgprint({
			title: __("Payment Status"),
			message: rows || __("No applicable Sales Orders found."),
			indicator: data.overall_indicator || "blue",
		});
	},

	_show_request_dialog(frm, stage, blockedOrders) {
		const soOptions = blockedOrders.map((s) => s.sales_order);
		const dialog = new frappe.ui.Dialog({
			title: __("Request {0} Payment Override", [stage]),
			fields: [
				{
					fieldname: "sales_order",
					label: __("Sales Order"),
					fieldtype: "Select",
					options: soOptions.join("\n"),
					default: soOptions[0],
					reqd: 1,
				},
				{
					fieldname: "reason",
					label: __("Business Justification"),
					fieldtype: "Small Text",
					reqd: 1,
				},
			],
			primary_action_label: __("Submit Request"),
			primary_action: (values) => {
				frappe.call({
					method: "glass_factory.glass_factory.payment_controls.request_payment_override",
					args: {
						sales_order: values.sales_order,
						override_stage: stage,
						reference_doctype: frm.doctype,
						reference_document: frm.doc.name,
						reason: values.reason,
					},
					freeze: true,
					callback: ({ message }) => {
						dialog.hide();
						frappe.show_alert({ message: message.message, indicator: "blue" });
						frm.reload_doc();
					},
				});
			},
		});
		dialog.show();
	},

	_show_approve_dialog(frm, pendingOverrides) {
		const options = pendingOverrides.map((o) => o.name);
		const dialog = new frappe.ui.Dialog({
			title: __("Approve Payment Override"),
			fields: [
				{
					fieldname: "override_name",
					label: __("Pending Override"),
					fieldtype: "Select",
					options: options.join("\n"),
					default: options[0],
					reqd: 1,
				},
			],
			primary_action_label: __("Approve"),
			primary_action: (values) => {
				frappe.call({
					method: "glass_factory.glass_factory.payment_controls.approve_payment_override",
					args: { override_name: values.override_name },
					freeze: true,
					callback: ({ message }) => {
						dialog.hide();
						frappe.show_alert({ message: message.message, indicator: "green" });
						frm.reload_doc();
					},
				});
			},
		});
		dialog.show();
	},
	};

	if (typeof root.register_module === "function") {
		root.register_module("payment_controls", () => payment_controls_api);
	} else {
		root.payment_controls = payment_controls_api;
	}
})(typeof window !== "undefined" ? window : globalThis);

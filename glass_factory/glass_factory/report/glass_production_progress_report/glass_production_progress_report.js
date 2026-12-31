frappe.query_reports["Glass Production Progress Report"] = {
	filters: [
		{
			fieldname: "company",
			label: __("Company"),
			fieldtype: "Link",
			options: "Company",
			default: frappe.defaults.get_user_default("Company"),
			reqd: 1
		},
		{
			fieldname: "from_date",
			label: __("From Date"),
			fieldtype: "Date",
			default: frappe.datetime.add_months(frappe.datetime.get_today(), -1)
		},
		{
			fieldname: "to_date",
			label: __("To Date"),
			fieldtype: "Date",
			default: frappe.datetime.get_today()
		},
		{
			fieldname: "customer",
			label: __("Customer"),
			fieldtype: "Link",
			options: "Customer"
		},
		{
			fieldname: "stage",
			label: __("Current Stage"),
			fieldtype: "Select",
			options: "\nSpec Created\nQuoted\nSales Order Created\nPlanned\nExecution In Progress\nExecution Confirmed — Awaiting Repack\nCutting Submitted — Awaiting Repack\nCutting Repack Draft\nCutting Repack Cancelled\nTotal Material Loss — Awaiting Finance\nCutting Posted — Remnants Only\nCutting Posted — No Usable Output\nCutting Job Cancelled\nCut WIP\nProcessing Pending\nPartially Processed\nProcessed\nFinished Goods\nDelivered"
		}
	],

	formatter(value, row, column, data, default_formatter) {
		const out = default_formatter(value, row, column, data);
		if (column.fieldname === "current_stage" && value) {
			const v = String(value);
			let color = "#475569";
			if (["Delivered", "Processed", "Finished Goods", "Cut WIP"].includes(v)) color = "#166534";
			else if (["Total Material Loss — Awaiting Finance", "Cutting Repack Cancelled", "Cutting Job Cancelled"].includes(v)) color = "#991b1b";
			else if (v.includes("Draft") || v.includes("Awaiting") || v.includes("Remnants Only") || v.includes("Partially")) color = "#92400e";
			return `<span style="font-weight:600;color:${color}">${out}</span>`;
		}
		if (column.fieldname === "qty_remaining_demand" && data && Number(data.qty_remaining_demand) > 0) {
			return `<span style="font-weight:600;color:#b45309">${out}</span>`;
		}
		if (column.fieldname === "qty_ready_for_processing" && data && Number(data.qty_ready_for_processing) > 0) {
			return `<span style="font-weight:600;color:#0f766e">${out}</span>`;
		}
		return out;
	}
};

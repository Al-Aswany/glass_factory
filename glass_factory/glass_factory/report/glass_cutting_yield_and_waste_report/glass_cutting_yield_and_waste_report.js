frappe.query_reports["Glass Cutting Yield and Waste Report"] = {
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
			fieldname: "cutting_job",
			label: __("Cutting Job"),
			fieldtype: "Link",
			options: "Cutting Job"
		}
	],

	formatter(value, row, column, data, default_formatter) {
		const out = default_formatter(value, row, column, data);
		if (column.fieldname === "scrap_posting_status" && value) {
			const v = String(value);
			const color = v === "Posted" ? "#166534" : "#92400e";
			return `<span style="font-weight:600;color:${color}">${out}</span>`;
		}
		if (column.fieldname === "metric_basis" && value && String(value).includes("Unconfirmed")) {
			return `<span style="color:#b45309;font-style:italic">${out}</span>`;
		}
		return out;
	}
};

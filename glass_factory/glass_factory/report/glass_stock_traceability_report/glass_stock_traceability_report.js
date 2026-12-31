frappe.query_reports["Glass Stock Traceability Report"] = {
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
			fieldname: "cutting_job",
			label: __("Cutting Job"),
			fieldtype: "Link",
			options: "Cutting Job"
		},
		{
			fieldname: "status",
			label: __("Status"),
			fieldtype: "Select",
			options: "\nSpec Created\nQuoted\nSales Order Created\nPlanned\nExecution In Progress\nExecution Confirmed — Awaiting Repack\nCutting Submitted — Awaiting Repack\nCutting Repack Draft\nCutting Repack Cancelled\nTotal Material Loss — Awaiting Finance\nCutting Posted — Remnants Only\nCutting Posted — No Usable Output\nCutting Job Cancelled\nCut WIP\nProcessing Pending\nPartially Processed\nProcessed\nDelivered"
		}
	],

	formatter(value, row, column, data, default_formatter) {
		const out = default_formatter(value, row, column, data);
		if (column.fieldname === "processing_eligible" && value) {
			const isYes = String(value) === "Yes";
			const tip = isYes
				? __("Historical cutting event posted positive Cut WIP. Check Production Progress for live ready-to-process quantity.")
				: __("This cutting event posted 0 Cut WIP.");
			return `<span title="${tip}" style="font-weight:600;color:${isYes ? "#166534" : "#64748b"}">${out}</span>`;
		}
		return out;
	}
};

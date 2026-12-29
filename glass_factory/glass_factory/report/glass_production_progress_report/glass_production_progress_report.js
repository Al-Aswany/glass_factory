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
			options: "\nSpec Created\nQuoted\nSales Order Created\nPlanned\nExecution Confirmed — Awaiting Repack\nCutting Submitted — Awaiting Repack\nCut WIP\nProcessing Pending\nPartially Processed\nProcessed\nFinished Goods\nDelivered"
		}
	]
};

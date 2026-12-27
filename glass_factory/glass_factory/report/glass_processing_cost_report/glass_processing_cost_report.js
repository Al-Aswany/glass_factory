frappe.query_reports["Glass Processing Cost Report"] = {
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
			fieldname: "operation",
			label: __("Operation"),
			fieldtype: "Select",
			options: "\nPolish\nBevel\nHole\nSpecial Hole\nSlot\nSpecial Slot\nTemper\nSandblast\nLaminate"
		},
		{
			fieldname: "document_status",
			label: __("Document Status"),
			fieldtype: "Select",
			options: "Submitted\nDraft\nAll",
			default: "Submitted"
		}
	]
};

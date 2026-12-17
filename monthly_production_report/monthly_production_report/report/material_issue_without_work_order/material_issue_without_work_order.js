// Material Issue Without Work Order
frappe.query_reports["Material Issue Without Work Order"] = {
	filters: [
		{
			fieldname: "company",
			label: __("Company"),
			fieldtype: "Link",
			options: "Company",
			default: frappe.defaults.get_user_default("Company"),
			reqd: 1,
		},
		{
			fieldname: "from_date",
			label: __("From Date"),
			fieldtype: "Date",
			default: frappe.datetime.month_start(),
			reqd: 1,
		},
		{
			fieldname: "to_date",
			label: __("To Date"),
			fieldtype: "Date",
			default: frappe.datetime.get_today(),
			reqd: 1,
		},
		{ fieldname: "item_code", label: __("Item Code"), fieldtype: "Link", options: "Item" },
		{ fieldname: "item_group", label: __("Item Group"), fieldtype: "Link", options: "Item Group" },
		{ fieldname: "source_warehouse", label: __("Source Warehouse"), fieldtype: "Link", options: "Warehouse" },
		{ fieldname: "owner", label: __("Created By"), fieldtype: "Link", options: "User" },
		{
			fieldname: "voucher_no",
			label: __("Voucher Number"),
			fieldtype: "Link",
			options: "Stock Entry",
			get_query: () => ({ filters: { purpose: "Material Issue", docstatus: 1 } }),
		},
		{ fieldname: "min_issue_value", label: __("Minimum Issue Value"), fieldtype: "Currency" },
		{
			fieldname: "high_value_threshold",
			label: __("High Value Threshold"),
			fieldtype: "Currency",
			description: __("Vouchers at or above this total are flagged. Empty = no flag."),
		},
		{
			fieldname: "work_order_linkage",
			label: __("Work Order Linkage"),
			fieldtype: "Select",
			options: ["Without Work Order", "With Work Order", "All"],
			default: "Without Work Order",
		},
	],

	formatter(value, row, column, data, default_formatter) {
		value = default_formatter(value, row, column, data);
		if (!data) return value;
		if (data.is_total_row) return `<strong>${value}</strong>`;
		if (column.fieldname === "indicator" && data.indicator) {
			value = `<span class="indicator-pill red">${data.indicator}</span>`;
		}
		if (column.fieldname === "amount" && data.indicator) {
			value = `<span style="color:var(--red-600);font-weight:600">${value}</span>`;
		}
		if (column.fieldname === "transaction_status" && !data.work_order) {
			value = `<span style="color:var(--orange-600)">${value}</span>`;
		}
		return value;
	},
};

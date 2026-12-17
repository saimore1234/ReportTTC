// Production Consumption vs BOM
frappe.query_reports["Production Consumption vs BOM"] = {
	filters: [
		{
			fieldname: "company",
			label: __("Company"),
			fieldtype: "Link",
			options: "Company",
			default: frappe.defaults.get_user_default("Company"),
			reqd: 1,
		},
		{ fieldname: "from_date", label: __("From Date"), fieldtype: "Date", default: frappe.datetime.month_start(), reqd: 1 },
		{ fieldname: "to_date", label: __("To Date"), fieldtype: "Date", default: frappe.datetime.get_today(), reqd: 1 },
		{
			fieldname: "work_order",
			label: __("Work Order"),
			fieldtype: "Link",
			options: "Work Order",
			get_query: () => ({ filters: { docstatus: 1 } }),
		},
		{ fieldname: "finished_good", label: __("Finished Good Item"), fieldtype: "Link", options: "Item" },
		{ fieldname: "raw_material", label: __("Raw Material Item"), fieldtype: "Link", options: "Item" },
		{ fieldname: "bom", label: __("BOM"), fieldtype: "Link", options: "BOM" },
		{ fieldname: "production_warehouse", label: __("Production Warehouse"), fieldtype: "Link", options: "Warehouse" },
		{
			fieldname: "status",
			label: __("Status"),
			fieldtype: "Select",
			options: ["", "Not Started", "In Process", "Completed", "Stopped", "Closed"],
		},
		{
			fieldname: "tolerance_percent",
			label: __("Tolerance %"),
			fieldtype: "Float",
			default: 5,
			description: __("Cost variance within +/- this % is shown green."),
		},
		{
			fieldname: "include_process_loss",
			label: __("Include Process Loss in Standard Output"),
			fieldtype: "Check",
			default: 0,
		},
	],

	formatter(value, row, column, data, default_formatter) {
		const raw = value;
		value = default_formatter(value, row, column, data);
		if (!data) return value;

		if (data.is_work_order_row) value = `<strong>${value}</strong>`;

		if (column.fieldname === "stock_entries" && raw) {
			value = String(raw)
				.split(",")
				.map((n) => n.trim())
				.filter(Boolean)
				.map((n) => `<a href="/app/stock-entry/${encodeURIComponent(n)}">${frappe.utils.escape_html(n)}</a>`)
				.join(", ");
		}

		const status = data.status || "";
		const colour = {
			"Excess consumption": "red",
			"Not in BOM (unplanned material)": "red",
			"Within tolerance": "green",
			"Under consumption": "blue",
			"No recorded production consumption": "orange",
			"No production recorded": "orange",
			"BOM missing": "orange",
			"UOM mismatch - not compared": "orange",
		}[status];
		if (colour && ["status", "cost_variance", "variance_pct", "qty_variance", "actual_qty", "actual_cost"].includes(column.fieldname)) {
			value = `<span style="color:var(--${colour}-600)${column.fieldname === "status" ? ";font-weight:600" : ""}">${value}</span>`;
		}
		return value;
	},

	after_datatable_render() {
		const report = frappe.query_report;
		report.page.main.find(".pcb-extra-chart").remove();
		const extra = report.chart_options && report.chart_options.extra;
		if (!extra || !extra.labels || !extra.labels.length) return;
		const $el = $('<div class="pcb-extra-chart" style="padding:12px 15px 0"></div>').insertAfter(report.$chart);
		new frappe.Chart($el[0], {
			title: __("Standard vs Actual Material Cost (Work Orders with largest variance)"),
			type: "bar",
			height: 240,
			colors: ["#4f7cff", "#e07b39"],
			axisOptions: { shortenYAxisNumbers: 1, numberFormatter: frappe.utils.format_chart_axis_number },
			data: {
				labels: extra.labels,
				datasets: [
					{ name: __("Standard Cost"), values: extra.standard },
					{ name: __("Actual Cost"), values: extra.actual },
				],
			},
		});
	},
};

// Monthly Production Cost Reconciliation
const MPCR_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];

frappe.query_reports["Monthly Production Cost Reconciliation"] = {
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
			fieldname: "fiscal_year",
			label: __("Fiscal Year"),
			fieldtype: "Link",
			options: "Fiscal Year",
			on_change: () => mpcr_apply_period(),
		},
		{
			fieldname: "month",
			label: __("Month"),
			fieldtype: "Select",
			options: [""].concat(MPCR_MONTHS).join("\n"),
			on_change: () => mpcr_apply_period(),
		},
		{ fieldname: "finished_good", label: __("Finished Good Item"), fieldtype: "Link", options: "Item" },
		{ fieldname: "item_group", label: __("Item Group"), fieldtype: "Link", options: "Item Group" },
		{ fieldname: "warehouse", label: __("Warehouse"), fieldtype: "Link", options: "Warehouse" },
		{
			fieldname: "work_order",
			label: __("Work Order"),
			fieldtype: "Link",
			options: "Work Order",
			get_query: () => ({ filters: { docstatus: 1 } }),
		},
		{
			fieldname: "cost_center",
			label: __("Cost Centre"),
			fieldtype: "Link",
			options: "Cost Center",
			get_query: () => ({ filters: { company: frappe.query_report.get_filter_value("company") } }),
		},
		{
			fieldname: "tolerance_percent",
			label: __("Tolerance %"),
			fieldtype: "Float",
			default: 5,
			description: __("Differences within +/- this % are shown green."),
		},
		{
			fieldname: "rnd_keywords",
			label: __("R&D Keywords"),
			fieldtype: "Data",
			default: "R&D, Research, Internal",
			description: __("Comma separated. Material issues without Work Order whose Stock Entry Type, cost centre, expense account or project contains one of these are counted as R&D / internal."),
		},
	],

	formatter(value, row, column, data, default_formatter) {
		const raw = value;
		value = default_formatter(value, row, column, data);
		if (!data) return value;
		if (data.is_header) return `<strong style="color:var(--text-color)">${value}</strong>`;

		if (column.fieldname === "drill" && raw) {
			try {
				const d = JSON.parse(raw);
				const qs = Object.entries(d.filters || {})
					.map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(Array.isArray(v) ? JSON.stringify(v) : v)}`)
					.join("&");
				return `<a href="/app/${frappe.router.slug(d.doctype)}?${qs}" target="_blank">${__("Open")} ${__(d.doctype)}</a>`;
			} catch (e) {
				return "";
			}
		}
		const colour = {
			"Reconciled": "green",
			"Within tolerance": "green",
			"Difference": "red",
			"Missing data": "orange",
		}[data.status];
		if (colour && ["status", "difference"].includes(column.fieldname)) {
			value = `<span style="color:var(--${colour}-600);font-weight:600">${value}</span>`;
		}
		return value;
	},

	after_datatable_render() {
		const report = frappe.query_report;
		report.page.main.find(".mpcr-charts").remove();
		const x = report.chart_options && report.chart_options.extra;
		if (!x) return;
		const $wrap = $(`
			<div class="mpcr-charts" style="display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));padding:12px 15px 0;">
				<div class="c-std"></div><div class="c-var"></div><div class="c-grp"></div><div class="c-fg"></div>
			</div>`).insertAfter(report.$chart);
		const axis = { shortenYAxisNumbers: 1, numberFormatter: frappe.utils.format_chart_axis_number };
		const make = (sel, title, type, labels, datasets, colors) => {
			if (!labels || !labels.length) return;
			new frappe.Chart($wrap.find(sel)[0], { title: __(title), type, height: 230, colors, axisOptions: axis, data: { labels, datasets } });
		};
		make(".c-std", "Standard BOM Cost vs Actual Cost", "bar", x.wo_labels,
			[{ name: __("Standard"), values: x.wo_standard }, { name: __("Actual"), values: x.wo_actual }], ["#4f7cff", "#e07b39"]);
		make(".c-var", "Work Order-wise Cost Variance", "bar", x.wo_labels, [{ name: __("Variance"), values: x.wo_variance }], ["#e24c4c"]);
		make(".c-grp", "Material Consumption by Item Group", "bar", x.group_labels, [{ name: __("Consumption"), values: x.group_values }], ["#2fa36b"]);
		make(".c-fg", "Monthly Finished Goods Production", "bar", x.months,
			[{ name: __("Value"), values: x.fg_value }], ["#8a63d2"]);
	},
};

function mpcr_apply_period() {
	const r = frappe.query_report;
	const fy = r.get_filter_value("fiscal_year");
	const month = r.get_filter_value("month");
	if (!fy) return;
	frappe.db.get_value("Fiscal Year", fy, ["year_start_date", "year_end_date"]).then(({ message }) => {
		if (!message) return;
		const start = frappe.datetime.str_to_obj(message.year_start_date);
		const end = frappe.datetime.str_to_obj(message.year_end_date);
		if (!month) {
			r.set_filter_value({ from_date: message.year_start_date, to_date: message.year_end_date });
			return;
		}
		const m = MPCR_MONTHS.indexOf(month);
		const year = [start.getFullYear(), end.getFullYear()].find((y) => {
			const d = new Date(y, m, 1);
			return d >= start && d <= end;
		});
		if (year === undefined) return;
		const first = `${year}-${String(m + 1).padStart(2, "0")}-01`;
		r.set_filter_value({ from_date: first, to_date: frappe.datetime.month_end(first) });
	});
}

"""Production Consumption vs BOM (Script Report).

Per Work Order: standard (BOM) consumption for the quantity actually produced against the actual
consumption posted by submitted Manufacture / Material Consumption for Manufacture Stock Entries.
All logic lives in ``production_common.get_work_order_comparison`` (see its module docstring).

Calculation
    standard qty   = BOM qty per finished unit x actual produced qty
                     (+ process loss qty when "Include Process Loss" is ticked)
    qty variance   = actual - standard
    standard cost  = standard qty x BOM rate (BOM line amount / stock qty)
    actual cost    = ledger value of the consumption rows
    cost variance  = actual cost - standard cost
    variance %     = cost variance / standard cost x 100
Quantities are compared in stock UOM; a material whose consumed stock UOM differs from the BOM's is
shown but not compared. Material Transfer for Manufacture is shown only as "Transferred to WIP" /
"Returned" and never counted as consumption. No consumption entries -> "No recorded production
consumption" (blank, not zero). Entries are measured up to To Date; Work Orders are listed when planned or
active in the date range. With a Raw Material filter the Work Order totals cover that material only.
"""

import frappe
from frappe import _
from frappe.utils import flt

from monthly_production_report.production_common import (
	ST_EXCESS,
	ST_NO_RECORD,
	get_work_order_comparison,
	money_precision,
	validate_dates,
)


def execute(filters=None):
	filters = frappe._dict(filters or {})
	validate_dates(filters)
	precision = money_precision()
	tolerance = flt(filters.get("tolerance_percent"))

	work_orders = get_work_order_comparison(
		company=filters.company,
		to_date=filters.to_date,
		from_date=filters.from_date,
		wo_filters={
			"work_order": filters.get("work_order"),
			"finished_good": filters.get("finished_good"),
			"bom": filters.get("bom"),
			"warehouse": filters.get("production_warehouse"),
			"status": filters.get("status"),
		},
		rm_item=filters.get("raw_material"),
		include_process_loss=bool(filters.get("include_process_loss")),
		tolerance=tolerance,
	)
	if filters.get("raw_material"):
		work_orders = [w for w in work_orders if w.materials]

	data = build_rows(work_orders, precision)
	return (
		get_columns(),
		data,
		None,
		get_chart(work_orders, precision),
		get_summary(work_orders, precision),
	)


def get_columns():
	L, f = _, lambda **k: k
	return [
		f(label=L("Work Order"), fieldname="work_order", fieldtype="Link", options="Work Order", width=170),
		f(label=L("Planned Date"), fieldname="planned_date", fieldtype="Date", width=95),
		f(label=L("Finished Good"), fieldname="fg_item", fieldtype="Link", options="Item", width=130),
		f(label=L("Finished Good Name"), fieldname="fg_item_name", fieldtype="Data", width=160),
		f(label=L("BOM"), fieldname="bom", fieldtype="Link", options="BOM", width=140),
		f(label=L("Planned Qty"), fieldname="planned_qty", fieldtype="Float", width=95),
		f(label=L("Actual Produced"), fieldname="produced_qty", fieldtype="Float", width=100),
		f(label=L("Pending Qty"), fieldname="pending_qty", fieldtype="Float", width=95),
		f(label=L("Work Order Status"), fieldname="wo_status", fieldtype="Data", width=110),
		f(label=L("Raw Material"), fieldname="rm_item", fieldtype="Link", options="Item", width=130),
		f(label=L("Raw Material Name"), fieldname="rm_item_name", fieldtype="Data", width=160),
		f(label=L("UOM"), fieldname="uom", fieldtype="Link", options="UOM", width=65),
		f(label=L("BOM Qty / Unit"), fieldname="per_unit", fieldtype="Float", precision=6, width=100),
		f(label=L("Standard Qty (Actual Production)"), fieldname="std_qty", fieldtype="Float", width=130),
		f(label=L("Transferred to WIP"), fieldname="transferred_qty", fieldtype="Float", width=110),
		f(label=L("Returned"), fieldname="returned_qty", fieldtype="Float", width=80),
		f(label=L("Actual Consumption Qty"), fieldname="actual_qty", fieldtype="Float", width=120),
		f(label=L("Consumption Variance"), fieldname="qty_variance", fieldtype="Float", width=115),
		f(label=L("BOM Rate"), fieldname="bom_rate", fieldtype="Currency", width=90),
		f(label=L("Actual Rate"), fieldname="actual_rate", fieldtype="Currency", width=90),
		f(label=L("Standard Material Cost"), fieldname="std_cost", fieldtype="Currency", width=125),
		f(label=L("Actual Material Cost"), fieldname="actual_cost", fieldtype="Currency", width=125),
		f(label=L("Cost Variance"), fieldname="cost_variance", fieldtype="Currency", width=115),
		f(label=L("Variance %"), fieldname="variance_pct", fieldtype="Percent", width=90),
		f(label=L("Consumption Status"), fieldname="status", fieldtype="Data", width=230),
		f(label=L("Stock Entries"), fieldname="stock_entries", fieldtype="Data", width=220),
	]


def get_summary(work_orders, precision):
	if not work_orders:
		return []
	std = sum(w.std_cost or 0 for w in work_orders)
	act = sum(w.actual_cost or 0 for w in work_orders)
	var = sum(w.cost_variance or 0 for w in work_orders)
	excess = sum(1 for w in work_orders if any(m.status == ST_EXCESS for m in w.materials))
	missing = sum(1 for w in work_orders if w.consumption_status == ST_NO_RECORD)
	return [
		{"value": len(work_orders), "label": _("Total Work Orders"), "datatype": "Int", "indicator": "blue"},
		{"value": sum(flt(w.qty) for w in work_orders), "label": _("Total Planned Production"), "datatype": "Float", "indicator": "blue"},
		{"value": sum(w.produced_to_date for w in work_orders), "label": _("Total Actual Production"), "datatype": "Float", "indicator": "green"},
		{"value": flt(std, precision), "label": _("Total Standard Material Cost"), "datatype": "Currency", "indicator": "blue"},
		{"value": flt(act, precision), "label": _("Total Actual Material Cost"), "datatype": "Currency", "indicator": "blue"},
		{"value": flt(var, precision), "label": _("Total Cost Variance"), "datatype": "Currency", "indicator": "red" if var > 0 else "green"},
		{"value": excess, "label": _("Work Orders with Excess Consumption"), "datatype": "Int", "indicator": "red" if excess else "green"},
		{"value": missing, "label": _("Work Orders with Missing Consumption Records"), "datatype": "Int", "indicator": "orange" if missing else "green"},
	]


def get_chart(work_orders, precision, limit=15):
	"""Native chart: cost variance per Work Order (largest absolute variance first).
	The JS file adds a second chart (standard vs actual cost) from ``extra``."""
	rows = [w for w in work_orders if w.cost_variance is not None]
	if not rows:
		return None
	rows = sorted(rows, key=lambda w: abs(w.cost_variance), reverse=True)[:limit]
	labels = [w.name for w in rows]
	return {
		"data": {"labels": labels, "datasets": [{"name": _("Cost Variance"), "values": [w.cost_variance for w in rows]}]},
		"type": "bar",
		"colors": ["#e24c4c"],
		"extra": {
			"labels": labels,
			"standard": [flt(w.std_cost, precision) for w in rows],
			"actual": [flt(w.actual_cost, precision) for w in rows],
		},
	}


def build_rows(work_orders, precision):
	data = []
	all_items = {m.item_code for wo in work_orders for m in wo.materials}
	names = (
		{
			r.name: r.item_name
			for r in frappe.get_all("Item", filters={"name": ["in", list(all_items)]}, fields=["name", "item_name"])
		}
		if all_items
		else {}
	)
	for wo in work_orders:
		data.append(
			{
				"work_order": wo.name,
				"planned_date": wo.planned_start_date.date() if wo.planned_start_date else None,
				"fg_item": wo.production_item,
				"fg_item_name": wo.item_name,
				"bom": wo.bom_no,
				"planned_qty": wo.qty,
				"produced_qty": wo.produced_to_date,
				"pending_qty": wo.pending_qty,
				"wo_status": wo.status,
				"uom": wo.stock_uom,
				"std_cost": wo.std_cost,
				"actual_cost": wo.actual_cost,
				"cost_variance": wo.cost_variance,
				"variance_pct": wo.variance_pct,
				"status": wo.consumption_status,
				"stock_entries": ", ".join(wo.manufacture_stock_entries + wo.consumption_stock_entries),
				"indent": 0,
				"is_work_order_row": 1,
			}
		)
		for m in wo.materials:
			data.append(
				{
					"work_order": wo.name,
					"rm_item": m.item_code,
					"rm_item_name": names.get(m.item_code),
					"uom": m.uom,
					"per_unit": m.per_unit,
					"std_qty": m.std_qty,
					"transferred_qty": m.transferred_qty,
					"returned_qty": m.returned_qty,
					"actual_qty": m.actual_qty,
					"qty_variance": m.qty_variance,
					"bom_rate": m.bom_rate,
					"actual_rate": m.actual_rate,
					"std_cost": flt(m.std_cost, precision) if m.std_cost is not None else None,
					"actual_cost": flt(m.actual_cost, precision) if m.actual_cost is not None else None,
					"cost_variance": flt(m.cost_variance, precision) if m.cost_variance is not None else None,
					"variance_pct": m.pct,
					"status": m.status,
					"stock_entries": ", ".join(m.stock_entries),
					"indent": 1,
				}
			)
	return data

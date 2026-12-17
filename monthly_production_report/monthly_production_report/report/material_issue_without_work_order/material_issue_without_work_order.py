"""Material Issue Without Work Order (Script Report).

Lists submitted ``Material Issue`` Stock Entries item by item, with their Work Order linkage.

* Source: ``Stock Entry`` (purpose = Material Issue, docstatus = 1) + ``Stock Entry Detail``.
  Cancelled (docstatus 2) and draft entries are never listed; an amended entry is a new submitted
  document, its cancelled original is excluded.
* "Without Work Order" = ``Stock Entry.work_order`` is empty. This is a *linkage* finding only: many
  issues (R&D, maintenance, sampling, ...) legitimately have no Work Order and are not classified as errors.
* Value = what the Stock Ledger posted for the row (``Stock Ledger Entry.stock_value_difference`` joined on
  ``voucher_detail_no``). If a row has no ledger entry the Stock Entry ``basic_amount`` is used and the row is
  marked "Stock Entry Detail" in *Value Source*.
* Quantity totals use ``transfer_qty`` (stock UOM) and are shown per UOM -- different UOMs are never added.
* The detail row is the grain; ledger values are pre-aggregated per detail row, so no join can duplicate a
  value. Voucher totals come from one extra grouped query, not from the filtered rows.
* ``Minimum Issue Value`` applies to the voucher total; ``High Value Threshold`` (voucher total) drives the
  indicator -- both are filters, nothing is hardcoded.
"""

import frappe
from frappe import _
from frappe.desk.reportview import get_match_cond
from frappe.utils import flt, fmt_money

from monthly_production_report.production_common import (
	chunks,
	item_group_condition,
	ledger_by_detail_sql,
	money_precision,
	month_key,
	month_label,
	out_value_expr,
	validate_dates,
	warehouse_condition,
)

LINK_WITHOUT = "Without Work Order"
LINK_WITH = "With Work Order"
LINK_ALL = "All"

SE = "`tabStock Entry`"


def execute(filters=None):
	filters = frappe._dict(filters or {})
	validate_dates(filters)
	if filters.get("work_order_linkage") not in (None, "", LINK_WITHOUT, LINK_WITH, LINK_ALL):
		frappe.throw(_("Invalid Work Order Linkage: {0}").format(filters.work_order_linkage))

	precision = money_precision()
	rows = get_rows(filters, precision)
	data = [*rows, get_total_row(rows, precision)] if rows else []
	return get_columns(), data, None, get_chart(rows, precision), get_summary(rows, filters, precision)


def get_columns():
	return [
		{"label": _("Posting Date"), "fieldname": "posting_date", "fieldtype": "Date", "width": 100},
		{"label": _("Voucher Number"), "fieldname": "voucher_no", "fieldtype": "Link", "options": "Stock Entry", "width": 150},
		{"label": _("Item Code"), "fieldname": "item_code", "fieldtype": "Link", "options": "Item", "width": 130},
		{"label": _("Item Name"), "fieldname": "item_name", "fieldtype": "Data", "width": 180},
		{"label": _("Item Group"), "fieldname": "item_group", "fieldtype": "Link", "options": "Item Group", "width": 120},
		{"label": _("Description"), "fieldname": "description", "fieldtype": "Data", "width": 200},
		{"label": _("Quantity"), "fieldname": "qty", "fieldtype": "Float", "width": 90},
		{"label": _("UOM"), "fieldname": "uom", "fieldtype": "Link", "options": "UOM", "width": 70},
		{"label": _("Stock Qty"), "fieldname": "stock_qty", "fieldtype": "Float", "width": 90},
		{"label": _("Stock UOM"), "fieldname": "stock_uom", "fieldtype": "Link", "options": "UOM", "width": 80},
		{"label": _("Basic Rate"), "fieldname": "basic_rate", "fieldtype": "Currency", "width": 100},
		{"label": _("Amount / Stock Value"), "fieldname": "amount", "fieldtype": "Currency", "width": 130},
		{"label": _("Voucher Total Value"), "fieldname": "voucher_total", "fieldtype": "Currency", "width": 130},
		{"label": _("Value Source"), "fieldname": "value_source", "fieldtype": "Data", "width": 120},
		{"label": _("Source Warehouse"), "fieldname": "source_warehouse", "fieldtype": "Link", "options": "Warehouse", "width": 160},
		{"label": _("Work Order"), "fieldname": "work_order", "fieldtype": "Link", "options": "Work Order", "width": 130},
		{"label": _("Owner"), "fieldname": "owner", "fieldtype": "Link", "options": "User", "width": 160},
		{"label": _("Creation Date"), "fieldname": "creation", "fieldtype": "Datetime", "width": 150},
		{"label": _("Remarks"), "fieldname": "remarks", "fieldtype": "Data", "width": 200},
		{"label": _("Transaction Status"), "fieldname": "transaction_status", "fieldtype": "Data", "width": 190},
		{"label": _("Indicator"), "fieldname": "indicator", "fieldtype": "Data", "width": 100},
	]


def get_rows(filters, precision):
	values = {"company": filters.company, "from_date": filters.from_date, "to_date": filters.to_date}
	ledger = ledger_by_detail_sql(values, filters.from_date, filters.to_date)

	conditions = f"""
		{SE}.docstatus = 1 AND {SE}.purpose = 'Material Issue' AND {SE}.company = %(company)s
		AND {SE}.posting_date BETWEEN %(from_date)s AND %(to_date)s
	"""
	linkage = filters.get("work_order_linkage") or LINK_WITHOUT
	if linkage == LINK_WITHOUT:
		conditions += f" AND IFNULL({SE}.work_order, '') = ''"
	elif linkage == LINK_WITH:
		conditions += f" AND IFNULL({SE}.work_order, '') != ''"

	for field, column in (
		("item_code", "d.item_code"),
		("owner", f"{SE}.owner"),
		("voucher_no", f"{SE}.name"),
	):
		if filters.get(field):
			values[field] = filters.get(field)
			conditions += f" AND {column} = %({field})s"
	if filters.get("item_group"):
		conditions += item_group_condition("d.item_code", filters.item_group, values)
	if filters.get("source_warehouse"):
		conditions += warehouse_condition("d.s_warehouse", filters.source_warehouse, values)

	# Respect User Permissions / company restrictions on Stock Entry.
	conditions += get_match_cond("Stock Entry")

	rows = frappe.db.sql(
		f"""
		SELECT {SE}.posting_date, {SE}.name AS voucher_no, {SE}.work_order, {SE}.owner, {SE}.creation,
			{SE}.remarks, {SE}.amended_from, {SE}.stock_entry_type,
			d.name AS detail_name, d.item_code, d.item_name, i.item_group,
			d.description, d.qty, d.uom, d.transfer_qty AS stock_qty, d.stock_uom, d.basic_rate,
			d.s_warehouse AS source_warehouse,
			sle.voucher_detail_no AS has_ledger,
			{out_value_expr()} AS amount
		FROM {SE}
		INNER JOIN `tabStock Entry Detail` d ON d.parent = {SE}.name
		LEFT JOIN `tabItem` i ON i.name = d.item_code
		LEFT JOIN {ledger} sle ON sle.voucher_detail_no = d.name
		WHERE {conditions}
		ORDER BY {SE}.posting_date, {SE}.name, d.idx
		""",
		values,
		as_dict=True,
	)
	if not rows:
		return []

	totals = get_voucher_totals({r.voucher_no for r in rows}, filters)
	minimum = flt(filters.get("min_issue_value"))
	threshold = flt(filters.get("high_value_threshold"))

	out = []
	for r in rows:
		total = flt(totals.get(r.voucher_no), precision)
		if minimum and total < minimum:
			continue
		r.amount = flt(r.amount, precision)
		r.voucher_total = total
		r.value_source = _("Stock Ledger") if r.has_ledger else _("Stock Entry Detail")
		r.transaction_status = _("Submitted (Amended)") if r.amended_from else _("Submitted")
		if not r.work_order:
			r.transaction_status += " - " + _("No Work Order reference")
		r.indicator = _("High Value") if threshold and total >= threshold else ""
		r.pop("has_ledger", None)
		out.append(r)
	return out


def get_voucher_totals(vouchers, filters):
	"""Whole-voucher value (all rows, independent of item/warehouse filters) in one grouped query per chunk."""
	totals = {}
	for part in chunks(sorted(vouchers)):
		values = {"company": filters.company, "vouchers": tuple(part)}
		ledger = ledger_by_detail_sql(values, filters.from_date, filters.to_date)
		for r in frappe.db.sql(
			f"""
			SELECT d.parent AS voucher_no, SUM({out_value_expr()}) AS total
			FROM `tabStock Entry Detail` d
			LEFT JOIN {ledger} sle ON sle.voucher_detail_no = d.name
			WHERE d.parent IN %(vouchers)s
			GROUP BY d.parent
			""",
			values,
			as_dict=True,
		):
			totals[r.voucher_no] = r.total
	return totals


def get_total_row(rows, precision):
	return {
		"voucher_no": _("Total"),
		"amount": flt(sum(r.amount for r in rows), precision),
		"is_total_row": 1,
	}


def get_summary(rows, filters, precision):
	if not rows:
		return []
	vouchers = {r.voucher_no for r in rows}
	without_wo = {r.voucher_no for r in rows if not r.work_order}
	qty_by_uom = {}
	for r in rows:
		qty_by_uom[r.stock_uom] = qty_by_uom.get(r.stock_uom, 0.0) + flt(r.stock_qty)
	qty_text = "; ".join(f"{flt(q, 3):,} {u}" for u, q in sorted(qty_by_uom.items()))
	total_value = flt(sum(r.amount for r in rows), precision)
	return [
		{"value": len(vouchers), "label": _("Total Vouchers"), "datatype": "Int", "indicator": "blue"},
		{"value": len(rows), "label": _("Total Item Rows"), "datatype": "Int", "indicator": "blue"},
		{"value": qty_text, "label": _("Total Quantity Issued (per stock UOM)"), "datatype": "Data", "indicator": "blue"},
		{"value": total_value, "label": _("Total Issue Value"), "datatype": "Currency", "indicator": "red"},
		{
			"value": len(without_wo),
			"label": _("Vouchers Without Work Order"),
			"datatype": "Int",
			"indicator": "orange" if without_wo else "green",
		},
	]


def get_chart(rows, precision):
	if not rows:
		return None
	by_month = {}
	for r in rows:
		k = month_key(r.posting_date)
		by_month[k] = by_month.get(k, 0.0) + r.amount
	keys = sorted(by_month)
	return {
		"data": {
			"labels": [month_label(k) for k in keys],
			"datasets": [{"name": _("Issue Value"), "values": [flt(by_month[k], precision) for k in keys]}],
		},
		"type": "bar",
		"colors": ["#e07b39"],
	}

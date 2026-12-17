"""Shared logic for the production consumption / cost reconciliation reports.

Reports built on this module
    * Material Issue Without Work Order
    * Production Consumption vs BOM
    * Monthly Production Cost Reconciliation

Verified ERPNext v15 facts this module relies on (checked against 15.78.1 source/schema):

* A Stock Entry is live only when ``docstatus = 1``. Cancelling sets ``docstatus = 2`` and flags its
  Stock Ledger / GL rows ``is_cancelled = 1``; an amendment is a *new* document (``amended_from``) so
  filtering ``docstatus = 1`` / ``is_cancelled = 0`` already drops the cancelled original.
* Raw-material consumption lives on ``Stock Entry Detail`` rows (``s_warehouse`` set, not
  ``is_finished_item``, not ``is_scrap_item``) of ``Manufacture`` and ``Material Consumption for
  Manufacture`` entries linked by ``Stock Entry.work_order`` -- the same rule ERPNext uses to fill
  ``Work Order Item.consumed_qty``. Job Card quantities are derived from those very entries, so Job
  Cards are not read separately (that would double count).
* ``Material Transfer for Manufacture`` only moves stock into the WIP warehouse; a return of unused
  material is the same purpose with ``is_return = 1``. It is reported as *transferred to WIP*, never as
  consumption.
* Work Order ``produced_qty`` = sum(``fg_completed_qty``) - sum(``process_loss_qty``) of Manufacture entries.
* Value truth = Stock Ledger Entry ``stock_value_difference`` joined on ``voucher_detail_no`` (it reflects
  repost/backdated valuation); ``Stock Entry Detail.basic_amount`` is only the fallback when a row has no
  ledger entry (e.g. non-stock item).
* Quantity comparisons use ``transfer_qty`` (stock UOM), so different transaction UOMs and UOM
  conversions never mix.
"""

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate

from monthly_production_report.stock_ledger import _tree_range

CONSUMPTION_PURPOSES = ("Manufacture", "Material Consumption for Manufacture")
WO_PURPOSES = ("Material Transfer for Manufacture", *CONSUMPTION_PURPOSES)
TRANSFER_PURPOSE = "Material Transfer for Manufacture"

# Consumption row statuses (colour mapping lives in the report JS files)
ST_NO_RECORD = "No recorded production consumption"
ST_NO_PRODUCTION = "No production recorded"
ST_NO_BOM = "BOM missing"
ST_NOT_IN_BOM = "Not in BOM (unplanned material)"
ST_UOM = "UOM mismatch - not compared"
ST_EXCESS = "Excess consumption"
ST_UNDER = "Under consumption"
ST_OK = "Within tolerance"


# --------------------------------------------------------------------------- #
# Generic helpers
# --------------------------------------------------------------------------- #
def money_precision():
	return cint(frappe.get_precision("Stock Entry Detail", "amount")) or 2


def validate_dates(filters):
	if not filters.get("company"):
		frappe.throw(_("Company is mandatory"))
	if not filters.get("from_date"):
		frappe.throw(_("From Date is mandatory"))
	if not filters.get("to_date"):
		frappe.throw(_("To Date is mandatory"))
	filters.from_date = getdate(filters.from_date)
	filters.to_date = getdate(filters.to_date)
	if filters.from_date > filters.to_date:
		frappe.throw(_("From Date cannot be greater than To Date"))
	# user-permission aware: refuse a company the user may not read
	if not frappe.has_permission("Company", "read", doc=filters.company):
		frappe.throw(_("You are not permitted to access company {0}").format(filters.company), frappe.PermissionError)


def warehouse_condition(column, warehouse, values, key="wh"):
	"""A group warehouse includes all of its children."""
	values[f"{key}_lft"], values[f"{key}_rgt"] = _tree_range("Warehouse", warehouse)
	return (
		f" AND {column} IN (SELECT w.name FROM `tabWarehouse` w "
		f"WHERE w.lft >= %({key}_lft)s AND w.rgt <= %({key}_rgt)s)"
	)


def item_group_condition(item_column, item_group, values, key="ig"):
	"""Item Group is a tree: a group includes all sub groups."""
	values[f"{key}_lft"], values[f"{key}_rgt"] = _tree_range("Item Group", item_group)
	return (
		f" AND {item_column} IN (SELECT i.name FROM `tabItem` i INNER JOIN `tabItem Group` g "
		f"ON g.name = i.item_group WHERE g.lft >= %({key}_lft)s AND g.rgt <= %({key}_rgt)s)"
	)


def ledger_by_detail_sql(values, date_from=None, date_to=None):
	"""Sub-select: one row per Stock Entry Detail with the ledger's outgoing / incoming value.

	Pre-aggregated by ``voucher_detail_no`` so joining it can never multiply a detail row.
	Rows that both leave and enter (a transfer row) contribute to both sides.
	"""
	cond = ""
	if date_from:
		values["sle_from"] = date_from
		cond += " AND sle.posting_date >= %(sle_from)s"
	if date_to:
		values["sle_to"] = date_to
		cond += " AND sle.posting_date <= %(sle_to)s"
	return f"""(
		SELECT sle.voucher_detail_no,
			SUM(CASE WHEN sle.stock_value_difference < 0 THEN -sle.stock_value_difference ELSE 0 END) AS out_val,
			SUM(CASE WHEN sle.stock_value_difference > 0 THEN sle.stock_value_difference ELSE 0 END) AS in_val
		FROM `tabStock Ledger Entry` sle
		WHERE sle.voucher_type = 'Stock Entry' AND sle.is_cancelled = 0
			AND sle.company = %(company)s {cond}
		GROUP BY sle.voucher_detail_no
	)"""


def out_value_expr(detail="d", ledger="sle"):
	"""Outgoing value of a detail row: ledger first, Stock Entry basic amount as fallback."""
	return f"CASE WHEN {ledger}.voucher_detail_no IS NULL THEN {detail}.basic_amount ELSE {ledger}.out_val END"


def in_value_expr(detail="d", ledger="sle"):
	return f"CASE WHEN {ledger}.voucher_detail_no IS NULL THEN {detail}.amount ELSE {ledger}.in_val END"


def chunks(seq, size=2000):
	seq = list(seq)
	for i in range(0, len(seq), size):
		yield seq[i : i + size]


def month_key(d):
	d = getdate(d)
	return d.strftime("%Y-%m")


def month_label(key):
	y, m = key.split("-")
	return getdate(f"{y}-{m}-01").strftime("%b %Y")


# --------------------------------------------------------------------------- #
# Work Order x BOM consumption comparison (single source of truth for reports 2 and 3)
# --------------------------------------------------------------------------- #
def work_order_conditions(wo_filters, values):
	"""Conditions on the *unaliased* ``tabWork Order`` (so get_match_cond can be appended)."""
	wo = "`tabWork Order`"
	cond = f" AND {wo}.docstatus = 1 AND {wo}.company = %(company)s"
	if wo_filters.get("work_order"):
		values["f_work_order"] = wo_filters.work_order
		cond += f" AND {wo}.name = %(f_work_order)s"
	if wo_filters.get("finished_good"):
		values["f_fg"] = wo_filters.finished_good
		cond += f" AND {wo}.production_item = %(f_fg)s"
	if wo_filters.get("bom"):
		values["f_bom"] = wo_filters.bom
		cond += f" AND {wo}.bom_no = %(f_bom)s"
	if wo_filters.get("status"):
		values["f_status"] = wo_filters.status
		cond += f" AND {wo}.status = %(f_status)s"
	if wo_filters.get("item_group"):
		cond += item_group_condition(f"{wo}.production_item", wo_filters.item_group, values, "wig")
	if wo_filters.get("warehouse"):
		w1 = warehouse_condition(f"{wo}.fg_warehouse", wo_filters.warehouse, values, "wfg")
		w2 = warehouse_condition(f"{wo}.wip_warehouse", wo_filters.warehouse, values, "wwip")
		cond += f" AND (1=1 {w1} OR 1=1 {w2})"
	return cond


def get_work_orders(company, to_date, from_date, wo_filters):
	from frappe.desk.reportview import get_match_cond

	values = {"company": company, "to_date": to_date}
	wo = "`tabWork Order`"
	cond = work_order_conditions(wo_filters, values)

	if from_date and not wo_filters.get("work_order"):
		values["from_date"] = from_date
		values["to_next"] = add_days(to_date, 1)
		purposes = ", ".join(frappe.db.escape(p) for p in WO_PURPOSES)
		# listed when planned in range OR when it had stock activity in range
		cond += f""" AND (
			({wo}.planned_start_date >= %(from_date)s AND {wo}.planned_start_date < %(to_next)s)
			OR EXISTS (SELECT 1 FROM `tabStock Entry` se2
				WHERE se2.work_order = {wo}.name AND se2.docstatus = 1 AND se2.purpose IN ({purposes})
					AND se2.posting_date BETWEEN %(from_date)s AND %(to_date)s)
		)"""

	cond += get_match_cond("Work Order")
	return frappe.db.sql(
		f"""
		SELECT {wo}.name, {wo}.planned_start_date, {wo}.production_item, {wo}.item_name, {wo}.bom_no,
			{wo}.qty, {wo}.produced_qty AS master_produced_qty, {wo}.status, {wo}.stock_uom,
			{wo}.skip_transfer, {wo}.use_multi_level_bom, {wo}.fg_warehouse, {wo}.wip_warehouse
		FROM {wo}
		WHERE 1 = 1 {cond}
		ORDER BY {wo}.planned_start_date, {wo}.name
		""",
		values,
		as_dict=True,
	)


def get_bom_standards(work_orders):
	"""{(bom, multi_level): {item_code: {per_unit, rate, uom}}} -- per FINISHED unit, in stock UOM.

	Rate = BOM line amount / BOM line stock qty, i.e. the BOM costing the user chose
	(Valuation Rate / Price List / Last Purchase Rate), expressed per stock UOM.
	"""
	by_mode = {0: set(), 1: set()}
	for wo in work_orders:
		if wo.bom_no:
			by_mode[1 if wo.use_multi_level_bom else 0].add(wo.bom_no)
	all_boms = by_mode[0] | by_mode[1]
	standards = {}
	if not all_boms:
		return standards

	quantity = {}
	for part in chunks(all_boms):
		for r in frappe.db.sql(
			"SELECT name, quantity FROM `tabBOM` WHERE name IN %(b)s", {"b": tuple(part)}, as_dict=True
		):
			quantity[r.name] = flt(r.quantity) or 1.0

	for multi_level, table in ((0, "BOM Item"), (1, "BOM Explosion Item")):
		boms = by_mode[multi_level]
		for part in chunks(boms):
			rows = frappe.db.sql(
				f"""
				SELECT parent AS bom, item_code, MAX(stock_uom) AS stock_uom,
					SUM(stock_qty) AS stock_qty, SUM(amount) AS amount
				FROM `tab{table}`
				WHERE parent IN %(b)s AND IFNULL(sourced_by_supplier, 0) = 0
					AND IFNULL(include_item_in_manufacturing, 1) = 1
				GROUP BY parent, item_code
				""",
				{"b": tuple(part)},
				as_dict=True,
			)
			for r in rows:
				per_unit = flt(r.stock_qty) / quantity.get(r.bom, 1.0)
				rate = flt(r.amount) / flt(r.stock_qty) if flt(r.stock_qty) else 0.0
				standards.setdefault((r.bom, multi_level), {})[r.item_code] = frappe._dict(
					per_unit=per_unit, rate=rate, uom=r.stock_uom
				)
	return standards


def classify(std_qty, std_cost, act_qty, act_cost, tolerance):
	"""Return (status, variance_pct) for a compared material row."""
	if flt(std_qty) <= 0 and flt(act_qty) > 0:
		return ST_EXCESS, None  # consumption without any standard / production
	if flt(std_cost) > 0:
		pct = (flt(act_cost) - flt(std_cost)) / flt(std_cost) * 100
	elif flt(std_qty) > 0:
		pct = (flt(act_qty) - flt(std_qty)) / flt(std_qty) * 100  # zero BOM rate: judge by quantity
	else:
		return ST_OK, None
	if pct > tolerance:
		return ST_EXCESS, pct
	if pct < -tolerance:
		return ST_UNDER, pct
	return ST_OK, pct


def get_work_order_comparison(
	company,
	to_date,
	from_date=None,
	measure_from=None,
	wo_filters=None,
	rm_item=None,
	cost_center=None,
	include_process_loss=False,
	tolerance=0.0,
):
	"""Compare actual consumption with the BOM for every selected Work Order.

	``from_date`` only selects Work Orders (planned or active in the range).
	``measure_from=None`` -> lifecycle view: everything posted up to ``to_date``.
	``measure_from`` set -> period view: only entries posted in [measure_from, to_date] are measured
	(pending quantity still uses everything up to ``to_date``).

	Returns ``list[dict]`` -- one dict per Work Order with a ``materials`` list.
	"""
	wo_filters = frappe._dict(wo_filters or {})
	precision = money_precision()
	work_orders = get_work_orders(company, to_date, from_date, wo_filters)
	if not work_orders:
		return []

	names = tuple(w.name for w in work_orders)
	standards = get_bom_standards(work_orders)

	values = {"company": company, "to_date": to_date}
	window = ""
	if measure_from:
		values["measure_from"] = measure_from
		window = " AND se.posting_date >= %(measure_from)s"
	ledger = ledger_by_detail_sql(values, measure_from, to_date)
	cc = ""
	if cost_center:
		values["cost_center"] = cost_center
		cc = " AND d.cost_center = %(cost_center)s"

	detail_rows = []
	for part in chunks(names, 1500):
		values["wos"] = tuple(part)
		detail_rows += frappe.db.sql(
			f"""
			SELECT se.name AS stock_entry, se.work_order, se.purpose, se.is_return, se.posting_date,
				d.item_code, d.original_item, d.is_finished_item, d.is_scrap_item,
				d.s_warehouse, d.t_warehouse, d.transfer_qty, d.stock_uom,
				d.basic_amount, d.amount, sle.voucher_detail_no AS has_ledger, sle.out_val, sle.in_val
			FROM `tabStock Entry` se
			INNER JOIN `tabStock Entry Detail` d ON d.parent = se.name
			LEFT JOIN {ledger} sle ON sle.voucher_detail_no = d.name
			WHERE se.docstatus = 1 AND se.work_order IN %(wos)s
				AND se.purpose IN ('Material Transfer for Manufacture', 'Manufacture',
					'Material Consumption for Manufacture')
				AND se.posting_date <= %(to_date)s {window} {cc}
			""",
			values,
			as_dict=True,
		)

	# header-level quantities (kept out of the detail join so they are never multiplied)
	hvalues = {"to_date": to_date, "from_date": measure_from or "1900-01-01"}
	header = {}
	for part in chunks(names, 1500):
		hvalues["wos"] = tuple(part)
		for r in frappe.db.sql(
			"""
			SELECT work_order,
				SUM(CASE WHEN posting_date >= %(from_date)s THEN fg_completed_qty - process_loss_qty ELSE 0 END) AS produced_window,
				SUM(CASE WHEN posting_date >= %(from_date)s THEN process_loss_qty ELSE 0 END) AS loss_window,
				SUM(CASE WHEN posting_date >= %(from_date)s THEN 1 ELSE 0 END) AS manufacture_entries,
				SUM(CASE WHEN posting_date >= %(from_date)s THEN total_additional_costs ELSE 0 END) AS additional_costs,
				SUM(fg_completed_qty - process_loss_qty) AS produced_to_date
			FROM `tabStock Entry`
			WHERE docstatus = 1 AND purpose = 'Manufacture' AND work_order IN %(wos)s
				AND posting_date <= %(to_date)s
			GROUP BY work_order
			""",
			hvalues,
			as_dict=True,
		):
			header[r.work_order] = r

	by_wo = {}
	for r in detail_rows:
		by_wo.setdefault(r.work_order, []).append(r)

	result = []
	for wo in work_orders:
		h = header.get(wo.name) or frappe._dict()
		produced_window = flt(h.get("produced_window"))
		loss_window = flt(h.get("loss_window"))
		produced_to_date = flt(h.get("produced_to_date"))
		basis_qty = produced_window + (loss_window if include_process_loss else 0)

		consumed, transferred, returned = {}, {}, {}
		scrap_val = fg_val = fg_qty = 0.0
		transfer_val = return_val = 0.0
		manufacture_ses, consumption_ses = set(), set()
		cons_rows = 0

		for r in by_wo.get(wo.name, []):
			if r.purpose == TRANSFER_PURPOSE:
				# a transfer row also has a target: its value is the incoming side
				val = flt(r.in_val) if r.has_ledger else flt(r.basic_amount)
				if r.is_return:
					returned[r.item_code] = returned.get(r.item_code, 0.0) + flt(r.transfer_qty)
					return_val += val
				else:
					transferred[r.item_code] = transferred.get(r.item_code, 0.0) + flt(r.transfer_qty)
					transfer_val += val
				continue

			if r.is_finished_item:
				fg_val += flt(r.in_val) if r.has_ledger else flt(r.amount)
				fg_qty += flt(r.transfer_qty)
				continue
			if r.is_scrap_item:
				scrap_val += flt(r.in_val) if r.has_ledger else flt(r.amount)
				continue
			if not r.s_warehouse:
				continue  # additional-cost style / target only rows are not consumption

			key = r.original_item or r.item_code  # a substitute item is judged against the BOM item
			c = consumed.setdefault(
				key, frappe._dict(qty=0.0, val=0.0, se_val=0.0, uoms=set(), ses=set(), has_ledger=True)
			)
			c.qty += flt(r.transfer_qty)
			c.val += flt(r.out_val) if r.has_ledger else flt(r.basic_amount)
			c.se_val += flt(r.basic_amount)
			c.uoms.add(r.stock_uom)
			c.ses.add(r.stock_entry)
			cons_rows += 1
			(manufacture_ses if r.purpose == "Manufacture" else consumption_ses).add(r.stock_entry)

		bom_map = standards.get((wo.bom_no, 1 if wo.use_multi_level_bom else 0)) if wo.bom_no else None
		keys = list(dict.fromkeys([*(bom_map or {}).keys(), *consumed.keys()]))
		if rm_item:
			keys = [k for k in keys if k == rm_item]
		keys.sort()

		materials = []
		for item in keys:
			std = (bom_map or {}).get(item)
			act = consumed.get(item)
			m = frappe._dict(
				item_code=item,
				uom=(std.uom if std else None) or (next(iter(act.uoms)) if act and act.uoms else None),
				transferred_qty=flt(transferred.get(item)) or None,
				returned_qty=flt(returned.get(item)) or None,
				stock_entries=sorted(act.ses) if act else [],
			)
			if std:
				m.per_unit = std.per_unit
				m.bom_rate = std.rate
				m.std_qty = std.per_unit * basis_qty
				m.std_cost = m.std_qty * std.rate
			else:
				m.per_unit = m.bom_rate = m.std_qty = m.std_cost = None

			if act:
				m.actual_qty = act.qty
				m.actual_cost = act.val
				m.se_cost = act.se_val
				m.actual_rate = act.val / act.qty if act.qty else None
			elif cons_rows:
				# this WO has recorded consumption for other materials: this one was genuinely not issued
				m.actual_qty, m.actual_cost, m.se_cost, m.actual_rate = 0.0, 0.0, 0.0, None
			else:
				m.actual_qty = m.actual_cost = m.se_cost = m.actual_rate = None  # unknown, not zero

			# ---- status ------------------------------------------------------------------
			if not wo.bom_no:
				m.status = ST_NO_BOM
			elif m.actual_qty is None:
				m.status = ST_NO_RECORD if produced_window > 0 or transferred.get(item) else ST_NO_PRODUCTION
			elif std is None:
				m.status = ST_NOT_IN_BOM
			elif act and std.uom and (act.uoms - {std.uom}):
				m.status = ST_UOM
			else:
				m.status, m.pct = classify(m.std_qty, m.std_cost, m.actual_qty, m.actual_cost, tolerance)
			m.setdefault("pct", None)

			comparable = m.status in (ST_EXCESS, ST_UNDER, ST_OK, ST_NOT_IN_BOM)
			if comparable and m.actual_qty is not None:
				m.qty_variance = m.actual_qty - flt(m.std_qty)
				m.cost_variance = m.actual_cost - flt(m.std_cost)
				if m.status == ST_NOT_IN_BOM:
					m.pct = None
			else:
				m.qty_variance = m.cost_variance = None
			materials.append(m)

		compared = [m for m in materials if m.cost_variance is not None]
		with_std = [m for m in materials if m.std_cost is not None]
		with_actual = [m for m in materials if m.actual_cost is not None]
		std_total = sum(m.std_cost for m in with_std)
		act_total = sum(m.actual_cost for m in with_actual)
		var_total = sum(m.cost_variance for m in compared)

		if not wo.bom_no:
			wo_status = ST_NO_BOM
		elif not cons_rows:
			wo_status = ST_NO_RECORD if (produced_window > 0 or transferred) else ST_NO_PRODUCTION
		elif any(m.status in (ST_EXCESS, ST_NOT_IN_BOM) for m in materials):
			wo_status = ST_EXCESS
		elif any(m.status == ST_UOM for m in materials):
			wo_status = ST_UOM
		elif any(m.status == ST_UNDER for m in materials):
			wo_status = ST_UNDER
		else:
			wo_status = ST_OK

		result.append(
			frappe._dict(
				wo,
				produced_window=produced_window,
				produced_to_date=produced_to_date,
				process_loss=loss_window,
				pending_qty=max(flt(wo.qty) - produced_to_date, 0.0),
				manufacture_entries=cint(h.get("manufacture_entries")),
				additional_costs=flt(h.get("additional_costs")),
				materials=materials,
				std_cost=flt(std_total, precision),
				actual_cost=flt(act_total, precision) if with_actual else None,
				cost_variance=flt(var_total, precision) if compared else None,
				excess_cost=flt(sum(max(m.cost_variance, 0) for m in compared), precision),
				variance_pct=(var_total / std_total * 100) if compared and std_total else None,
				fg_value=fg_val,
				fg_qty=fg_qty,
				scrap_value=scrap_val,
				transfer_value=transfer_val,
				return_value=return_val,
				consumption_se_value=sum(m.se_cost for m in with_actual),
				consumption_ledger_value=sum(m.actual_cost for m in with_actual),
				consumption_status=wo_status,
				manufacture_stock_entries=sorted(manufacture_ses),
				consumption_stock_entries=sorted(consumption_ses),
			)
		)
	return result

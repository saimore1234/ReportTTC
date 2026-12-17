"""Monthly Production Cost Reconciliation (Script Report).

Five sections, every figure from submitted data only (Stock Entry docstatus 1, ledger rows with
``is_cancelled = 0``):

A. Stock Movement Summary  -- Stock Ledger Entry ``stock_value_difference`` (the valuation truth).
   Opening = sum of all ledger rows before From Date; Closing = sum up to To Date;
   movements = rows inside the range. ``Opening + movements = Closing`` is checked and reported.
B. Production Summary      -- selected Work Orders (planned or active in range) and their Manufacture entries.
C. Material Consumption    -- standard BOM value vs actual consumption (shared engine with the
   "Production Consumption vs BOM" report), issues without a Work Order, R&D / internal, returns, excess.
D. Production Cost Analysis-- raw material (actual), operating cost (Stock Entry additional costs),
   subcontracting (Subcontracting Receipt service cost), scrap / process loss, finished goods value.
E. Reconciliation          -- each category shown three ways: Stock Entry (basic amount), Stock Ledger and
   GL Entry; the differences are listed, never forced to match.

Definitions
* Material Issues Without Work Order are *kept separate* from verified production consumption and are not
  production cost. Only Manufacture / Material Consumption for Manufacture rows of a Work Order are
  production consumption. Material Transfer (incl. for Manufacture) is a warehouse move, never consumption.
* Production Cost Variance = actual material consumption value - standard BOM value for the production
  measured in the period. In a monthly view material issued in one month may be used for production in the
  next, so read it together with the lifetime "Production Consumption vs BOM" report.
* GL is compared for Material Issue / Receipt / Transfer entries and for total Stock-account balance. Manufacture
  entries post the stock side net per account, so they are not split in GL. GL needs perpetual inventory and the
  GL Entry read permission; otherwise the GL column is blank with a warning.
* Cost Centre exists on Stock Entry rows and GL only: it is applied to Sections B-E (Stock Entry based) and
  cannot be applied to the Stock Ledger (Section A).
* Item Group / Warehouse scope the material rows (Sections A, C, E); for Sections B and D they select the
  Work Orders by finished good group / FG-or-WIP warehouse. Finished Good and Work Order filters scope
  only production (B-D).
"""

import json
import calendar
from datetime import date

import frappe
from frappe import _
from frappe.desk.reportview import get_match_cond
from frappe.utils import flt, getdate

from monthly_production_report.production_common import (
	CONSUMPTION_PURPOSES,
	chunks,
	get_work_order_comparison,
	in_value_expr,
	item_group_condition,
	ledger_by_detail_sql,
	money_precision,
	month_key,
	month_label,
	out_value_expr,
	validate_dates,
	warehouse_condition,
)

SE = "`tabStock Entry`"
SLE = "`tabStock Ledger Entry`"
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]

TRANSFER_PURPOSES = ("Material Transfer", "Send to Subcontractor", "Material Transfer for Manufacture")
PRODUCTION_PURPOSES = ("Manufacture", "Material Consumption for Manufacture", "Repack", "Disassemble")

S_OK, S_TOL, S_DIFF, S_MISSING, S_INFO = "Reconciled", "Within tolerance", "Difference", "Missing data", ""


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def execute(filters=None):
	filters = frappe._dict(filters or {})
	resolve_period(filters)
	validate_dates(filters)

	ctx = frappe._dict(
		f=filters,
		precision=money_precision(),
		tol=flt(filters.get("tolerance_percent")),
		warnings=[],
		can_gl=frappe.has_permission("GL Entry", "read"),
		row_filtered=bool(filters.get("item_group") or filters.get("warehouse") or filters.get("cost_center")),
	)
	ctx.gl_ok = ctx.can_gl and not ctx.row_filtered
	if not ctx.can_gl:
		ctx.warnings.append(_("You do not have read permission on GL Entry: GL columns are blank."))
	elif ctx.row_filtered:
		ctx.warnings.append(_("GL Entry is not split by item / warehouse: GL columns are blank while Item Group, Warehouse or Cost Center is filtered."))
	if filters.get("cost_center"):
		ctx.warnings.append(_("Cost Center cannot be applied to the Stock Ledger: Section A ignores it."))

	work_orders = get_work_order_comparison(
		company=filters.company,
		to_date=filters.to_date,
		from_date=filters.from_date,
		measure_from=filters.from_date,
		wo_filters={
			"work_order": filters.get("work_order"),
			"finished_good": filters.get("finished_good"),
			"item_group": filters.get("item_group"),
			"warehouse": filters.get("warehouse"),
		},
		cost_center=filters.get("cost_center"),
		tolerance=ctx.tol,
	)
	ctx.wos = work_orders

	rows = []
	section_a(ctx, rows)
	issues = get_issue_data(ctx)
	gl = get_gl_data(ctx)
	returns = get_returns_value(ctx)
	prod = production_totals(ctx)
	section_b(ctx, rows, prod)
	section_c(ctx, rows, prod, issues, returns)
	section_d(ctx, rows, prod)
	section_e(ctx, rows, prod, issues, gl, returns)

	monthly = get_monthly(ctx)
	message = "".join(f"<div class='text-warning'>&#9888; {frappe.utils.escape_html(w)}</div>" for w in ctx.warnings) or None
	return (
		get_columns(),
		rows,
		message,
		get_chart(ctx, monthly, prod),
		get_summary(ctx, issues, prod),
	)


def resolve_period(filters):
	"""Fiscal Year / Month filters set (or clamp) the date range."""
	fy = filters.get("fiscal_year")
	start = end = None
	if fy:
		start, end = frappe.db.get_value("Fiscal Year", fy, ["year_start_date", "year_end_date"])
		start, end = getdate(start), getdate(end)
		filters.from_date = max(getdate(filters.from_date), start) if filters.get("from_date") else start
		filters.to_date = min(getdate(filters.to_date), end) if filters.get("to_date") else end
	month = filters.get("month")
	if month:
		if month not in MONTHS:
			frappe.throw(_("Invalid Month: {0}").format(month))
		m = MONTHS.index(month) + 1
		if fy:
			year = next((y for y in (start.year, end.year) if start <= date(y, m, 1) <= end), None)
			if year is None:
				frappe.throw(_("{0} is not part of Fiscal Year {1}").format(month, fy))
		else:
			year = getdate(filters.get("from_date") or frappe.utils.nowdate()).year
		filters.from_date = date(year, m, 1)
		filters.to_date = date(year, m, calendar.monthrange(year, m)[1])


def get_columns():
	return [
		{"label": _("Section"), "fieldname": "section", "fieldtype": "Data", "width": 230},
		{"label": _("Metric"), "fieldname": "metric", "fieldtype": "Data", "width": 330},
		{"label": _("Count"), "fieldname": "count", "fieldtype": "Float", "precision": 2, "width": 90},
		{"label": _("Value (Stock Ledger basis)"), "fieldname": "value", "fieldtype": "Currency", "width": 160},
		{"label": _("Stock Entry Value"), "fieldname": "se_value", "fieldtype": "Currency", "width": 140},
		{"label": _("GL Value"), "fieldname": "gl_value", "fieldtype": "Currency", "width": 140},
		{"label": _("Difference"), "fieldname": "difference", "fieldtype": "Currency", "width": 130},
		{"label": _("Status"), "fieldname": "status", "fieldtype": "Data", "width": 130},
		{"label": _("Basis / Note"), "fieldname": "note", "fieldtype": "Data", "width": 420},
		{"label": _("Drill-down"), "fieldname": "drill", "fieldtype": "Data", "width": 110},
	]


def R(ctx, section, metric, value=None, count=None, se_value=None, gl_value=None, difference=None,
	status="", note="", drill=None, indent=1):
	p = ctx.precision
	rnd = lambda v: None if v is None else flt(v, p)
	return {
		"section": section, "metric": metric, "count": count, "value": rnd(value), "se_value": rnd(se_value),
		"gl_value": rnd(gl_value), "difference": rnd(difference), "status": status, "note": note,
		"drill": json.dumps(drill) if drill else None, "indent": indent,
	}


def header(title):
	return {"section": title, "metric": "", "is_header": 1, "indent": 0}


def recon_status(ctx, diff, base):
	"""Status of a difference: rounding noise is Reconciled; otherwise judged against the tolerance filter."""
	if diff is None:
		return S_MISSING
	if abs(diff) <= 0.5 * 10 ** -ctx.precision:
		return S_OK
	if base and abs(diff) / abs(base) * 100 <= ctx.tol:
		return S_TOL
	return S_DIFF


def drill_se(ctx, purpose=None, wo="any", extra=None):
	f = {"docstatus": 1, "company": ctx.f.company, "posting_date": ["Between", [str(ctx.f.from_date), str(ctx.f.to_date)]]}
	if purpose:
		f["purpose"] = purpose
	if wo == "none":
		f["work_order"] = ["is", "not set"]
	elif wo == "set":
		f["work_order"] = ["is", "set"]
	f.update(extra or {})
	return {"doctype": "Stock Entry", "filters": f}


def drill_gl(ctx, extra=None):
	f = {"voucher_type": "Stock Entry", "is_cancelled": 0, "company": ctx.f.company,
		"posting_date": ["Between", [str(ctx.f.from_date), str(ctx.f.to_date)]]}
	f.update(extra or {})
	return {"doctype": "GL Entry", "filters": f}


# --------------------------------------------------------------------------- #
# A. Stock movement (Stock Ledger)
# --------------------------------------------------------------------------- #
def ledger_conditions(ctx, values):
	f = ctx.f
	values.update(company=f.company, from_date=f.from_date, to_date=f.to_date)
	cond = f" AND {SLE}.is_cancelled = 0 AND {SLE}.company = %(company)s"
	if f.get("item_group"):
		cond += item_group_condition(f"{SLE}.item_code", f.item_group, values)
	if f.get("warehouse"):
		cond += warehouse_condition(f"{SLE}.warehouse", f.warehouse, values)
	return cond + get_match_cond("Stock Ledger Entry")


def section_a(ctx, rows):
	f, S = ctx.f, _("A. Stock Movement Summary")
	rows.append(header(S))
	values = {}
	cond = ledger_conditions(ctx, values)
	bal = frappe.db.sql(
		f"""
		SELECT SUM(CASE WHEN {SLE}.posting_date < %(from_date)s THEN {SLE}.stock_value_difference ELSE 0 END) AS opening,
			SUM({SLE}.stock_value_difference) AS closing
		FROM {SLE} WHERE {SLE}.posting_date <= %(to_date)s {cond}
		""",
		values, as_dict=True,
	)[0]
	moves = frappe.db.sql(
		f"""
		SELECT {SLE}.voucher_type, IFNULL(se.purpose, '') AS purpose, COUNT(DISTINCT {SLE}.voucher_no) AS vouchers,
			SUM(CASE WHEN {SLE}.stock_value_difference > 0 THEN {SLE}.stock_value_difference ELSE 0 END) AS in_val,
			SUM(CASE WHEN {SLE}.stock_value_difference < 0 THEN -{SLE}.stock_value_difference ELSE 0 END) AS out_val
		FROM {SLE}
		LEFT JOIN {SE} se ON {SLE}.voucher_type = 'Stock Entry' AND se.name = {SLE}.voucher_no
		WHERE {SLE}.posting_date BETWEEN %(from_date)s AND %(to_date)s {cond}
		GROUP BY {SLE}.voucher_type, se.purpose
		""",
		values, as_dict=True,
	)

	opening, closing = flt(bal.opening), flt(bal.closing)
	ctx.opening, ctx.closing = opening, closing
	rows.append(R(ctx, S, _("Opening Stock Value"), value=opening, note=_("Sum of all live ledger rows before From Date")))

	groups = {"receipt": [0, 0.0, 0.0], "issue": [0, 0.0, 0.0], "transfer": [0, 0.0, 0.0], "production": [0, 0.0, 0.0]}
	others = []
	for m in moves:
		if m.voucher_type == "Stock Entry" and m.purpose == "Material Receipt":
			k = "receipt"
		elif m.voucher_type == "Stock Entry" and m.purpose == "Material Issue":
			k = "issue"
		elif m.voucher_type == "Stock Entry" and m.purpose in TRANSFER_PURPOSES:
			k = "transfer"
		elif m.voucher_type == "Stock Entry" and m.purpose in PRODUCTION_PURPOSES:
			k = "production"
		else:
			others.append(m)
			continue
		g = groups[k]
		g[0] += m.vouchers
		g[1] += flt(m.in_val)
		g[2] += flt(m.out_val)

	net = 0.0
	def add(label, cnt, signed, note="", drill=None):
		nonlocal net
		net += signed
		rows.append(R(ctx, S, label, value=signed, count=cnt, note=note, drill=drill))

	rc, iss, tr, pr = groups["receipt"], groups["issue"], groups["transfer"], groups["production"]
	add(_("Material Receipts"), rc[0], rc[1] - rc[2], _("Stock Entry - Material Receipt (incoming value)"), drill_se(ctx, "Material Receipt"))
	add(_("Material Issues"), iss[0], iss[1] - iss[2], _("Stock Entry - Material Issue (shown as outgoing, negative)"), drill_se(ctx, "Material Issue"))
	add(_("Material Transfers - outgoing"), tr[0], -tr[2], _("Warehouse moves leave the source; not consumption"), drill_se(ctx, "Material Transfer"))
	add(_("Material Transfers - incoming"), tr[0], tr[1], _("Same vouchers, receiving side; incoming minus outgoing = valuation difference"))
	add(_("Production - materials consumed"), pr[0], -pr[2], _("Manufacture / Consumption / Repack / Disassemble, outgoing"), drill_se(ctx, "Manufacture"))
	add(_("Production - goods produced and scrap"), None, pr[1], _("Same entries, incoming (finished goods, scrap)"))
	for m in others:
		label = m.voucher_type if m.voucher_type != "Stock Entry" else f"Stock Entry - {m.purpose or _('Other')}"
		add(_("Other: {0}").format(label), m.vouchers, flt(m.in_val) - flt(m.out_val), _("Documents outside the groups above"))

	rows.append(R(ctx, S, _("Closing Stock Value (Stock Ledger)"), value=closing,
		note=_("Sum of all live ledger rows up to To Date"), drill={"doctype": "Stock Ledger Entry", "filters": {"company": f.company, "is_cancelled": 0, "posting_date": ["<=", str(f.to_date)]}}))
	expected = opening + net
	diff = closing - expected
	st = recon_status(ctx, diff, closing)
	rows.append(R(ctx, S, _("Check: Opening + movements - Closing"), value=expected, difference=diff, status=st,
		note=_("Must be nil. Opening + incoming - outgoing = Closing")))
	if st == S_DIFF:
		ctx.warnings.append(_("Stock movement does not reconcile: opening + movements differs from closing by {0}.").format(flt(diff, ctx.precision)))

	if ctx.gl_ok:
		gl_close = flt(frappe.db.sql(
			"""SELECT SUM(ge.debit - ge.credit) FROM `tabGL Entry` ge INNER JOIN `tabAccount` a ON a.name = ge.account
			WHERE ge.is_cancelled = 0 AND ge.company = %s AND ge.posting_date <= %s AND a.account_type = 'Stock'""",
			(f.company, f.to_date))[0][0])
		d = gl_close - closing
		rows.append(R(ctx, S, _("Closing Stock per GL (Stock accounts)"), value=closing, gl_value=gl_close, difference=d,
			status=recon_status(ctx, d, closing), drill=drill_gl(ctx, {"voucher_type": ["!=", ""]}),
			note=_("Ledger valuation vs accounting balance are separate: differences arise from perpetual inventory switched off, manual journals on stock accounts or pending reposts")))
		if recon_status(ctx, d, closing) == S_DIFF:
			ctx.warnings.append(_("Stock Ledger closing value differs from the GL balance of Stock accounts by {0}.").format(flt(d, ctx.precision)))


# --------------------------------------------------------------------------- #
# Stock Entry based data
# --------------------------------------------------------------------------- #
def detail_row_conditions(ctx, values, warehouse_column="d.s_warehouse"):
	f = ctx.f
	cond = ""
	if f.get("item_group"):
		cond += item_group_condition("d.item_code", f.item_group, values, "dig")
	if f.get("warehouse"):
		cond += warehouse_condition(warehouse_column, f.warehouse, values, "dwh")
	if f.get("cost_center"):
		values["cost_center"] = f.cost_center
		cond += " AND d.cost_center = %(cost_center)s"
	return cond


def rnd_condition(ctx, values):
	words = [w.strip() for w in (ctx.f.get("rnd_keywords") or "").split(",") if w.strip()]
	if not words:
		return None
	parts = []
	for i, w in enumerate(words):
		values[f"kw{i}"] = "%" + w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
		parts.append(
			f"(se.stock_entry_type LIKE %(kw{i})s OR IFNULL(d.cost_center, '') LIKE %(kw{i})s "
			f"OR IFNULL(d.expense_account, '') LIKE %(kw{i})s OR IFNULL(se.project, '') LIKE %(kw{i})s)"
		)
	return "(" + " OR ".join(parts) + ")"


def get_issue_data(ctx):
	"""Material Issue entries split by Work Order linkage: voucher count, SE value, ledger value, R&D value."""
	f = ctx.f
	values = {"company": f.company, "from_date": f.from_date, "to_date": f.to_date}
	ledger = ledger_by_detail_sql(values, f.from_date, f.to_date)
	rnd = rnd_condition(ctx, values)
	rnd_sql = f"SUM(CASE WHEN {rnd} THEN {out_value_expr()} ELSE 0 END)" if rnd else "NULL"
	cond = detail_row_conditions(ctx, values) + get_match_cond("Stock Entry")
	out = {0: frappe._dict(vouchers=0, se=0.0, led=0.0, rnd=None), 1: frappe._dict(vouchers=0, se=0.0, led=0.0, rnd=None)}
	for r in frappe.db.sql(
		f"""
		SELECT IF(IFNULL(se.work_order, '') = '', 0, 1) AS has_wo, COUNT(DISTINCT se.name) AS vouchers,
			SUM(d.basic_amount) AS se_val, SUM({out_value_expr()}) AS led_val, {rnd_sql} AS rnd_val
		FROM {SE} se
		INNER JOIN `tabStock Entry Detail` d ON d.parent = se.name
		LEFT JOIN {ledger} sle ON sle.voucher_detail_no = d.name
		WHERE se.docstatus = 1 AND se.purpose = 'Material Issue' AND se.company = %(company)s
			AND se.posting_date BETWEEN %(from_date)s AND %(to_date)s {cond.replace("`tabStock Entry`", "se")}
		GROUP BY has_wo
		""",
		values, as_dict=True,
	):
		out[r.has_wo] = frappe._dict(vouchers=r.vouchers, se=flt(r.se_val), led=flt(r.led_val),
			rnd=None if r.rnd_val is None else flt(r.rnd_val))
	return out


def get_gl_data(ctx):
	"""GL totals of Stock Entries by (purpose, linked to WO?, account type)."""
	if not ctx.gl_ok:
		return None
	f = ctx.f
	rows = frappe.db.sql(
		"""
		SELECT se.purpose, IF(IFNULL(se.work_order, '') = '', 0, 1) AS has_wo, a.account_type,
			SUM(ge.debit) AS debit, SUM(ge.credit) AS credit
		FROM `tabGL Entry` ge
		INNER JOIN `tabStock Entry` se ON ge.voucher_type = 'Stock Entry' AND se.name = ge.voucher_no
		INNER JOIN `tabAccount` a ON a.name = ge.account
		WHERE ge.is_cancelled = 0 AND se.docstatus = 1 AND ge.company = %(company)s
			AND ge.posting_date BETWEEN %(from_date)s AND %(to_date)s
		GROUP BY se.purpose, has_wo, a.account_type
		""",
		{"company": f.company, "from_date": f.from_date, "to_date": f.to_date}, as_dict=True,
	)
	return rows


def gl_stock_side(gl, purpose, has_wo=None, outgoing=True):
	"""Stock-account value of the GL for a purpose: credit-debit when stock leaves, debit-credit when it arrives."""
	if gl is None:
		return None
	total = 0.0
	for r in gl:
		if r.purpose == purpose and r.account_type == "Stock" and (has_wo is None or r.has_wo == has_wo):
			total += (flt(r.credit) - flt(r.debit)) if outgoing else (flt(r.debit) - flt(r.credit))
	return total


def get_returns_value(ctx):
	"""Stock returned: incoming ledger value of ``is_return`` Stock Entries (all purposes)."""
	f = ctx.f
	values = {"company": f.company, "from_date": f.from_date, "to_date": f.to_date}
	ledger = ledger_by_detail_sql(values, f.from_date, f.to_date)
	cond = detail_row_conditions(ctx, values, "d.t_warehouse") + get_match_cond("Stock Entry")
	row = frappe.db.sql(
		f"""
		SELECT COUNT(DISTINCT se.name) AS vouchers, SUM({in_value_expr()}) AS val
		FROM {SE} se INNER JOIN `tabStock Entry Detail` d ON d.parent = se.name
		LEFT JOIN {ledger} sle ON sle.voucher_detail_no = d.name
		WHERE se.docstatus = 1 AND se.is_return = 1 AND IFNULL(d.t_warehouse, '') != ''
			AND se.company = %(company)s AND se.posting_date BETWEEN %(from_date)s AND %(to_date)s
			{cond.replace("`tabStock Entry`", "se")}
		""",
		values, as_dict=True,
	)[0]
	return frappe._dict(vouchers=row.vouchers or 0, value=flt(row.val))


def get_subcontracting_cost(ctx):
	f = ctx.f
	if not frappe.db.exists("DocType", "Subcontracting Receipt") or not frappe.has_permission("Subcontracting Receipt", "read"):
		return None
	values = {"company": f.company, "from_date": f.from_date, "to_date": f.to_date}
	cond = ""
	if f.get("finished_good"):
		values["fg"] = f.finished_good
		cond = " AND i.item_code = %(fg)s"
	r = frappe.db.sql(
		f"""
		SELECT SUM(i.service_cost_per_qty * i.qty * IF(r.is_return = 1, -1, 1))
		FROM `tabSubcontracting Receipt Item` i INNER JOIN `tabSubcontracting Receipt` r ON r.name = i.parent
		WHERE r.docstatus = 1 AND r.company = %(company)s AND r.posting_date BETWEEN %(from_date)s AND %(to_date)s {cond}
		""", values)
	return flt(r[0][0])


def production_totals(ctx):
	"""Aggregate the per-Work-Order engine result."""
	t = frappe._dict(
		wo_count=len(ctx.wos), planned=0.0, produced=0.0, pending=0.0, entries=0, fg_value=0.0, std=0.0, std_compared=0.0,
		actual=0.0, cost_var=0.0, excess=0.0, scrap=0.0, loss_value=0.0, operating=0.0, transfer=0.0, wip_return=0.0,
		cons_se=0.0, cons_led=0.0, no_record=0,
	)
	for w in ctx.wos:
		t.planned += flt(w.qty)
		t.produced += w.produced_window
		t.pending += w.pending_qty
		t.entries += w.manufacture_entries
		t.fg_value += w.fg_value
		t.std += w.std_cost
		t.actual += w.actual_cost or 0
		t.excess += w.excess_cost
		t.scrap += w.scrap_value
		t.operating += w.additional_costs
		t.transfer += w.transfer_value
		t.wip_return += w.return_value
		t.cons_se += w.consumption_se_value
		t.cons_led += w.consumption_ledger_value
		if w.cost_variance is not None:
			t.cost_var += w.cost_variance
			t.std_compared += sum((m.std_cost or 0) for m in w.materials if m.cost_variance is not None)
		if w.consumption_status == "No recorded production consumption":
			t.no_record += 1
		if w.fg_qty and w.process_loss:
			t.loss_value += w.process_loss * w.fg_value / w.fg_qty
	t.subcontracting = get_subcontracting_cost(ctx)
	return t


# --------------------------------------------------------------------------- #
# B - E
# --------------------------------------------------------------------------- #
def section_b(ctx, rows, t):
	S = _("B. Production Summary")
	rows.append(header(S))
	wo_drill = {"doctype": "Work Order", "filters": {"company": ctx.f.company, "docstatus": 1}}
	rows.append(R(ctx, S, _("Total Work Orders (planned or active in period)"), count=t.wo_count, drill=wo_drill))
	rows.append(R(ctx, S, _("Planned Production Quantity"), count=t.planned, note=_("Sum of Work Order qty (stock UOM of each item)")))
	rows.append(R(ctx, S, _("Actual Produced Quantity (in period)"), count=t.produced, note=_("Manufacture entries in range: fg_completed_qty - process_loss_qty")))
	rows.append(R(ctx, S, _("Pending Production Quantity (to To Date)"), count=t.pending, note=_("max(Work Order qty - lifetime produced up to To Date, 0)")))
	rows.append(R(ctx, S, _("Manufacture Stock Entries"), count=t.entries, drill=drill_se(ctx, "Manufacture", "set")))
	rows.append(R(ctx, S, _("Total Finished Goods Receipt Value"), value=t.fg_value, note=_("Ledger value of finished-good rows of Manufacture entries"), drill=drill_se(ctx, "Manufacture", "set")))
	if t.no_record:
		ctx.warnings.append(_("{0} Work Order(s) have no recorded production consumption in this period.").format(t.no_record))


def section_c(ctx, rows, t, issues, returns):
	S = _("C. Material Consumption")
	rows.append(header(S))
	wo_i = issues[0]
	rows.append(R(ctx, S, _("Standard BOM Consumption Value"), value=t.std, note=_("BOM qty per unit x produced qty x BOM rate; materials in the BOM only")))
	rows.append(R(ctx, S, _("Actual Production Consumption Value"), value=t.actual, se_value=t.cons_se,
		note=_("Work Order linked Manufacture / Consumption entries; excludes Material Transfer for Manufacture"), drill=drill_se(ctx, "Manufacture", "set")))
	rows.append(R(ctx, S, _("Material Issue Without Work Order Value"), value=wo_i.led, count=wo_i.vouchers,
		note=_("Kept apart from production consumption; a missing link is not necessarily an error"), drill=drill_se(ctx, "Material Issue", "none")))
	keywords = (ctx.f.get("rnd_keywords") or "").strip()
	if keywords:
		rows.append(R(ctx, S, _("  of which R&D / Internal Consumption"), value=wo_i.rnd or 0,
			note=_("Issues without Work Order whose Stock Entry Type, cost centre, expense account or project matches: {0}").format(keywords)))
	else:
		rows.append(R(ctx, S, _("  of which R&D / Internal Consumption"), status=S_MISSING, note=_("Not identifiable: enter R&D Keywords in the filters")))
	rows.append(R(ctx, S, _("Material Returns"), value=returns.value, count=returns.vouchers,
		note=_("Incoming value of Stock Entries flagged Is Return"), drill=drill_se(ctx, None, "any", {"is_return": 1})))
	rows.append(R(ctx, S, _("Excess Consumption"), value=t.excess,
		note=_("Sum of positive cost variances per Work Order x material (over-use and unplanned materials)")))


def section_d(ctx, rows, t):
	S = _("D. Production Cost Analysis")
	rows.append(header(S))
	sub = t.subcontracting
	total_cost = t.actual + t.operating + (sub or 0)
	rows.append(R(ctx, S, _("Raw Material Cost (actual)"), value=t.actual))
	rows.append(R(ctx, S, _("Operating Cost"), value=t.operating,
		note=_("Additional costs of Manufacture entries (operating cost / other charges) where posted"),
		status=S_INFO if t.operating else S_MISSING))
	rows.append(R(ctx, S, _("Subcontracting Cost"), value=sub,
		note=_("Service cost of submitted Subcontracting Receipts") if sub is not None else _("Not available: no permission / module"),
		status=S_INFO if sub else S_MISSING))
	rows.append(R(ctx, S, _("Scrap / Wastage Value - scrap recovered"), value=t.scrap, note=_("Value of scrap rows of Manufacture entries (already credited against finished good cost by ERPNext)")))
	rows.append(R(ctx, S, _("Scrap / Wastage Value - process loss"), value=t.loss_value, note=_("Process loss qty x finished good unit value")))
	rows.append(R(ctx, S, _("Total Production Cost"), value=total_cost, note=_("Raw material + operating + subcontracting")))
	rows.append(R(ctx, S, _("Finished Goods Production Value"), value=t.fg_value, note=_("As posted to stock")))
	absorbed = (total_cost - t.scrap) - t.fg_value
	rows.append(R(ctx, S, _("Cost absorbed check: (Total cost - scrap) - FG value"), value=total_cost - t.scrap, se_value=None, difference=absorbed,
		status=recon_status(ctx, absorbed, t.fg_value),
		note=_("Differences reflect WIP / timing between months and costs not in this report; not an error by itself")))
	pct = (t.cost_var / t.std_compared * 100) if t.std_compared else None
	st = S_MISSING if pct is None else (S_TOL if abs(pct) <= ctx.tol else S_DIFF)
	rows.append(R(ctx, S, _("Production Cost Variance (actual material - standard BOM)"), value=t.cost_var, status=st,
		note=_("Positive = over standard; only materials with both a BOM standard and a recorded consumption")))
	r = R(ctx, S, _("Cost Variance %"), status=st, note=_("Variance / standard cost of compared materials"))
	r["count"] = flt(pct, 2) if pct is not None else None
	rows.append(r)


def section_e(ctx, rows, t, issues, gl, returns):
	S = _("E. Reconciliation")
	rows.append(header(S))
	i0, i1 = issues[0], issues[1]

	def line(label, se, led, glv, note, drill=None, count=None):
		# Difference column = the larger gap of (Stock Entry - Ledger) and (Ledger - GL)
		gaps = []
		if se is not None:
			gaps.append(se - led)
		if glv is not None:
			gaps.append(led - glv)
		d = max(gaps, key=abs) if gaps else None
		st = recon_status(ctx, d, led) if gaps else S_INFO
		rows.append(R(ctx, S, label, value=led, se_value=se, gl_value=glv, difference=d,
			status=st, note=note, drill=drill, count=count))
		return st

	tot_se, tot_led = i0.se + i1.se, i0.led + i1.led
	gl_issue = gl_stock_side(gl, "Material Issue")
	line(_("Total Material Issues"), tot_se, tot_led, gl_issue,
		_("Difference column: ledger - GL stock-account credit. Stock Entry vs ledger differences come from repost / backdating"),
		drill_se(ctx, "Material Issue"), i0.vouchers + i1.vouchers)
	line(_("Material Consumption Linked to Work Orders"), t.cons_se, t.cons_led, None,
		_("Manufacture / Consumption entries; GL posts these net per account so no GL split is possible"), drill_se(ctx, "Manufacture", "set"))
	line(_("Material Issues Without Work Orders"), i0.se, i0.led, gl_stock_side(gl, "Material Issue", 0),
		_("Material Issue entries with no Work Order reference"), drill_se(ctx, "Material Issue", "none"), i0.vouchers)
	if i1.vouchers:
		line(_("Material Issues Linked to a Work Order"), i1.se, i1.led, gl_stock_side(gl, "Material Issue", 1),
			_("Material Issue purpose entries that carry a Work Order"), drill_se(ctx, "Material Issue", "set"), i1.vouchers)
	rows.append(R(ctx, S, _("Material Transfers to WIP (Material Transfer for Manufacture)"), value=t.transfer,
		note=_("Warehouse move into WIP - not consumption; shown for flow, selected Work Orders only"),
		drill=drill_se(ctx, "Material Transfer for Manufacture", "set")))
	rows.append(R(ctx, S, _("Material Returned from WIP"), value=t.wip_return, note=_("Material Transfer for Manufacture returns of selected Work Orders")))
	rows.append(R(ctx, S, _("Material Returned (all return entries)"), value=returns.value, count=returns.vouchers))
	rows.append(R(ctx, S, _("Finished Goods Produced"), value=t.fg_value, drill=drill_se(ctx, "Manufacture", "set")))

	# Stock Adjustment accounts of Stock Entries (accounting view)
	if gl is not None:
		dr = sum(flt(r.debit) for r in gl if r.account_type == "Stock Adjustment")
		cr = sum(flt(r.credit) for r in gl if r.account_type == "Stock Adjustment")
		other_dr = sum(flt(r.debit) for r in gl if r.purpose == "Material Issue" and r.account_type not in ("Stock", "Stock Adjustment"))
		rows.append(R(ctx, S, _("GL - Stock Adjustment accounts: debit (Stock Entries)"), gl_value=dr, drill=drill_gl(ctx)))
		rows.append(R(ctx, S, _("GL - Stock Adjustment accounts: credit (Stock Entries)"), gl_value=cr))
		rows.append(R(ctx, S, _("GL - Net Stock Adjustment debit"), gl_value=dr - cr))
		rows.append(R(ctx, S, _("GL - Material Issues debited to other (non Stock Adjustment) accounts"), gl_value=other_dr,
			note=_("Explains Stock Entry vs Stock Adjustment differences: issues can post to any expense account")))
		if gl_issue is not None and tot_led and not gl_issue:
			ctx.warnings.append(_("No GL entries found for Material Issues while the ledger shows issues: perpetual inventory may be disabled for this company."))

	unrec = (t.cons_se - t.cons_led) + (i0.se - i0.led) + (i1.se - i1.led)
	st = recon_status(ctx, unrec, tot_led + t.cons_led)
	rows.append(R(ctx, S, _("Unreconciled Consumption Value"), difference=unrec, status=st,
		note=_("Stock Entry value - Stock Ledger value over all consumption categories; nil when entries and ledger agree")))
	if st == S_DIFF:
		ctx.warnings.append(_("Consumption does not reconcile between Stock Entries and the Stock Ledger (difference {0}).").format(flt(unrec, ctx.precision)))


# --------------------------------------------------------------------------- #
# Monthly series, KPIs, charts
# --------------------------------------------------------------------------- #
def get_monthly(ctx):
	f = ctx.f
	months = {}
	def bucket(k):
		return months.setdefault(k, {"issue": 0.0, "issue_no_wo": 0.0, "consumption": 0.0, "fg_value": 0.0, "fg_qty": 0.0})

	values = {"company": f.company, "from_date": f.from_date, "to_date": f.to_date}
	ledger = ledger_by_detail_sql(values, f.from_date, f.to_date)
	cond = detail_row_conditions(ctx, values) + get_match_cond("Stock Entry")
	for r in frappe.db.sql(
		f"""
		SELECT DATE_FORMAT(se.posting_date, '%%Y-%%m') AS ym, SUM({out_value_expr()}) AS val,
			SUM(CASE WHEN IFNULL(se.work_order, '') = '' THEN {out_value_expr()} ELSE 0 END) AS no_wo
		FROM {SE} se INNER JOIN `tabStock Entry Detail` d ON d.parent = se.name
		LEFT JOIN {ledger} sle ON sle.voucher_detail_no = d.name
		WHERE se.docstatus = 1 AND se.purpose = 'Material Issue' AND se.company = %(company)s
			AND se.posting_date BETWEEN %(from_date)s AND %(to_date)s {cond.replace("`tabStock Entry`", "se")}
		GROUP BY ym
		""", values, as_dict=True):
		b = bucket(r.ym)
		b["issue"], b["issue_no_wo"] = flt(r.val), flt(r.no_wo)

	groups = {}
	names = [w.name for w in ctx.wos]
	for part in chunks(names, 1500):
		v = {"company": f.company, "from_date": f.from_date, "to_date": f.to_date, "wos": tuple(part)}
		ledger = ledger_by_detail_sql(v, f.from_date, f.to_date)
		cc = ""
		if f.get("cost_center"):
			v["cost_center"] = f.cost_center
			cc = " AND d.cost_center = %(cost_center)s"
		for r in frappe.db.sql(
			f"""
			SELECT DATE_FORMAT(se.posting_date, '%%Y-%%m') AS ym, i.item_group,
				SUM(CASE WHEN se.purpose IN ('Manufacture', 'Material Consumption for Manufacture')
					AND IFNULL(d.s_warehouse, '') != '' AND IFNULL(d.is_finished_item, 0) = 0 AND IFNULL(d.is_scrap_item, 0) = 0
					THEN {out_value_expr()} ELSE 0 END) AS cons,
				SUM(CASE WHEN se.purpose = 'Manufacture' AND d.is_finished_item = 1 THEN {in_value_expr()} ELSE 0 END) AS fg_val,
				SUM(CASE WHEN se.purpose = 'Manufacture' AND d.is_finished_item = 1 THEN d.transfer_qty ELSE 0 END) AS fg_qty
			FROM {SE} se INNER JOIN `tabStock Entry Detail` d ON d.parent = se.name
			LEFT JOIN `tabItem` i ON i.name = d.item_code
			LEFT JOIN {ledger} sle ON sle.voucher_detail_no = d.name
			WHERE se.docstatus = 1 AND se.work_order IN %(wos)s AND se.posting_date BETWEEN %(from_date)s AND %(to_date)s {cc}
			GROUP BY ym, i.item_group
			""", v, as_dict=True):
			b = bucket(r.ym)
			b["consumption"] += flt(r.cons)
			b["fg_value"] += flt(r.fg_val)
			b["fg_qty"] += flt(r.fg_qty)
			if flt(r.cons):
				groups[r.item_group or _("No Item Group")] = groups.get(r.item_group or _("No Item Group"), 0.0) + flt(r.cons)
	ctx.groups = groups
	return months


def get_summary(ctx, issues, t):
	tol = ctx.tol
	pct = (t.cost_var / t.std_compared * 100) if t.std_compared else None
	var_ind = "orange" if pct is None else ("green" if abs(pct) <= tol else "red")
	i0, i1 = issues[0], issues[1]
	return [
		{"value": flt(i0.led + i1.led, ctx.precision), "label": _("Total Material Issue Value"), "datatype": "Currency", "indicator": "blue"},
		{"value": flt(i0.led, ctx.precision), "label": _("Issue Value Without Work Order"), "datatype": "Currency", "indicator": "orange" if i0.led else "green"},
		{"value": flt(t.actual, ctx.precision), "label": _("Actual Production Consumption"), "datatype": "Currency", "indicator": "blue"},
		{"value": flt(t.fg_value, ctx.precision), "label": _("Finished Goods Production Value"), "datatype": "Currency", "indicator": "green"},
		{"value": flt(t.cost_var, ctx.precision), "label": _("Total Production Cost Variance"), "datatype": "Currency", "indicator": var_ind},
	]


def get_chart(ctx, monthly, t, limit=15):
	keys = sorted(monthly)
	if not keys:
		return None
	p = ctx.precision
	labels = [month_label(k) for k in keys]
	wos = sorted([w for w in ctx.wos if w.cost_variance is not None], key=lambda w: abs(w.cost_variance), reverse=True)[:limit]
	return {
		"data": {"labels": labels, "datasets": [
			{"name": _("Material Issue"), "values": [flt(monthly[k]["issue"], p) for k in keys]},
			{"name": _("Production Consumption"), "values": [flt(monthly[k]["consumption"], p) for k in keys]},
		]},
		"type": "bar",
		"colors": ["#e07b39", "#4f7cff"],
		"extra": {
			"months": labels,
			"fg_value": [flt(monthly[k]["fg_value"], p) for k in keys],
			"fg_qty": [flt(monthly[k]["fg_qty"], 3) for k in keys],
			"wo_labels": [w.name for w in wos],
			"wo_standard": [flt(w.std_cost, p) for w in wos],
			"wo_actual": [flt(w.actual_cost, p) for w in wos],
			"wo_variance": [flt(w.cost_variance, p) for w in wos],
			"group_labels": list(ctx.groups.keys()),
			"group_values": [flt(v, p) for v in ctx.groups.values()],
		},
	}

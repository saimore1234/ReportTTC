"""Read-only validation of the three production reports against raw Stock Ledger / GL totals.

Run on the site that holds the real data (nothing is written):

    bench --site <site> execute monthly_production_report.validation.run \
        --kwargs '{"company": "Tint Tech Coatings Private Limited"}'

Defaults to August 2026. The reference figures below are *expectations to compare against*, supplied by the
business; they are never used to compute a report value. Every line prints: reference, found in the database,
the report's figure and the difference, so a mismatch is explained rather than forced.
"""

import frappe
from frappe.utils import flt

REFERENCE = {
	"Material Issue": {"vouchers": 494, "value": 60707203.40},
	"Material Transfer": {"vouchers": 13, "value": 92063.63},
	"Material Receipt": {"vouchers": 538, "value": 46892220.31},
	"Stock Adjustment debit": 60702597.31,
	"Stock Adjustment credit": 46892220.32,
	"Net Stock Adjustment debit": 13810376.99,
}


def run(company, from_date="2026-08-01", to_date="2026-08-31"):
	frappe.set_user("Administrator")
	out = []

	def say(line=""):
		out.append(line)
		print(line)

	say(f"Validation for {company}  {from_date} .. {to_date}\n")

	# --- Stock Entry vs Stock Ledger, by purpose -------------------------------------------------
	say("1. Stock Entry (submitted) vs Stock Ledger (is_cancelled = 0), by purpose")
	se = {
		r.purpose: r
		for r in frappe.db.sql(
			"""SELECT se.purpose, COUNT(DISTINCT se.name) vouchers,
				SUM(d.basic_amount) se_value
			FROM `tabStock Entry` se JOIN `tabStock Entry Detail` d ON d.parent = se.name
			WHERE se.docstatus = 1 AND se.company = %s AND se.posting_date BETWEEN %s AND %s
				AND IFNULL(d.s_warehouse, '') != '' GROUP BY se.purpose""",
			(company, from_date, to_date), as_dict=True)
	}
	se_in = {
		r.purpose: r
		for r in frappe.db.sql(
			"""SELECT se.purpose, COUNT(DISTINCT se.name) vouchers, SUM(d.basic_amount) se_value
			FROM `tabStock Entry` se JOIN `tabStock Entry Detail` d ON d.parent = se.name
			WHERE se.docstatus = 1 AND se.company = %s AND se.posting_date BETWEEN %s AND %s
				AND IFNULL(d.t_warehouse, '') != '' GROUP BY se.purpose""",
			(company, from_date, to_date), as_dict=True)
	}
	led = {
		r.purpose: r
		for r in frappe.db.sql(
			"""SELECT se.purpose, COUNT(DISTINCT se.name) vouchers,
				SUM(CASE WHEN sle.stock_value_difference < 0 THEN -sle.stock_value_difference ELSE 0 END) out_val,
				SUM(CASE WHEN sle.stock_value_difference > 0 THEN sle.stock_value_difference ELSE 0 END) in_val
			FROM `tabStock Ledger Entry` sle JOIN `tabStock Entry` se ON se.name = sle.voucher_no
			WHERE sle.voucher_type = 'Stock Entry' AND sle.is_cancelled = 0 AND se.docstatus = 1
				AND sle.company = %s AND sle.posting_date BETWEEN %s AND %s GROUP BY se.purpose""",
			(company, from_date, to_date), as_dict=True)
	}
	for purpose, side in (("Material Issue", "out"), ("Material Transfer", "out"), ("Material Receipt", "in")):
		ref = REFERENCE[purpose]
		l = led.get(purpose)
		s = (se if side == "out" else se_in).get(purpose)
		l_val = flt(l.out_val if side == "out" else l.in_val) if l else 0.0
		say(f"  {purpose:<18} reference {ref['vouchers']:>4} vouchers / {ref['value']:>16,.2f}")
		say(f"  {'':<18} Stock Entry    {s.vouchers if s else 0:>4} vouchers / {flt(s.se_value) if s else 0:>16,.2f}")
		say(f"  {'':<18} Stock Ledger   {l.vouchers if l else 0:>4} vouchers / {l_val:>16,.2f}   diff vs reference {l_val - ref['value']:,.2f}")
	tin = flt(led.get("Material Transfer").in_val) if led.get("Material Transfer") else 0.0
	say(f"  Material Transfer incoming (ledger): {tin:,.2f}  (reference {REFERENCE['Material Transfer']['value']:,.2f})\n")

	# --- GL ---------------------------------------------------------------------------------------
	say("2. GL Entry (is_cancelled = 0) on Stock Entries, by account type")
	gl = frappe.db.sql(
		"""SELECT se.purpose, a.account_type, SUM(ge.debit) debit, SUM(ge.credit) credit
		FROM `tabGL Entry` ge JOIN `tabStock Entry` se ON ge.voucher_type = 'Stock Entry' AND se.name = ge.voucher_no
		JOIN `tabAccount` a ON a.name = ge.account
		WHERE ge.is_cancelled = 0 AND se.docstatus = 1 AND ge.company = %s AND ge.posting_date BETWEEN %s AND %s
		GROUP BY se.purpose, a.account_type ORDER BY se.purpose, a.account_type""",
		(company, from_date, to_date), as_dict=True)
	for r in gl:
		say(f"  {r.purpose:<36} {r.account_type or '(none)':<18} Dr {flt(r.debit):>16,.2f}  Cr {flt(r.credit):>16,.2f}")
	dr = sum(flt(r.debit) for r in gl if r.account_type == "Stock Adjustment")
	cr = sum(flt(r.credit) for r in gl if r.account_type == "Stock Adjustment")
	say("")
	for label, found, key in (
		("Stock Adjustment debit", dr, "Stock Adjustment debit"),
		("Stock Adjustment credit", cr, "Stock Adjustment credit"),
		("Net Stock Adjustment debit", dr - cr, "Net Stock Adjustment debit"),
	):
		say(f"  {label:<28} reference {REFERENCE[key]:>16,.2f}   GL {found:>16,.2f}   diff {found - REFERENCE[key]:,.2f}")

	# --- Explanation of Stock Entry vs GL gaps ----------------------------------------------------
	say("\n3. Why Stock Entry totals and GL totals can differ (evidence from this database)")
	issue_gl_other = sum(flt(r.debit) for r in gl if r.purpose == "Material Issue" and r.account_type not in ("Stock", "Stock Adjustment"))
	say(f"  Material Issue debited to accounts that are not 'Stock Adjustment' type: {issue_gl_other:,.2f}")
	no_gl = frappe.db.sql(
		"""SELECT COUNT(*) FROM `tabStock Entry` se WHERE se.docstatus = 1 AND se.company = %s
		AND se.posting_date BETWEEN %s AND %s AND NOT EXISTS (SELECT 1 FROM `tabGL Entry` g
		WHERE g.voucher_type = 'Stock Entry' AND g.voucher_no = se.name AND g.is_cancelled = 0)""",
		(company, from_date, to_date))[0][0]
	say(f"  Submitted Stock Entries with no GL entry at all (zero value / perpetual inventory off): {no_gl}")
	zero = frappe.db.sql(
		"""SELECT COUNT(DISTINCT se.name) FROM `tabStock Entry` se JOIN `tabStock Entry Detail` d ON d.parent = se.name
		WHERE se.docstatus = 1 AND se.company = %s AND se.posting_date BETWEEN %s AND %s AND se.purpose = 'Material Issue'
		AND d.basic_amount = 0""", (company, from_date, to_date))[0][0]
	say(f"  Material Issue vouchers containing zero-value rows: {zero}")
	say("  Other causes: backdated entries repriced by Repost Item Valuation (ledger moves, Stock Entry rate does not),")
	say("  rounding at row level, entries posted to a different company/fiscal year, manual journals on stock accounts.\n")

	# --- Reports ----------------------------------------------------------------------------------
	say("4. The three reports for the same period")
	from monthly_production_report.monthly_production_report.report.material_issue_without_work_order import (
		material_issue_without_work_order as r1,
	)
	from monthly_production_report.monthly_production_report.report.monthly_production_cost_reconciliation import (
		monthly_production_cost_reconciliation as r3,
	)
	from monthly_production_report.monthly_production_report.report.production_consumption_vs_bom import (
		production_consumption_vs_bom as r2,
	)

	f = {"company": company, "from_date": from_date, "to_date": to_date, "tolerance_percent": 5}
	res1 = r1.execute(dict(f, work_order_linkage="All"))
	total1 = [r for r in res1[1] if r.get("is_total_row")]
	say(f"  Report 1 (all Material Issues): {len({r['voucher_no'] for r in res1[1] if not r.get('is_total_row')})} vouchers, "
		f"value {flt(total1[0]['amount']) if total1 else 0:,.2f}  vs ledger {flt(led.get('Material Issue').out_val) if led.get('Material Issue') else 0:,.2f}")
	res2 = r2.execute(dict(f))
	say(f"  Report 2: {sum(1 for r in res2[1] if r.get('is_work_order_row'))} Work Orders, summary: "
		+ "; ".join(f"{s['label']}={s['value']}" for s in res2[4]))
	res3 = r3.execute(dict(f))
	say("  Report 3 reconciliation section:")
	for r in res3[1]:
		if (r.get("section") or "").startswith(("A.", "E.")) and r.get("metric"):
			say(f"    {r['metric']:<62} value {r.get('value')!s:>16}  SE {r.get('se_value')!s:>16}  GL {r.get('gl_value')!s:>16}  {r.get('status') or ''}")
	if res3[2]:
		say("  Warnings: " + res3[2])
	return "\n".join(out)

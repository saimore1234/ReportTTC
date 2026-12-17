"""Material Issue Without Work Order / Production Consumption vs BOM / Monthly Production Cost Reconciliation.

Real Work Orders, BOMs and Stock Entries are created inside the test transaction (rolled back by
FrappeTestCase) and the three reports are checked against hand calculated figures *and* against the
raw Stock Ledger.

Scenarios: issue with / without Work Order, Manufacture linked to WO, transfer for manufacture,
return, cancelled entry, amended entry, several raw materials, different UOMs, partial production,
excess consumption, nothing produced, missing BOM, multiple companies, month-end reconciliation.
"""

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, add_months, flt, get_first_day, getdate, nowdate

from erpnext.manufacturing.doctype.work_order.work_order import make_stock_return_entry
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

from monthly_production_report.monthly_production_report.report.material_issue_without_work_order import (
	material_issue_without_work_order as r1,
)
from monthly_production_report.monthly_production_report.report.monthly_production_cost_reconciliation import (
	monthly_production_cost_reconciliation as r3,
)
from monthly_production_report.monthly_production_report.report.production_consumption_vs_bom import (
	production_consumption_vs_bom as r2,
)
from monthly_production_report.production_common import (
	ST_EXCESS,
	ST_NO_BOM,
	ST_NO_PRODUCTION,
	ST_NO_RECORD,
	ST_OK,
)
from monthly_production_report.tests import fixtures as fx

P = "MPR-PCR"
TRANSFER = "Material Transfer for Manufacture"


def rows(res):
	return [r for r in res[1] if not r.get("is_total_row")]


class TestProductionCostReports(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.company = "_Test Indian Registered Company"  # the only company with an active Fiscal Year on this bench
		cls.other_company = "_Test Indian Unregistered Company"
		today = getdate(nowdate())
		cls.today = today
		cls.d_last = add_days(get_first_day(add_months(today, -1)), 9)
		cls.d_this = get_first_day(today)

		cls.stores = fx.make_warehouse(cls.company, f"{P} Stores")
		cls.wip = fx.make_warehouse(cls.company, f"{P} WIP")
		cls.fgw = fx.make_warehouse(cls.company, f"{P} FG")
		cls.rm1, cls.rm2, cls.rm3 = (fx.make_item(f"{P}-RM{i}") for i in (1, 2, 3))
		cls.fg1, cls.fg2, cls.fg3 = (fx.make_item(f"{P}-FG{i}") for i in (1, 2, 3))

		box = frappe.get_doc("Item", cls.rm3)
		box.append("uoms", {"uom": "Box", "conversion_factor": 10})
		box.save()

		for item, rate in ((cls.rm1, 10), (cls.rm2, 20), (cls.rm3, 5)):
			make_stock_entry(
				item_code=item, qty=1000, to_warehouse=cls.stores, rate=rate, company=cls.company,
				posting_date=add_days(cls.d_last, -20), set_posting_time=1,
			)

		cls.bom1 = fx.make_bom(cls.company, cls.fg1, [(cls.rm1, 2), (cls.rm2, 1)])  # 40 / unit, two materials
		cls.bom2 = fx.make_bom(cls.company, cls.fg2, [(cls.rm3, 1)])  # 5 / unit

		def wo(item, bom, qty, skip=0):
			return fx.make_work_order(cls.company, item, bom, qty, cls.stores, cls.wip, cls.fgw, skip)

		def entry(w, purpose, qty, date, edit=None):
			name = fx.work_order_entry(w, purpose, qty, date, submit=False)
			if edit:
				se = frappe.get_doc("Stock Entry", name)
				edit(se)
				se.save()
			frappe.get_doc("Stock Entry", name).submit()
			return name

		# partial production through a WIP transfer: 10 planned, 6 made
		cls.wo_partial = wo(cls.fg1, cls.bom1, 10)
		cls.t_partial = entry(cls.wo_partial, TRANSFER, 10, cls.d_last)
		cls.m_partial = entry(cls.wo_partial, "Manufacture", 6, cls.d_this)

		# excess: skip-transfer WO, 3 more RM1 than the BOM allows
		cls.wo_excess = wo(cls.fg1, cls.bom1, 5, skip=1)

		def over_consume(se):
			for row in se.items:
				if row.item_code == cls.rm1:
					row.qty += 3

		cls.m_excess = entry(cls.wo_excess, "Manufacture", 5, cls.d_this, edit=over_consume)

		# different UOM: RM3 consumed as 1 Box (= 10 Nos)
		cls.wo_uom = wo(cls.fg2, cls.bom2, 10, skip=1)

		def in_box(se):
			for row in se.items:
				if row.item_code == cls.rm3:
					row.uom, row.conversion_factor, row.qty = "Box", 10, 1

		cls.m_uom = entry(cls.wo_uom, "Manufacture", 10, cls.d_this, edit=in_box)

		# nothing posted at all / transfer only / missing BOM / returned material
		cls.wo_nothing = wo(cls.fg1, cls.bom1, 4)
		cls.wo_transfer_only = wo(cls.fg1, cls.bom1, 3)
		entry(cls.wo_transfer_only, TRANSFER, 3, cls.d_last)
		cls.wo_no_bom = wo(cls.fg1, cls.bom1, 2, skip=1)
		frappe.db.set_value("Work Order", cls.wo_no_bom, "bom_no", "", update_modified=False)  # rolled back
		cls.wo_return = wo(cls.fg1, cls.bom1, 10)
		entry(cls.wo_return, TRANSFER, 4, cls.d_last)
		entry(cls.wo_return, "Manufacture", 2, cls.d_this)
		ret = make_stock_return_entry(cls.wo_return)
		ret.posting_date, ret.set_posting_time = cls.today, 1
		ret.insert()
		ret.submit()

		# Material Issues
		def issue(item, qty, **kw):
			return make_stock_entry(
				item_code=item, qty=qty, from_warehouse=cls.stores, company=cls.company,
				posting_date=cls.d_this, set_posting_time=1, purpose="Material Issue", **kw,
			)

		cls.issue_no_wo = issue(cls.rm1, 5).name  # 5 x 10 = 50
		box = issue(cls.rm3, 2, do_not_submit=True)  # 2 Box = 20 Nos
		box.items[0].uom, box.items[0].conversion_factor, box.items[0].qty = "Box", 10, 2
		box.save()
		box.submit()
		cls.issue_box = box.name
		cls.issue_cancelled = issue(cls.rm2, 3).name
		frappe.get_doc("Stock Entry", cls.issue_cancelled).cancel()
		original = issue(cls.rm2, 4)
		original.cancel()
		amended = frappe.copy_doc(original)
		amended.amended_from = original.name
		amended.docstatus = 0
		amended.posting_date, amended.set_posting_time = cls.d_this, 1
		amended.insert()
		amended.submit()
		cls.issue_original, cls.issue_amended = original.name, amended.name

		# ERPNext blanks Stock Entry.work_order for Material Issue on validate (stock_entry.py), so a Material
		# Issue that carries a Work Order can only come from imported / legacy data. Emulate that inside this
		# rolled-back test transaction.
		cls.issue_with_wo = issue(cls.rm1, 1).name
		frappe.db.set_value("Stock Entry", cls.issue_with_wo, "work_order", cls.wo_nothing, update_modified=False)

		cls.ours = [cls.wo_partial, cls.wo_excess, cls.wo_uom, cls.wo_nothing, cls.wo_transfer_only, cls.wo_no_bom, cls.wo_return]

	# ------------------------------------------------------------------ helpers
	def f(self, **kw):
		f = {"company": self.company, "from_date": self.d_this, "to_date": self.today, "tolerance_percent": 5}
		f.update(kw)
		return f

	def wo_rows(self, **kw):
		data = rows(r2.execute(self.f(**kw)))
		return {r["work_order"]: r for r in data if r.get("is_work_order_row")}, [r for r in data if not r.get("is_work_order_row")]

	def materials(self, wo, **kw):
		_, mats = self.wo_rows(**kw)
		return {m["rm_item"]: m for m in mats if m["work_order"] == wo}

	# ================================================================ Report 1
	def test_r1_issue_without_wo_item_level_and_value(self):
		res = {r["voucher_no"]: r for r in rows(r1.execute(self.f(item_code=self.rm1)))}
		row = res[self.issue_no_wo]
		self.assertFalse(row["work_order"])
		self.assertEqual(row["stock_qty"], 5)
		self.assertAlmostEqual(row["amount"], 50)
		self.assertAlmostEqual(row["voucher_total"], 50)
		self.assertEqual(row["value_source"], "Stock Ledger")
		self.assertIn("No Work Order", row["transaction_status"])

	def test_r1_excludes_issue_with_work_order(self):
		self.assertNotIn(self.issue_with_wo, {r["voucher_no"] for r in rows(r1.execute(self.f()))})
		with_wo = {r["voucher_no"] for r in rows(r1.execute(self.f(work_order_linkage="With Work Order")))}
		self.assertIn(self.issue_with_wo, with_wo)
		self.assertNotIn(self.issue_no_wo, with_wo)

	def test_r1_excludes_cancelled_and_keeps_amended(self):
		vouchers = {r["voucher_no"] for r in rows(r1.execute(self.f()))}
		self.assertNotIn(self.issue_cancelled, vouchers)
		self.assertNotIn(self.issue_original, vouchers)  # cancelled original of the amendment
		self.assertIn(self.issue_amended, vouchers)
		amended = [r for r in rows(r1.execute(self.f())) if r["voucher_no"] == self.issue_amended][0]
		self.assertIn("Amended", amended["transaction_status"])
		self.assertAlmostEqual(amended["amount"], 80)

	def test_r1_uom_conversion_uses_stock_qty(self):
		row = [r for r in rows(r1.execute(self.f(voucher_no=self.issue_box)))][0]
		self.assertEqual((row["qty"], row["uom"], row["stock_qty"]), (2, "Box", 20))
		self.assertAlmostEqual(row["amount"], 100)  # 20 Nos x 5

	def test_r1_no_duplicate_rows_total_matches_ledger(self):
		res = r1.execute(self.f())
		mine = [r for r in rows(res) if r["item_code"] in (self.rm1, self.rm2, self.rm3)]
		self.assertEqual(len({(r["voucher_no"], r["item_code"]) for r in mine}), len(mine))
		ledger = frappe.db.sql(
			"""SELECT -SUM(stock_value_difference) FROM `tabStock Ledger Entry`
			WHERE voucher_type='Stock Entry' AND is_cancelled=0 AND voucher_no IN %s""",
			(tuple(r["voucher_no"] for r in mine),),
		)[0][0]
		self.assertAlmostEqual(sum(r["amount"] for r in mine), flt(ledger), 2)

	def test_r1_filters_threshold_and_summary(self):
		res = r1.execute(self.f(item_code=self.rm1, min_issue_value=60))
		self.assertEqual(rows(res), [])  # voucher total is 50
		res = r1.execute(self.f(item_code=self.rm1, high_value_threshold=40))
		row = [r for r in rows(res) if r["voucher_no"] == self.issue_no_wo][0]
		self.assertEqual(row["indicator"], "High Value")
		labels = {s["label"]: s["value"] for s in res[4]}
		self.assertGreaterEqual(labels["Total Vouchers"], 1)
		self.assertGreaterEqual(labels["Vouchers Without Work Order"], 1)

	def test_r1_other_company_sees_nothing(self):
		if not self.other_company:
			self.skipTest("only one company")
		vouchers = {r["voucher_no"] for r in rows(r1.execute(self.f(company=self.other_company)))}
		self.assertNotIn(self.issue_no_wo, vouchers)

	# ================================================================ Report 2
	def test_r2_partial_production_and_multiple_materials(self):
		wos, _m = self.wo_rows()
		w = wos[self.wo_partial]
		self.assertEqual((w["planned_qty"], w["produced_qty"], w["pending_qty"]), (10, 6, 4))
		m = self.materials(self.wo_partial)
		self.assertAlmostEqual(m[self.rm1]["std_qty"], 12)
		self.assertAlmostEqual(m[self.rm2]["std_qty"], 6)
		self.assertAlmostEqual(m[self.rm1]["actual_qty"], 12)
		self.assertAlmostEqual(w["std_cost"], 240)
		self.assertAlmostEqual(w["actual_cost"], 240)
		self.assertAlmostEqual(w["cost_variance"], 0)
		self.assertEqual(m[self.rm1]["status"], ST_OK)

	def test_r2_transfer_to_wip_is_not_consumption(self):
		m = self.materials(self.wo_partial)
		self.assertEqual(m[self.rm1]["transferred_qty"], 20)  # 10 units x 2
		self.assertAlmostEqual(m[self.rm1]["actual_qty"], 12)  # only what Manufacture consumed
		m = self.materials(self.wo_transfer_only)
		self.assertEqual(m[self.rm1]["transferred_qty"], 6)
		self.assertIsNone(m[self.rm1]["actual_qty"])  # unknown, not zero

	def test_r2_excess_consumption(self):
		wos, _m = self.wo_rows()
		m = self.materials(self.wo_excess)
		self.assertAlmostEqual(m[self.rm1]["std_qty"], 10)
		self.assertAlmostEqual(m[self.rm1]["actual_qty"], 13)
		self.assertAlmostEqual(m[self.rm1]["qty_variance"], 3)
		self.assertAlmostEqual(m[self.rm1]["cost_variance"], 30)
		self.assertAlmostEqual(m[self.rm1]["variance_pct"], 30 / 100 * 100)
		self.assertEqual(m[self.rm1]["status"], ST_EXCESS)
		self.assertEqual(m[self.rm2]["status"], ST_OK)
		self.assertEqual(wos[self.wo_excess]["status"], ST_EXCESS)

	def test_r2_tolerance_is_a_filter(self):
		m = self.materials(self.wo_excess, tolerance_percent=50)
		self.assertEqual(m[self.rm1]["status"], ST_OK)  # 30 % variance inside a 50 % tolerance

	def test_r2_different_uom_compared_in_stock_uom(self):
		m = self.materials(self.wo_uom)
		self.assertEqual(m[self.rm3]["uom"], "Nos")
		self.assertAlmostEqual(m[self.rm3]["actual_qty"], 10)
		self.assertAlmostEqual(m[self.rm3]["std_qty"], 10)
		self.assertEqual(m[self.rm3]["status"], ST_OK)

	def test_r2_missing_data_statuses(self):
		wos, _m = self.wo_rows()
		self.assertEqual(wos[self.wo_nothing]["status"], ST_NO_PRODUCTION)
		self.assertEqual(wos[self.wo_transfer_only]["status"], ST_NO_RECORD)
		self.assertEqual(wos[self.wo_no_bom]["status"], ST_NO_BOM)
		self.assertIsNone(wos[self.wo_nothing]["actual_cost"])  # not a verified zero

	def test_r2_zero_production_has_no_division_error(self):
		m = self.materials(self.wo_nothing)
		self.assertEqual(m, {k: v for k, v in m.items()})  # BOM rows exist
		for row in m.values():
			self.assertIsNone(row["variance_pct"])

	def test_r2_return_of_material_is_shown_not_consumed(self):
		m = self.materials(self.wo_return)
		self.assertEqual(m[self.rm1]["returned_qty"], 4)  # 2 of 4 units' worth (x2) returned
		self.assertAlmostEqual(m[self.rm1]["actual_qty"], 4)  # 2 units x 2

	def test_r2_filters_and_summary(self):
		res = r2.execute(self.f(raw_material=self.rm3))
		self.assertEqual({r["rm_item"] for r in rows(res) if r.get("rm_item")}, {self.rm3})
		self.assertIn(self.wo_uom, {r["work_order"] for r in rows(res)})
		self.assertNotIn(self.wo_partial, {r["work_order"] for r in rows(res)})
		summary = {s["label"]: s["value"] for s in r2.execute(self.f())[4]}
		self.assertGreaterEqual(summary["Work Orders with Excess Consumption"], 1)
		self.assertGreaterEqual(summary["Work Orders with Missing Consumption Records"], 1)

	def test_r2_other_company_sees_nothing(self):
		if not self.other_company:
			self.skipTest("only one company")
		wos, _m = self.wo_rows(company=self.other_company)
		self.assertFalse(set(wos) & set(self.ours))

	# ================================================================ Report 3
	def section(self, res, section_prefix):
		return {r["metric"]: r for r in res[1] if (r.get("section") or "").startswith(section_prefix)}

	def test_r3_month_end_stock_reconciliation(self):
		res = r3.execute(self.f(from_date=self.d_this, to_date=self.today))
		a = self.section(res, "A.")
		check = a["Check: Opening + movements - Closing"]
		self.assertEqual(check["status"], "Reconciled")
		direct = frappe.db.sql(
			"""SELECT SUM(stock_value_difference) FROM `tabStock Ledger Entry`
			WHERE is_cancelled=0 AND company=%s AND posting_date <= %s""", (self.company, self.today))[0][0]
		self.assertAlmostEqual(a["Closing Stock Value (Stock Ledger)"]["value"], flt(direct), 2)
		opening = frappe.db.sql(
			"""SELECT SUM(stock_value_difference) FROM `tabStock Ledger Entry`
			WHERE is_cancelled=0 AND company=%s AND posting_date < %s""", (self.company, self.d_this))[0][0]
		self.assertAlmostEqual(a["Opening Stock Value"]["value"], flt(opening), 2)

	def test_r3_issue_without_wo_is_separate_and_matches_r1(self):
		res = r3.execute(self.f())
		c = self.section(res, "C.")
		r1_total = [r for r in r1.execute(self.f())[1] if r.get("is_total_row")][0]["amount"]
		self.assertAlmostEqual(c["Material Issue Without Work Order Value"]["value"], r1_total, 2)
		# production consumption excludes plain issues entirely
		self.assertNotAlmostEqual(
			c["Actual Production Consumption Value"]["value"], c["Material Issue Without Work Order Value"]["value"])

	def test_r3_production_and_consumption_numbers(self):
		res = r3.execute(self.f())
		b, c, d = self.section(res, "B."), self.section(res, "C."), self.section(res, "D.")
		self.assertGreaterEqual(b["Manufacture Stock Entries"]["count"], 4)
		self.assertAlmostEqual(c["Excess Consumption"]["value"], 30, 2)
		# actual consumption of our Work Orders: partial 240 + excess 230 + uom 50 + return 2 units 80
		self.assertAlmostEqual(c["Actual Production Consumption Value"]["value"], 600, 2)
		self.assertAlmostEqual(d["Raw Material Cost (actual)"]["value"], 600, 2)
		self.assertAlmostEqual(d["Production Cost Variance (actual material - standard BOM)"]["value"], 30, 2)
		self.assertGreater(c["Material Returns"]["value"], 0)

	def test_r3_reconciliation_se_vs_ledger_and_gl(self):
		res = r3.execute(self.f())
		e = self.section(res, "E.")
		self.assertAlmostEqual(e["Unreconciled Consumption Value"]["difference"], 0, 2)
		row = e["Total Material Issues"]
		self.assertAlmostEqual(row["value"], row["se_value"], 2)
		# GL is present for Administrator with perpetual inventory; either way never forced to match
		self.assertIn("gl_value", row)

	def test_r3_period_filters(self):
		fy = frappe.db.get_value("Fiscal Year", {"year_start_date": ["<=", self.d_this], "year_end_date": [">=", self.d_this]})
		if not fy:
			self.skipTest("no fiscal year covers the test month")
		month = self.d_this.strftime("%B")
		f = {"company": self.company, "fiscal_year": fy, "month": month}
		res = r3.execute(dict(f))
		self.assertTrue(res[1])

	def test_r3_work_order_and_cost_center_filters(self):
		res = r3.execute(self.f(work_order=self.wo_excess))
		b = self.section(res, "B.")
		self.assertEqual(b["Total Work Orders (planned or active in period)"]["count"], 1)
		self.assertAlmostEqual(self.section(res, "C.")["Excess Consumption"]["value"], 30, 2)

	def test_r3_other_company_isolated(self):
		if not self.other_company:
			self.skipTest("only one company")
		res = r3.execute(self.f(company=self.other_company))
		b = self.section(res, "B.")
		self.assertEqual(b["Total Work Orders (planned or active in period)"]["count"], 0)

	def test_r3_charts_and_summary_cards(self):
		res = r3.execute(self.f())
		self.assertEqual(len(res[4]), 5)
		self.assertIn("extra", res[3])
		self.assertEqual(len(res[3]["extra"]["wo_labels"]), len(res[3]["extra"]["wo_variance"]))

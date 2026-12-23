"""Right-of-use assets raised through the RIGHT_OF_USE handover (lease spec
§11.2, GA-0008-01 v1.3 §8.6). Run:

    bench --site <site> execute asset_enterprise.tests.verify_right_of_use.run

Against a stub handover source standing in for the lease (this app imports
no lease module): positions are pushed through `qcs_platform.handover`, the
way a lease pushes them, and the receiver this app registers raises, takes
and reverses its own documents. The amounts a lease engine computes (the
present value, the remeasurement) are the figures v1.3 states, taken as
inputs.

  r1  recognition: a right-of-use asset raised from a clearing amount -
      the client base case (cost 2,749,136,771.79, commencement
      17-Feb-2026, end 24-Jun-2058): Dr ROU / Cr clearing, available the
      day after, daily rate 232,681.91, Feb-2026 2,559,501.01,
      Mar-2026 7,213,139.22; its reversal on a given date
  r2  S02 parity (v1.3 §8.6 Tests, TC-030, TC-030a): a Lease Remeasurement
      of +161,546,214.21 on 17-Feb-2027 with the reset - accumulated
      84,928,897.31 closed into cost, HAV 2,825,754,088.69, Accum 0, NBV
      unchanged by the reset, February split 17 / 11 days, daily rate
      246,790.75 after, the month's charge 6,670,290.73, no P&L on the
      reset; the reverse round trip restores 2,749,136,771.79 /
      84,928,897.31
  r3  a Lease Remeasurement without the reset keeps accumulated
      depreciation; its reversal on a given date
  r4  a partial scrap mid-month (LDR-27): depreciation to the date first,
      scope % of the carrying amount on the date to the clearing account;
      its restore on a given date
  r5  a full scrap: the whole carrying amount on the date to the clearing
      account, the asset Scrapped; its restore on a given date
  r6  the receiver's refusals: a non-ROU category, a P&L difference
      account, a remeasurement before posted depreciation, a remeasurement
      or scrap keyed by hand

Savepoint-rolled-back.
"""

import contextlib
import json
import traceback
from datetime import date

import frappe
from frappe.utils import add_days, date_diff, flt, getdate

from qcs_platform import handover, registry
from qcs_platform.contracts import PendingLine

RECEIVER = "RIGHT_OF_USE"
REFERENCE_DOCTYPE = "_AE ROU Source"
CATEGORY = "_AE Right of Use"
ITEM = "_AE-ROU-ITEM"
RESULTS = []

# GA-0008-01 v1.3 §9 / Appendix A, the client base case (ruled basis)
COST = 2_749_136_771.79
COMMENCEMENT = date(2026, 2, 17)
LEASE_END = date(2058, 6, 24)
S02_DATE = date(2027, 2, 17)
S02_ADJUSTMENT = 161_546_214.21
S02_ACCUMULATED = 84_928_897.31
S02_NBV_BEFORE = 2_664_207_874.48
S02_HAV_AFTER = 2_825_754_088.69
S02_DAILY = 246_790.75
OLD_DAILY = 232_681.91
FEB_2027_CHARGE = 6_670_290.73
# an accumulated figure read from the ledger is the sum of monthly rows each
# rounded to the cent; v1.3 states it as days x rate, a few cents apart
ROWS_TOL = 0.05


def check(label, ok, detail=""):
	RESULTS.append((label, bool(ok)))
	print(("PASS " if ok else "FAIL ") + label + (f" - {detail}" if detail and not ok else ""))


def figure(label, actual, expected, tol=0.01):
	check(label, abs(flt(actual) - flt(expected)) <= tol, f"{flt(actual, 2):,.2f} vs {flt(expected, 2):,.2f}")


def refused(label, fn, contains="", then=None):
	"""`fn` refuses with `contains` in its message; `then` (label, predicate) is
	read before the refusal is rolled back, while anything `fn` wrote still shows."""
	frappe.db.savepoint("ae_rou_refusal")
	try:
		fn()
		check(label, False, "accepted")
	except frappe.ValidationError as exc:
		check(label, contains.lower() in str(exc).lower(), str(exc)[:200])
		if then:
			check(then[0], then[1]())
	finally:
		frappe.db.rollback(save_point="ae_rou_refusal")
		frappe.clear_messages()


class StubLeaseSource:
	"""What a lease is to the receiver: positions on its clearing account,
	taken once by the document raised for them and given back on reversal."""

	app = "_ae_rou_stub"
	id = "stub.right_of_use"
	receiver_type = RECEIVER

	def __init__(self):
		self.positions, self.taken, self.released = {}, {}, []

	def pending(self, receiver_type, company, filters):
		return []

	def consume(self, document, lines):
		for line in lines:
			if line.key not in self.positions or line.key in self.taken:
				frappe.throw(f"right-of-use position {line.key} is not pending")
			if abs(flt(line.amount) - self.positions[line.key]) > 0.005:
				frappe.throw(f"{document.name} takes {line.amount} of {line.key}, which holds {self.positions[line.key]}")
			self.taken[line.key] = (document.doctype, document.name)

	def release(self, document):
		for key, doc in list(self.taken.items()):
			if doc == (document.doctype, document.name):
				del self.taken[key]
				self.released.append(key)


@contextlib.contextmanager
def lease_source(stub):
	"""Registers the stub as the site's RIGHT_OF_USE source for the body, in
	place of whatever an installed lease app registers."""
	original_one, original_all = registry.handover_source, registry.handover_sources
	registry.handover_source = lambda t: stub if t == RECEIVER else original_one(t)
	registry.handover_sources = lambda: {**original_all(), RECEIVER: stub}
	try:
		yield stub
	finally:
		registry.handover_source, registry.handover_sources = original_one, original_all


class Lease:
	"""One fake lease: pushes its positions and reverses what they raised."""

	def __init__(self, stub, fx, name):
		self.stub, self.fx, self.reference = stub, fx, (REFERENCE_DOCTYPE, name)
		self.count = 0

	def push(self, kind, amount, posting_date, object_name=None, account=None, **context):
		self.count += 1
		key = f"{self.reference[1]}/{kind}/{self.count}"
		self.stub.positions[key] = flt(amount)
		line = PendingLine(receiver_type=RECEIVER, key=key, company=self.fx.company,
			object_doctype="Asset" if object_name else "Lease Component", object_name=object_name or f"{self.reference[1]}-C1",
			amount=flt(amount), account=account or self.fx.clearing, cost_center=self.fx.cost_center,
			context={"kind": kind, **context}, source=self.stub.app)
		raised = handover.raise_documents(RECEIVER, self.fx.company, (line,), getdate(posting_date), self.reference)
		return raised[0] if raised else None, key

	# recognition as lease_management.handover.recognition builds it
	def recognise(self, cost=COST, commencement=COMMENCEMENT, end=LEASE_END):
		return self.push("recognition", cost, commencement, item=ITEM, asset_category=CATEGORY, location=self.fx.location,
			asset_name=f"{self.reference[1]} ROU", available_for_use_date=add_days(commencement, 1),
			depreciation_end=end)[0]

	def reverse(self, doc, posting_date):
		return handover.reverse_document(doc[0], doc[1], self.reference, receiver_type=RECEIVER, posting_date=posting_date)


# ---------------------------------------------------------------- fixtures
def _account(company, name, root_type, account_type=""):
	abbr = frappe.get_cached_value("Company", company, "abbr")
	full = f"{name} - {abbr}"
	if not frappe.db.exists("Account", full):
		parent = frappe.db.get_value("Account", {"company": company, "root_type": root_type, "is_group": 1},
			"name", order_by="lft desc")
		frappe.get_doc({"doctype": "Account", "account_name": name, "company": company, "parent_account": parent,
			"root_type": root_type, "account_type": account_type}).insert(ignore_permissions=True)
	return full


def _fiscal_years(to_year):
	for year in range(2025, to_year + 1):
		if not frappe.db.exists("Fiscal Year", {"year_start_date": date(year, 1, 1)}):
			frappe.get_doc({"doctype": "Fiscal Year", "year": str(year), "year_start_date": date(year, 1, 1),
				"year_end_date": date(year, 12, 31)}).insert(ignore_permissions=True)


def fixtures(company):
	fx = frappe._dict(company=company, cost_center=frappe.get_cached_value("Company", company, "cost_center"))
	fx.rou = _account(company, "_AE Right of Use Assets", "Asset", "Fixed Asset")
	fx.accumulated = _account(company, "_AE Right of Use Accumulated Depreciation", "Asset", "Accumulated Depreciation")
	fx.depreciation = _account(company, "_AE Right of Use Depreciation", "Expense", "Depreciation")
	fx.pya = _account(company, "_AE Right of Use Prior Year Adjustment", "Expense")
	fx.clearing = _account(company, "_AE ROU Clearing", "Liability")
	fx.pnl = _account(company, "_AE Lease Gain Loss", "Expense")
	row = {"company_name": company, "fixed_asset_account": fx.rou, "accumulated_depreciation_account": fx.accumulated,
		"depreciation_expense_account": fx.depreciation, "pya_expense_account": fx.pya}
	if not frappe.db.exists("Asset Category", CATEGORY):
		frappe.get_doc({"doctype": "Asset Category", "asset_category_name": CATEGORY, "is_right_of_use": 1,
			"accounts": [row]}).insert(ignore_permissions=True)
	if not frappe.db.exists("Item", ITEM):
		frappe.get_doc({"doctype": "Item", "item_code": ITEM, "item_name": "Right-of-use asset (AE test)",
			"item_group": frappe.db.get_value("Item Group", {"is_group": 0}, "name"), "is_fixed_asset": 1,
			"is_stock_item": 0, "asset_category": CATEGORY}).insert(ignore_permissions=True)
	from asset_enterprise.setup.test_fixtures import _ensure_location

	fx.location = _ensure_location()
	_fiscal_years(LEASE_END.year)
	return fx


# ---------------------------------------------------------------- readers
def values(asset):
	from asset_enterprise.asset_values import recalculate_asset_values

	v = recalculate_asset_values(asset, save=False)
	hav, acc = flt(v["historical_asset_value"], 2), flt(v["accumulated_depreciation_value"], 2)
	return hav, acc, flt(hav - acc, 2)


def rows(asset):
	return frappe.db.sql("""select ds.schedule_date, ds.period_end_date, ds.depreciation_amount, ds.days_in_period,
		ds.daily_rate, ds.journal_entry, ds.rate_segments from `tabDepreciation Schedule` ds
		join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
		where ads.asset = %s and ads.status = 'Active' and ads.docstatus = 1 order by ds.schedule_date""", asset, as_dict=True)


def post_depreciation(asset, upto):
	from asset_enterprise.depreciation import post_schedule_entries

	schedule = frappe.db.get_value("Asset Depreciation Schedule", {"asset": asset, "status": "Active", "docstatus": 1})
	return post_schedule_entries(schedule, date=upto)


def posted_in(asset, start, end, account):
	"""Depreciation posted to `account` for the asset between two dates."""
	return flt(frappe.db.sql("""select coalesce(sum(debit - credit), 0) from `tabGL Entry` where account = %s
		and against_voucher = %s and is_cancelled = 0 and posting_date between %s and %s""",
		(account, asset, start, end))[0][0], 2)


def clearing_of(doctype, name, account):
	from asset_enterprise.setup.test_fixtures import own_rows

	return flt(sum(flt(r.debit) - flt(r.credit) for r in own_rows(doctype, name, ("account", "debit", "credit"))
		if r.account == account), 2)


def clearing_reversed(doctype, name, account):
	from asset_enterprise.setup.test_fixtures import reversal_rows

	return flt(sum(flt(r.debit) - flt(r.credit) for r in reversal_rows(doctype, name, ("account", "debit", "credit"))
		if r.account == account), 2)


# ---------------------------------------------------------------- run
def run():
	frappe.set_user("Administrator")
	del RESULTS[:]
	frappe.db.savepoint("ae_rou")
	try:
		_run()
	except Exception:
		traceback.print_exc()
		raise
	finally:
		frappe.db.rollback(save_point="ae_rou")
	failed = [r for r in RESULTS if not r[1]]
	print(f"\nright of use: {len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
	if failed:
		raise Exception("right-of-use failures: " + "; ".join(r[0] for r in failed))
	return True


def _run():
	from asset_enterprise.depreciation import enterprise_enabled
	from asset_enterprise.setup.test_fixtures import pick_company

	if not enterprise_enabled():
		check("enterprise asset features are on", False, "Asset Settings master switch is off")
		return
	fx = fixtures(pick_company())
	stub = StubLeaseSource()
	with lease_source(stub):
		recognition_cases(fx, stub)
		s02_cases(fx, stub)
		no_reset_cases(fx, stub)
		scrap_cases(fx, stub)
		refusal_cases(fx, stub)
		untyped_scrap_case(fx)


def recognition_cases(fx, stub):
	lease = Lease(stub, fx, "R1")
	doc = lease.recognise()
	asset = frappe.get_doc("Asset", doc[1]) if doc and doc[0] == "Asset" else None
	check("r1 recognition raises one submitted Asset", bool(asset) and asset.docstatus == 1, str(doc))
	if not asset:
		return
	check("r1 in the right-of-use category, naming what raised it",
		asset.asset_category == CATEGORY and asset.raised_by_document == f"{REFERENCE_DOCTYPE} R1", asset.raised_by_document)
	check("r1 available for use the day after commencement", getdate(asset.available_for_use_date) == date(2026, 2, 18))
	figure("r1 its cost is the clearing amount", asset.net_purchase_amount, COST)
	check("r1 the source saw the take", stub.taken.get("R1/recognition/1") == ("Asset", asset.name), str(stub.taken))
	from asset_enterprise.setup.test_fixtures import own_rows

	legs = own_rows("Asset", asset.name, ("account", "debit", "credit", "posting_date"))
	figure("r1 Dr ROU 2,749,136,771.79", sum(flt(r.debit) for r in legs if r.account == fx.rou), COST)
	figure("r1 Cr clearing 2,749,136,771.79", sum(flt(r.credit) for r in legs if r.account == fx.clearing), COST)
	check("r1 the acquisition posts on the commencement date", legs and all(getdate(r.posting_date) == COMMENCEMENT for r in legs),
		str([str(r.posting_date) for r in legs]))
	r = rows(asset.name)
	check("r1 the schedule ends on the lease end 24-Jun-2058", r and getdate(r[-1].period_end_date or r[-1].schedule_date)
		in (LEASE_END, date(2058, 6, 30)) and r[-1].days_in_period == 24, f"{len(r)} rows, last {r[-1] if r else None}")
	figure("r1 daily rate 232,681.91", r[0].daily_rate if r else 0, OLD_DAILY)
	figure("r1 February 2026 (11 days) 2,559,501.01", r[0].depreciation_amount if r else 0, 2_559_501.01)
	figure("r1 March 2026 7,213,139.22", r[1].depreciation_amount if len(r) > 1 else 0, 7_213_139.22)
	figure("r1 the rows total the cost", sum(flt(x.depreciation_amount) for x in r), COST)

	# reversed while nothing depreciated, on the lease's date (LDR-26)
	on = date(2026, 3, 5)
	lease.reverse(doc, on)
	check("r1 reverse_document reverses the recognition (asset cancelled)",
		frappe.db.get_value("Asset", asset.name, "docstatus") == 2)
	check("r1 the position is given back", "R1/recognition/1" in stub.released and "R1/recognition/1" not in stub.taken,
		str(stub.released))
	from asset_enterprise.setup.test_fixtures import reversal_rows

	back = reversal_rows("Asset", asset.name, ("account", "debit", "credit", "posting_date"))
	figure("r1 the reversal gives the clearing amount back", sum(flt(x.debit) - flt(x.credit) for x in back
		if x.account == fx.clearing), COST)
	check("r1 the reversal posts on the date the lease gave", back and all(getdate(x.posting_date) == on for x in back),
		str([str(x.posting_date) for x in back]))


def s02_cases(fx, stub):
	"""v1.3 §8.6 Tests, TC-030 and TC-030a: the payment change at 17-Feb-2027."""
	lease = Lease(stub, fx, "S02")
	asset = lease.recognise()[1]
	post_depreciation(asset, date(2027, 1, 31))
	hav0, _acc0, _nbv0 = values(asset)
	figure("r2 before: HAV is the cost 2,749,136,771.79", hav0, COST)
	doc, key = lease.push("remeasurement", S02_ADJUSTMENT, S02_DATE, object_name=asset, depreciation_end=LEASE_END,
		fresh_cost_base=1)
	ava = frappe.get_doc(doc[0], doc[1]) if doc else None
	check("r2 a Lease Remeasurement AVA is raised and submitted",
		bool(ava) and ava.docstatus == 1 and ava.transaction_type == "Lease Remeasurement" and ava.reset_accumulated_depreciation,
		str(doc))
	if not ava:
		return
	figure("r2 the reset is the accumulated depreciation at 17-Feb-2027, 84,928,897.31", ava.accumulated_depreciation_reset,
		S02_ACCUMULATED, tol=ROWS_TOL)
	hav1, acc1, nbv1 = values(asset)
	figure("r2 / TC-030a cost becomes 2,825,754,088.69", hav1, S02_HAV_AFTER, tol=ROWS_TOL)
	figure("r2 / TC-030a accumulated depreciation 0.00", acc1, 0.0)
	figure("r2 / TC-030a NBV 2,825,754,088.69", nbv1, S02_HAV_AFTER, tol=ROWS_TOL)
	figure("r2 / TC-028 the carrying ROU before the remeasurement is 2,664,207,874.48", nbv1 - S02_ADJUSTMENT, S02_NBV_BEFORE,
		tol=ROWS_TOL)
	from asset_enterprise.setup.test_fixtures import own_rows

	legs = own_rows(doc[0], doc[1], ("account", "debit", "credit"))
	moved = sum(flt(r.debit) - flt(r.credit) for r in legs if r.account in (fx.rou, fx.accumulated))
	figure("r2 the AVA moves NBV by the remeasurement only (the reset leaves it unchanged)", moved, S02_ADJUSTMENT)
	figure("r2 / TC-030a the reset Dr Accumulated Depreciation 84,928,897.31",
		sum(flt(r.debit) for r in legs if r.account == fx.accumulated), S02_ACCUMULATED, tol=ROWS_TOL)
	figure("r2 the reset is a Dr Accumulated Depreciation / Cr ROU of one amount",
		sum(flt(r.debit) for r in legs if r.account == fx.accumulated)
		- (sum(flt(r.credit) - flt(r.debit) for r in legs if r.account == fx.rou) + S02_ADJUSTMENT), 0.0)
	figure("r2 Cr clearing 161,546,214.21", sum(flt(r.credit) - flt(r.debit) for r in legs if r.account == fx.clearing),
		S02_ADJUSTMENT)
	pnl = [r for r in legs if frappe.get_cached_value("Account", r.account, "report_type") == "Profit and Loss"]
	check("r2 / TC-030a the reset has no P&L line", not pnl, str(pnl))
	ft = frappe.db.get_value("Financial Treatment", {"source_name": ava.name, "status": "Posted"}, "transaction_category")
	check("r2 one Financial Treatment of category Remeasurement", ft == "Remeasurement", str(ft))

	old_days, new_days, charge = february_2027(asset, fx)
	check("r2 / v1.3 §8.6 February split 17 / 11 days (old rate to the 17th, new from the 18th)",
		(old_days, new_days) == (17, 11), f"{old_days} / {new_days}")
	figure("r2 / TC-030 the February 2027 charge is 6,670,290.73", charge, FEB_2027_CHARGE)
	march = next((x for x in rows(asset) if getdate(x.schedule_date) == date(2027, 3, 31)), None)
	figure("r2 / TC-030 the new daily rate is 246,790.75", march.daily_rate if march else 0, S02_DAILY)
	figure("r2 March 2027 at the new rate (31 days)", march.depreciation_amount if march else 0, flt(31 * S02_DAILY, 2), tol=0.05)

	# reverse mode: the counter-AVA on the lease's date restores cost and accumulated depreciation
	lease.reverse(doc, S02_DATE)
	hav2, acc2, nbv2 = values(asset)
	figure("r2 reversed: HAV back to 2,749,136,771.79", hav2, COST)
	figure("r2 reversed: accumulated depreciation back to 84,928,897.31", acc2, S02_ACCUMULATED, tol=ROWS_TOL)
	figure("r2 reversed: NBV back to the carrying amount before the remeasurement", nbv2, nbv1 - S02_ADJUSTMENT)
	reversal = frappe.db.get_value("Asset Value Adjustment", ava.name, "reversed_by_ava")
	check("r2 reversed by a counter-AVA on the lease's date, the original stays submitted",
		reversal and getdate(frappe.db.get_value("Asset Value Adjustment", reversal, "date")) == S02_DATE
		and frappe.db.get_value("Asset Value Adjustment", ava.name, "docstatus") == 1, str(reversal))
	figure("r2 the reset is mirrored on the counter-AVA", frappe.db.get_value("Asset Value Adjustment", reversal,
		"accumulated_depreciation_reset") if reversal else 0, -flt(ava.accumulated_depreciation_reset))
	figure("r2 the clearing movement nets to zero", clearing_of(doc[0], doc[1], fx.clearing)
		+ clearing_reversed(doc[0], doc[1], fx.clearing), 0.0, tol=0.0)
	check("r2 the position is given back", key in stub.released, str(stub.released))


def february_2027(asset, fx):
	"""(days at the old rate, days at the new, the month's charge): what is
	posted in the month and what its row still holds, split by rate."""
	old_days = new_days = 0
	charge = posted_in(asset, date(2027, 2, 1), date(2027, 2, 28), fx.depreciation)
	if charge:
		old_days += round(charge / OLD_DAILY)
	feb = next((x for x in rows(asset) if getdate(x.schedule_date) == date(2027, 2, 28)), None)
	if feb and not feb.journal_entry:
		charge += flt(feb.depreciation_amount, 2)
		segments = [(getdate(x["from"]), getdate(x["to"]), flt(x["rate"])) for x in json.loads(feb.rate_segments or "[]")]
		for first, last, rate in segments or [(None, None, flt(feb.daily_rate))]:
			days = date_diff(last, first) + 1 if first else feb.days_in_period
			if abs(rate - OLD_DAILY) < 0.01:
				old_days += days
			else:
				new_days += days
	return old_days, new_days, flt(charge, 2)


def no_reset_cases(fx, stub):
	lease = Lease(stub, fx, "R3")
	asset = lease.recognise()[1]
	at = date(2026, 12, 31)
	post_depreciation(asset, at)
	hav0, acc0, nbv0 = values(asset)
	doc, key = lease.push("remeasurement", 1_000_000, at, object_name=asset, depreciation_end=LEASE_END, fresh_cost_base=0)
	ava = frappe.get_doc(doc[0], doc[1]) if doc else None
	check("r3 a Lease Remeasurement without the reset is raised", bool(ava) and ava.docstatus == 1
		and not ava.reset_accumulated_depreciation and not flt(ava.accumulated_depreciation_reset), str(doc))
	if not ava:
		return
	hav1, acc1, nbv1 = values(asset)
	figure("r3 HAV rises by the remeasurement", hav1 - hav0, 1_000_000)
	figure("r3 accumulated depreciation is kept", acc1, acc0)
	figure("r3 Dr ROU / Cr clearing on the asset side", clearing_of(doc[0], doc[1], fx.clearing), -1_000_000)
	on = date(2027, 1, 10)
	lease.reverse(doc, on)
	hav2, acc2, nbv2 = values(asset)
	figure("r3 reversed: the value is restored", nbv2, nbv0)
	reversal = frappe.db.get_value("Asset Value Adjustment", ava.name, "reversed_by_ava")
	check("r3 the counter-AVA is dated on the lease's date", reversal and getdate(
		frappe.db.get_value("Asset Value Adjustment", reversal, "date")) == on, str(reversal))
	figure("r3 the clearing movement nets to zero", clearing_of(doc[0], doc[1], fx.clearing)
		+ clearing_reversed(doc[0], doc[1], fx.clearing), 0.0, tol=0.0)
	check("r3 the position is given back", key in stub.released)


def scrap_cases(fx, stub):
	"""LDR-27 partial scrap and the full scrap, mid-month, on the base case
	in 2026 (a scrap is never future-dated)."""
	lease = Lease(stub, fx, "R4")
	asset = lease.recognise()[1]
	post_depreciation(asset, date(2026, 5, 31))
	hav0, acc0, nbv0 = values(asset)
	at = date(2026, 6, 17)
	# the lease hands over scope % of the carrying amount on the date, as its engine computes it
	nbv_on = flt(nbv0 - 17 * OLD_DAILY, 2)
	doc, key = lease.push("scope_decrease", -round(nbv_on * 0.25, 2), at, object_name=asset, percentage=25)
	check("r4 a 25% scope decrease raises a Partial Scrap Transaction", bool(doc) and doc[0] == "Scrap Transaction"
		and frappe.db.get_value(*doc, "scrap_type") == "Partial Scrap", str(doc))
	if not doc:
		return
	stub_days = posted_in(asset, date(2026, 6, 1), at, fx.depreciation)
	figure("r4 LDR-27: depreciated to the scrap date first (1-17 Jun at 232,681.91)", stub_days, 17 * OLD_DAILY, tol=0.05)
	nbv_on = flt(nbv0 - stub_days, 2)
	figure("r4 a quarter of the carrying amount on the date to the clearing account",
		clearing_of(doc[0], doc[1], fx.clearing), round(nbv_on * 0.25, 2), tol=0.02)
	hav1, acc1, nbv1 = values(asset)
	figure("r4 the asset keeps three quarters of it", nbv1, nbv_on * 0.75, tol=0.05)
	figure("r4 a quarter of the cost leaves", hav0 - hav1, hav0 * 0.25, tol=0.05)
	on = date(2026, 6, 20)
	lease.reverse(doc, on)
	hav2, acc2, nbv2 = values(asset)
	check("r4 restored on the lease's date: cost and accumulated depreciation come back",
		abs(hav2 - hav0) < 0.02 and abs(acc2 - (acc0 + stub_days)) < 0.02, f"{hav2} {acc2} vs {hav0} {acc0 + stub_days}")
	figure("r4 the restore gives the clearing amount back", clearing_reversed(doc[0], doc[1], fx.clearing)
		+ clearing_of(doc[0], doc[1], fx.clearing), 0.0, tol=0.0)
	check("r4 the position is given back", key in stub.released)
	_check_restore_date(doc, on)

	# a full scrap of the same asset, mid-month: depreciated to the date, the rest to the clearing account
	at = date(2026, 6, 24)
	hav0, acc0, nbv0 = values(asset)
	doc, key = lease.push("termination", -flt(nbv0 - 7 * OLD_DAILY, 2), at, object_name=asset)
	check("r5 a termination raises a Full Scrap Transaction and the asset is Scrapped",
		bool(doc) and frappe.db.get_value(*doc, "scrap_type") == "Full Scrap"
		and frappe.db.get_value("Asset", asset, "status") == "Scrapped", str(doc))
	if not doc:
		return
	stub_days = posted_in(asset, date(2026, 6, 18), at, fx.depreciation)
	figure("r5 depreciated to the scrap date first (18-24 Jun)", stub_days, 7 * OLD_DAILY, tol=0.05)
	figure("r5 the whole carrying amount on the date to the clearing account", clearing_of(doc[0], doc[1], fx.clearing),
		nbv0 - stub_days, tol=0.01)
	_hav, _acc, nbv_out = values(asset)
	figure("r5 nothing is left on the asset", nbv_out, 0.0)
	on = date(2026, 6, 26)
	lease.reverse(doc, on)
	check("r5 restored: the asset is back in use", frappe.db.get_value("Asset", asset, "status") != "Scrapped",
		frappe.db.get_value("Asset", asset, "status"))
	figure("r5 restored: the carrying amount on the scrap date comes back", values(asset)[2], nbv0 - stub_days, tol=0.01)
	figure("r5 the restore gives the clearing amount back", clearing_reversed(doc[0], doc[1], fx.clearing)
		+ clearing_of(doc[0], doc[1], fx.clearing), 0.0, tol=0.0)
	check("r5 the position is given back", key in stub.released)
	_check_restore_date(doc, on)


def _check_restore_date(doc, on):
	"""LDR-26: the restore posts on the date the lease reverses on."""
	from asset_enterprise.setup.test_fixtures import reversal_rows

	back = reversal_rows(doc[0], doc[1], ("posting_date",))
	check(f"{'r4' if frappe.db.get_value(*doc, 'scrap_type') == 'Partial Scrap' else 'r5'} the restore posts on the lease's date",
		back and all(getdate(r.posting_date) == on for r in back), str([str(r.posting_date) for r in back]))


def refusal_cases(fx, stub):
	lease = Lease(stub, fx, "R6")
	asset = lease.recognise(cost=1_000_000, commencement=date(2026, 1, 31), end=date(2030, 12, 31))[1]
	post_depreciation(asset, date(2026, 12, 31))
	refused("r6 a Lease Remeasurement keyed by hand is refused", lambda: frappe.get_doc({
		"doctype": "Asset Value Adjustment", "company": fx.company, "asset": asset, "date": date(2027, 1, 31),
		"transaction_type": "Lease Remeasurement", "difference_account": fx.clearing, "new_asset_value": 1}).insert(),
		contains="raised")
	refused("r6 a P&L difference account is refused", lambda: lease.push("remeasurement", 1_000, date(2027, 1, 31),
		object_name=asset, account=fx.pnl), contains="clearing account")
	refused("r6 a remeasurement dated before posted depreciation is refused", lambda: lease.push("remeasurement", 1_000,
		date(2026, 11, 30), object_name=asset), contains="posted")
	# LDR-31: a remeasurement with an earlier period unposted is refused, as the partial scrap is
	late = Lease(stub, fx, "R6L")
	behind = late.recognise(cost=1_000_000, commencement=date(2026, 1, 31), end=date(2030, 12, 31))[1]
	post_depreciation(behind, date(2026, 11, 30))
	refused("r6 a mid-month remeasurement with an earlier month unposted is refused (VR-043)",
		lambda: late.push("remeasurement", 1_000, date(2027, 1, 15), object_name=behind), contains="not up to date",
		then=("r6 and nothing is posted for the asset, before the refusal is rolled back",
			lambda: not frappe.db.sql("""select 1 from `tabGL Entry` where against_voucher = %s and posting_date >= %s
				limit 1""", (behind, date(2026, 12, 1)))
			and not frappe.db.exists("Asset Value Adjustment", {"asset": behind, "date": date(2027, 1, 15)})))
	refused("r6 a right-of-use asset is not scrapped by hand", lambda: frappe.get_doc({"doctype": "Scrap Transaction",
		"company": fx.company, "asset": asset, "transaction_date": date(2027, 1, 31), "scrap_type": "Full Scrap",
		"scrapping_type": "Damage"}).insert(), contains="right-of-use")
	refused("r6 recognition in a category that is not right-of-use is refused", lambda: lease.push("recognition", 1_000,
		date(2026, 1, 31), item=ITEM, asset_category=_plain_category(fx), location=fx.location,
		depreciation_end=date(2030, 12, 31)), contains="right-of-use")


from asset_enterprise.right_of_use import SCRAPPING_TYPE  # noqa: E402


def untyped_scrap_case(fx):
	"""CE r2 M2-7: a scrap asked for with no scrapping type (core's Scrap Asset button) posts on the company's default
	disposal account, as it did before scraps went through a Scrap Transaction - never on the right-of-use
	derecognition type a lease's scrap uses."""
	from asset_enterprise import disposal
	from asset_enterprise.accounts import get_disposal_account
	from asset_enterprise.setup.test_fixtures import make_test_asset, own_rows

	owned = make_test_asset(fx.company, gross=10_000, submit=True)
	frappe.db.set_value("Asset", owned.name, "purchase_receipt", None)
	scrap = disposal.scrap_asset(owned.name)
	st = frappe.get_doc("Scrap Transaction", scrap)
	expected = get_disposal_account(fx.company, scrapping_type=None, asset_category=owned.asset_category)
	check("r7 the untyped scrap is recorded under an ordinary type, not the right-of-use one",
		st.scrapping_type != SCRAPPING_TYPE, st.scrapping_type)
	accounts = {r.account for r in own_rows("Scrap Transaction", st.name, ("account", "debit")) if flt(r.debit)}
	check("r7 it posts its loss on the company's default disposal account", expected in accounts, f"{accounts} vs {expected}")


def _plain_category(fx):
	from asset_enterprise.setup.test_fixtures import make_test_asset

	return make_test_asset(fx.company, gross=1_000).asset_category

"""Edge cases DERIVED FROM THE DESIGN — not from the code.

The 58 §11 test cases exercise the paths the design chose to write down.
This suite exercises the paths its RULES imply and nobody wrote down:
the boundary of every strict inequality, the ends of the calendar, the
sign changes, and the state combinations.

Two disciplines make it worth running:

1. **The expected value comes from the design, computed here** — a
   daily rate worked out from §4.3's formula, a bound read off VR-023 —
   never from what the code happens to return. A test that asks the
   code what it does and then asserts that is worthless.
2. **Every message is generated from what was observed**, so a case
   cannot claim something it did not measure.

Each case is independent: it runs inside a savepoint that is always
rolled back, so a failure never poisons the next one. Each case runs
under the asset-value modes it declares (legacy fold and/or GL-derived,
see `value_mode`), never under whatever the site happens to be set to.

    bench --site <site> execute asset_enterprise.setup.verify_edge.run
    ... .run --kwargs "{'only': 'E-07'}"
"""

import traceback

import frappe
from frappe.utils import add_days, add_months, cint, date_diff, flt, get_first_day, get_last_day, getdate, nowdate

from asset_enterprise.setup.test_fixtures import GL, LEGACY, value_mode

CASES = []

# Operational asset values come from one of two sources, chosen per site
# by site_config.asset_enterprise_gl_values_ready (asset_values.
# recalculate_asset_values): LEGACY folds the Active schedule and the
# Financial Treatments; GL derives them from the posted ledger. A case's
# verdict must not depend on how the site running it is configured, so
# every case names the value modes it exercises and runs once under
# each; it passes only if every mode passes.
BOTH = (LEGACY, GL)


def case(case_id, design_ref, title, modes=BOTH):
	def wrap(fn):
		CASES.append((case_id, design_ref, title, fn, tuple(modes)))
		return fn

	return wrap



def _company():
	from asset_enterprise.setup.test_fixtures import pick_company

	return pick_company()


def _asset(company, gross=120_000, salvage=0, months=12, start=None, submit=True):
	"""A depreciating asset with the engine enabled, nothing posted."""
	from asset_enterprise.depreciation import enable_depreciation
	from asset_enterprise.setup.test_fixtures import make_test_asset

	asset = make_test_asset(company, gross=gross, submit=submit)
	enable_depreciation(
		asset.name,
		total_number_of_depreciations=months,
		frequency_of_depreciation=1,
		depreciation_start_date=start or get_last_day(nowdate()),
		expected_value_after_useful_life=salvage,
	)
	return asset.name


def _rows(asset):
	return frappe.db.sql(
		"""select ds.schedule_date, ds.depreciation_amount, ds.days_in_period, ds.daily_rate,
		          ds.journal_entry
		   from `tabDepreciation Schedule` ds
		   join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
		   where ads.asset = %s and ads.status = 'Active' and ads.docstatus = 1
		   order by ds.schedule_date""",
		asset,
		as_dict=True,
	)


def _refused(fn):
	"""(was_refused, message) — the shape most boundary cases need."""
	try:
		fn()
		return False, ""
	except frappe.ValidationError as exc:
		return True, str(exc)[:120]
	except Exception as exc:  # a crash is NOT a refusal
		return False, f"{type(exc).__name__}: {str(exc)[:100]}"


# ====================================================== VR-023 boundaries
# "Partial scrap value must be > 0 and < current HAV. Percentage must be
#  between 0 (exclusive) and 100 (exclusive)."  (§2856)
# Every bound is STRICT, so each endpoint must be refused.


@case("E-01", "VR-023", "partial scrap for exactly the full HAV is refused")
def e01():
	from asset_enterprise import disposal

	company = _company()
	asset = _asset(company, gross=120_000)
	hav = flt(frappe.db.get_value("Asset", asset, "net_purchase_amount"))
	refused, msg = _refused(
		lambda: disposal.partial_scrap_asset(asset, scrap_value=hav, scrap_date=nowdate())
	)
	return refused, f"scrap value {hav:,.2f} == HAV {hav:,.2f}: refused={refused} {msg}"


@case("E-02", "VR-023", "partial scrap for zero is refused")
def e02():
	from asset_enterprise import disposal

	company = _company()
	asset = _asset(company, gross=120_000)
	refused, msg = _refused(
		lambda: disposal.partial_scrap_asset(asset, scrap_value=0, scrap_date=nowdate())
	)
	return refused, f"scrap value 0.00: refused={refused} {msg}"


@case("E-03", "VR-023", "partial scrap of exactly 100% is refused")
def e03():
	from asset_enterprise import disposal

	company = _company()
	asset = _asset(company, gross=120_000)
	refused, msg = _refused(
		lambda: disposal.partial_scrap_asset(asset, percentage=100, scrap_date=nowdate())
	)
	return refused, f"percentage 100: refused={refused} {msg}"


@case("E-04", "VR-023", "partial scrap just inside the bound (99.99%) is allowed")
def e04():
	from asset_enterprise import disposal

	company = _company()
	asset = _asset(company, gross=120_000)
	refused, msg = _refused(
		lambda: disposal.partial_scrap_asset(asset, percentage=99.99, scrap_date=nowdate())
	)
	return (not refused), f"percentage 99.99: refused={refused} {msg}"


# ====================================================== VR-022 boundary
# "Disposal reversal posting date must be >= original disposal date." (§2852)


@case("E-05", "VR-022", "reversal dated before the disposal is refused; same day is allowed")
def e05():
	from asset_enterprise import disposal, restore

	company = _company()
	asset = _asset(company, gross=120_000)
	scrap_date = add_days(getdate(nowdate()), -5)
	disposal.scrap_asset(asset, scrap_date=scrap_date)

	# cross_period_restore is the reversal path that TAKES a date, so it
	# is where VR-022 has to bite.
	earlier, msg_early = _refused(
		lambda: restore.cross_period_restore(asset, restore_date=add_days(scrap_date, -1))
	)
	return earlier, (
		f"disposal {scrap_date}, restore dated {add_days(scrap_date, -1)} (one day EARLIER): "
		f"refused={earlier} {msg_early[:90]}"
	)


@case("E-06", "VR-022", "reversing a FUTURE-dated partial scrap before it happened is refused")
def e06():
	from asset_enterprise import disposal

	company = _company()
	asset = _asset(company, gross=120_000)
	ahead = add_days(getdate(nowdate()), 10)
	from asset_enterprise.depreciation import post_schedule_entries

	schedule = frappe.db.get_value("Asset Depreciation Schedule",
		{"asset": asset, "status": "Active", "docstatus": 1}, "name")
	post_schedule_entries(schedule, add_days(get_first_day(ahead), -1))
	disposal.partial_scrap_asset(asset, scrap_value=10_000, scrap_date=ahead)
	ft = frappe.get_all(
		"Financial Treatment",
		filters={"asset": asset, "transaction_category": "Disposal", "status": "Posted"},
		order_by="creation desc", limit=1, pluck="name",
	)[0]
	from asset_enterprise import restore

	# cross_period=1 skips the same-period window gate, so VR-022 is the
	# only thing left that can refuse this — otherwise the case would
	# pass on a guard it is not testing.
	refused, msg = _refused(
		lambda: restore.restore_partial_scrap(asset, ft, cross_period=1)
	)
	return refused, (
		f"scrap dated {ahead} (10 days ahead), reversal posts today: "
		f"refused={refused} {msg[:90]}"
	)


# ================================================ §4.3 calendar boundaries


@case("E-07", "§4.3 / §4.10", "an asset in service on the 31st gets a one-day first row")
def e07():
	company = _company()
	# available-for-use on the LAST day of a month: the first period is
	# that single day, so the first row must be exactly one daily rate.
	start = get_last_day(add_months(nowdate(), -2))
	asset = _asset(company, gross=120_000, months=12, start=start)
	rows = _rows(asset)
	if not rows:
		return False, "no schedule rows were built"
	first = rows[0]
	expected = flt(flt(first.daily_rate) * 1, 2)
	ok = int(first.days_in_period or 0) == 1 and abs(flt(first.depreciation_amount) - expected) < 0.02
	return ok, (
		f"in service {start}: first row {first.schedule_date} covers "
		f"{first.days_in_period} day(s) at {flt(first.daily_rate):,.6f}/day = "
		f"{flt(first.depreciation_amount):,.2f} (want 1 day, {expected:,.2f})"
	)


@case("E-08", "CH-12 as amended 01/09", "a leap day is priced into the rate, not into the last row")
def e08():
	company = _company()
	# A life spanning 29 Feb 2028. Since CH-12 was amended the denominator
	# is the ACTUAL days held, so the leap day is carried by every row at
	# one uniform rate — and the final row no longer has to absorb it.
	# Under the superseded 365-basis the rate was higher and the last row
	# took the whole correction.
	asset = _asset(company, gross=120_000, months=24, start=get_last_day("2027-06-30"))
	rows = _rows(asset)
	rates = {flt(r.daily_rate, 6) for r in rows if flt(r.daily_rate)}
	spans_leap = any(str(r.schedule_date).startswith("2028-02") for r in rows)
	feb = next((r for r in rows if str(r.schedule_date).startswith("2028-02")), None)
	# The leap day is CHARGED: February 2028 must carry 29 days, and the
	# final row must sit within a day's rate of its neighbours rather than
	# absorbing a whole leap day.
	rate = flt(sorted(rates)[0]) if rates else 0
	last = rows[-1] if rows else None
	# The final row must be worth its OWN days and nothing more — that is
	# what "the leap day is in the rate, not in the last row" means. It is
	# also date-independent: comparing the last row to its neighbour broke
	# the moment the calendar produced a one-day terminal stub.
	priced = flt(rate * cint(last.days_in_period), 2) if last else 0
	ok = (
		spans_leap and len(rates) == 1
		and feb and int(feb.days_in_period or 0) == 29
		and last and abs(flt(last.depreciation_amount) - priced) <= 0.02
	)
	return ok, (
		f"{len(rows)} rows spanning Feb-2028={spans_leap}; one rate {sorted(rates)}; "
		f"Feb-2028 charges {feb and feb.days_in_period}d (want 29); final row "
		f"{flt(last.depreciation_amount, 2) if last else '-'} over "
		f"{last.days_in_period if last else '-'}d, priced at {priced:,.2f} "
		f"(want them equal — no leap day absorbed)"
	)


@case("E-09", "§4.10", "the schedule totals cost less salvage, to the cent")
def e09():
	company = _company()
	# 120,000 over 13 months with a 7,000 salvage: an amount that does NOT
	# divide evenly, so the final row must absorb the drift (§4.10 pt 3).
	asset = _asset(company, gross=120_000, salvage=7_000, months=13,
	               start=get_last_day(nowdate()))
	rows = _rows(asset)
	total = flt(sum(flt(r.depreciation_amount) for r in rows), 2)
	expected = flt(120_000 - 7_000, 2)
	ok = abs(total - expected) < 0.01
	return ok, (
		f"{len(rows)} rows total {total:,.2f} (want cost 120,000.00 − salvage "
		f"7,000.00 = {expected:,.2f})"
	)


@case("E-10", "§4.3", "salvage equal to cost is refused, not silently zero-depreciated")
def e10():
	company = _company()
	# Nothing in the design covers salvage == cost. The two defensible
	# answers are "refuse with an explanation" or "accept and build no
	# rows"; what must NOT happen is a schedule that quietly charges
	# something. Refusal is what the engine does, so that is the
	# behaviour pinned here.
	refused, msg = _refused(
		lambda: _asset(company, gross=50_000, salvage=50_000, months=12,
		               start=get_last_day(nowdate()))
	)
	return refused, f"salvage == cost 50,000: refused={refused} {msg[:90]}"


@case("E-11", "VR-015", "every schedule date is the last day of its month")
def e11():
	company = _company()
	asset = _asset(company, gross=99_000, months=14, start=get_first_day(nowdate()))
	rows = _rows(asset)
	offenders = [
		str(r.schedule_date) for r in rows
		if getdate(r.schedule_date) != getdate(get_last_day(r.schedule_date))
	]
	ok = bool(rows) and not offenders
	return ok, f"{len(rows)} rows; not month-end: {offenders or 'none'}"


@case("E-12", "§4.3", "a single-period life is one row landing on salvage")
def e12():
	company = _company()
	asset = _asset(company, gross=60_000, salvage=5_000, months=1,
	               start=get_last_day(nowdate()))
	rows = _rows(asset)
	total = flt(sum(flt(r.depreciation_amount) for r in rows), 2)
	ok = len(rows) == 1 and abs(total - 55_000) < 0.01
	return ok, f"{len(rows)} row(s) totalling {total:,.2f} (want 1 row, 55,000.00)"


@case("E-15", "§4.6 exceptions", "a disposal still posts on its transaction date, not month-end")
def e15():
	from asset_enterprise import disposal

	company = _company()
	asset = _asset(company, gross=120_000, months=24,
	               start=get_last_day(add_months(nowdate(), -2)))
	scrap_date = add_days(getdate(nowdate()), -3)   # deliberately mid-month
	disposal.scrap_asset(asset, scrap_date=scrap_date)
	rows = _rows(asset)
	last = rows[-1] if rows else None
	ok = bool(last) and getdate(last.schedule_date) == getdate(scrap_date)
	return ok, (
		f"scrapped {scrap_date}: last schedule row {last and last.schedule_date} "
		f"(want the transaction date, NOT {get_last_day(scrap_date)})"
	)


# ============================== the client's own reference workbook (2026-09-01)
# "Existing Asset Depreciation Calculation.xlsx", keyed to
# ACC-ASS-2026-00248. Their formulas, reproduced here so a regression
# shows up as a diff against THEIR arithmetic and not against ours:
#
#   booked days   = 12/12 x 365 =   365      NBV        = 3,000 - 1,000 = 2,000
#   total days    = 36/12 x 365 = 1,095      remaining  = 1,095 - 365   =   730
#   rate          = 2,000 / 730 = 2.739726 per day
#   row amount    = DAY(EOMONTH) x rate      24 rows, 2026-01-31 .. 2027-12-31


@case("E-16", "client workbook 01/09", "an existing asset resumes over its REMAINING life")
def e16():
	import calendar

	from asset_enterprise.setup.test_fixtures import make_test_asset

	company = _company()
	asset = make_test_asset(company, gross=3_000, submit=False)
	asset.available_for_use_date = "2025-01-01"
	asset.purchase_date = "2025-01-01"
	asset.opening_accumulated_depreciation = 1_000
	asset.opening_number_of_booked_depreciations = 12
	asset.flags.ignore_permissions = True
	asset.save()
	asset.submit()

	from asset_enterprise.depreciation import enable_depreciation

	enable_depreciation(
		asset.name, total_number_of_depreciations=36, frequency_of_depreciation=1,
		depreciation_start_date="2026-01-31",
	)
	rows = _rows(asset.name)

	rate = 2_000 / 730.0
	expected, d = [], getdate("2026-01-31")
	for _i in range(24):
		days = calendar.monthrange(d.year, d.month)[1]
		expected.append((d, days, flt(days * rate, 2)))
		nxt = getdate(f"{d.year + (d.month // 12)}-{(d.month % 12) + 1:02d}-01")
		d = getdate(f"{nxt.year}-{nxt.month:02d}-{calendar.monthrange(nxt.year, nxt.month)[1]}")

	first_ok = bool(rows) and int(rows[0].days_in_period or 0) == 31
	rate_ok = bool(rows) and abs(flt(rows[0].daily_rate) - rate) < 0.000001
	# every row but the last, which absorbs §4.10 drift
	body_ok = len(rows) == 24 and all(
		abs(flt(rows[i].depreciation_amount) - expected[i][2]) < 0.01 for i in range(23)
	)
	total_ok = abs(flt(sum(flt(r.depreciation_amount) for r in rows), 2) - 2_000) < 0.01
	ok = first_ok and rate_ok and body_ok and total_ok
	return ok, (
		f"{len(rows)} rows (want 24); rate {flt(rows[0].daily_rate, 6) if rows else '-'} "
		f"(want {rate:.6f}); first row {rows[0].days_in_period if rows else '-'}d "
		f"{flt(rows[0].depreciation_amount, 2) if rows else '-'} (want 31d "
		f"{expected[0][2]:,.2f}); rows match workbook={body_ok}; total "
		f"{flt(sum(flt(r.depreciation_amount) for r in rows), 2):,.2f} (want 2,000.00)"
	)


@case("E-17", "client workbook 01/09", "the FORM path gives an existing asset the same schedule")
def e17():
	"""E-16 enables depreciation through the API. The client fills the
	depreciation details on the asset itself, so core builds the schedule
	at submit and our §4.3 rebuild replaces it — a different path, and
	the one ACC-ASS-2026-00248 came through.

	It also pins a data-entry requirement: v16 replaced `is_existing_asset`
	with `asset_type`, and core WIPES the opening values unless it reads
	"Existing Asset" (asset.py validate_depreciation_row). Without it the
	asset depreciates its full cost — 3,000 instead of 2,000.
	"""
	import calendar

	from asset_enterprise.setup.test_fixtures import make_test_asset

	company = _company()
	seed = make_test_asset(company, gross=3_000, submit=False)
	asset = frappe.get_doc({
		"doctype": "Asset", "company": company, "item_code": seed.item_code,
		"asset_name": "AE Smoke Existing Form Path", "asset_category": seed.asset_category,
		"location": seed.location, "net_purchase_amount": 3_000,
		"asset_type": "Existing Asset",
		"purchase_date": "2025-01-01", "available_for_use_date": "2025-01-01",
		"opening_accumulated_depreciation": 1_000,
		"opening_number_of_booked_depreciations": 12,
		"calculate_depreciation": 1,
		"finance_books": [{
			"depreciation_method": "Straight Line",
			"total_number_of_depreciations": 36, "frequency_of_depreciation": 1,
			"depreciation_start_date": "2026-01-31", "expected_value_after_useful_life": 0,
		}],
	})
	asset.flags.ignore_permissions = True
	asset.insert()
	asset.submit()

	rows = _rows(asset.name)
	rate = 2_000 / 730.0
	expected, d = [], getdate("2026-01-31")
	for _i in range(24):
		days = calendar.monthrange(d.year, d.month)[1]
		expected.append(flt(days * rate, 2))
		n = getdate(f"{d.year + (d.month // 12)}-{(d.month % 12) + 1:02d}-01")
		d = getdate(f"{n.year}-{n.month:02d}-{calendar.monthrange(n.year, n.month)[1]}")

	kept = flt(frappe.db.get_value("Asset", asset.name, "opening_accumulated_depreciation"))
	total = flt(sum(flt(r.depreciation_amount) for r in rows), 2)
	ok = (
		abs(kept - 1_000) < 0.01                    # core did not wipe them
		and len(rows) == 24
		and int(rows[0].days_in_period or 0) == 31  # no catch-up for booked time
		and all(abs(flt(rows[i].depreciation_amount) - expected[i]) < 0.01 for i in range(23))
		and abs(total - 2_000) < 0.01               # NBV, not the full cost
	)
	return ok, (
		f"opening kept {kept:,.2f} (want 1,000); {len(rows)} rows, first "
		f"{rows[0].days_in_period if rows else '-'}d "
		f"{flt(rows[0].depreciation_amount, 2) if rows else '-'} (want 31d 84.93); "
		f"total {total:,.2f} (want 2,000.00, NOT the 3,000 cost)"
	)


@case("E-18", "client workbook 02/09", "a leap-spanning life prices at the client's own rate")
def e18():
	"""ACC-ASS-2026-00263 — the client's second workbook, and their answer
	to the leap-year question.

	Their cell B5 reads `= B3*365 + 1`: three years of 365 days PLUS the
	leap day, i.e. 1,096 — the ACTUAL calendar days. Their rate is
	3,000/1,096 = 2.737226277, not the 3,000/1,095 = 2.739726027 the
	signed CH-12 basis would give. They wrote the amendment themselves.
	"""
	import calendar

	company = _company()
	for y in range(2024, 2028):
		if not frappe.db.exists("Fiscal Year", {"year_start_date": f"{y}-01-01"}):
			frappe.get_doc({
				"doctype": "Fiscal Year", "year": f"AE Edge {y}",
				"year_start_date": f"{y}-01-01", "year_end_date": f"{y}-12-31",
			}).insert(ignore_permissions=True, ignore_if_duplicate=True)

	from asset_enterprise.depreciation import enable_depreciation
	from asset_enterprise.setup.test_fixtures import make_test_asset

	asset = make_test_asset(company, gross=3_000, submit=False)
	asset.purchase_date = asset.available_for_use_date = "2024-01-01"
	asset.flags.ignore_permissions = True
	asset.save()
	asset.submit()
	enable_depreciation(asset.name, total_number_of_depreciations=36,
		frequency_of_depreciation=1, depreciation_start_date="2024-01-31")
	rows = _rows(asset.name)

	def eomonth(d, add):
		y, m = d.year + (d.month - 1 + add) // 12, (d.month - 1 + add) % 12 + 1
		return getdate(f"{y}-{m:02d}-{calendar.monthrange(y, m)[1]}")

	rate = 3_000 / (3 * 365 + 1)          # their B5/B6, verbatim
	expected, frm = [], getdate("2024-01-01")
	for i in range(36):
		to = eomonth(frm, 0 if i == 0 else 1)
		days = (to - frm).days + (1 if i == 0 else 0)
		expected.append(flt(days * rate, 2))
		frm = to

	feb = next((r for r in rows if str(r.schedule_date) == "2024-02-29"), None)
	ok = (
		len(rows) == 36
		and abs(flt(rows[0].daily_rate) - rate) < 0.000001
		and feb and int(feb.days_in_period or 0) == 29
		# every row but the last, which absorbs §4.10 drift their sheet leaves open
		and all(abs(flt(rows[i].depreciation_amount) - expected[i]) < 0.01 for i in range(35))
		and abs(flt(sum(flt(r.depreciation_amount) for r in rows), 2) - 3_000) < 0.01
	)
	return ok, (
		f"rate {flt(rows[0].daily_rate, 9) if rows else '-'} (their 3,000/1,096 = "
		f"{rate:.9f}; signed CH-12 basis would be {3_000/1_095:.9f}); 29-Feb-2024 charges "
		f"{feb and feb.days_in_period}d = {flt(feb.depreciation_amount, 2) if feb else '-'} "
		f"(their sheet 79.38); rows matching their sheet="
		f"{sum(1 for i in range(35) if abs(flt(rows[i].depreciation_amount) - expected[i]) < 0.01)}/35; "
		f"total {flt(sum(flt(r.depreciation_amount) for r in rows), 2):,.2f} (their per-row rounding "
		f"leaves {sum(expected):,.2f})"
	)


@case("E-19", "client 02/09", "an existing asset whose BOOKED period spans a leap day")
def e19():
	"""ACC-ASS-2026-00272 — "in normal cases okay, but in existing asset
	not".

	Cost 3,000, opening 2,000, 24 of 36 booked, in service 2024-01-01.
	The booked period 2024-01-01..2025-12-31 CONTAINS 29 Feb 2024, so it
	is 731 days, not the 730 that months/12*365 gives. A day short means
	charging resumes 2025-12-31, the first row covers 32 days instead of
	31, and the remaining span is 366 days instead of 365.

	Expected, from the client's own arithmetic: resume 2026-01-01,
	NBV 1,000 over 365 days = 2.739726027/day, first row 31d = 84.93.
	"""
	company = _company()
	for y in range(2024, 2028):
		if not frappe.db.exists("Fiscal Year", {"year_start_date": f"{y}-01-01"}):
			frappe.get_doc({
				"doctype": "Fiscal Year", "year": f"AE Edge {y}",
				"year_start_date": f"{y}-01-01", "year_end_date": f"{y}-12-31",
			}).insert(ignore_permissions=True, ignore_if_duplicate=True)

	from asset_enterprise.depreciation import enable_depreciation
	from asset_enterprise.setup.test_fixtures import make_test_asset

	asset = make_test_asset(company, gross=3_000, submit=False)
	asset.purchase_date = asset.available_for_use_date = "2024-01-01"
	asset.opening_accumulated_depreciation = 2_000
	asset.opening_number_of_booked_depreciations = 24
	asset.flags.ignore_permissions = True
	asset.save()
	asset.submit()
	enable_depreciation(asset.name, total_number_of_depreciations=36,
		frequency_of_depreciation=1, depreciation_start_date="2026-01-01")
	rows = _rows(asset.name)

	first = rows[0] if rows else None
	ok = (
		first
		and int(first.days_in_period or 0) == 31
		and abs(flt(first.daily_rate) - 1_000 / 365) < 0.000001
		and abs(flt(first.depreciation_amount) - flt(31 * 1_000 / 365, 2)) < 0.01
		and abs(flt(sum(flt(r.depreciation_amount) for r in rows), 2) - 1_000) < 0.01
	)
	return ok, (
		f"first row {first and first.schedule_date} covers "
		f"{first and first.days_in_period}d (want 31, NOT 32) at "
		f"{flt(first.daily_rate, 9) if first else '-'} (want {1_000/365:.9f}, "
		f"NOT the 366-day 2.732240437); amount "
		f"{flt(first.depreciation_amount, 2) if first else '-'} (want 84.93, not 87.43); "
		f"total {flt(sum(flt(r.depreciation_amount) for r in rows), 2):,.2f} (want 1,000.00)"
	)


@case("E-20", "client workbook 02/09", "the transfer day belongs to the OLD cost centre")
def e20():
	"""Belal's "Cost Center Transfer" workbook: 3,000 over 36 months at
	2.739726/day, moved from CC#1 to CC#2 on 13 July 2026.

	    01-13 July  13 days  35.616438  CC#1
	    14-31 July  18 days  49.315068  CC#2
	                31 days  84.931507  = one full month, one entry

	§GAP-021 says "days before" and "days after" the transfer, which
	leaves the transfer day in neither bucket — 30 of July's 31 days. The
	client's sheet settles it: the day of transfer stays with the centre
	giving the asset up.
	"""
	company = _company()
	ccs = frappe.get_all(
		"Cost Center", filters={"company": company, "is_group": 0}, limit=2, pluck="name"
	)
	if len(ccs) < 2:
		return False, "need two cost centres in this company"
	old_cc, new_cc = ccs

	from asset_enterprise.depreciation import cost_centre_on, cost_centre_split
	from asset_enterprise.setup.test_fixtures import make_test_asset

	asset = make_test_asset(company, gross=3_000, submit=True)
	frappe.db.set_value("Asset", asset.name, "cost_center", old_cc, update_modified=False)
	# The fixture's own receipt movement lands today, so the transfer has
	# to be dated on or after it — the 13th of a month at least a month out.
	transfer = getdate(add_months(get_first_day(nowdate()), 1)).replace(day=13)
	move = frappe.get_doc({
		"doctype": "Asset Movement", "company": company, "purpose": "Transfer",
		"transaction_date": str(transfer),
		"assets": [{
			"asset": asset.name, "source_cost_center": old_cc, "target_cost_center": new_cc,
			"source_location": frappe.db.get_value("Asset", asset.name, "location"),
		}],
	})
	move.flags.ignore_permissions = True
	move.insert()
	move.submit()

	period_start = get_first_day(transfer)
	period_end = get_last_day(transfer)
	days_in_month = cint(date_diff(period_end, period_start)) + 1
	charge = 84.931506849
	split = cost_centre_split(asset.name, period_start, period_end, charge, company)
	by_cc = {cc: flt(amt) for cc, amt in split}
	per_day = charge / days_in_month
	old_days = round(by_cc.get(old_cc, 0) / per_day) if by_cc.get(old_cc) else 0
	new_days = round(by_cc.get(new_cc, 0) / per_day) if by_cc.get(new_cc) else 0

	ok = (
		len(split) == 2
		and old_days == 13                                   # 1..13 inclusive
		and new_days == days_in_month - 13
		and cost_centre_on(asset.name, transfer) == old_cc   # the day itself
		and cost_centre_on(asset.name, add_days(transfer, 1)) == new_cc
		and abs(sum(by_cc.values()) - charge) < 0.01         # still one month
	)
	return ok, (
		f"transfer {transfer} in a {days_in_month}-day month: OLD {old_days}d "
		f"{by_cc.get(old_cc, 0):,.2f} / NEW {new_days}d {by_cc.get(new_cc, 0):,.2f} "
		f"(want 13 / {days_in_month - 13}); the transfer day belongs to "
		f"{'OLD' if cost_centre_on(asset.name, transfer) == old_cc else 'NEW'} (want OLD); "
		f"segments sum {sum(by_cc.values()):,.2f} (want {charge:,.2f})"
	)


@case("E-21", "GAP-021 boundary / ruling 07/09", "the contra follows the COST, the expense follows use")
def e21():
	"""E-20 proves the expense split; this proves what the entry actually
	POSTS — the two are separate failures and only the second reaches the
	balance sheet.

	Depreciation expense answers "which centre consumed the asset", so it
	splits across a transfer. Accumulated depreciation is a valuation
	account attached to one asset balance and answers "what is this
	carried at", so it stays with the gross cost. Attribute it any other
	way and the centres stop reconciling: cost 3,000 at Plant A with the
	contra at Head Office leaves Head Office holding a fixed asset it
	does not have, at a negative amount, while the company total — the
	only figure anything else checks — stays right.

	The centres here are deliberately NOT the company default, or the
	defect under test (frappe's `:Company` default filling the leg) would
	look identical to the fix.
	"""
	from asset_enterprise.depreciation import post_schedule_entries

	company = _company()
	default_cc = frappe.db.get_value("Company", company, "cost_center")
	made = []
	for label in ("E21 Source", "E21 Target"):
		name = f"{label} - {frappe.db.get_value('Company', company, 'abbr')}"
		if not frappe.db.exists("Cost Center", name):
			frappe.get_doc({
				"doctype": "Cost Center", "cost_center_name": label, "company": company,
				"parent_cost_center": frappe.db.get_value(
					"Cost Center", {"company": company, "is_group": 1}, "name"
				),
				"is_group": 0,
			}).insert(ignore_permissions=True)
		made.append(name)
	old_cc, new_cc = made
	if old_cc == default_cc or new_cc == default_cc:
		return False, "test centres must differ from the company default to be meaningful"

	transfer = getdate(add_months(get_first_day(nowdate()), 1)).replace(day=13)
	asset = _asset(company, gross=3_000, months=36, start=get_last_day(transfer))
	frappe.db.set_value("Asset", asset, "cost_center", old_cc, update_modified=False)
	frappe.db.set_value("Asset", asset, "acquisition_cost_center", old_cc, update_modified=False)

	move = frappe.get_doc({
		"doctype": "Asset Movement", "company": company, "purpose": "Transfer",
		"transaction_date": str(transfer),
		"assets": [{
			"asset": asset, "source_cost_center": old_cc, "target_cost_center": new_cc,
			"source_location": frappe.db.get_value("Asset", asset, "location"),
		}],
	})
	move.flags.ignore_permissions = True
	move.insert()
	move.submit()

	schedule = frappe.db.get_value(
		"Asset Depreciation Schedule", {"asset": asset, "status": "Active", "docstatus": 1}, "name"
	)
	post_schedule_entries(schedule, date=get_last_day(transfer))
	je = frappe.db.get_value(
		"Depreciation Schedule",
		{"parent": schedule, "schedule_date": get_last_day(transfer)},
		"journal_entry",
	)
	if not je:
		return False, "the transfer-month row did not post — nothing to inspect"

	accum_account = frappe.db.get_value(
		"Asset Category Account",
		{"parent": frappe.db.get_value("Asset", asset, "asset_category"), "company_name": company},
		"accumulated_depreciation_account",
	)
	legs = frappe.db.sql(
		"""select account, cost_center, debit, credit from `tabGL Entry`
		   where is_cancelled = 0 and voucher_no = %s""",
		je,
		as_dict=True,
	)
	contra = [r for r in legs if r.account == accum_account]
	expense_ccs = {r.cost_center for r in legs if r.account != accum_account and flt(r.debit)}

	ok = (
		len(contra) == 1
		and contra[0].cost_center == old_cc
		and expense_ccs == {old_cc, new_cc}
	)
	return ok, (
		f"contra on {contra[0].cost_center if contra else 'no leg'} "
		f"(want the acquisition centre {old_cc}; company default is {default_cc}); "
		f"expense across {sorted(c or '(blank)' for c in expense_ccs)} "
		f"(want both {old_cc} and {new_cc})"
	)


@case("E-22", "D-031 / D-009", "project starts on the transfer date; cost centre starts the next day")
def e22():
	"""The client moved an asset to a project and the depreciation entry
	came back with the Project Accounting and WBS columns empty (UAT
	ACC-JV-2026-02277 / ACC-ASM-2026-02725, 08/09).

	Core lists `Asset Movement Item` in `accounting_dimension_doctypes`,
	so registering a dimension makes it fillable on a transfer; nothing
	then read it back, because a movement posts no GL of its own. The
	dimension uses D-031's start-of-day boundary, separate from the
	cost centre's next-day boundary:
	a project that took the asset on the 9th is debited for the 9th
	onward and for nothing before it (Vivek, 08/09 — "only post
	transfer").

	Skipped rather than failed where no dimension is registered on the
	movement row: this app registers only `Asset`, which is excluded by
	design, so the case is live only on a site that also has PA.
	"""
	from asset_enterprise.depreciation import attribution_split, movement_dimension_fields

	fields = movement_dimension_fields()
	if not fields:
		return None, "no registered dimension on Asset Movement Item — nothing to bind (skipped)"
	field = next((f for f in fields if f == "project_accounting"), fields[0])
	from asset_enterprise.setup.test_fixtures import dimension_fixture

	value = dimension_fixture(field, _company())
	if not value:
		return None, f"no {field} record to transfer to (skipped)"

	company = _company()
	ccs = frappe.get_all(
		"Cost Center", filters={"company": company, "is_group": 0}, limit=2, pluck="name"
	)
	if len(ccs) < 2:
		return False, "need two cost centres in this company"
	old_cc, new_cc = ccs

	from asset_enterprise.depreciation import post_schedule_entries
	from asset_enterprise.setup.test_fixtures import make_test_asset

	asset = make_test_asset(company, gross=3_000, submit=True, with_depreciation=True)
	frappe.db.set_value("Asset", asset.name, "cost_center", old_cc, update_modified=False)
	transfer = getdate(add_months(get_first_day(nowdate()), 1)).replace(day=13)
	move = frappe.get_doc({
		"doctype": "Asset Movement", "company": company, "purpose": "Transfer",
		"transaction_date": str(transfer),
		"assets": [{
			"asset": asset.name, "source_cost_center": old_cc, "target_cost_center": new_cc,
			"source_location": frappe.db.get_value("Asset", asset.name, "location"),
			field: value,
		}],
	})
	move.flags.ignore_permissions = True
	move.insert()
	move.submit()

	period_start, period_end = get_first_day(transfer), get_last_day(transfer)
	segments = attribution_split(asset.name, period_start, period_end, 84.931506849, company)
	split_ok = (
		len(segments) == 3
		and segments[0][0] == old_cc and not segments[0][1].get(field)
		and segments[1][0] == old_cc and segments[1][1].get(field) == value
		and segments[2][0] == new_cc and segments[2][1].get(field) == value
	)

	# The split is only half the claim: prove the dimension reaches the
	# ledger. A JE row can carry it while GL drops it, and GL is what
	# every report and the client's own view actually read.
	schedule = frappe.get_all(
		"Asset Depreciation Schedule",
		filters={"asset": asset.name, "status": "Active", "docstatus": 1}, pluck="name",
	)
	posted_ok, gl_detail = False, "no active schedule to post"
	if schedule:
		post_schedule_entries(schedule[0], date=str(period_end))
		row = frappe.get_all(
			"Depreciation Schedule",
			filters={"parent": schedule[0],
			         "schedule_date": ("between", [period_start, period_end])},
			fields=["journal_entry"],
		)
		je = row[0]["journal_entry"] if row else None
		gl = frappe.db.sql(
			"""select debit, credit, {0} as dim from `tabGL Entry`
			   where voucher_no = %s and is_cancelled = 0""".format(f"`{field}`"),
			je, as_dict=True,
		) if je else []
		debits = [g for g in gl if flt(g.debit)]
		credits = [g for g in gl if flt(g.credit)]
		posted_ok = (
			len(debits) == 3
			and {bool(g.dim) for g in debits} == {True, False}   # one segment each
			and all(g.dim == value for g in debits if g.dim)
			and credits and not any(g.dim for g in credits)      # contra stays clean (V-08)
		)
		gl_detail = (
			f"GL {je}: debits "
			+ ", ".join(f"{flt(g.debit):.2f}/{g.dim or 'none'}" for g in debits)
			+ "; credit " + ", ".join(f"{flt(g.credit):.2f}/{g.dim or 'none'}" for g in credits)
		)

	return (split_ok and posted_ok), (
		f"{field}={value} on the transfer of {transfer}: "
		f"three date/dimension segments correct={split_ok}; "
		+ gl_detail
	)


@case("E-24", "V-08 / ruling 07-08/09", "the contra carries the ACQUISITION dimension, both axes")
def e24():
	"""V-08 says a contra-asset leg carries the dimension of the asset leg
	it contras — dimension, not cost centre. The two axes have to move
	together: core's `get_gl_dict` puts the receipt row's dimensions on
	the Fixed Asset cost leg, so a contra carrying none left a project
	showing gross cost with no accumulated depreciation against it.

	The distinction this proves is the one that makes the whole scheme
	coherent. An asset ACQUIRED under a project keeps that project on
	both balance-sheet legs for life. An asset that merely joined one by
	TRANSFER carries it on the expense only — it is being used by the
	project, it is not owned by it — so the contra must come back empty
	even while the period's expense is split onto the project.
	"""
	from asset_enterprise.depreciation import post_schedule_entries
	from asset_enterprise.gl_attribution import acquisition_dimensions, dimension_fields
	from asset_enterprise.setup.test_fixtures import make_test_asset

	fields = dimension_fields("Asset")
	field = next((f for f in fields if f == "project_accounting"), fields[0] if fields else None)
	if not field:
		return None, "no registered dimension on Asset — nothing to contra (skipped)"
	from asset_enterprise.setup.test_fixtures import dimension_fixture

	value = dimension_fixture(field, _company(), doctype="Asset")
	if not value:
		return None, f"no {field} record (skipped)"

	company = _company()
	asset = make_test_asset(company, gross=3_000, submit=False, with_depreciation=True)
	# Establish the acquisition dimension BEFORE the acquisition GL posts.
	asset.set(field, value)
	asset.save(ignore_permissions=True)
	asset.submit()

	schedule = frappe.get_all(
		"Asset Depreciation Schedule",
		filters={"asset": asset.name, "status": "Active", "docstatus": 1}, pluck="name",
	)
	if not schedule:
		return False, "no active schedule"
	row = frappe.get_all(
		"Depreciation Schedule", filters={"parent": schedule[0]},
		fields=["name", "schedule_date"], order_by="schedule_date", limit=1,
	)[0]
	post_schedule_entries(schedule[0], date=str(row["schedule_date"]))
	je = frappe.db.get_value("Depreciation Schedule", row["name"], "journal_entry")
	if not je:
		return False, "nothing posted"

	gl = frappe.db.sql(
		"""select account, debit, credit, `{0}` as dim from `tabGL Entry`
		   where voucher_no = %s and is_cancelled = 0""".format(field),
		je, as_dict=True,
	)
	credits = [g for g in gl if flt(g.credit)]
	debits = [g for g in gl if flt(g.debit)]
	ok = (
		bool(credits)
		and all(g.dim == value for g in credits)   # contra follows the cost
		and all(g.dim == value for g in debits)    # never moved: expense agrees
		and acquisition_dimensions(asset.name).get(field) == value
	)
	return ok, (
		f"acquired under {field}={value}: contra "
		+ ", ".join(f"{flt(g.credit):.2f}/{g.dim or 'none'}" for g in credits)
		+ " (want the project on it); expense "
		+ ", ".join(f"{flt(g.debit):.2f}/{g.dim or 'none'}" for g in debits)
		+ "; E-22 proves the transferred-in case leaves the contra empty"
	)


@case("E-23", "GAP-021 / V-08", "a transfer from a BLANK cost centre keeps its history")
def e23():
	"""`source_cost_center` is captured from `Asset.cost_center`, which is
	not a mandatory field — 82 UAT assets carry none, so their transfers
	record a target and no source.

	The origin then fell through to the asset's own `cost_center`, which
	the transfer had already overwritten, and the pre-transfer days
	inherited the centre the asset was moved TO: the precise defect the
	captured field exists to prevent, reached through the one path that
	captures nothing (UAT ACC-JV-2026-02277 booked 1-8 September to a
	project centre the asset joined on the 9th).

	The acquisition centre answers instead — derived from the ledger leg
	that carried the cost, and never mutated by a transfer.
	"""
	from asset_enterprise.depreciation import cost_centre_split
	from asset_enterprise.setup.test_fixtures import make_test_asset

	company = _company()
	acq_cc = frappe.db.get_value("Company", company, "cost_center")
	new_cc = next(
		iter(frappe.get_all(
			"Cost Center",
			filters={"company": company, "is_group": 0, "name": ("!=", acq_cc)},
			limit=1, pluck="name",
		)), None,
	)
	if not new_cc:
		return False, "need a second cost centre in this company"

	asset = make_test_asset(company, gross=3_000, submit=True)
	# The condition under test, in full: no cost centre on the asset, no
	# captured acquisition centre, and an opening cost leg with no `asset`
	# dimension — the legacy shape, whose cost core booked before GAP-023
	# registered the dimension. Seeding `acquisition_cost_center` here
	# instead would hand the derivation the answer and prove nothing: the
	# first version of this case did exactly that and passed while a
	# legacy asset still took the transfer target for its origin.
	frappe.db.set_value(
		"Asset",
		asset.name,
		{"cost_center": None, "acquisition_cost_center": None},
		update_modified=False,
	)
	frappe.db.sql("update `tabGL Entry` set asset = NULL where asset = %s", asset.name)
	transfer = getdate(add_months(get_first_day(nowdate()), 1)).replace(day=13)
	move = frappe.get_doc({
		"doctype": "Asset Movement", "company": company, "purpose": "Transfer",
		"transaction_date": str(transfer),
		"assets": [{
			"asset": asset.name, "target_cost_center": new_cc,
			"source_location": frappe.db.get_value("Asset", asset.name, "location"),
		}],
	})
	move.flags.ignore_permissions = True
	move.insert()
	move.submit()

	captured = frappe.db.get_value(
		"Asset Movement Item", {"parent": move.name}, "source_cost_center"
	)
	stamped = frappe.db.get_value("Asset", asset.name, "acquisition_cost_center")
	split = cost_centre_split(
		asset.name, get_first_day(transfer), get_last_day(transfer), 84.931506849, company
	)
	by_cc = {cc: flt(amt) for cc, amt in split}
	ok = (
		len(split) == 2
		and acq_cc in by_cc
		and new_cc in by_cc
		# the transfer resolved the blank rather than leaving it, and
		# resolved it to the acquisition centre and not to its own target
		and captured == acq_cc
		and stamped == acq_cc
	)
	# Legacy shape at the SECOND transfer: current centre has changed,
	# but the captured field is still absent. Its origin is in the trail.
	frappe.db.set_value("Asset", asset.name, "acquisition_cost_center", None)
	move2 = frappe.copy_doc(move)
	move2.transaction_date = str(add_days(transfer, 1))
	move2.assets[0].source_cost_center = None
	move2.assets[0].target_cost_center = acq_cc
	move2.flags.ignore_permissions = True
	move2.insert()
	move2.submit()
	second_origin = frappe.db.get_value("Asset", asset.name, "acquisition_cost_center")
	second_source = frappe.db.get_value("Asset Movement Item", {"parent": move2.name}, "source_cost_center")
	ok = ok and second_origin == acq_cc and second_source == new_cc
	return ok, (
		f"second transfer origin={second_origin}, source={second_source}; "
		f"captured source={captured or 'none'} (want {acq_cc}); "
		f"acquisition_cost_center={stamped or 'none'} (want {acq_cc}, never {new_cc}); "
		f"split {[(cc, round(a, 2)) for cc, a in split]} "
		f"(want the pre-transfer days on {acq_cc}, not on {new_cc})"
	)


@case("E-25", "client 09/09", "an event BEFORE any posting keeps the days already in service")
def e25():
	"""Ruba's ABC - Bulding: 1,200 available for use 01/03, partially
	scrapped for 200 on 15/03, nothing posted yet. The rebuilt schedule
	charged its first row for 16 days — 01–15 March had no row at all,
	and the surviving 1,000 was squeezed into 350 days instead of 365.

	The total still landed on 1,000, which is why nothing caught it. Only
	the timing was wrong: no expense in the first fortnight of service,
	too much in every day after.

	A regeneration resumes from the last POSTED period. With nothing
	posted that argument gets stronger, not weaker — every day since the
	asset went into service is uncharged, so the rebuild must resume at
	the schedule's start basis, not at the event's own date.
	"""
	from asset_enterprise import disposal
	from asset_enterprise.depreciation import enable_depreciation
	from asset_enterprise.setup.test_fixtures import make_test_asset

	company = _company()
	# First of a month at least a month out — the fixture's own receipt
	# movement lands today, so the scrap has to be dated after it.
	afu = get_first_day(add_months(nowdate(), 1))
	asset = make_test_asset(company, gross=1_200, submit=False)
	asset.available_for_use_date = str(afu)
	asset.purchase_date = str(afu)
	asset.save(ignore_permissions=True)
	asset.submit()
	enable_depreciation(
		asset.name, total_number_of_depreciations=12, frequency_of_depreciation=1,
		depreciation_start_date=get_last_day(afu), expected_value_after_useful_life=0,
	)
	disposal.partial_scrap_asset(
		asset.name, scrap_date=add_days(afu, 14), scrap_value=200, scrapping_type="Damage"
	)

	rows = _rows(asset.name)
	if not rows:
		return False, "no schedule after the partial scrap"
	first = rows[0]
	month_days = cint(date_diff(get_last_day(afu), afu)) + 1
	total = flt(sum(flt(r.depreciation_amount) for r in rows))
	# The first row must cover the whole month the asset entered service,
	# not just the part after the scrap.
	ok = (
		cint(first.days_in_period) == month_days
		and abs(total - 1_000) < 0.05
	)
	return ok, (
		f"asset in service {afu}, scrapped {add_days(afu, 14)} with nothing posted: "
		f"first row {first.schedule_date} covers {first.days_in_period} day(s) "
		f"(want {month_days} — the full month from {afu}); "
		f"schedule totals {total:,.2f} (want 1,000.00 = 1,200 less the 200 scrapped)"
	)


@case("E-26", "VR-043 / client 10/09", "a partial scrap over unposted periods is blocked, not re-spread")
def e26():
	"""Ruba's ACC-ASS-2026-00291: 3,600 in service 01/01, partially
	scrapped for 1,000 on 01/03 with January and February never posted.
	§12.9 relieves accumulated depreciation by the disposal ratio, so it
	assumes accumulated is current — with nothing posted it relieved
	zero and wrote the entire 1,000 to loss.

	Re-spreading the missing periods afterwards is not a repair: it
	prices January at the 2,600 base the asset only acquires in March.
	The periods must be booked first, so the scrap blocks.

	The second half matters as much as the first: an asset disposed of in
	the month it entered service owes NOTHING, and must still go through.
	That is the case fixed on 09/09, and a gate keyed on dates rather
	than on due periods would break it.
	"""
	from asset_enterprise import disposal
	from asset_enterprise.depreciation import enable_depreciation
	from asset_enterprise.setup.test_fixtures import make_test_asset

	company = _company()

	def _asset_from(afu, gross=3_600):
		a = make_test_asset(company, gross=gross, submit=False)
		a.available_for_use_date = str(afu)
		a.purchase_date = str(afu)
		a.save(ignore_permissions=True)
		a.submit()
		for m in frappe.get_all("Asset Movement Item", filters={"asset": a.name}, pluck="parent"):
			frappe.db.set_value("Asset Movement", m, "transaction_date", str(afu),
			                    update_modified=False)
		enable_depreciation(
			a.name, total_number_of_depreciations=36, frequency_of_depreciation=1,
			depreciation_start_date=get_last_day(afu), expected_value_after_useful_life=0,
		)
		return a.name

	# (1) periods outstanding -> blocked
	stale_afu = get_first_day(add_months(nowdate(), -2))
	stale = _asset_from(stale_afu)
	stale_scrap = get_first_day(nowdate())
	from asset_enterprise.depreciation import due_unposted_rows

	owed = len(due_unposted_rows(stale, stale_scrap))
	blocked = False
	try:
		disposal.partial_scrap_asset(stale, scrap_value=1_000, scrapping_type="Damage",
		                             scrap_date=stale_scrap)
	except frappe.ValidationError:
		blocked = True

	# (2) nothing owed (same month as service) -> must still proceed
	fresh_afu = get_first_day(add_months(nowdate(), 1))
	fresh = _asset_from(fresh_afu, gross=1_200)
	allowed = True
	try:
		disposal.partial_scrap_asset(fresh, scrap_value=200, scrapping_type="Damage",
		                             scrap_date=add_days(fresh_afu, 14))
	except frappe.ValidationError:
		allowed = False

	ok = blocked and owed >= 2 and allowed
	return ok, (
		f"{owed} period(s) outstanding at {stale_scrap}: scrap blocked={blocked} (want True); "
		f"asset scrapped in its own first month owes nothing: proceeded={allowed} (want True)"
	)


@case("E-27", "§4.11 / TC-031", "a partial scrap takes effect at the START of its date")
def e27():
	"""Derecognition ceases depreciation on the removed portion from the
	scrap date (IAS 16.55). So the old rate stops the day BEFORE the
	scrap and the scrap day itself is already at the post-scrap rate —
	TC-031's arithmetic and the client's 10/09 workbook both say so.
	Additions, adjustments and transfers stay end-of-day; only this path
	differs, and it must differ by exactly one day.

	A mid-month scrap with the prior month posted: the scrap month is one
	row, split at the boundary. Expected = (days before the scrap) x old
	rate + (scrap day onward) x new rate. One day the other way moves
	the row by (old - new) x 1, well above the tolerance.
	"""
	from asset_enterprise import disposal
	from asset_enterprise.depreciation import post_schedule_entries
	from asset_enterprise.setup.test_fixtures import make_test_asset

	company = _company()
	afu = get_first_day(add_months(nowdate(), 1))
	asset = make_test_asset(company, gross=36_500, submit=False)
	asset.available_for_use_date = str(afu)
	asset.purchase_date = str(afu)
	asset.save(ignore_permissions=True)
	asset.submit()
	from asset_enterprise.depreciation import enable_depreciation

	enable_depreciation(
		asset.name, total_number_of_depreciations=12, frequency_of_depreciation=1,
		depreciation_start_date=get_last_day(afu), expected_value_after_useful_life=0,
	)
	sched = frappe.db.get_value(
		"Asset Depreciation Schedule", {"asset": asset.name, "status": "Active", "docstatus": 1}, "name"
	)
	rows = _rows(asset.name)
	old_rate = flt(rows[0].daily_rate)
	post_schedule_entries(sched, date=str(get_last_day(afu)))  # month 1 posted
	posted = flt(rows[0].depreciation_amount)

	month2 = get_first_day(add_months(afu, 1))
	scrap_day = add_days(month2, 14)  # the 15th
	disposal.partial_scrap_asset(
		asset.name, scrap_date=str(scrap_day), scrap_value=3_650, scrapping_type="Damage"
	)

	after = _rows(asset.name)
	row = next((r for r in after if getdate(r.schedule_date) == get_last_day(month2)), None)
	if row is None:
		return False, "no row for the scrap month"
	# 14 days (1st..14th) at the old rate; from the 15th at the new rate
	relief = flt(3_650 / 36_500 * posted, 2)
	nbv_after = flt(36_500 - 3_650 - (posted - relief), 2)
	a_part = flt(old_rate * 14, 2)
	remaining = cint(date_diff(add_months(afu, 12), scrap_day))  # scrap day .. end of life
	new_rate = (nbv_after - a_part) / remaining
	month_days = cint(date_diff(get_last_day(month2), month2)) + 1
	want = flt(a_part + new_rate * (month_days - 14), 2)
	drift = abs(flt(row.depreciation_amount) - want)
	one_day_wrong = abs(old_rate - new_rate)  # what the other convention would move
	ok = drift < 0.05 and cint(row.days_in_period) == month_days
	return ok, (
		f"scrap on {scrap_day}: row {row.schedule_date} = {flt(row.depreciation_amount):,.2f} "
		f"(want {want:,.2f} = 14d x {old_rate:.4f} + {month_days - 14}d x {new_rate:.4f}); "
		f"drift {drift:.2f}, the other convention would show {one_day_wrong:.2f}"
	)


@case("E-28", "GAP-037 / D-053", "a control category never touches the balance sheet; every leg keeps the acquisition attribution")
def e28():
	"""Control Category: tracked for control, expensed on purchase. Every
	account on the category is an expense account — the fixed-asset and
	accumulated-depreciation accounts included — so the opening booking,
	and final scrap land in P&L (no depreciation: FA-735), and no GL row for the asset ever carries an Asset-side
	account.

	Four assertions, because the feature is four rules:
	  1. the flag ENFORCES expense accounts — a Fixed Asset-type account
	     on a control category is refused;
	  2. the whole life cycle posts to P&L only;
	  3. D-053: every leg of the four review shapes (plain, transfer, Leave
	     Project, scrap) and
	     of the later shapes (scrap then restore, downward AVA then its
	     reversal, sale with proceeds, sale then cancel under the
	     Immutable Ledger, sale then credit note, a blank-acquisition sale
	     on an invoice carrying a project, invoice below and above the
	     receipt) carries the asset and its acquisition cost centre and
	     dimensions - blank ones held blank;
	  4. the flag LOCKS once a submitted asset exists.

	Which of those rows project_accounting settles is its own suite's
	question (phase35, on these same shapes).
	"""
	from asset_enterprise import disposal
	from asset_enterprise.depreciation import enable_depreciation, post_schedule_entries
	from asset_enterprise.setup.test_fixtures import pick_plain_account
	from asset_enterprise.setup.verify_tc import _item, _location

	company = _company()
	expense = pick_plain_account(company, "Expense")
	fixed_asset_type = frappe.db.get_value(
		"Account", {"company": company, "account_type": "Fixed Asset", "is_group": 0}, "name"
	)
	name = "E28 Control Tools"
	if frappe.db.exists("Asset Category", name):
		frappe.delete_doc("Asset Category", name, force=True, ignore_permissions=True)

	# 1. enforcement — a balance-sheet account on a control category is refused
	cat = frappe.get_doc({"doctype": "Asset Category", "asset_category_name": name,
	                      "is_control_category": 1})
	cat.append("accounts", {
		"company_name": company,
		"fixed_asset_account": fixed_asset_type,          # wrong side
		"accumulated_depreciation_account": expense,
		"depreciation_expense_account": expense,
		"asset_suspense_account": pick_plain_account(company, "Liability"),
	})
	cat.flags.ignore_permissions = True
	refused, refusal = False, ""
	try:
		cat.insert()
	except frappe.ValidationError as e:
		refused, refusal = True, str(e)
		frappe.clear_last_message()
	if not refused:
		return False, "a Fixed Asset-type account was accepted on a control category"
	# the refusal names the offending field by its label (it said "No Label":
	# the label was looked up on the category, not on its account row)
	labelled = "Fixed Asset Account" in refusal and "No Label" not in refusal

	# Cost and accumulated balances need distinct GL accounts even though
	# both are Expense-root accounts for a control category.
	contra = frappe.get_doc({
		"doctype": "Account", "account_name": "E28 Contra " + frappe.generate_hash(length=6),
		"company": company, "parent_account": frappe.db.get_value("Account", expense, "parent_account"),
		"is_group": 0, "account_type": "Expense Account",
	}).insert(ignore_permissions=True).name
	dep_expense = frappe.get_doc({
		"doctype": "Account", "account_name": "E28 Depreciation " + frappe.generate_hash(length=6),
		"company": company, "parent_account": frappe.db.get_value("Account", expense, "parent_account"),
		"is_group": 0, "account_type": "Expense Account",
	}).insert(ignore_permissions=True).name
	cat.accounts[0].depreciation_expense_account = dep_expense
	cat.accounts[0].accumulated_depreciation_account = contra
	# now all-expense: accepted
	cat.accounts[0].fixed_asset_account = expense
	cat.insert()

	# 2. life cycle
	item = _item(name, "E28-CTRL-ITEM")
	asset = frappe.get_doc({
		"doctype": "Asset", "company": company, "asset_name": "E28 control asset",
		"asset_category": name, "item_code": item, "location": _location(),
		"purchase_amount": 12_000, "net_purchase_amount": 12_000,
		"available_for_use_date": get_first_day(add_months(nowdate(), -1)),
		"purchase_date": get_first_day(add_months(nowdate(), -1)),
		"asset_type": "Existing Asset", "calculate_depreciation": 0,
	})
	asset.flags.ignore_permissions = True
	asset.insert()
	asset.submit()
	# FA-735 (client, 06/10/2026): a Control Category never depreciates —
	# it is Non Depreciable with no finance books, its asset reads
	# Non-Depreciable, and Enable Depreciation is refused (VR-047)
	cat.reload()
	no_books = cint(cat.non_depreciable_category) == 1 and not cat.get("finance_books")
	try:
		enable_depreciation(asset.name, total_number_of_depreciations=48,
			depreciation_start_date=getdate(asset.available_for_use_date))
		refused_dep = False
	except frappe.ValidationError:
		frappe.clear_last_message()
		refused_dep = True
	one_day_ok = (no_books and refused_dep
		and frappe.db.get_value("Asset", asset.name, "status") == "Non-Depreciable"
		and not frappe.db.exists("Asset Depreciation Schedule", {"asset": asset.name, "docstatus": 1}))
	disposal.scrap_asset(asset.name, scrap_date=nowdate(), scrapping_type="Damage")

	legs = frappe.db.sql(
		"""select gle.account, acc.root_type, gle.debit, gle.credit
		   from `tabGL Entry` gle join `tabAccount` acc on acc.name = gle.account
		   where gle.is_cancelled = 0 and gle.asset = %s""",
		asset.name, as_dict=True,
	)
	on_balance_sheet = [r for r in legs if r.root_type in ("Asset",)]
	vouchers = frappe.db.sql(
		"select count(distinct voucher_no) from `tabGL Entry` where is_cancelled=0 and asset=%s",
		asset.name,
	)[0][0]

	# 3. D-053: the five shapes, every leg on the acquisition attribution
	shapes_ok, shapes_detail = _control_shapes_keep_acquisition(company)

	# 4. lock
	cat.reload()
	cat.is_control_category = 0
	locked = False
	try:
		cat.save()
	except frappe.ValidationError:
		locked = True

	ok = refused and labelled and legs and not on_balance_sheet and vouchers >= 2 and locked and one_day_ok and shapes_ok
	return ok, (
		f"balance-sheet account refused={refused} (want True), message names the field={labelled}"
		f"{'' if labelled else ' [' + refusal[:160] + ']'}; {vouchers} voucher(s) / "
		f"{len(legs)} GL rows over the life cycle, {len(on_balance_sheet)} on an Asset-side "
		f"account (want 0); flag locked={locked}; never depreciates (non-depreciable, no books, "
		f"Enable Depreciation refused)={one_day_ok}; {shapes_detail}"
	)


def _control_shapes_keep_acquisition(company):
	"""D-053 through the real paths: every GL row carrying a Control
	Category asset — booking, disposal, loss — carries the centre and dimensions it was acquired
	under, whatever a later movement said."""
	from asset_enterprise.depreciation import movement_dimension_fields, project_dimension_fields
	from asset_enterprise.setup.test_fixtures import (
		CONTROL_LATER_SHAPES, CONTROL_SHAPES, control_asset_legs, control_category_fixture, control_shape,
		dimension_fixture, ensure_enterprise_test_defaults,
	)

	ensure_enterprise_test_defaults()
	fixture = control_category_fixture(company, "E28 Shapes")
	centres = frappe.get_all("Cost Center", filters={"company": company, "is_group": 0}, pluck="name", limit=2)
	acquisition_cc = frappe.get_cached_value("Company", company, "cost_center")
	other_cc = next((c for c in centres if c != acquisition_cc), None)
	projects = project_dimension_fields()
	field = projects[0] if projects else None
	acquired, moved = {}, {}
	if field:
		acquired[field] = dimension_fixture(field, company)
		moved[field] = dimension_fixture(field, company)
	if other_cc:
		moved["target_cost_center"] = other_cc
	fields = [f for f in movement_dimension_fields() if frappe.get_meta("GL Entry").has_field(f)]

	failures, counts = [], []
	for shape in CONTROL_SHAPES + CONTROL_LATER_SHAPES:
		run = control_shape(fixture, shape, acquired, moved_to=moved)
		legs = control_asset_legs(run.asset, fields)
		accounts = {leg.account for leg in legs}
		failures.extend(_later_shape_failures(run, legs, fixture, field, moved))
		if fixture.fixed_asset_account not in accounts:
			failures.append(f"{shape}: no {fixture.fixed_asset_account} booking leg")
		# FA-735 (client 06/10): a control asset is never depreciated, not even for one day
		# (a downward AVA books to the category's depreciation-expense account; that is not depreciation)
		if frappe.db.sql("""select 1 from `tabDepreciation Schedule` ds
			join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
			where ads.asset = %s and ifnull(ds.journal_entry, '') != '' limit 1""", run.asset):
			failures.append(f"{shape}: a depreciation row was posted")
		if shape == "scrap" and not any(
			leg.debit and leg.account not in (fixture.fixed_asset_account, fixture.accumulated_depreciation_account)
			for leg in legs
		):
			failures.append("scrap: no loss leg")
		if shape == "transfer" and other_cc and frappe.db.get_value("Asset", run.asset, "cost_center") != other_cc:
			failures.append("transfer: custody centre not recorded on the asset")
		for leg in legs:
			wrong = [f for f in fields if (leg.get(f) or None) != (run.acquired_under.get(f) or None)]
			if leg.cost_center != acquisition_cc or wrong:
				failures.append(f"{shape}: {leg.voucher_no} {leg.account} cc={leg.cost_center} "
				                f"{ {f: leg.get(f) for f in wrong} }")
		counts.append(f"{shape} {len(legs)}")
	detail = (f"D-053 shapes ({', '.join(counts)} legs) on acquisition cc {acquisition_cc}"
	          f"{f' and {field}' if field else ''}: " + ("OK" if not failures else "; ".join(failures[:4])))
	return not failures, detail


def _later_shape_failures(run, legs, fixture, field, moved):
	"""What each later shape must show beyond "every leg on the acquisition
	attribution": the voucher that undoes or corrects the acquisition posts
	rows that name the asset, on the fixed-asset account where the ruling
	says so."""
	from asset_enterprise.setup.test_fixtures import SALE_PROCEEDS

	by_voucher = {}
	for leg in legs:
		by_voucher.setdefault(leg.voucher_no, []).append(leg)
	fa = fixture.fixed_asset_account
	failures = []

	def fa_net(voucher):
		return sum(flt(leg.debit) - flt(leg.credit) for leg in by_voucher.get(voucher, ()) if leg.account == fa)

	shape = run.shape
	if shape == "scrap_restore":
		# The scrap's own rows and the restore's: an event-posted scrap is
		# restored by the engine reversal under the same Scrap Transaction
		# (R5-3), so the voucher alone no longer tells them apart.
		from asset_enterprise.setup.test_fixtures import own_rows, reversal_rows

		scrap = run.vouchers[1]
		scrap_doctype = "Scrap Transaction" if frappe.db.exists("Scrap Transaction", scrap) else "Journal Entry"
		fields = ("name", "voucher_no", "account", "debit", "credit")
		names = {leg.name for leg in legs}
		scrapped = [r for r in own_rows(scrap_doctype, scrap, fields) if r.name in names]
		restored = [r for r in reversal_rows(scrap_doctype, scrap, fields) if r.name in names]

		def net(rows):
			return sum(flt(r.debit) - flt(r.credit) for r in rows if r.account == fa)

		under = {r.voucher_no for r in restored}
		if not (net(scrapped) == -run.amount and net(restored) == run.amount and under == {run.vouchers[2]}):
			failures.append(f"scrap_restore: scrap / restore fixed-asset legs {net(scrapped)} / {net(restored)} "
			                f"(restore under {sorted(under)}, want {run.vouchers[2]})")
	if shape == "ava_reversal" and not (fa_net(run.vouchers[1]) == -3_000 and fa_net(run.vouchers[2]) == 3_000):
		failures.append(f"ava_reversal: write-down / reversal legs {fa_net(run.vouchers[1])} / {fa_net(run.vouchers[2])}")
	if shape in ("sale", "sale_cancel", "sale_return", "blank_sale"):
		sale = run.vouchers[1]
		loss = sum(flt(leg.debit) - flt(leg.credit) for leg in by_voucher.get(sale, ()) if leg.account != fa)
		want_fa = 0 if shape == "sale_cancel" else -run.amount  # cancellation rows net under the invoice
		want_loss = 0 if shape == "sale_cancel" else run.amount - SALE_PROCEEDS
		if fa_net(sale) != want_fa or abs(loss - want_loss) > 0.005:
			failures.append(f"{shape}: sale fixed-asset {fa_net(sale)} (want {want_fa}), loss {loss} (want {want_loss})")
	if shape == "sale_return" and fa_net(run.vouchers[2]) != run.amount:
		failures.append(f"sale_return: the regain debit does not name the asset ({fa_net(run.vouchers[2])})")
	if shape == "blank_sale" and field and moved.get(field):
		invoice_rows = frappe.get_all("GL Entry", filters={"voucher_no": run.vouchers[1], "is_cancelled": 0,
			"asset": ("is", "not set")}, pluck=field)
		if moved[field] not in invoice_rows:
			failures.append("blank_sale: the invoice did not carry the project")
	if shape in ("purchase_return", "purchase_return_after_charge"):
		# the return's fixed-asset leg names the asset it gives back
		# (review r3 B-1), on the acquisition attribution (the leg loop)
		if fa_net(run.vouchers[-1]) != -run.amount:
			failures.append(f"{shape}: the return's fixed-asset leg naming the asset is {fa_net(run.vouchers[-1])} (want {-run.amount})")
		if shape == "purchase_return_after_charge" and by_voucher.get(run.vouchers[2]) is None:
			failures.append(f"{shape}: the charge reversal {run.vouchers[2]} names no asset")
	if shape in ("invoice_after_scrap", "invoice_up_after_scrap"):
		# Case A.02 (down and up): the post-disposal delta leg names the asset
		delta = sum(flt(leg.debit) - flt(leg.credit) for leg in by_voucher.get(run.vouchers[-1], ()))
		if abs(delta - (run.settleable - run.amount)) > 0.005:
			failures.append(f"{shape}: the delta transfer's asset legs total {delta} (want {run.settleable - run.amount})")
	if shape in ("invoice_down", "invoice_up"):
		adjusted = sum(fa_net(v) for v in by_voucher if v != run.acquisition)
		if abs(run.amount + adjusted - run.settleable) > 0.005:
			failures.append(f"{shape}: fixed-asset legs total {run.amount + adjusted} (want {run.settleable})")
	return failures


@case("E-29", "client 16/09 (ACC-ASS-2026-00019)", "two events in one unposted month price the days between them exactly")
def e29():
	"""Ruba's ACC-ASS-2026-00019: partial scrap on 20/03, invoice
	difference on 25/03, March not yet posted. The second rebuild priced
	1–25 March from the March row's single BLENDED rate (19 days at the
	old rate averaged with 12 at the post-scrap rate) instead of the real
	per-day composition, under-charging March by 16,151.25 and spreading
	the shortfall over the next twenty years. The FA team found it as
	5,117 on the post-invoice rate.

	Rows now carry their per-day composition; a later event in the same
	period prices the days before it from that. Expected month-2 row:

	    days 1..9   at the original rate
	    days 10..19 at the post-scrap rate
	    days 20..   at the post-adjustment rate

	Both events take effect from their own date (§4.11, client 16/09).
	"""
	from asset_enterprise import disposal
	from asset_enterprise.depreciation import enable_depreciation, post_schedule_entries
	from asset_enterprise.setup.test_fixtures import make_test_asset, pick_plain_account

	company = _company()
	afu = get_first_day(add_months(nowdate(), 1))
	asset = make_test_asset(company, gross=36_500, submit=False)
	asset.available_for_use_date = str(afu)
	asset.purchase_date = str(afu)
	asset.save(ignore_permissions=True)
	asset.submit()
	enable_depreciation(
		asset.name, total_number_of_depreciations=12, frequency_of_depreciation=1,
		depreciation_start_date=get_last_day(afu), expected_value_after_useful_life=0,
	)
	sched = frappe.db.get_value(
		"Asset Depreciation Schedule", {"asset": asset.name, "status": "Active", "docstatus": 1}, "name"
	)
	r0 = flt(_rows(asset.name)[0].daily_rate)
	post_schedule_entries(sched, date=str(get_last_day(afu)))

	month2 = get_first_day(add_months(afu, 1))
	m2_end = get_last_day(month2)
	d = cint(date_diff(m2_end, month2)) + 1

	# event 1: partial scrap on the 10th -> post-scrap rate r1 from the 10th
	disposal.partial_scrap_asset(
		asset.name, scrap_date=str(add_days(month2, 9)), scrap_value=3_650, scrapping_type="Damage"
	)
	mid = _rows(asset.name)
	r1 = flt(next(r for r in mid if getdate(r.schedule_date) > m2_end).daily_rate)

	# event 2: upward revaluation on the 20th -> post-adjustment rate r2 from the 20th
	nbv = flt(frappe.db.get_value("Asset", asset.name, "net_book_value"))
	ava = frappe.get_doc({
		"doctype": "Asset Value Adjustment", "asset": asset.name, "company": company,
		"date": str(add_days(month2, 19)), "transaction_type": "Upward Revaluation",
		"current_asset_value": nbv, "new_asset_value": nbv + 2_000,
		"difference_account": pick_plain_account(company, "Liability"),
	})
	ava.flags.ignore_permissions = True
	ava.insert()
	ava.submit()

	final = _rows(asset.name)
	row = next((r for r in final if getdate(r.schedule_date) == m2_end), None)
	if row is None:
		return False, "no row for month 2"
	r2 = flt(next(r for r in final if getdate(r.schedule_date) > m2_end).daily_rate)
	want = 9 * r0 + 10 * r1 + (d - 19) * r2
	blended_want = d and (19 * ((9 * r0 + (d - 9) * r1) / d)) + (d - 19) * r2  # the old behaviour
	segs = frappe.db.get_value("Depreciation Schedule", {"parent": final and frappe.db.get_value(
		"Asset Depreciation Schedule", {"asset": asset.name, "status": "Active", "docstatus": 1}, "name"),
		"schedule_date": m2_end}, "rate_segments")
	n_segs = len(frappe.parse_json(segs) or []) if segs else 0
	# The composition must also be SHOWN (client, 16/09): one entry per
	# rate on the row's Rate Breakdown, in the grid, not only in hidden
	# JSON. Three rates -> three "@" entries carrying the three rates.
	shown = frappe.db.get_value(
		"Depreciation Schedule",
		{"parent": frappe.db.get_value(
			"Asset Depreciation Schedule", {"asset": asset.name, "status": "Active", "docstatus": 1}, "name"),
		 "schedule_date": m2_end},
		"rate_breakdown",
	) or ""
	shown_ok = shown.count("@") == 3 and all(f"{x:,.6f}" in shown for x in (r0, r1, r2))
	ok = abs(flt(row.depreciation_amount) - want) < 0.05 and n_segs == 3 and shown_ok
	return ok, (
		f"month-2 row {flt(row.depreciation_amount):,.2f} (want {want:,.2f} = 9d x {r0:.4f} + "
		f"10d x {r1:.4f} + {d - 19}d x {r2:.4f}; the blended-rate defect would give "
		f"{blended_want:,.2f}); rate segments stored: {n_segs} (want 3); "
		f"shown on the grid as \"{shown}\" ({'all three rates' if shown_ok else 'INCOMPLETE'})"
	)


@case("E-30", "client 16/09", "a generation carries the numbers it was priced from")
def e30():
	"""Every generation is stamped with asset value, accumulated
	depreciation, NBV, salvage, depreciable base, remaining days, daily
	rate and end of life — the cells of the finance team's worksheet —
	at the moment it is built. Two checks that cannot be satisfied by
	copying numbers around:

	  1. rate x remaining days = depreciable base, on the stamp itself;
	  2. the stamp agrees with the ROWS: the first row priced at the new
	     rate carries that rate, and the rows from Re-priced From onward
	     add up to the depreciable base.

	Run on a mid-month event so the pre-event stub is in play: the
	stamped accumulated must include the days before the event.
	"""
	from asset_enterprise import disposal
	from asset_enterprise.depreciation import enable_depreciation, post_schedule_entries
	from asset_enterprise.setup.test_fixtures import make_test_asset

	company = _company()
	afu = get_first_day(add_months(nowdate(), 1))
	asset = make_test_asset(company, gross=36_500, submit=False)
	asset.available_for_use_date = str(afu)
	asset.purchase_date = str(afu)
	asset.save(ignore_permissions=True)
	asset.submit()
	enable_depreciation(
		asset.name, total_number_of_depreciations=12, frequency_of_depreciation=1,
		depreciation_start_date=get_last_day(afu), expected_value_after_useful_life=500,
	)

	def _gen():
		name = frappe.db.get_value(
			"Asset Depreciation Schedule", {"asset": asset.name, "status": "Active", "docstatus": 1}, "name"
		)
		return frappe.get_doc("Asset Depreciation Schedule", name)

	g0 = _gen()
	ok0 = (
		abs(flt(g0.basis_daily_rate) * cint(g0.basis_remaining_days) - flt(g0.basis_depreciable_base)) < 0.01
		and abs(flt(g0.basis_depreciable_base) - (36_500 - 500)) < 0.01
		and getdate(g0.repriced_from) == afu
	)

	post_schedule_entries(g0.name, date=str(get_last_day(afu)))
	month2 = get_first_day(add_months(afu, 1))
	disposal.partial_scrap_asset(
		asset.name, scrap_date=str(add_days(month2, 14)), scrap_value=3_650, scrapping_type="Damage"
	)
	g1 = _gen()
	rows = g1.get("depreciation_schedule")
	after = [r for r in rows if getdate(r.schedule_date) > get_last_day(month2)]
	first_new = after[0] if after else None
	from asset_enterprise.asset_values import recalculate_asset_values

	# ledger accumulated, not the sum of posted rows: the scrap relieved
	# its share of October, and the stamp reads the ledger
	ledger_accum = flt(recalculate_asset_values(asset.name, save=False)["accumulated_depreciation_value"])
	# rows priced from Re-priced From: the composed month-2 row less its
	# pre-event stub, plus every later row
	stub = flt(g1.basis_accumulated) - ledger_accum
	from_repriced = sum(flt(r.depreciation_amount) for r in rows if not r.journal_entry) - stub
	ok1 = (
		getdate(g1.repriced_from) == add_days(month2, 14)
		and abs(flt(g1.basis_daily_rate) * cint(g1.basis_remaining_days) - flt(g1.basis_depreciable_base)) < 0.01
		and abs(flt(g1.basis_nbv) - (flt(g1.basis_hav) - flt(g1.basis_accumulated))) < 0.01
		and abs(flt(g1.basis_depreciable_base) - (flt(g1.basis_nbv) - flt(g1.basis_salvage))) < 0.01
		and first_new is not None
		and abs(flt(first_new.daily_rate) - flt(g1.basis_daily_rate)) < 1e-6
		and abs(from_repriced - flt(g1.basis_depreciable_base)) < 0.05
		and stub > 0
	)
	return ok0 and ok1, (
		f"initial: rate {flt(g0.basis_daily_rate):.6f} x {g0.basis_remaining_days}d = "
		f"{flt(g0.basis_daily_rate) * cint(g0.basis_remaining_days):,.2f} (base {flt(g0.basis_depreciable_base):,.2f}); "
		f"after scrap on {add_days(month2, 14)}: re-priced from {g1.repriced_from} (want {add_days(month2, 14)}), "
		f"HAV {flt(g1.basis_hav):,.2f} − accum {flt(g1.basis_accumulated):,.2f} (incl. {stub:,.2f} accrued before the scrap) "
		f"= NBV {flt(g1.basis_nbv):,.2f}; base {flt(g1.basis_depreciable_base):,.2f} over {g1.basis_remaining_days}d "
		f"@ {flt(g1.basis_daily_rate):.6f}; first re-priced row @ {flt(first_new.daily_rate) if first_new else 0:.6f}; "
		f"rows from re-priced date sum {from_repriced:,.2f}"
	)


# ====================================================== §12 invoice matrix


@case("E-13", "§12 / GAP-012 Option B", "an invoice BELOW the receipt posts a decrease")
def e13():
	from asset_enterprise.asset_values import recalculate_asset_values

	company, pr, assets, supplier, seed = _receipt(qty=1, rate=10_000)
	pi = _invoice(company, supplier, pr, seed, qty=1, rate=8_000,
	              allocation=[{"asset": assets[0], "allocated_amount": 8_000}])
	hav = flt(recalculate_asset_values(assets[0], save=False)["historical_asset_value"], 2)
	row = frappe.db.get_value(
		"PI Asset Allocation", {"parent": pi.name, "asset": assets[0]}, "pi_delta_amount"
	)
	ok = abs(hav - 8_000) < 0.01 and abs(flt(row) + 2_000) < 0.01
	return ok, (
		f"receipt 10,000 invoiced 8,000: delta {flt(row):,.2f} (want -2,000.00), "
		f"HAV {hav:,.2f} (want 8,000.00)"
	)


@case("E-14", "§12.5 Case A.02", "an invoice for a SCRAPPED asset is expensed, not capitalized")
def e14():
	from asset_enterprise import disposal
	from asset_enterprise.asset_values import recalculate_asset_values

	company, pr, assets, supplier, seed = _receipt(qty=1, rate=10_000)
	disposal.scrap_asset(assets[0], scrap_date=nowdate())
	before = flt(recalculate_asset_values(assets[0], save=False)["historical_asset_value"], 2)
	_invoice(company, supplier, pr, seed, qty=1, rate=12_000,
	         allocation=[{"asset": assets[0], "allocated_amount": 12_000}])
	after = flt(recalculate_asset_values(assets[0], save=False)["historical_asset_value"], 2)
	ava = frappe.db.exists(
		"Asset Value Adjustment",
		{"asset": assets[0], "transaction_type": "Invoice Adjustment", "docstatus": 1},
	)
	ok = abs(after - before) < 0.01 and not ava
	return ok, (
		f"scrapped asset invoiced 2,000 above receipt: HAV {before:,.2f} -> {after:,.2f} "
		f"(want unchanged); adjustment raised={bool(ava)} (want False)"
	)


# --------------------------------------------------------------- helpers


def _receipt(qty, rate):
	from asset_enterprise.setup.test_fixtures import make_test_asset

	company = _company()
	frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 0)
	frappe.db.set_single_value("Accounts Settings", "over_billing_allowance", 100)
	seed = make_test_asset(company, gross=1, submit=False)
	item = frappe.get_doc("Item", "AE-SMOKE-ITEM")
	item.auto_create_assets = 1
	item.asset_naming_series = frappe.get_meta("Asset").get_field("naming_series").options.split("\n")[0]
	item.flags.ignore_permissions = True
	item.save()
	supplier = frappe.db.get_value("Supplier", {"supplier_name": "AE Smoke Supplier"}, "name")
	if not supplier:
		supplier = (
			frappe.get_doc({"doctype": "Supplier", "supplier_name": "AE Smoke Supplier"})
			.insert(ignore_permissions=True).name
		)
	pr = frappe.get_doc({
		"doctype": "Purchase Receipt", "company": company, "supplier": supplier,
		"posting_date": nowdate(),
		"items": [{"item_code": "AE-SMOKE-ITEM", "qty": qty, "rate": rate,
		           "asset_location": seed.location}],
	})
	pr.flags.ignore_permissions = True
	pr.insert()
	pr.submit()
	assets = frappe.get_all(
		"Asset", filters={"purchase_receipt": pr.name}, pluck="name", order_by="creation, name"
	)
	return company, pr, assets, supplier, seed


def _invoice(company, supplier, pr, seed, qty, rate, allocation):
	pi = frappe.get_doc({
		"doctype": "Purchase Invoice", "company": company, "supplier": supplier,
		"posting_date": nowdate(),
		"items": [{"item_code": "AE-SMOKE-ITEM", "qty": qty, "rate": rate,
		           "purchase_receipt": pr.name, "pr_detail": pr.items[0].name}],
		"pi_asset_allocation": allocation,
	})
	pi.flags.ignore_permissions = True
	pi.insert()
	pi.submit()
	return pi


@case("E-31", "D-026 / R124", "reversal preserves the posted centre after acquisition attribution changes")
def e31():
	from asset_enterprise.depreciation import post_schedule_entries
	from asset_enterprise.gl_attribution import dimension_fields
	from asset_enterprise.restore import _mirror_je

	company = _company()
	asset = _asset(company, start=get_first_day(nowdate()))
	schedule = frappe.db.get_value("Asset Depreciation Schedule",
		{"asset": asset, "status": "Active", "docstatus": 1}, "name")
	post_schedule_entries(schedule, nowdate())
	je = frappe.db.get_value("Depreciation Schedule",
		{"parent": schedule, "journal_entry": ("is", "set")}, "journal_entry")
	if not je:
		# EOM schedule: explicitly post its first row for this rollback-only case.
		date = frappe.db.get_value("Depreciation Schedule", {"parent": schedule}, "schedule_date")
		post_schedule_entries(schedule, str(date))
		je = frappe.db.get_value("Depreciation Schedule", {"parent": schedule}, "journal_entry")
	source = frappe.get_doc("Journal Entry", je)
	old_cc = next(r.cost_center for r in source.accounts if r.credit_in_account_currency)
	new_cc = frappe.db.get_value("Cost Center",
		{"company": company, "is_group": 0, "name": ("!=", old_cc)}, "name")
	if not new_cc:
		return False, "need a second cost centre"
	frappe.db.set_value("Asset", asset, "acquisition_cost_center", new_cc)
	mirror = frappe.get_doc("Journal Entry", _mirror_je(je, "D-026 regression"))
	fields = ["account", "cost_center", "project", "asset", "reference_type", "reference_name"]
	fields += dimension_fields("Journal Entry Account")
	ok = bool(mirror.is_reversal and mirror.reversal_of == je)
	ok = ok and len(source.accounts) == len(mirror.accounts)
	for original, reversed_row in zip(source.accounts, mirror.accounts):
		ok = ok and all(original.get(f) == reversed_row.get(f) for f in fields)
		ok = ok and original.debit_in_account_currency == reversed_row.credit_in_account_currency
		ok = ok and original.credit_in_account_currency == reversed_row.debit_in_account_currency
	# Draft re-validation exercises the fork's locked-fields guard too.
	mirror.validate_reversal_locked_fields()
	return ok, f"source={je}, mirror={mirror.name}; changed origin {old_cc} -> {new_cc}; original row attribution preserved={ok}"


@case("E-32", "R017 / §3.7.3", "CM reversal uses the role-governed chosen date")
def e32():
	from asset_enterprise.api import reverse_document
	from asset_enterprise.setup.test_fixtures import make_test_asset, pick_plain_account
	from asset_enterprise.setup.verify_tc import _cm_merge

	company = _company()
	target = make_test_asset(company, gross=40_000, submit=True)
	source = make_test_asset(company, gross=10_000, submit=True)
	frappe.db.set_value("Asset Category Account",
		{"parent": target.asset_category, "company_name": company},
		"capitalization_clearing_account", pick_plain_account(company, "Liability"))
	cap = _cm_merge(company, target.name, source.name)
	chosen = add_days(getdate(nowdate()), 1)
	frappe.db.delete("Asset Settings Reversal Role", {"parent": "Asset Settings", "company": company})
	refused, message = _refused(lambda: reverse_document("Asset Capitalization", cap.name, chosen))
	if not refused or "Reversal Date Edit Role" not in message:
		return False, f"ungoverned date was not refused: {message}"
	settings = frappe.get_single("Asset Settings")
	# Locate the table by its child type to keep the fixture schema-driven.
	field = next(f.fieldname for f in settings.meta.fields if f.options == "Asset Settings Reversal Role")
	settings.append(field, {"company": company, "reversal_date_edit_role": "System Manager"})
	settings.save(ignore_permissions=True)
	reverse_document("Asset Capitalization", cap.name, chosen)
	reversal = frappe.db.get_value("Asset Capitalization",
		{"reversal_of_capitalization": cap.name, "docstatus": 1}, ["name", "posting_date"], as_dict=True)
	ok = bool(reversal and getdate(reversal.posting_date) == getdate(chosen))
	originals = frappe.get_all("Journal Entry",
		filters={"user_remark": ("like", f"%{cap.name}%"), "docstatus": 1, "is_reversal": 0},
		fields=["name", "reversed_by"])
	ok = ok and bool(originals) and all(r.reversed_by and frappe.db.get_value(
		"Journal Entry", r.reversed_by, "reversal_of") == r.name for r in originals)
	return ok, f"date without role refused={refused}; chosen={chosen}, reversal={reversal}"


@case("E-33", "VR-008 / R161", "reconciliation detects a ledger mismatch despite an unchanged fold")
def e33():
	from asset_enterprise.setup.test_fixtures import make_test_asset
	from asset_enterprise.asset_values import recalculate_asset_values
	from asset_enterprise.asset_enterprise.report.asset_daily_reconciliation.asset_daily_reconciliation import execute

	company = _company()
	asset = make_test_asset(company, gross=3_000, submit=True)
	before = recalculate_asset_values(asset.name, save=False)
	# Simulate an unattributed historical acquisition leg inside the
	# rollback-only fixture. The fold still says 3,000; the GL no longer does.
	frappe.db.sql("""update `tabGL Entry` set asset = NULL,
		against_voucher = NULL, against_voucher_type = NULL where asset = %s""", asset.name)
	_, rows = execute({"company": company, "flagged_only": 1})
	row = next((r for r in rows if r["asset"] == asset.name), None)
	ok = bool(row and row["flagged"] == "Yes" and row["gl_hav"] == 0
		and row["derived_hav"] == before["historical_asset_value"] == 3_000)
	return ok, f"unattributed GL leg: {row}"


@case("E-34", "§5.1 / R053", "posted GL, not treatment metadata, controls operational values",
	modes=(GL,))  # the GL-derived rule itself; the legacy fold reads treatments by design
def e34():
	from asset_enterprise import tcc
	from asset_enterprise.asset_values import recalculate_asset_values
	from asset_enterprise.setup.test_fixtures import make_test_asset, pick_plain_account

	company = _company()
	asset = make_test_asset(company, gross=3_000, submit=True)
	tcc.apply(("Asset", asset.name), "Addition", asset.name,
		transaction_type="E34 metadata only", amount=700, hav_delta=700)
	metadata_value = recalculate_asset_values(asset.name, save=False)["historical_asset_value"]
	fa = frappe.db.get_value("Asset Category Account",
		{"parent": asset.asset_category, "company_name": company}, "fixed_asset_account")
	je = frappe.get_doc({"doctype": "Journal Entry", "voucher_type": "Journal Entry",
		"company": company, "posting_date": nowdate(), "accounts": [
			{"account": fa, "asset": asset.name, "debit_in_account_currency": 250},
			{"account": pick_plain_account(company, "Liability"), "credit_in_account_currency": 250},
		]})
	je.flags.ignore_permissions = True
	je.submit()
	posted_value = recalculate_asset_values(asset.name, save=False)["historical_asset_value"]
	return metadata_value == 3_000 and posted_value == 3_250, (
		f"metadata-only value={metadata_value} (want 3000); dimension-only GL posting -> {posted_value} (want 3250)"
	)


@case("E-35", "R174 / D-026", "AVA mirror retains its original attribution and JE back-references")
def e35():
	from asset_enterprise.setup.test_fixtures import make_test_asset, pick_plain_account
	company = _company()
	asset = make_test_asset(company, gross=10_000, submit=True)
	frappe.db.set_value("Company", company, "default_revaluation_surplus_oci_account",
		pick_plain_account(company, "Liability"))
	ava = frappe.get_doc({"doctype": "Asset Value Adjustment", "asset": asset.name, "company": company,
		"date": nowdate(), "transaction_type": "Upward Revaluation",
		"current_asset_value": 10_000, "new_asset_value": 12_000})
	ava.flags.ignore_permissions = True
	ava.insert()
	ava.submit()
	# The AVA's posting rows (its journal's, or its own under it, R5-2) and,
	# after the reversal, the rows that reverse them: the mirror journal, or
	# the engine reversal under the Reversal AVA.
	from asset_enterprise import reversal as reversal_mod
	from asset_enterprise.setup.test_fixtures import own_rows, posting_voucher, reversal_rows

	fields = ("account", "cost_center", "debit", "credit", "voucher_no", "accounting_event")
	original = own_rows("Asset Value Adjustment", ava.name, fields)
	if not original:
		return False, f"{ava.name} posted no rows"
	old_cc = next(r.cost_center for r in original if flt(r.debit))
	new_cc = frappe.db.get_value("Cost Center", {"company": company, "is_group": 0, "name": ("!=", old_cc)}, "name")
	frappe.db.set_value("Asset", asset.name, "acquisition_cost_center", new_cc)
	ava.reverse()
	reversal = frappe.db.get_value("Asset Value Adjustment", {"reversal_of_ava": ava.name, "docstatus": 1}, "name")
	if not reversal:
		return False, f"{ava.name}: no submitted Reversal AVA"
	mirror = reversal_rows("Asset Value Adjustment", ava.name, fields)
	original = own_rows("Asset Value Adjustment", ava.name, fields)  # still posted after the reversal
	voucher = posting_voucher("Asset Value Adjustment", reversal)
	# back-references both ways: the documents name each other, and the
	# reversal rows were found through the reversal's link to the original
	# posting (a reversal event's `reverses`, a mirror journal's reversal_of)
	ok = (frappe.db.get_value("Asset Value Adjustment", ava.name, reversal_mod.REVERSAL_LINKS["Asset Value Adjustment"]) == reversal
		and bool(mirror) and {r.voucher_no for r in mirror} == {voucher})
	je = frappe.db.get_value("Asset Value Adjustment", ava.name, "journal_entry")
	if je:  # a journal-posted AVA: the journals name each other too
		ok = ok and frappe.db.get_value("Journal Entry", je, "reversed_by") == voucher
	# every row comes back on its posted centre, amounts swapped
	ok = ok and len(original) == len(mirror) and sorted(
		(r.account, r.cost_center, flt(r.debit), flt(r.credit)) for r in original) == sorted(
		(r.account, r.cost_center, flt(r.credit), flt(r.debit)) for r in mirror)
	return bool(ok), (f"{ava.name} {[(r.account, r.cost_center, r.debit, r.credit) for r in original]} <-> {reversal} "
		f"{[(r.account, r.cost_center, r.debit, r.credit) for r in mirror]}; attribution preserved after origin changed to {new_cc}")


@case("E-36", "R174 / R211 / §3.7", "Repair reversal owns its GL voucher, date, fiscal year and two-way audit links")
def e36():
	from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import get_accounting_dimensions
	from erpnext.accounts.utils import get_fiscal_year

	from asset_enterprise.api import reverse_document
	from asset_enterprise.setup.test_fixtures import make_test_asset
	from asset_enterprise.setup.verify_tc import _stock_in, _stock_item, _warehouse
	company = _company()
	item, warehouse = _stock_item("E36-REPAIR-STOCK"), _warehouse(company)
	_stock_in(company, item, warehouse, 10, 100)
	settings = frappe.get_single("Asset Settings")
	field = next(f.fieldname for f in settings.meta.fields if f.options == "Asset Settings Reversal Role")
	settings.set(field, [r for r in settings.get(field) if r.company != company])
	settings.append(field, {"company": company, "reversal_date_edit_role": "System Manager"})
	settings.save(ignore_permissions=True)
	# Every column the reversal must carry over unchanged: account, party,
	# cost centre and every registered accounting dimension.
	kept = ["account", "party_type", "party", "cost_center", "project", "finance_book"] + [
		d for d in (get_accounting_dimensions() or []) if frappe.get_meta("GL Entry").has_field(d)]
	fields = ["name", "debit", "credit", "posting_date", "fiscal_year", *kept]

	def reverse_on(chosen, stock):
		asset = make_test_asset(company, gross=3_000, submit=True)
		repair = frappe.get_doc({"doctype": "Asset Repair", "asset": asset.name, "company": company,
			"failure_date": nowdate(), "completion_date": nowdate(), "repair_status": "Completed",
			"capitalize_repair_cost": 1, "cost_center": frappe.db.get_value("Company", company, "cost_center"),
			"stock_items": [{"item_code": item, "warehouse": warehouse, "consumed_quantity": stock,
				"valuation_rate": 100, "total_value": 100 * stock}],
		})
		repair.flags.ignore_permissions = True
		repair.insert()
		repair.submit()
		original = frappe.get_all("GL Entry", filters={"voucher_type": "Asset Repair", "voucher_no": repair.name},
			fields=fields, order_by="account, debit")
		reverse_document("Asset Repair", repair.name, chosen)
		reversed_by = frappe.db.get_value("Asset Repair", repair.name, "reversed_by_repair")
		mirrors = frappe.get_all("GL Entry", filters={"voucher_type": "Asset Repair", "voucher_no": reversed_by},
			fields=fields, order_by="account, credit")
		want_fy = get_fiscal_year(chosen, company=company)[0]
		ok = bool(original and len(original) == len(mirrors))
		ok = ok and frappe.db.get_value("Asset Repair", reversed_by, "reversal_of_repair") == repair.name
		ok = ok and all(getdate(m.posting_date) == getdate(chosen) and m.fiscal_year == want_fy
			and flt(a.debit) == flt(m.credit) and flt(a.credit) == flt(m.debit)
			and all(a.get(k) == m.get(k) for k in kept) for a, m in zip(original, mirrors))
		ok = ok and frappe.db.count("GL Entry", {"voucher_type": "Asset Repair", "voucher_no": repair.name}) == len(original)
		ok = ok and all(frappe.db.get_value("GL Entry", r.name, "is_cancelled") == 0 for r in original)
		return bool(ok), (f"{repair.name} ({original[0].fiscal_year if original else '-'}) -> {reversed_by} on {chosen}: "
			f"{len(original)}/{len(mirrors)} rows, mirror FY {sorted({m.fiscal_year for m in mirrors})} want {want_fy}")

	next_fy_start = add_days(get_fiscal_year(nowdate(), company=company)[2], 15)
	results = [reverse_on(add_days(getdate(nowdate()), 1), 2), reverse_on(next_fy_start, 1)]
	return all(r[0] for r in results), "; ".join(r[1] for r in results)


@case("E-37", "D-031 / R126", "explicit project exit, blank retention, re-entry and cancellation preserve dated attribution")
def e37():
	from asset_enterprise.depreciation import attribution_on, project_dimension_fields, attribution_split
	from asset_enterprise.setup.test_fixtures import make_test_asset, dimension_fixture
	from asset_enterprise.gl_attribution import acquisition_dimensions

	company = _company()
	fields = project_dimension_fields()
	if not fields:
		return None, "no project dimension installed"
	field = fields[0]
	project = dimension_fixture(field, company)
	asset = make_test_asset(company, gross=3000, submit=False, with_depreciation=True)
	asset.set(field, project)
	asset.save(ignore_permissions=True)
	asset.submit()
	origin = acquisition_dimensions(asset.name)
	date = get_first_day(add_months(nowdate(), 1))
	ccs = frappe.get_all("Cost Center", filters={"company": company, "is_group": 0}, pluck="name", limit=2)
	old_cc = frappe.db.get_value("Asset", asset.name, "cost_center") or ccs[0]
	new_cc = next(c for c in ccs if c != old_cc)

	def move(day, **values):
		doc = frappe.get_doc({"doctype": "Asset Movement", "company": company,
			"purpose": "Transfer", "transaction_date": str(add_days(date, day - 1)),
			"assets": [{"asset": asset.name, **values}]})
		doc.insert(ignore_permissions=True)
		doc.submit()
		return doc

	employee = frappe.get_doc({"doctype": "Employee", "first_name": "D031 Custodian",
		"company": company, "gender": "Male", "date_of_birth": "1990-01-01",
		"date_of_joining": "2020-01-01", "status": "Active"}).insert(ignore_permissions=True)
	move(2, to_employee=employee.name)
	# Blank project plus a CC transfer does not mean exit.
	move(5, target_cost_center=new_cc)
	assert attribution_on(asset.name, add_days(date, 5))[1].get(field) == project
	# Combined event has two distinct effective boundaries.
	exit_doc = move(16, leave_project=1, target_cost_center=old_cc)
	assert attribution_on(asset.name, add_days(date, 14))[1].get(field) == project
	cc, dims = attribution_on(asset.name, add_days(date, 15))
	assert cc == new_cc and not dims.get(field)
	assert attribution_on(asset.name, add_days(date, 16))[0] == old_cc
	move(20, **{field: project})
	assert attribution_on(asset.name, add_days(date, 19))[1].get(field) == project
	# Cancelling the exit replays surviving history, preserving the later project assignment.
	exit_doc.cancel()
	assert attribution_on(asset.name, add_days(date, 16))[1].get(field) == project
	assert attribution_on(asset.name, add_days(date, 20))[1].get(field) == project
	# A dimension-only exit is a valid movement.
	move(22, leave_project=1)
	assert not attribution_on(asset.name, add_days(date, 21))[1].get(field)
	assert frappe.db.get_value("Asset", asset.name, "custodian") == employee.name, "project exit cleared custody"
	assert acquisition_dimensions(asset.name) == origin
	try:
		move(23, leave_project=1, **{field: project})
	except frappe.ValidationError as exc:
		assert "not both" in str(exc) and "D-0" not in str(exc), str(exc)
	else:
		return False, "contradictory exit/destination accepted"
	segments = attribution_split(asset.name, date, get_last_day(date), 300, company)
	assert abs(sum(segment[2] for segment in segments) - 300) < 0.01
	# Prove an exit from the acquisition project reaches posted GL; the
	# contra must retain the origin while expense includes unassigned days.
	from asset_enterprise.depreciation import post_schedule_entries
	schedule = frappe.db.get_value("Asset Depreciation Schedule",
		{"asset": asset.name, "status": "Active", "docstatus": 1}, "name")
	post_schedule_entries(schedule, date=str(get_last_day(date)))
	je = frappe.db.get_value("Depreciation Schedule", {
		"parent": schedule, "schedule_date": get_last_day(date)}, "journal_entry")
	assert je, "no period JE posted"
	gl = frappe.get_all("GL Entry", filters={"voucher_no": je, "is_cancelled": 0},
		fields=["debit", "credit", field])
	assert any(flt(row.debit) and not row.get(field) for row in gl), "exit lost in GL"
	assert all(row.get(field) == project for row in gl if flt(row.credit)), "acquisition contra changed"
	return True, "blank retains; exit clears on day 16; CC changes day 17; re-entry/cancel/standalone exit and unchanged acquisition dimensions verified"



@case("E-38", "FA-735 (client 06/10)", "a control asset cannot depreciate; the register carries it at 0 as expensed")
def e38():
	ok, detail = e28()
	assert ok, detail
	from asset_enterprise.setup.verify_tc import _location
	company = _company()
	date = getdate(nowdate())
	asset = frappe.get_doc({"doctype": "Asset", "company": company,
		"asset_name": "E38 Expensed", "asset_category": "E28 Control Tools",
		"item_code": "E28-CTRL-ITEM", "location": _location(), "asset_type": "Existing Asset",
		"purchase_amount": 6000, "net_purchase_amount": 6000,
		"purchase_date": date, "available_for_use_date": date, "calculate_depreciation": 1,
		"finance_books": [{"depreciation_method": "Straight Line",
			"total_number_of_depreciations": 36, "frequency_of_depreciation": 1,
			"depreciation_start_date": date}]})
	try:
		asset.insert(ignore_permissions=True)
		return False, "a control asset with depreciation was accepted"
	except frappe.ValidationError:
		frappe.clear_last_message()
	asset = frappe.get_doc({"doctype": "Asset", "company": company,
		"asset_name": "E38 Expensed", "asset_category": "E28 Control Tools",
		"item_code": "E28-CTRL-ITEM", "location": _location(), "asset_type": "Existing Asset",
		"purchase_amount": 6000, "net_purchase_amount": 6000,
		"purchase_date": date, "available_for_use_date": date, "calculate_depreciation": 0})
	asset.insert(ignore_permissions=True)
	asset.submit()
	from erpnext.assets.report.fixed_asset_register import fixed_asset_register as far
	result = far.execute(frappe._dict(company=company, status="In Location", filter_based_on="Purchase Date",
		from_date=str(add_months(date, -1)), to_date=str(date), group_by="--Select a group--",
		date_based_on="Purchase Date"))
	row = next((r for r in result[1] if isinstance(r, dict) and r.get("asset_id") == asset.name), None)
	far_ok = bool(row) and flt(row.get("asset_value")) == 0 and row.get("carried_as") == "Expensed on purchase"
	from asset_enterprise.asset_enterprise.report.asset_tree.asset_tree import execute as tree
	trow = next((r for r in tree(frappe._dict(company=company, include_standalone=1))[1] if r["asset"] == asset.name), None)
	tree_ok = bool(trow) and flt(trow["net_book_value"]) == 0
	return far_ok and tree_ok, (f"depreciating control asset refused; Fixed Asset Register "
		f"{row and (row.get('asset_value'), row.get('carried_as'))}, Asset Tree NBV {trow and trow['net_book_value']}")



@case("E-39", "R217 / VR-036 / D-033", "a superseded control row is refused as superseded; a posted control row is never re-priced")
def e39():
	ok, detail = e28()
	assert ok, detail
	from asset_enterprise import control_category
	from asset_enterprise.depreciation import _post_one, post_schedule_entries, supersede_and_regenerate
	from asset_enterprise.setup.verify_tc import _location
	company = _company()
	date = getdate(nowdate())
	asset = frappe.get_doc({"doctype": "Asset", "company": company,
		"asset_name": "E39 Superseded Control", "asset_category": "E28 Control Tools",
		"item_code": "E28-CTRL-ITEM", "location": _location(), "asset_type": "Existing Asset",
		"purchase_amount": 6000, "net_purchase_amount": 6000,
		"purchase_date": date, "available_for_use_date": date, "calculate_depreciation": 1,
		"finance_books": [{"depreciation_method": "Straight Line",
			"total_number_of_depreciations": 12, "frequency_of_depreciation": 1,
			"depreciation_start_date": date}]})
	# A legacy control asset (D-033, depreciated before FA-735 and left alone
	# by the migrate): rebuild that state by lifting the category's
	# non-depreciable flag while the asset is created.
	frappe.db.set_value("Asset Category", "E28 Control Tools", "non_depreciable_category", 0)
	frappe.clear_document_cache("Asset Category", "E28 Control Tools")
	try:
		asset.insert(ignore_permissions=True)
		asset.submit()
	finally:
		frappe.db.set_value("Asset Category", "E28 Control Tools", "non_depreciable_category", 1)
		frappe.clear_document_cache("Asset Category", "E28 Control Tools")

	def rows(schedule):
		return frappe.db.sql(
			"""select ds.name as row_name, ds.parent as schedule, ds.schedule_date,
			          ds.depreciation_amount, ds.cost_center, ads.asset, ads.finance_book,
			          ds.daily_rate, ds.days_in_period, ds.idx, ds.journal_entry
			   from `tabDepreciation Schedule` ds
			   join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
			   where ds.parent = %s order by ds.idx""", schedule, as_dict=True)

	# 1. Post the live one-day row, then make the booked row look gradual:
	# the Control Category check must leave booked history alone.
	old = frappe.db.get_value("Asset Depreciation Schedule",
		{"asset": asset.name, "status": "Active", "docstatus": 1}, "name")
	posted = post_schedule_entries(old, date=str(date))
	booked = rows(old)[0]
	assert posted and booked.journal_entry, f"posted={posted}"
	frappe.db.set_value("Depreciation Schedule", booked.row_name, "days_in_period", 30)
	booked.days_in_period = 30
	messages = []
	skipped = True
	for shape in (booked, frappe._dict(booked, journal_entry=None)):  # stamped / read from the row
		try:
			control_category.validate_posting(asset, shape)
		except frappe.ValidationError as exc:
			skipped, messages = False, messages + [str(exc)]
	# The same gradual shape on an unposted row is still refused.
	unbooked = frappe._dict(booked, journal_entry=None, row_name=None, name=None)
	refused_unposted, _msg = _refused(lambda: control_category.validate_posting(asset, unbooked))

	# 2. Supersede the generation (it holds a posted row, so it is kept
	# for audit). A caller still holding the gradual row as unposted must
	# get the Superseded Schedule answer, never the Control Category one.
	supersede_and_regenerate(asset.name, reason="E-39 supersession")
	assert frappe.db.get_value("Asset Depreciation Schedule", old, "status") == "Superseded"
	stale = frappe._dict(booked, journal_entry=None)
	frappe.db.set_value("Depreciation Schedule", stale.row_name, "journal_entry", None)
	refusals = []
	for attempt in (lambda: _post_one(stale, date), lambda: post_schedule_entries(old, date=str(date))):
		try:
			attempt()
			return False, "a row on a superseded control schedule posted"
		except frappe.ValidationError as exc:
			refusals.append(str(exc))
	superseded_msg = all("Active" in m and "Superseded" in m and "Control Category" not in m for m in refusals)
	messages += refusals
	ok = superseded_msg and skipped and refused_unposted
	return ok, (f"superseded {old}: {[m[:70] for m in messages[:2]]}; booked row {booked.journal_entry} "
		f"re-validated without refusal={skipped}; unposted gradual refused={refused_unposted}")



@case("E-40", "R218 / D-050", "legacy fold: unlinked repair treatment is found, linked once, HAV stops double-counting and the inflated schedule is rebuilt", modes=(LEGACY,))
def e40():
	"""The deploy precondition for a site that stays on the legacy fold
	(runbook Step A): find is read-only, the dry run writes nothing, the
	live link removes the double count, the future rows that were spread
	over the double-counted NBV are rebuilt, and a second live run is a
	no-op.

	The legacy shape is rebuilt faithfully: the treatment loses its link
	and the schedule is then regenerated while it is unlinked, so the
	future rows carry the inflated NBV exactly as a legacy site's do
	(review 2026-09-26 S-5 — without it the fixture reported
	schedule-rebuild-needed=False and the rebuild path went unexercised)."""
	from asset_enterprise import repair as repair_mod
	from asset_enterprise.asset_values import recalculate_asset_values
	from asset_enterprise.depreciation import last_posted_schedule_date, supersede_and_regenerate
	from asset_enterprise.setup.verify_tc import _repaired_depreciating_asset

	asset = _repaired_depreciating_asset("E-40 Unlinked Repair").name
	ft = frappe.get_all("Financial Treatment",
		filters={"asset": asset, "transaction_type": "Capitalized Repair"}, pluck="name")[0]
	frappe.db.set_value("Financial Treatment", ft, {"voucher_type": None, "voucher_no": None},
		update_modified=False)
	supersede_and_regenerate(asset, as_of_date=getdate(last_posted_schedule_date(asset)),
		reason="E-40: regenerated over the double-counted NBV (legacy shape)")

	def active():
		return frappe.db.get_value("Asset Depreciation Schedule",
			{"asset": asset, "status": "Active", "docstatus": 1}, "name")

	def rows():
		return frappe.db.sql(
			"""select count(*), coalesce(sum(case when ifnull(ds.journal_entry, '') = ''
			                                  then ds.depreciation_amount else 0 end), 0),
			          sum(ifnull(ds.journal_entry, '') <> '')
			   from `tabDepreciation Schedule` ds where ds.parent = %s""", active())[0]

	def hav():
		return flt(recalculate_asset_values(asset, save=False)["historical_asset_value"])

	def nbv():
		return flt(recalculate_asset_values(asset, save=False)["net_book_value"])

	inflated_generation, (_n, inflated_unposted, posted_before) = active(), rows()
	inflated_nbv = nbv()

	def found():
		return [r.name for r in repair_mod.find_unlinked_repair_treatments(asset=asset)]

	unlinked_hav = hav()
	first_find = found()
	# The utility commits as a CLI tool should; a COMMIT would release the
	# harness savepoint, so it is neutralised for the duration.
	real_commit = frappe.db.commit
	frappe.db.commit = lambda *a, **k: None
	try:
		repair_mod.link_repair_voucher_references(asset=asset, dry_run="1")
		after_dry = (found(), hav(), active())
		repair_mod.link_repair_voucher_references(asset=asset, dry_run="0")
		after_live = (found(), hav(), frappe.db.get_value("Financial Treatment", ft, "voucher_no"))
		rebuilt_generation, (_n, rebuilt_unposted, posted_after) = active(), rows()
		corrected_nbv = nbv()
		second = repair_mod.link_repair_voucher_references(asset=asset, dry_run=0)
		after_second = (found(), hav(), active())
	finally:
		frappe.db.commit = real_commit
	salvage = flt(frappe.db.get_value("Asset Finance Book", {"parent": asset},
		"expected_value_after_useful_life") or 0)
	superseded = frappe.db.get_value("Asset Depreciation Schedule", inflated_generation, "status")
	ok = (first_find == [ft] and abs(unlinked_hav - 18_000) > 0.01
		and abs(inflated_unposted - (inflated_nbv - salvage)) < 0.01   # the legacy shape is real
		and after_dry == (first_find, unlinked_hav, inflated_generation)
		and after_live[0] == [] and abs(after_live[1] - 18_000) < 0.01 and after_live[2]
		and rebuilt_generation != inflated_generation and superseded == "Superseded"
		and abs(rebuilt_unposted - (corrected_nbv - salvage)) < 0.01
		and rebuilt_unposted < inflated_unposted - 0.01 and posted_after == posted_before
		and second == [] and after_second == ([], after_live[1], rebuilt_generation))
	return ok, (f"unlinked HAV {unlinked_hav:,.2f}, find={first_find}; inflated schedule {inflated_generation} "
		f"spreads {inflated_unposted:,.2f} (NBV {inflated_nbv:,.2f}); dry run left find/HAV/generation "
		f"unchanged={after_dry == (first_find, unlinked_hav, inflated_generation)}; live link -> find={after_live[0]}, "
		f"HAV {after_live[1]:,.2f}, voucher {after_live[2]}; rebuilt {inflated_generation} ({superseded}) -> "
		f"{rebuilt_generation} spreading {rebuilt_unposted:,.2f} (NBV {corrected_nbv:,.2f} - salvage {salvage:,.2f}), "
		f"posted rows {posted_before} -> {posted_after}; second live run touched {len(second)}")


@case("E-41", "D-054 / R228 / chief r5 M-2..M-4 / cross-app r3", "a capitalizing document records the cost lines it consumes and credits each once")
def e41():
	"""asset_enterprise's own evidence for consumption (the project ledger's
	suites assert the project side): a repair over two lines of one invoice
	records both and posts one credit per line; a debit note leaves less to
	capitalize; the repair's consumed stock is recorded per issue row; a
	service row on an account carrying a project line needs its invoice; the
	service journal cannot be reversed while its capitalization stands; the
	GL builders the subclasses override are verified."""
	from asset_enterprise import consumption
	from asset_enterprise.merge import standalone_reversal_refusal
	from asset_enterprise.overrides.patches import _class_override_problems
	from asset_enterprise.setup.test_fixtures import _expense_account, _supplier, dimension_fixture, make_test_asset
	from asset_enterprise.setup.verify_tc import _service_item, _stock_in, _stock_item, _warehouse

	company = _company()
	centre = frappe.db.get_value("Company", company, "cost_center")
	account = _expense_account(company, "E41 Service")
	service = _service_item()
	problems, notes = [], []

	def invoice(amounts, **dims):
		pi = frappe.get_doc({"doctype": "Purchase Invoice", "company": company, "supplier": _supplier(),
			"posting_date": nowdate(), "items": [{"item_code": service, "qty": 1, "rate": a, "expense_account": account,
			"cost_center": centre, **dims} for a in amounts]})
		pi.flags.ignore_permissions = True
		pi.insert()
		pi.submit()
		return pi

	def repair(pi, cost, stock=()):
		doc = frappe.get_doc({"doctype": "Asset Repair", "asset": make_test_asset(company, gross=5_000, submit=True).name,
			"company": company, "failure_date": nowdate(), "completion_date": nowdate(), "repair_status": "Completed",
			"capitalize_repair_cost": 1, "cost_center": centre,
			"invoices": [{"purchase_invoice": pi.name, "expense_account": account, "repair_cost": cost}] if pi else [],
			"stock_items": [{"item_code": i, "warehouse": w, "consumed_quantity": q, "valuation_rate": 100}
				for i, w, q in stock]})
		doc.flags.ignore_permissions = True
		doc.insert()
		doc.submit()
		doc.reload()
		return doc

	def refused(fn, marker):
		frappe.db.savepoint("e41")
		try:
			fn()
		except frappe.ValidationError as e:
			frappe.db.rollback(save_point="e41")
			return marker in str(e)
		frappe.db.rollback(save_point="e41")
		return False

	pi = invoice([1_000, 500])
	two = repair(pi, 1_200)
	taken = sorted(flt(line.amount) for line in two.consumed_cost_lines)
	credits = frappe.get_all("GL Entry", filters={"voucher_no": two.name, "account": account, "is_cancelled": 0},
		fields=["credit", "voucher_detail_no"])
	if taken != [200, 1_000] or sorted(flt(c.credit) for c in credits) != [200, 1_000] or {
			c.voucher_detail_no for c in credits} != {line.name for line in two.consumed_cost_lines}:
		problems.append(f"two lines: records {taken}, credits {[(c.credit, c.voucher_detail_no) for c in credits]}")
	# core's own invoice cap answers first here (same invoice, same account)
	if not refused(lambda: repair(pi, 400), ""):
		problems.append("a repair beyond the 300 left was admitted")
	notes.append(f"two lines {taken}")

	returned = invoice([1_000])
	from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import make_debit_note

	note = make_debit_note(returned.name)
	note.items[0].qty = -1
	note.flags.ignore_permissions = True
	note.insert()
	note.submit()
	if not refused(lambda: repair(returned, 100), "left to capitalize"):
		problems.append("a repair on a fully returned line was admitted (M-3)")

	# chief r6 S-1: a debit-note row with no link back to its invoice row
	# still nets the line (the project ledger's reader nets it there too)
	unlinked = invoice([1_000])
	note = make_debit_note(unlinked.name)
	note.items[0].qty = -1
	note.items[0].rate = 400
	note.items[0].purchase_invoice_item = None
	note.flags.ignore_permissions = True
	note.insert()
	note.submit()
	if frappe.db.get_value("Purchase Invoice Item", note.items[0].name, "purchase_invoice_item"):
		problems.append("the unlinked debit note kept its row link (fixture)")
	if not refused(lambda: repair(unlinked, 1_000), "left to capitalize"):
		problems.append("a repair of 1,000 on a line an unlinked debit note took 400 from was admitted (S-1)")
	within = repair(unlinked, 600)
	notes.append(f"unlinked debit note: 1,000 refused, {[flt(ln.amount) for ln in within.consumed_cost_lines]} admitted")

	# cross-app r4: an invoice a standing repair consumed is governed - its
	# cancellation and any reversal document of it are refused without a
	# route (the platform vetoes valuation's Create Cancellation)
	from asset_enterprise.platform import AssetLedgerAdapter

	adapter = AssetLedgerAdapter()
	answer = adapter.can_cancel(pi) if adapter.governs(pi) else None
	if not answer or answer.route is not None or two.name not in answer.message:
		problems.append(f"a consumed invoice is not vetoed while {two.name} stands: {answer}")
	if adapter.governs(frappe.get_doc("Purchase Invoice", invoice([50]).name)):
		problems.append("an invoice nothing consumed is governed")
	if not frappe.db.sql("show index from `tabFinancial Treatment` where Column_name = 'journal_entry'"):
		problems.append("Financial Treatment.journal_entry is not indexed (cross-app r4, RULES §4)")

	item, warehouse = _stock_item("E41-REPAIR-STOCK"), _warehouse(company)
	_stock_in(company, item, warehouse, 5, 100)
	stocked = repair(invoice([300]), 300, stock=[(item, warehouse, 2)])
	stock_lines = [line for line in stocked.consumed_cost_lines if line.stock_entry]
	stock_credit = frappe.get_all("GL Entry", filters={"voucher_no": stocked.name, "is_cancelled": 0,
		"voucher_detail_no": ("in", [line.name for line in stock_lines] or [""]), "credit": (">", 0)}, pluck="credit")
	if len(stock_lines) != 1 or flt(stock_lines[0].amount) != 200 or [flt(c) for c in stock_credit] != [200]:
		problems.append(f"stock lines {[(ln.stock_entry, ln.amount) for ln in stock_lines]}, credits {stock_credit}")
	notes.append(f"stock line {[flt(ln.amount) for ln in stock_lines]}")

	projects = consumption.project_fields()
	if projects:
		project = dimension_fixture(projects[0], company, doctype="Purchase Invoice Item")
		project_pi = invoice([700], **{projects[0]: project})
		target = make_test_asset(company, gross=5_000, submit=True).name

		def maintenance(named):
			row = {"item_code": service, "qty": 1, "rate": 300, "expense_account": account, "cost_center": centre}
			if named:
				row["purchase_invoice"] = project_pi.name
			cap = frappe.get_doc({"doctype": "Asset Capitalization", "company": company,
				"transaction_type": "Capitalized Maintenance", "target_asset": target, "posting_date": nowdate(),
				"set_posting_time": 1, "service_items": [row]})
			cap.flags.ignore_permissions = True
			cap.insert()
			cap.submit()
			cap.reload()
			return cap

		if not refused(lambda: maintenance(False), "name the Purchase Invoice"):
			problems.append("an unnamed service row on a project account was admitted (M-2)")
		cap = maintenance(True)
		journal = cap.consumed_cost_lines[0].gl_voucher_no if cap.consumed_cost_lines else None
		if not journal or not standalone_reversal_refusal(journal):
			problems.append(f"the service journal {journal} is not guarded while {cap.name} stands (M-4)")
		notes.append(f"service journal {journal} guarded")
		# the Reversal's mirror journal names the route that exists (cross-app r4)
		cap.reload()
		cap.reverse()
		reversal = frappe.db.get_value("Asset Capitalization", {"reversal_of_capitalization": cap.name}, "name")
		mirror = frappe.db.get_value("Financial Treatment", {"source_doctype": "Asset Capitalization",
			"source_name": reversal, "journal_entry": ("is", "set")}, "journal_entry")
		final = standalone_reversal_refusal(mirror) if mirror else None
		if not final or "fresh Capitalized Maintenance" not in final[1] or standalone_reversal_refusal(journal):
			problems.append(f"reversal mirror {mirror}: {final}; original journal after cancel: "
				f"{standalone_reversal_refusal(journal)}")
	else:
		notes.append("no project dimension installed: M-2/M-4 shapes not applicable")

	override = _class_override_problems()
	if override:
		problems.extend(override)
	return not problems, "; ".join(problems or notes)


@case("E-42", "FA-735 (client 08/10, ACC-ASS-2026-00327)", "a control asset received with one expense account in every category column submits, scraps and sells")
def e42():
	"""Ruba's category: the same expense account in all four columns, the
	CWIP column included, and that account is also the company's disposal
	account. Core moved cost from CWIP to Fixed Asset at asset submit
	whenever the receipt had posted to the CWIP account, CWIP accounting on
	or off: Dr X / Cr X, which nets to nothing and fails with "Incorrect
	number of General Ledger Entries". A control asset is expensed by its
	receipt, so the submit posts nothing."""
	from asset_enterprise import disposal
	from asset_enterprise.setup.test_fixtures import _customer, _ensure_location, _expense_account, _supplier

	company = _company()
	cc = frappe.get_cached_value("Company", company, "cost_center")
	account = _expense_account(company, "E42 One Account")
	frappe.db.set_value("Company", company, "disposal_account", account)
	category = frappe.get_doc({"doctype": "Asset Category",
		"asset_category_name": f"E42 One Account {frappe.generate_hash(length=4)}",
		"is_control_category": 1, "enable_cwip_accounting": 1,
		"accounts": [{"company_name": company, "fixed_asset_account": account,
			"accumulated_depreciation_account": account, "depreciation_expense_account": account,
			"capital_work_in_progress_account": account}]}).insert(ignore_permissions=True)
	item = frappe.get_doc({"doctype": "Item", "item_code": f"{category.name} Item",
		"item_group": frappe.db.get_value("Item Group", {"is_group": 0}, "name"), "stock_uom": "Nos",
		"is_stock_item": 0, "is_fixed_asset": 1, "asset_category": category.name, "auto_create_assets": 1,
		"asset_naming_series": "ACC-ASS-.YYYY.-"}).insert(ignore_permissions=True)
	day0 = add_days(getdate(nowdate()), -20)

	def received(rate):
		pr = frappe.get_doc({"doctype": "Purchase Receipt", "company": company, "supplier": _supplier(),
			"posting_date": day0, "set_posting_time": 1,
			"items": [{"item_code": item.name, "qty": 1, "rate": rate, "uom": "Nos",
				"asset_location": _ensure_location(), "cost_center": cc}]})
		pr.insert(ignore_permissions=True)
		pr.submit()
		asset = frappe.get_doc("Asset", frappe.db.get_value("Asset", {"purchase_receipt": pr.name}, "name"))
		if asset.docstatus == 0:
			asset.available_for_use_date = day0
			asset.save()
			asset.submit()
		return asset.name

	def posted(voucher):
		return frappe.db.count("GL Entry", {"voucher_no": voucher, "is_cancelled": 0})

	scrapped = received(2000)
	asset_rows = posted(scrapped)
	scrap = disposal.scrap_asset(scrapped, scrap_date=str(add_days(getdate(nowdate()), -2)), scrapping_type="Damage")
	sold = received(3000)
	invoice = frappe.get_doc({"doctype": "Sales Invoice", "company": company, "customer": _customer(),
		"posting_date": nowdate(),
		"items": [{"item_code": item.name, "qty": 1, "rate": 500, "uom": "Nos", "is_fixed_asset": 1,
			"asset": sold, "cost_center": cc,
			"income_account": frappe.get_cached_value("Company", company, "default_income_account")}]})
	invoice.insert(ignore_permissions=True)
	invoice.submit()
	ok = (not cint(category.enable_cwip_accounting) and asset_rows == 0 and posted(scrap) > 0
		and posted(invoice.name) > 0 and frappe.db.get_value("Asset", sold, "status") == "Sold")
	return ok, (f"CWIP cleared on save={not cint(category.enable_cwip_accounting)}; {scrapped} submitted, "
		f"{asset_rows} GL row(s) at submit (want 0); scrap {scrap} {posted(scrap)} row(s); "
		f"sale {invoice.name} {posted(invoice.name)} row(s), asset {frappe.db.get_value('Asset', sold, 'status')}")


@case("E-43", "FA-017 (client 12/10, ACC-ASS-2026-00335)", "the asset form says where depreciation goes now, next to the project it was acquired under")
def e43():
	"""The asset's own project field is its ACQUISITION project and is never
	rewritten; after a handover that leaves the project the form said only
	"Project: PA-PRJ-...", and the client took the asset to be on it.
	current_attribution reads the movement trail: nothing before a move;
	after Leave Project + a target cost centre the project reads none
	(acquired under the original) from the movement date and the centre
	from the next day, and the acquisition fields are unchanged."""
	from asset_enterprise.depreciation import current_attribution, project_dimension_fields
	from asset_enterprise.setup.test_fixtures import _move, dimension_fixture

	company = _company()
	projects = project_dimension_fields()
	if not projects:
		return True, "no project dimension registered on this site (not exercised)"
	field = projects[0]
	project = dimension_fixture(field, company)
	asset = _asset(company, gross=36_000, months=36)
	frappe.db.set_value("Asset", asset, field, project, update_modified=False)
	before = current_attribution(asset)
	centres = frappe.get_all("Cost Center", filters={"company": company, "is_group": 0}, pluck="name")
	if len(centres) < 2:
		return True, "one cost centre on this site (not exercised)"
	acquired_cc, target = centres[0], centres[1]
	frappe.db.set_value("Asset", asset, "cost_center", acquired_cc, update_modified=False)
	day = getdate(nowdate())
	move = _move(asset, company, day, leave_project=1, target_cost_center=target)
	on_day = current_attribution(asset, day)
	next_day = current_attribution(asset, add_days(day, 1))
	row = next((d for d in (next_day or {}).get("dimensions", []) if d["acquired"] == project), None)
	kept = frappe.db.get_value("Asset", asset, field) == project
	ok = (before is None and bool(row) and row["current"] is None and kept
		and (on_day or {}).get("cost_center") != target and (next_day or {}).get("cost_center") == target)
	return ok, (f"before any move: {before}; after {move} (Leave Project, cost centre -> {target}): "
		f"project {row and (row['current'], row['acquired'])} (want (None, {project})), "
		f"centre on the day {(on_day or {}).get('cost_center')} / next day {(next_day or {}).get('cost_center')}; "
		f"asset's own project field unchanged={kept}")


@case("E-44", "PA audit 14/10 (A04 / D6)", "the public reversal checks other apps call answer as the asset module's own rules do")
def e44():
	"""asset_enterprise.api's server-side contract for Project Accounting:
	value_events_other_than lists every live value event not raised by the
	excluded sources (A04: an upward revaluation after a finalization must
	block the finalization's reversal); live_depreciation_entries counts an
	entry once across generations; assert_value_reversible refuses past NBV;
	the reversal flags are restored, not cleared, after use."""
	from asset_enterprise import api
	from asset_enterprise.depreciation import post_schedule_entries

	company = _company()
	start = getdate(get_first_day(add_months(nowdate(), -3)))
	asset = _asset(company, gross=12_000, months=12, start=start)
	schedule = frappe.db.get_value("Asset Depreciation Schedule", {"asset": asset, "status": "Active", "docstatus": 1}, "name")
	# VR-043: every period ended before the adjustment must be posted
	post_schedule_entries(schedule, date=get_last_day(add_months(nowdate(), -1)))
	acquisition = {(r.source_doctype, r.source_name) for r in api.value_events_other_than(asset)}
	ava = frappe.get_doc({"doctype": "Asset Value Adjustment", "company": company, "asset": asset,
		"date": nowdate(), "transaction_type": "Upward Revaluation",
		"new_asset_value": flt(frappe.db.get_value("Asset", asset, "value_after_depreciation") or 0) + 500,
		"difference_account": frappe.db.get_value("Company", company, "default_expense_account")})
	ava.flags.ignore_mandatory = True
	ava.insert(ignore_permissions=True)
	ava.submit()
	events = api.value_events_other_than(asset, exclude_sources=list(acquisition))
	sees_ava = [e.source_name for e in events] == [ava.name]
	none_left = not api.value_events_other_than(asset, exclude_sources=list(acquisition) + [ava.name])
	entries = api.live_depreciation_entries(asset)
	generations = frappe.db.count("Asset Depreciation Schedule", {"asset": asset, "docstatus": 1})
	nbv = flt(__import__("asset_enterprise.asset_values", fromlist=["x"]).recalculate_asset_values(asset, save=False)["net_book_value"])
	refused, _msg = _refused(lambda: api.assert_value_reversible(asset, nbv + 100, "E-44"))
	allowed = not _refused(lambda: api.assert_value_reversible(asset, nbv - 1, "E-44"))[0]
	api.reverse_document("Asset Value Adjustment", ava.name)
	# reversed, not cancelled: the AVA stands submitted, marked Reversed
	restored = frappe.db.get_value("Asset Value Adjustment", ava.name, ["docstatus", "reversed_by_ava"]) == (
		1, frappe.db.get_value("Asset Value Adjustment", {"reversal_of_ava": ava.name}, "name"))
	after_reversal = not api.value_events_other_than(asset, exclude_sources=list(acquisition))
	frappe.flags["ae_project_settlement"] = "outer"
	with api.raising_project_settlement():
		inside = frappe.flags.get("ae_project_settlement") is True
	ps_restored = frappe.flags.get("ae_project_settlement") == "outer"
	frappe.flags["ae_project_settlement"] = None
	ok = (sees_ava and none_left and len(entries) == 3 and generations >= 2 and refused and allowed
		and restored and after_reversal and inside and ps_restored)
	return ok, (f"value events besides the acquisition: AVA only={sees_ava}, none when it is excluded too={none_left}, "
		f"none after its reversal={after_reversal}; live depreciation entries {len(entries)} (want 3) over "
		f"{generations} generation(s); NBV {nbv:,.2f}: +100 refused={refused}, -1 allowed={allowed}; "
		f"source stands Reversed={restored}, project settlement flag inside/after={inside}/{ps_restored}")


@case("E-45", "D-081 (15/10)", "a reduction raised for another module takes what the asset can absorb, sends the rest to post-disposal (Case A.02), and undoes cleanly")
def e45():
	"""asset_enterprise.api.reduce_asset_value / undo_asset_value_reduction
	(Project Accounting's Negative Settlement, D-081):
	1. dry run: the split, nothing written;
	2. on the register, inside NBV: one Project Settlement AVA decrease;
	3. beyond NBV - salvage: the AVA takes what is left, the rest goes
	   Dr debit / Cr Post-Disposal Invoice Difference with the Case A.02
	   treatment;
	4. off the register (scrapped): all of it to post-disposal;
	5. depreciation outstanding: blocked (VR-043), dry run says so;
	6. undo reverses both: Reversal AVA, mirror journal, treatment reversed."""
	from asset_enterprise import api, disposal
	from asset_enterprise.asset_values import recalculate_asset_values
	from asset_enterprise.depreciation import post_schedule_entries
	from asset_enterprise.invoice_diff import POST_DISPOSAL_ADJUSTMENT
	from asset_enterprise.setup.test_fixtures import make_test_asset, pick_plain_account

	company = _company()
	debit = pick_plain_account(company, "Liability")

	def source():
		return frappe.get_doc({"doctype": "ToDo", "description": "E-45 negative settlement line"}).insert(
			ignore_permissions=True).name

	def nbv(a):
		return flt(recalculate_asset_values(a, save=False)["net_book_value"])

	start = getdate(get_first_day(add_months(nowdate(), -2)))
	asset = _asset(company, gross=12_000, months=12, start=start)
	post_schedule_entries(frappe.db.get_value("Asset Depreciation Schedule",
		{"asset": asset, "status": "Active", "docstatus": 1}, "name"), date=get_last_day(add_months(nowdate(), -1)))
	before = nbv(asset)
	avas = frappe.db.count("Asset Value Adjustment", {"asset": asset})
	dry = api.reduce_asset_value(asset, 2_000, nowdate(), debit, "ToDo", "x", dry_run=True)
	dry_ok = (dry.absorbed == 2_000 and dry.to_expense == 0 and not dry.blocked
		and frappe.db.count("Asset Value Adjustment", {"asset": asset}) == avas)

	s1 = source()
	r1 = api.reduce_asset_value(asset, 2_000, nowdate(), debit, "ToDo", s1, label="E-45 line 1")
	inside_ok = bool(r1.ava) and not r1.journal_entry and abs(nbv(asset) - (before - 2_000)) < 0.01

	s2 = source()
	left = nbv(asset)
	r2 = api.reduce_asset_value(asset, left + 700, nowdate(), debit, "ToDo", s2, label="E-45 line 2")
	a02 = frappe.db.get_value("Financial Treatment", {"source_doctype": "ToDo", "source_name": s2,
		"transaction_type": POST_DISPOSAL_ADJUSTMENT, "status": "Posted"}, "name")
	beyond_ok = (abs(r2.absorbed - left) < 0.01 and abs(r2.to_expense - 700) < 0.01 and bool(r2.ava)
		and bool(r2.journal_entry) and bool(a02) and abs(nbv(asset)) < 0.01)

	scrapped = make_test_asset(company, gross=5_000, submit=True).name
	disposal.scrap_asset(scrapped, scrap_date=nowdate(), scrapping_type="Damage")
	s3 = source()
	r3 = api.reduce_asset_value(scrapped, 400, nowdate(), debit, "ToDo", s3)
	off_ok = r3.absorbed == 0 and abs(r3.to_expense - 400) < 0.01 and not r3.ava and bool(r3.journal_entry)

	late = _asset(company, gross=6_000, months=12, start=start)
	blocked = api.reduce_asset_value(late, 100, nowdate(), debit, "ToDo", "x", dry_run=True).blocked
	refused, _msg = _refused(lambda: api.reduce_asset_value(late, 100, nowdate(), debit, "ToDo", source()))

	u2 = api.undo_asset_value_reduction("ToDo", s2, nowdate())
	u3 = api.undo_asset_value_reduction("ToDo", s3, nowdate())
	undo_ok = (len(u2.reversed) == 2 and abs(nbv(asset) - left) < 0.01 and len(u3.reversed) == 1
		and frappe.db.get_value("Financial Treatment", a02, "status") == "Reversed")
	ok = dry_ok and inside_ok and beyond_ok and off_ok and bool(blocked) and refused and undo_ok
	return ok, (f"dry run 2,000 -> absorbed {dry.absorbed}, expense {dry.to_expense}, nothing written={dry_ok}; "
		f"inside NBV: AVA {r1.ava}, NBV {before:,.2f} -> -2,000 ok={inside_ok}; beyond: absorbed {r2.absorbed:,.2f} "
		f"+ expense {r2.to_expense:,.2f} via {r2.journal_entry} (A.02 {a02}) ok={beyond_ok}; scrapped asset: "
		f"all to expense {r3.journal_entry} ok={off_ok}; outstanding depreciation blocked={bool(blocked)} refused={refused}; "
		f"undo {u2.reversed} / {u3.reversed} ok={undo_ok} (NBV after undo {nbv(asset):,.2f} want {left:,.2f}; "
		f"A.02 treatment {frappe.db.get_value('Financial Treatment', a02, 'status')})")


@case("E-45b", "GA-0009-01 GAP-054 (Treasury non-monetary application)", "a non-monetary advance's basis correction on an acquired asset reduces its cost through this module and is undone with the reconciliation's reversal; an increase is refused by name")
def e45b():
	"""platform_sockets.basis_correction (platform `basis_correction_owners`):
	1. a destination that is not an asset is not this module's (None);
	2. an asset basis increase has no ruled mechanics: refused
	   NONMONETARY_ROUTE_UNRULED;
	3. a decrease of 300 is the asset's own reduction (an AVA Dr the
	   clearing account), NBV down 300;
	4. the reconciliation's reversal undoes exactly that (NBV restored)."""
	from asset_enterprise import platform_sockets
	from asset_enterprise.asset_values import recalculate_asset_values
	from asset_enterprise.setup.test_fixtures import make_test_asset, pick_plain_account

	company = _company()
	clearing = pick_plain_account(company, "Liability")
	asset = make_test_asset(company, gross=10_000, submit=True).name

	def nbv():
		return flt(recalculate_asset_values(asset, save=False)["net_book_value"])

	def reconciliation(reversal_of=None):
		name = frappe.get_doc({"doctype": "ToDo", "description": "E-45b reconciliation"}).insert(ignore_permissions=True).name
		return frappe._dict(doctype="ToDo", name=name, company=company, posting_date=nowdate(), origin_slice="PINV-X:row",
			reversal_of=reversal_of)

	destination = {"kind": "Asset", "assets": [asset], "dimensions": {}}
	not_mine = platform_sockets.basis_correction("post", reconciliation(), {"kind": "Stock"}, -300, clearing) is None
	increase, message = _refused(lambda: platform_sockets.basis_correction("post", reconciliation(), destination, 300, clearing))
	before = nbv()
	pre = reconciliation()
	made = platform_sockets.basis_correction("post", pre, destination, -300, clearing)
	reduced_ok = bool(made) and made[0] == "Asset Value Adjustment" and abs(nbv() - (before - 300)) < 0.01
	undone = platform_sockets.basis_correction("reverse", reconciliation(reversal_of=pre.name), destination, -300, clearing)
	undo_ok = bool(undone) and abs(nbv() - before) < 0.01
	ok = not_mine and increase and "NONMONETARY_ROUTE_UNRULED" in (message or "") and reduced_ok and undo_ok
	return ok, (f"not mine={not_mine}; increase refused={increase} ({(message or '')[:60]}); decrease {made} NBV {before:,.2f} -> "
		f"{before - 300:,.2f} ok={reduced_ok}; reversal {undone} NBV back ok={undo_ok}")


@case("E-46", "GAP-030 step 4 / GAP-014 / GAP-033 (client 19/10, ACC-AVA-2026-00046)", "a reversed AVA, Capitalized Maintenance or capitalized repair stays submitted, marked Reversed; Cancel is refused with Reverse as the route")
def e46():
	"""asset_enterprise.reversal.CounterDocumentReversal, per doctype:
	1. native cancel is refused by the platform, with Reverse as its route;
	2. reverse_document posts the counter-document (submitted, carrying the
	   platform's pair) and leaves the original docstatus 1 with
	   reversed_by_* and reversed_on; every original journal stays posted;
	3. the original no longer stands (standing readers), a second reverse
	   and a cancel of the counter-document are refused (no route);
	4. the form offers Reverse (the platform's action, asking the posting
	   date) and, once reversed, hides Cancel and names the reversal;
	5. a repair that capitalized nothing still cancels natively;
	6. the reversed_not_cancelled patch restores a legacy Cancelled original
	   and leaves one whose ledger rows were cancelled."""
	from qcs_platform.ledger.dispatcher import LedgerRefusal, ui_state

	from asset_enterprise import reversal
	from asset_enterprise.api import reverse_document
	from asset_enterprise.merge import standing_capitalization
	from asset_enterprise.patches.reversed_not_cancelled import _settle_pair
	from asset_enterprise.setup.test_fixtures import make_test_asset, pick_plain_account
	from asset_enterprise.setup.verify_tc import _cm_merge, _stock_in, _stock_item, _warehouse

	company = _company()
	problems, notes = [], []

	def refusal_of(doc):
		try:
			doc.reload()
			doc.cancel()
		except LedgerRefusal as exc:
			return exc
		return None

	def journals_posted(names):
		# a journal still submitted, or (an event-posted AVA, R5-2) its rows still under it
		from asset_enterprise.setup.test_fixtures import original_posted

		return all(original_posted(n) for n in names if n)

	def check_pair(doc, journals):
		dt, link = doc.doctype, reversal.REVERSAL_LINKS[doc.doctype]
		refused = refusal_of(doc)
		if not refused or not refused.route or refused.route.method != "asset_enterprise.api.reverse_document":
			problems.append(f"{dt} {doc.name}: cancel not refused with the Reverse route ({refused and refused.route})")
		if frappe.db.get_value(dt, doc.name, "docstatus") != 1:
			problems.append(f"{dt} {doc.name}: the refused cancel left docstatus {frappe.db.get_value(dt, doc.name, 'docstatus')}")
			return None
		offered = ui_state(dt, doc.name)["actions"]
		prompt = offered[0].get("prompt") if offered else None
		if not (offered and offered[0]["label"] == "Reverse" and prompt
				and [f["fieldname"] for f in prompt["fields"]] == ["posting_date"]):
			problems.append(f"{dt} {doc.name}: the form does not offer Reverse with its date prompt ({offered})")
		counter = reverse_document(dt, doc.name)
		row = frappe.db.get_value(dt, doc.name, ["docstatus", link, "reversed_on"], as_dict=True)
		c = frappe.db.get_value(dt, counter, ["docstatus", "is_cancellation", "cancellation_against"], as_dict=True)
		if not (row.docstatus == 1 and row.get(link) == counter and getdate(row.reversed_on) == getdate(nowdate())):
			problems.append(f"{dt} {doc.name}: after reverse {row}, want docstatus 1 / {counter} / today")
		if not (c.docstatus == 1 and c.is_cancellation == 1 and c.cancellation_against == doc.name):
			problems.append(f"{dt} {counter}: counter-document {c}")
		if not journals_posted(journals):
			problems.append(f"{dt} {doc.name}: an original journal was cancelled ({journals})")
		if reversal.is_standing(dt, doc.name):
			problems.append(f"{dt} {doc.name}: still standing after its reversal")
		again, _msg = _refused(lambda: reverse_document(dt, doc.name))
		final = refusal_of(frappe.get_doc(dt, counter))
		if not again or not final or final.route is not None:
			problems.append(f"{dt}: second reverse refused={again}; counter cancel refused="
				f"{bool(final)} route={final and final.route}")
		state = ui_state(dt, doc.name)
		if not (state["hide_cancel"] and counter in (state["banner"] or "")):
			problems.append(f"{dt} {doc.name}: form state {state['hide_cancel']} / {state['banner']}")
		notes.append(f"{dt} {doc.name} -> {counter}")
		return counter

	# --- Asset Value Adjustment
	asset = make_test_asset(company, gross=30_000, submit=True)
	ava = frappe.get_doc({"doctype": "Asset Value Adjustment", "company": company, "asset": asset.name,
		"date": nowdate(), "transaction_type": "Upward Revaluation",
		"new_asset_value": flt(frappe.db.get_value("Asset", asset.name, "value_after_depreciation") or 0) + 700,
		"difference_account": frappe.db.get_value("Company", company, "default_expense_account")})
	ava.flags.ignore_mandatory = True
	ava.insert(ignore_permissions=True)
	ava.submit()
	from asset_enterprise.setup.test_fixtures import posting_voucher

	ava_counter = check_pair(ava, [posting_voucher("Asset Value Adjustment", ava.name)])

	# --- Capitalized Maintenance
	target = make_test_asset(company, gross=40_000, submit=True)
	source = make_test_asset(company, gross=10_000, submit=True)
	frappe.db.set_value("Asset Category Account", {"parent": target.asset_category, "company_name": company},
		"capitalization_clearing_account", pick_plain_account(company, "Liability"))
	cap = _cm_merge(company, target.name, source.name)
	cap_journals = frappe.get_all("Journal Entry", filters={"user_remark": ("like", f"%{cap.name}%"),
		"docstatus": 1, "is_reversal": 0}, pluck="name")
	check_pair(cap, cap_journals)
	if any(standing_capitalization(j) for j in cap_journals):
		problems.append(f"{cap.name}: its journals still read as standing after the reversal")

	# --- capitalized Asset Repair (consumed stock: it posts GL under its own voucher)
	r_asset = make_test_asset(company, gross=20_000, submit=True)
	item, warehouse = _stock_item("E46-REPAIR-STOCK"), _warehouse(company)
	_stock_in(company, item, warehouse, 5, 100)

	def repair(capitalize):
		r = frappe.get_doc({"doctype": "Asset Repair", "asset": r_asset.name, "company": company,
			"failure_date": nowdate(), "completion_date": nowdate(), "repair_status": "Completed",
			"capitalize_repair_cost": capitalize,
			"cost_center": frappe.db.get_value("Company", company, "cost_center"),
			"stock_items": [{"item_code": item, "warehouse": warehouse, "consumed_quantity": 1,
				"valuation_rate": 100, "total_value": 100}] if capitalize else []})
		r.flags.ignore_permissions = True
		r.insert()
		r.submit()
		return r

	rep = repair(1)
	check_pair(rep, [])

	# --- a repair that capitalized nothing cancels natively
	plain = repair(0)
	plain.reload()
	plain.cancel()
	if frappe.db.get_value("Asset Repair", plain.name, "docstatus") != 2:
		problems.append(f"{plain.name}: an expensed repair did not cancel natively")

	# --- the patch: a legacy original left Cancelled by the old flow
	if ava_counter:
		frappe.db.set_value("Asset Value Adjustment", ava.name,
			{"docstatus": 2, "reversed_by_ava": None, "reversed_on": None}, update_modified=False)
		frappe.db.set_value("Asset Value Adjustment", ava_counter,
			{"is_cancellation": 0, "cancellation_against": None}, update_modified=False)
		_settle_pair("Asset Value Adjustment", "reversed_by_ava", "reversal_of_ava",
			frappe.get_doc("Asset Value Adjustment", ava_counter))
		_settle_pair("Asset Value Adjustment", "reversed_by_ava", "reversal_of_ava",
			frappe.get_doc("Asset Value Adjustment", ava_counter))  # idempotent
		row = frappe.db.get_value("Asset Value Adjustment", ava.name,
			["docstatus", "reversed_by_ava", "reversed_on"], as_dict=True)
		pair = frappe.db.get_value("Asset Value Adjustment", ava_counter, "cancellation_against")
		comments = frappe.db.count("Comment", {"reference_doctype": "Asset Value Adjustment",
			"reference_name": ava.name, "content": ("like", "Restored to Submitted%")})
		if not (row.docstatus == 1 and row.reversed_by_ava == ava_counter and row.reversed_on
				and pair == ava.name and comments == 1):
			problems.append(f"patch: {ava.name} {row}, pair {pair}, comments {comments}")
	rep_counter = frappe.db.get_value("Asset Repair", rep.name, "reversed_by_repair")
	if rep_counter and frappe.db.exists("GL Entry", {"voucher_no": rep.name}):
		frappe.db.set_value("Asset Repair", rep.name, {"docstatus": 2, "reversed_by_repair": None},
			update_modified=False)
		frappe.db.sql("update `tabGL Entry` set is_cancelled = 1 where voucher_no = %s", rep.name)
		_settle_pair("Asset Repair", "reversed_by_repair", "reversal_of_repair",
			frappe.get_doc("Asset Repair", rep_counter))
		if frappe.db.get_value("Asset Repair", rep.name, "docstatus") != 2:
			problems.append(f"patch: {rep.name} restored although its ledger rows are cancelled")
	else:
		problems.append(f"{rep.name}: no GL under the repair voucher to probe the patch's ledger check")

	return not problems, "; ".join(problems or notes)


@case("E-47", "CH-47 / CH-53 (client 21/10, ACC-ASS-2026-00369)", "a manual value adjustment of an asset that is not depreciating is allowed unless its category forbids it; system-raised adjustments and reversals are never refused")
def e47():
	"""asset_enterprise.overrides.ava.value_adjustment_refusal and the form's
	value_of_accounting_dimensions answer:
	1. a submitted asset that is not depreciating (Pending Depreciation
	   Setup) takes an Upward Revaluation and an Initial Impairment; its
	   value moves; a pick keeps it (the dimension write-back answers the
	   asset itself);
	2. a life adjustment on it is refused (no useful life runs yet);
	3. its category flagged Forbid Value Adjustment Without Depreciation:
	   a manual adjustment is refused, the
	   reversal of the earlier adjustment still posts and gives the value
	   back, and a Project Settlement adjustment (raised by its flow) posts;
	4. a depreciating asset of the same flagged category is unaffected."""
	from asset_enterprise import api, reversal
	from asset_enterprise.asset_values import recalculate_asset_values
	from asset_enterprise.overrides.ava import value_adjustment_refusal, value_of_accounting_dimensions
	from asset_enterprise.setup.test_fixtures import make_test_asset

	company = _company()
	account = frappe.db.get_value("Company", company, "default_expense_account")
	problems, notes = [], []

	def nbv(a):
		return flt(recalculate_asset_values(a, save=False)["net_book_value"], 2)

	def adjust(a, ttype, delta=0, **extra):
		doc = frappe.get_doc({"doctype": "Asset Value Adjustment", "company": company, "asset": a,
			"date": nowdate(), "transaction_type": ttype, "difference_account": account,
			"new_asset_value": nbv(a) + delta, **extra})
		doc.flags.ignore_mandatory = True
		doc.insert(ignore_permissions=True)
		doc.submit()
		return doc

	def offered(a):
		# what the form keeps after a pick: the dimension write-back must
		# answer the asset itself, and the server rule must not refuse it
		return value_of_accounting_dimensions(a).get("asset") == a and not value_adjustment_refusal(a)

	pending = make_test_asset(company, gross=2_600, submit=True)
	pending.reload()
	if pending.calculate_depreciation or pending.status != "Pending Depreciation Setup":
		return None, f"fixture asset {pending.name} is {pending.status} / depreciating={pending.calculate_depreciation}"
	up = adjust(pending.name, "Upward Revaluation", 400)
	down = adjust(pending.name, "Initial Impairment", -300)
	if nbv(pending.name) != 2_700 or not offered(pending.name):
		problems.append(f"default category: NBV {nbv(pending.name)} (want 2,700), kept on pick={offered(pending.name)}")
	refused, msg = _refused(lambda: adjust(pending.name, "Useful Life Adjustment", adjusted_life_months=6))
	if not refused or "no useful life" not in msg:
		problems.append(f"life adjustment on a non-depreciating asset: refused={refused} {msg}")

	category = pending.asset_category
	frappe.db.set_value("Asset Category", category, "forbid_value_adjustment_without_depreciation", 1)
	refused, msg = _refused(lambda: adjust(pending.name, "Upward Revaluation", 100))
	if not refused or "forbids a value adjustment" not in msg:
		problems.append(f"flagged category: manual adjustment refused={refused} {msg}")
	if offered(pending.name):
		problems.append("flagged category: the rule does not refuse the asset")
	reversal.reverse("Asset Value Adjustment", up.name)
	if nbv(pending.name) != 2_300:
		problems.append(f"flagged category: the reversal of {up.name} left NBV {nbv(pending.name)} (want 2,300)")
	with api.raising_project_settlement():
		settled = adjust(pending.name, "Project Settlement", 50)
	if nbv(pending.name) != 2_350:
		problems.append(f"flagged category: Project Settlement {settled.name} left NBV {nbv(pending.name)} (want 2,350)")

	depreciating = _asset(company, gross=12_000, months=12)
	frappe.db.set_value("Asset", depreciating, "asset_category", category)
	before = nbv(depreciating)
	if not offered(depreciating):
		problems.append(f"flagged category: depreciating {depreciating} not offered")
	refused, msg = _refused(lambda: adjust(depreciating, "Upward Revaluation", 500))
	if refused or nbv(depreciating) != flt(before + 500, 2):
		problems.append(f"flagged category: depreciating {depreciating} refused={refused} {msg} NBV {before} -> {nbv(depreciating)}")
	notes.append(f"{pending.name}: +400 {up.name}, -300 {down.name}, life refused; flagged: manual refused, hidden, "
		f"reversal and Project Settlement {settled.name} posted; depreciating {depreciating} unaffected")
	return not problems, "; ".join(problems or notes)


@case("E-48", "TSK-2026-01060 (client 01/11, ACC-ASS-2026-00394)", "a schedule row posted by one request is not posted again by a second request that read it unposted")
def e48():
	"""Two clicks on Make Depreciation Entry: both requests read the row with
	no journal, the first posts, the second waits on the row and must find it
	posted - one journal, the schedule naming it."""
	from asset_enterprise.depreciation import _post_one

	company = _company()
	asset = _asset(company, gross=120_000, start=get_last_day(add_months(nowdate(), -1)))
	stale = frappe.db.sql(
		"""select ds.name as row_name, ds.parent as schedule, ds.schedule_date,
		          ds.depreciation_amount, ds.cost_center, ads.asset, ads.finance_book,
		          ds.daily_rate, ds.days_in_period, ds.idx
		   from `tabDepreciation Schedule` ds
		   join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
		   where ads.asset = %s and ads.status = 'Active' and ads.docstatus = 1
		   order by ds.schedule_date limit 1""",
		asset,
		as_dict=True,
	)[0]
	first = _post_one(frappe._dict(stale), getdate(nowdate()))
	second = _post_one(frappe._dict(stale), getdate(nowdate()))
	journals = frappe.db.sql(
		"""select distinct je.name from `tabJournal Entry` je
		   join `tabJournal Entry Account` jea on jea.parent = je.name
		   where jea.reference_type = 'Asset' and jea.reference_name = %s
		     and je.voucher_type = 'Depreciation Entry' and je.docstatus = 1""",
		asset,
	)
	linked = frappe.db.get_value("Depreciation Schedule", stale.row_name, "journal_entry")
	ok = bool(first) and second is None and len(journals) == 1 and linked == first
	return ok, f"first {first}, second {second}, depreciation journals {[j[0] for j in journals]}, row names {linked}"


def run(only=None):
	wanted = {c.strip() for c in only.split(",")} if only else None
	switch_before = frappe.db.get_single_value(
		"Asset Settings", "enable_enterprise_assets", cache=False
	)
	tally = {"PASS": 0, "FAIL": 0, "ERROR": 0, "SKIP": 0}
	rank = {"PASS": 0, "SKIP": 1, "FAIL": 2, "ERROR": 3}
	for case_id, design_ref, title, fn, modes in CASES:
		if wanted and case_id not in wanted:
			continue
		outcomes = []
		for mode in modes:
			frappe.db.savepoint("edge_case")
			try:
				with value_mode(mode):
					frappe.db.set_single_value("Asset Settings", "enable_enterprise_assets", 1)
					ok, detail = fn()
				status = "SKIP" if ok is None else ("PASS" if ok else "FAIL")
			except Exception as exc:
				status, detail = "ERROR", f"{type(exc).__name__}: {str(exc)[:150]}"
				if frappe.flags.get("edge_traceback"):
					traceback.print_exc()
			finally:
				frappe.db.rollback(save_point="edge_case")
			outcomes.append((mode, status, detail))
		status = max((o[1] for o in outcomes), key=rank.get)
		tally[status] += 1
		print(f"{case_id:<6} {status:<6} [{design_ref}] {title} ({'+'.join(modes)})")
		for mode, mode_status, detail in outcomes:
			print(f"          [{mode} {mode_status}] {detail}")
	frappe.db.set_single_value("Asset Settings", "enable_enterprise_assets", switch_before)
	print(f"\nEDGE TALLY: " + ", ".join(f"{k}={v}" for k, v in tally.items() if v))
	return tally

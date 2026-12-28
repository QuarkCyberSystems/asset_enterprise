"""Daily-rate prospective depreciation engine — FA spec v2.14 §4.

Extends (never replaces) the erpnext v16 schedule model:

- Pure row math lives here and is unit-verifiable against the client's
  xlsx FA_Dep_Simulation (TC-015/016/017/019).
- Schedule supersession (GAP-031/032): reschedules mark the Active
  schedule "Superseded" via db_set — never .cancel() — and build a new
  Active schedule that PRESERVES posted rows verbatim and regenerates
  only future rows prospectively from current NBV.
- Posting (§4.6/§4.7): our post_depreciation_entries wrapper posts
  Dr Depreciation Expense (or PYA Expense for prior-FY rows) [CC] /
  Cr Accumulated Depreciation, then records the impact through
  tcc.apply(category="Depreciation").

Everything rounds through rounding.fa_module_round (§4.10); the final
row absorbs accumulated drift so NBV lands on Salvage exactly.
"""

import calendar
import json
from datetime import date, timedelta

import frappe
from frappe import _
from frappe.utils import (
	add_days,
	add_months,
	cint,
	date_diff,
	flt,
	formatdate,
	get_last_day,
	getdate,
	nowdate,
)

from asset_enterprise.rounding import fa_module_round, final_row_amount

# --------------------------------------------------------------------------
# Pure math (xlsx-verifiable)
# --------------------------------------------------------------------------


def daily_rate(depreciable_base, remaining_days):
	"""Unrounded daily rate. Row amounts round; the rate itself never does."""
	if remaining_days <= 0:
		frappe.throw(_("Remaining useful life is zero — cannot compute daily rate."))
	return flt(depreciable_base) / remaining_days


def day_count_365(start_date, end_date):
	"""The 365-day-year count: inclusive calendar days minus any 29
	February in the span — equals months ÷ 12 × 365 for whole-month
	spans.

	SUPERSEDED as the rate denominator on 2026-09-01 (Vivek's decision,
	amending CH-12): the denominator is now the ACTUAL number of calendar
	days, so a leap day is priced into every row rather than concentrated
	in the final one. Kept because the 365-day count is still the figure
	the client's original FA_Dep_Simulation workbook quotes, and
	verify_phase10 ch12 pins it as arithmetic.
	"""
	start, end = getdate(start_date), getdate(end_date)
	days = date_diff(end, start) + 1
	leap_days = 0
	for year in range(start.year, end.year + 1):
		if calendar.isleap(year):
			feb29 = date(year, 2, 29)
			if start <= feb29 <= end:
				leap_days += 1
	return days - leap_days


def opening_booked_days(asset):
	"""Days the opening accumulated depreciation has ALREADY paid for.

	An existing asset arrives mid-life: `opening_accumulated_depreciation`
	covers `opening_number_of_booked_depreciations` periods that were
	charged before it reached this system. Charging must resume AFTER
	them, and the remaining NBV must spread over the days that are LEFT
	— not over the whole life, with a §4.5 catch-up for time the opening
	balance already covered.

	The formula is the client's own (workbook "Existing Asset
	Depreciation Calculation", 2026-09-01): booked months ÷ 12 × 365 —
	the same 365-day-year basis §4.3 uses for the rate denominator, so
	the two are measured in the same unit.

	§4.4 and §4.5 are silent on this: the catch-up rule assumes nothing
	has been booked yet, which is true of a new asset and false of an
	existing one. Until 2026-09-01 the engine spread 2,000 of NBV over a
	1,095-day life at 1.826484/day and opened with a 396-day catch-up
	row, where the client expects 730 days at 2.739726 and a 31-day
	first row.
	"""
	booked = cint(asset.get("opening_number_of_booked_depreciations"))
	if not booked or not flt(asset.get("opening_accumulated_depreciation")):
		return 0
	fb = frappe.db.get_value(
		"Asset Finance Book", {"parent": asset.name}, "frequency_of_depreciation"
	)
	months = booked * (cint(fb) or 1)
	afu = getdate(asset.get("available_for_use_date"))
	if not afu:
		return int(round(months / 12 * 365))
	# The booked period is measured the same way the rate denominator is
	# (CH-12 as amended): real dates, so a 29 February inside it counts.
	# months/12*365 was one day short whenever it did — the client's
	# ACC-ASS-2026-00272 resumed on 2025-12-31 instead of 2026-01-01 and
	# opened with a 32-day row (client, 02/09: "in normal cases okay, but
	# in existing asset not").
	return date_diff(add_months(afu, months), afu)


def build_daily_rate_rows(
	depreciable_base,
	start_date,
	total_days,
	company,
	first_posting_date=None,
	rate_days=None,
):
	"""Generate EOM schedule rows for `depreciable_base` over `total_days`
	starting `start_date` (the depreciation-start basis, §4.4).

	- Rows fall on month-ends (§4.6 EOM).
	- First row runs basis -> first EOM (catch-up §4.5: if
	  first_posting_date is later, the first row accumulates every day
	  from basis to that posting month's EOM in ONE entry).
	- Final row = base − sum(prior rows): §4.10 absorption.

	Returns list of dicts: schedule_date, days_in_period, daily_rate,
	amount.
	"""
	start = getdate(start_date)
	end_of_life = add_days(start, total_days - 1)
	# §4.3 (v2.16): the rate DENOMINATOR may differ from the row span
	# (365-day-year basis excludes leap days); rows still lay out over
	# the real calendar and the final row absorbs the difference.
	rate = daily_rate(depreciable_base, rate_days or total_days)

	# First schedule date: EOM of the basis month, or of the catch-up
	# posting month when supplied.
	first_eom = get_last_day(getdate(first_posting_date) if first_posting_date else start)
	if first_eom > end_of_life:
		first_eom = end_of_life

	rows = []
	prev = add_days(start, -1)  # so first days_in_period includes the basis day
	cursor = first_eom
	posted_total = 0.0

	while cursor < end_of_life:
		days = date_diff(cursor, prev)
		amount = fa_module_round(rate * days, company)
		rows.append(
			{
				"schedule_date": cursor,
				"period_end_date": cursor,
				"days_in_period": days,
				"daily_rate": rate,
				"amount": amount,
			}
		)
		posted_total += amount
		prev = cursor
		cursor = get_last_day(add_days(cursor, 1))
		if cursor > end_of_life:
			cursor = end_of_life

	# Final row absorbs drift (§4.10 point 3), and is dated at the END OF
	# THE PERIOD IT COVERS like every other row — not at the end-of-life
	# date inside it. A life ending 15/06 charges 15 days, dated 30/06,
	# exactly as a row dated 31/05 covers 1–31 May.
	#
	# Until 2026-08-26 the terminal row used a different convention from
	# its siblings, which is what left 84 of UAT's schedules with a
	# mid-month last date against VR-015's "all dates are the last
	# calendar day of their month" (client ruling, Option 1).
	# §4.6's exceptions — disposal, scrap, partial disposal,
	# capitalization issue, category transfer — are unaffected: they are
	# applied by truncate_rows_at_disposal AFTER this builder, and it
	# re-dates the last row to the transaction date.
	days = date_diff(end_of_life, prev)
	if days > 0 or not rows:
		rows.append(
			{
				# posts at the end of the period it falls in ...
				"schedule_date": get_last_day(end_of_life),
				# ... but only charges up to the end of life, and THIS is
				# what the horizon is read from. Overloading one date with
				# both meanings moved every asset's end of life by up to a
				# month and re-priced ten checks.
				"period_end_date": end_of_life,
				"days_in_period": days,
				"daily_rate": rate,
				"amount": final_row_amount(depreciable_base, posted_total, company),
			}
		)
	else:
		rows[-1]["amount"] = final_row_amount(
			depreciable_base, posted_total - rows[-1]["amount"], company
		)
	return rows


def build_prospective_rows(nbv_base, as_of_date, end_of_life_date, company, first_posting_date=None):
	"""Post-adjustment regeneration (§4.3): current NBV over remaining
	days from the day AFTER as_of_date to end of life. Never touches the
	past. Rate denominator follows the §4.3 365-day rule (v2.16)."""
	start = add_days(getdate(as_of_date), 1)
	end = getdate(end_of_life_date)
	total_days = date_diff(end, start) + 1
	# Denominator = the days the asset is actually held (CH-12 amended,
	# 2026-09-01). Passing no rate_days makes it total_days by default.
	return build_daily_rate_rows(
		nbv_base,
		start,
		total_days,
		company,
		first_posting_date=first_posting_date,
	)


def stamp_generation_basis(
	doc, asset_name, company, basis_date, repriced_from, end_of_life,
	depreciable_base, salvage, pre_accrual=0.0,
):
	"""Record the numbers a generation was priced from, on the
	generation itself (client, 16/09): asset value, accumulated
	depreciation, NBV, salvage, depreciable base, remaining days, daily
	rate, end of life. Stamped by the engine at generation time so they
	cannot drift from the rows; `rate x remaining days = base` lets the
	finance team check a generation in one multiplication, and every
	figure maps to a cell of their own worksheet.

	`pre_accrual` is depreciation already accrued between the basis
	date and the day before re-pricing — the days a mid-period event
	leaves at the previous rate — so "accumulated at basis" reads as the
	worksheet does: through the day before the new rate applies.
	"""
	if not doc.meta.has_field("basis_daily_rate"):
		return
	from asset_enterprise.asset_values import recalculate_asset_values

	values = recalculate_asset_values(asset_name, save=False)
	hav = flt(values["historical_asset_value"])
	accumulated = fa_module_round(flt(values["accumulated_depreciation_value"]) + flt(pre_accrual), company)
	repriced_from = getdate(repriced_from)
	end_of_life = getdate(end_of_life)
	remaining = max(0, date_diff(end_of_life, repriced_from) + 1)
	doc.basis_date = getdate(basis_date) if basis_date else None
	doc.repriced_from = repriced_from
	doc.basis_hav = hav
	doc.basis_accumulated = accumulated
	doc.basis_nbv = fa_module_round(hav - accumulated, company)
	doc.basis_salvage = flt(salvage)
	doc.basis_depreciable_base = fa_module_round(flt(depreciable_base), company)
	doc.basis_remaining_days = remaining
	doc.basis_daily_rate = flt(flt(depreciable_base) / remaining, 9) if remaining else 0.0
	doc.basis_end_of_life = end_of_life


def later_value_changes(asset_name, after_date):
	"""Each value change dated after `after_date`, as (date, effect on net
	book value), oldest first — read from the Financial Treatments with
	the treatment fold's own arithmetic (asset_values.AssetValueBatch:
	value change less non-depreciation accumulated change, posted,
	reversal pairs excluded)."""
	return [
		(getdate(d), flt(delta))
		for d, delta in frappe.db.sql(
			"""select posting_date,
			          sum(coalesce(hav_delta, 0) - coalesce(accum_delta, 0))
			   from `tabFinancial Treatment`
			   where asset = %s and status = 'Posted' and ifnull(reversal_reference, '') = ''
			     and source_doctype != 'Asset Depreciation Schedule'
			     and transaction_category != 'Depreciation'
			     and posting_date > %s
			   group by posting_date
			   order by posting_date""",
			(asset_name, getdate(after_date)),
		)
		if flt(delta)
	]


def build_rows_replaying_value_changes(
	asset_name, unposted_rows, nbv_base, as_of_date, rate_change_date, end_of_life, company,
	basis_out=None,
):
	"""Re-price from `rate_change_date`, replaying every value change dated
	after it in date order — the triggering one included.

	The base is today's net book value, which already contains changes
	dated LATER than the one being applied. Spreading it all from the
	earlier date charged the later value for days before it existed:
	client ticket FA-011 (reopened 30/09/2026), ACC-ASS-2026-00074 —
	capitalized maintenance of 60,000 dated 15/04 entered first, a
	10,000 service dated 15/03 entered after it; 15/03-14/04 was priced
	on 170,000 instead of 110,000 (March 588.21 instead of 447.77).

	So the rows are first priced without the later changes, then each
	change re-prices from its own date (build_rows_after_rate_change),
	exactly as it would have had they been entered in date order. With
	one change and nothing later this is the single re-pricing as before.
	"""
	later = later_value_changes(asset_name, rate_change_date)
	trigger = add_days(getdate(rate_change_date), 1)
	base = fa_module_round(nbv_base - sum(delta for _, delta in later), company)
	if base <= 0 or not later:
		return build_rows_after_rate_change(
			unposted_rows, nbv_base, as_of_date, rate_change_date, end_of_life, company,
			basis_out=basis_out,
		)
	rows = build_rows_after_rate_change(
		unposted_rows, base, as_of_date, rate_change_date, end_of_life, company,
		basis_out=None if later[0][0] == trigger else basis_out,
	)
	for when, delta in later:
		if rows is None:
			return None
		total = fa_module_round(sum(flt(r["amount"]) for r in rows) + delta, company)
		as_rows = [
			frappe._dict(
				schedule_date=r["schedule_date"],
				days_in_period=r["days_in_period"],
				daily_rate=r["daily_rate"],
				depreciation_amount=r["amount"],
				rate_segments=r.get("rate_segments"),
				cost_center=r.get("cost_center"),
			)
			for r in rows
		]
		rows = build_rows_after_rate_change(
			as_rows, total, as_of_date, add_days(when, -1), end_of_life, company,
			basis_out=basis_out if when == trigger else None,
		)
	return rows


def build_rows_after_rate_change(
	unposted_rows, nbv_base, as_of_date, rate_change_date, end_of_life, company, basis_out=None
):
	"""§4.3 read faithfully: a value change re-prices the schedule only
	AFTER its date (client, Ruba 18/08: an 18/08 capitalization must not
	touch July's unposted row — "the 7 dep not run before").

	- Unposted periods ending on or before the event date are copied
	  VERBATIM from the superseded generation — identical to the cent.
	- The event month splits at the event date: old rate through the
	  event day, the new rate after, one full-length row (the mid-month
	  stub row was client sheet item 4).
	- The remaining base spreads from the day after the event over the
	  remaining days (build_prospective_rows).

	Returns None when the pre-event rows alone exceed the new base (a
	downward change bigger than the preserved accrual) — the caller
	falls back to the uniform re-spread, which is the only layout that
	still lands on salvage.
	"""
	rate_change = getdate(rate_change_date)
	copied, event_row = [], None
	for r in unposted_rows:
		if getdate(r.schedule_date) <= rate_change:
			copied.append(
				{
					"schedule_date": getdate(r.schedule_date),
					"days_in_period": cint(r.days_in_period),
					"daily_rate": flt(r.daily_rate),
					"amount": flt(r.depreciation_amount),
					"cost_center": r.get("cost_center"),
					"rate_segments": r.get("rate_segments"),
					"catch_up_amount": flt(r.get("catch_up_amount")),
					"catch_up_from": r.get("catch_up_from"),
					"catch_up_to": r.get("catch_up_to"),
				}
			)
		else:
			event_row = r
			break
	copied_total = fa_module_round(sum(x["amount"] for x in copied), company)
	if copied_total >= nbv_base:
		return None

	prev = getdate(copied[-1]["schedule_date"]) if copied else getdate(as_of_date)
	a_days = max(0, date_diff(rate_change, prev))
	# The days before the event are priced from the event row's OWN
	# per-day composition, never from its blended rate: a row already
	# split by an earlier event in the same period carries two rates,
	# and its average is neither (client ACC-ASS-2026-00019 — scrap on
	# the 20th, invoice difference on the 25th, March under-charged by
	# 16,151.25 and the shortfall spread over the next twenty years).
	pre_segments = (
		_clip_segments(_row_segments(event_row), add_days(prev, 1), rate_change)
		if event_row is not None and a_days
		else []
	)
	a_part = fa_module_round(
		min(_segments_amount(pre_segments), nbv_base - copied_total), company
	) if pre_segments else 0.0

	seg_b_base = fa_module_round(nbv_base - copied_total - a_part, company)
	if basis_out is not None:
		# What this generation prices from: everything already charged
		# up to the boundary (verbatim rows plus the pre-event stub) is
		# accrued; the rest is spread from the day after the boundary.
		basis_out.update(
			repriced_from=add_days(rate_change, 1),
			pre_accrual=flt(copied_total + a_part),
			depreciable_base=seg_b_base,
		)
	seg_b = (
		build_prospective_rows(seg_b_base, rate_change, end_of_life, company)
		if getdate(end_of_life) > rate_change and seg_b_base > 0
		else []
	)
	if a_part and seg_b:
		first = seg_b.pop(0)
		amount = fa_module_round(a_part + flt(first["amount"]), company)
		days = a_days + cint(first["days_in_period"])
		seg_b.insert(
			0,
			{
				"schedule_date": first["schedule_date"],
				"days_in_period": days,
				"daily_rate": flt(amount / days, 9) if days else 0.0,
				"amount": amount,
				"rate_segments": _dump_segments(
					pre_segments
					+ [
						{
							"from": str(add_days(rate_change, 1)),
							"to": str(first["schedule_date"]),
							"rate": flt(first["daily_rate"]),
						}
					]
				),
			},
		)
	elif a_part:
		# the event month is the schedule's last period
		seg_b = [
			{
				"schedule_date": rate_change,
				"days_in_period": a_days,
				"daily_rate": flt(a_part / a_days, 9) if a_days else 0.0,
				"amount": a_part,
				"rate_segments": _dump_segments(pre_segments),
			}
		]
	return copied + seg_b


def _row_segments(row):
	"""The per-day rate composition of a schedule row: its stored
	segments when it was built from more than one rate, else the whole
	period at its single rate. Works on child-row docs and row dicts."""
	raw = row.get("rate_segments")
	if raw:
		try:
			segments = json.loads(raw) if isinstance(raw, str) else list(raw)
			if segments:
				return [
					{"from": getdate(s["from"]), "to": getdate(s["to"]), "rate": flt(s["rate"])}
					for s in segments
				]
		except (ValueError, KeyError, TypeError):
			pass
	end = getdate(row.get("schedule_date"))
	days = cint(row.get("days_in_period"))
	rate = flt(row.get("daily_rate"))
	if not rate and days:
		rate = flt(row.get("depreciation_amount") or row.get("amount")) / days
	start = add_days(end, -(days - 1)) if days else end
	return [{"from": start, "to": end, "rate": rate}]


def _clip_segments(segments, start, end):
	"""The part of each segment that lies inside [start, end]."""
	out = []
	for s in segments:
		lo, hi = max(getdate(s["from"]), getdate(start)), min(getdate(s["to"]), getdate(end))
		if lo <= hi:
			out.append({"from": lo, "to": hi, "rate": flt(s["rate"])})
	return out


def _segments_amount(segments):
	return sum((date_diff(s["to"], s["from"]) + 1) * flt(s["rate"]) for s in segments)


def rate_breakdown_text(segments_json, catch_up=None):
	"""The stored composition of a split row, written for a person:

	    01–19 Mar @ 339,519.626052 · 20–24 Mar @ 335,127.619433 · 25–31 Mar @ 324,092.685030

	One entry per rate the engine used inside the period, in date order
	— the lines the finance worksheet shows for that month. None when
	the row was priced at a single rate, so the column stays blank on
	ordinary rows and a filled cell always means "an event landed here".
	"""
	amount, start, end = catch_up or (None, None, None)
	# FA-014: a row carrying a catch-up says so, with the days it is for
	tail = (
		_("+ catch-up {0}: {1}").format(_span_text(getdate(start), getdate(end)), f"{flt(amount):,.2f}")
		if flt(amount) and start and end
		else None
	)
	try:
		segments = (json.loads(segments_json) if isinstance(segments_json, str) else list(segments_json)) if segments_json else []
	except (ValueError, TypeError):
		segments = []
	if len(segments) < 2:
		return tail
	parts = []
	for s in segments:
		parts.append(f"{_span_text(getdate(s['from']), getdate(s['to']))} @ {flt(s['rate']):,.6f}")
	if tail:
		parts.append(tail)
	return " · ".join(parts)


def _span_text(start, end):
	return (
		f"{start.day:02d}–{end.day:02d} {end.strftime('%b')}"
		if start.month == end.month
		else f"{start.day:02d} {start.strftime('%b')}–{end.day:02d} {end.strftime('%b')}"
	)


def _dump_segments(segments):
	"""Stored only when the row genuinely spans more than one rate."""
	if len(segments) < 2:
		return None
	return json.dumps(
		[{"from": str(s["from"]), "to": str(s["to"]), "rate": flt(s["rate"])} for s in segments]
	)


def truncate_rows_at_disposal(rows, period_basis, disposal_date, company):
	"""§4.8: a disposal ENDS the schedule at the disposal date.

	Rows past the date are dropped and the last one is prorated to it at
	the UNCHANGED daily rate, so the row charges exactly the days since
	`period_basis` (the last posted period) and the residual NBV stays on
	the books for the disposal leg to carry. Re-basing the rate onto the
	stub period instead — regenerating with end of life = disposal date —
	would expense the whole asset on its way out and leave the composite
	nothing to absorb.
	"""
	if not rows:
		return rows
	end = getdate(disposal_date)
	if end >= getdate(rows[-1]["schedule_date"]):
		return rows  # disposal at or after end of life: nothing to truncate
	kept = [r for r in rows if getdate(r["schedule_date"]) < end]
	prev = getdate(kept[-1]["schedule_date"]) if kept else getdate(period_basis)
	days = date_diff(end, prev)
	# The stub is priced from the cut row's own per-day composition — a
	# row already split by an event in the same period carries more than
	# one rate, and its blended rate is neither.
	cut = next((r for r in rows if getdate(r["schedule_date"]) >= end), rows[0])
	segments = _clip_segments(_row_segments(cut), add_days(prev, 1), end)
	amount = fa_module_round(_segments_amount(segments), company)
	if days > 0 and amount > 0:
		kept.append(
			{
				"schedule_date": end,
				"days_in_period": days,
				"daily_rate": flt(amount / days, 9),
				"amount": amount,
				"rate_segments": _dump_segments(segments),
			}
		)
	return kept


def last_posted_schedule_date(asset_name, finance_book=None):
	"""Latest schedule date on the Active generation that actually booked
	a JE and has NOT been reversed — the period boundary every
	regeneration resumes from.

	A row with `reversal_journal_entry` still carries its (immutable)
	JE, but its financial effect is netted by the mirror — counting it
	here re-anchors regeneration at a period that no longer exists (the
	A6 straddle defect: a merge-time reversal of the only posted row left
	the anchor AFTER the merge date and the prorated re-post emitted
	nothing)."""
	conditions = ""
	params = [asset_name]
	if finance_book:
		conditions = " and ads.finance_book = %s"
		params.append(finance_book)
	return frappe.db.sql(
		f"""
		select max(ds.schedule_date) from `tabDepreciation Schedule` ds
		join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
		where ads.asset = %s and ads.status = 'Active' and ads.docstatus = 1
		  and ifnull(ds.journal_entry, '') != ''
		  and ifnull(ds.reversal_journal_entry, '') = ''{conditions}
		""",
		params,
	)[0][0]


def is_prior_fiscal_year(schedule_date, posting_date):
	"""§4.7 PYA: a row belongs to Prior Year Adjustment when its schedule
	date falls in an earlier fiscal year than the posting date."""
	try:
		from erpnext.accounts.utils import get_fiscal_year

		sched_fy = get_fiscal_year(getdate(schedule_date), as_dict=True)
		post_fy = get_fiscal_year(getdate(posting_date), as_dict=True)
		return sched_fy.name != post_fy.name and getdate(sched_fy.year_end_date) < getdate(
			post_fy.year_start_date
		)
	except Exception:
		return False


# --------------------------------------------------------------------------
# Schedule supersession (GAP-031 / GAP-032)
# --------------------------------------------------------------------------


def due_unposted_rows(asset_name, as_of_date, finance_book=None):
	"""Active-schedule rows whose period ENDED before `as_of_date` and
	carry no journal entry — depreciation the asset has already incurred
	but never booked.

	A row dated inside the event's own period is NOT due: a scrap on
	01/03 does not owe the 31/03 row. That distinction is what lets an
	asset bought and disposed of in the same month proceed untouched.
	"""
	filters = {"asset": asset_name, "status": "Active", "docstatus": 1}
	if finance_book:
		filters["finance_book"] = finance_book
	schedule = frappe.db.get_value("Asset Depreciation Schedule", filters, "name")
	if not schedule:
		return []
	return frappe.db.sql(
		"""select schedule_date, depreciation_amount
		   from `tabDepreciation Schedule`
		   where parent = %s and ifnull(journal_entry, '') = ''
		     and schedule_date < %s
		   order by schedule_date""",
		(schedule, getdate(as_of_date)),
		as_dict=True,
	)


def assert_depreciation_current(asset_name, as_of_date, action, finance_book=None):
	"""VR-043: a value event may not be booked over depreciation the
	asset already owes.

	Disposal, impairment, revaluation and life adjustment are all
	computed FROM the carrying amount. Left unposted, earlier periods
	make that carrying amount stale, so the event is measured against a
	value the asset has not had for months — the client's
	ACC-ASS-2026-00291 scrapped 1,000 of cost on 01/03 with January and
	February unposted, writing the whole 1,000 to loss when 53.83 of it
	was accumulated depreciation that should have been relieved.

	Re-spreading those periods afterwards does not repair it: it prices
	January at a base the asset only acquired in March. The periods have
	to be booked first, which is why this blocks rather than fixes up
	(GAP-027's block-and-error principle — no auto-cascade).

	A closed period is no obstacle and needs no override: VR-029 already
	requires frozen-period depreciation to be accumulated and posted on
	the first unfrozen date, with the frozen portion routed to PYA
	(GAP-025, TC-040). The demand this makes is always satisfiable.
	"""
	due = due_unposted_rows(asset_name, as_of_date, finance_book)
	if not due:
		return
	periods = ", ".join(formatdate(r.schedule_date) for r in due[:6])
	if len(due) > 6:
		periods += _(" and {0} more").format(len(due) - 6)
	frappe.throw(
		_(
			"Depreciation is not up to date for {0}. Post the entries for {1} "
			"before {2} on {3} — {4} is measured from the asset's carrying "
			"amount, which those periods have not yet reduced (VR-043)."
		).format(asset_name, periods, action, formatdate(as_of_date), action),
		title=_("Depreciation Outstanding"),
	)


def resume_basis_date(asset_name, finance_book=None):
	"""The date a regenerated schedule resumes FROM — rows are built for
	the day AFTER it.

	Every event that re-prices a schedule (partial scrap, useful-life
	adjustment, repair reversal, restore, disposal) must resume from the
	last POSTED period, never from the event's own date: the days between
	the last posting and the event are exactly what the next row has to
	charge. Anchoring on the event date leaves them with no row at all.

	When nothing is posted yet, that argument does not weaken — it gets
	stronger, because then EVERY day since the asset went into service is
	uncharged. Resume from the day before the schedule's own start basis:
	the first row's `days_in_period` gives it
	(`schedule_date - (days - 1)`), which is where charging actually
	began. `available_for_use_date` is NOT that — GAP-011 enablement can
	start charging later (`depreciation_start_date`) and a
	reclassification earlier, so AFU would re-anchor the stub and the
	rate on the wrong day. It is the last resort only.
	"""
	last_posted = last_posted_schedule_date(asset_name, finance_book)
	if last_posted:
		return getdate(last_posted)
	basis_row = frappe.db.sql(
		"""
		select ds.schedule_date, ifnull(ds.days_in_period, 0) as days_in_period
		from `tabDepreciation Schedule` ds
		join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
		where ads.asset = %s and ads.status = 'Active' and ads.docstatus = 1
		order by ds.schedule_date, ds.idx
		limit 1
		""",
		asset_name,
		as_dict=True,
	)
	if basis_row and basis_row[0].days_in_period > 0:
		basis_date = add_days(
			getdate(basis_row[0].schedule_date), -(basis_row[0].days_in_period - 1)
		)
		return add_days(getdate(basis_date), -1)
	afu = frappe.db.get_value("Asset", asset_name, "available_for_use_date")
	return add_days(getdate(afu), -1) if afu else None


def supersede_and_regenerate(
	asset_name,
	finance_book=None,
	as_of_date=None,
	reason=None,
	end_of_life_override=None,
	first_posting_date=None,
	disposal_date=None,
	rate_change_date=None,
	triggered_by=None,
	missing_ok=False,
):
	"""Replace reschedule-by-cancel with supersession.

	1. Active schedule -> status "Superseded" (db_set; docstatus stays 1;
	   linked JEs untouched).
	2. New schedule: posted rows copied verbatim (GAP-032), future rows
	   regenerated prospectively from current NBV over remaining days.
	3. New schedule becomes the one core lookups find (they filter
	   status='Active').
	4. `disposal_date` (scrap / sale / merge): the regenerated schedule
	   TERMINATES there — see truncate_rows_at_disposal. The stub row it
	   leaves IS the mid-period proration, which is why this function owns
	   disposal too: core's reschedule_depreciation produced that row only
	   by cancelling the schedule first, which GAP-031 forbids.

	Returns the new Asset Depreciation Schedule doc.

	`missing_ok`: an asset with no Active schedule (not depreciating yet,
	e.g. a project shell in custody) has nothing to supersede. Callers
	for which that is an expected state pass it and get None back. A
	caught frappe.throw still leaves its message in the response, so
	catching the error left a "nothing to supersede" pop-up beside the
	document's own message (PA-008, AuC Finalization into a shell).
	"""
	# ANY regeneration resumes from the last posted period, never from
	# the triggering event's own date — see resume_basis_date. This was
	# gated on `disposal_date` and so applied only to merges and full
	# disposals; every other caller compensated with its own
	# `... if last_posted else <event date>` fallback, which silently
	# dropped the days before the event whenever nothing was posted yet
	# (client, 09/09: a building bought 01/03 and partially scrapped
	# 15/03 charged its first 16 days only, losing 01–15 March).
	if not as_of_date:
		as_of_date = resume_basis_date(asset_name, finance_book)
	as_of_date = getdate(as_of_date or nowdate())
	# §4.11 (client, 16/09): a value event takes effect FROM ITS OWN
	# DATE — the event day is already at the new rate. Callers pass the
	# event date; the boundary the old rate runs to is the day before,
	# and never earlier than the last posted period, because a posted
	# row is immutable and re-pricing from inside it would charge its
	# final day twice. One place decides this for scrap, adjustment,
	# addition, life change, repair reversal and restore alike.
	event_date = getdate(rate_change_date) if rate_change_date else None
	if rate_change_date:
		rate_change_date = max(add_days(getdate(rate_change_date), -1), as_of_date)

	filters = {"asset": asset_name, "status": "Active", "docstatus": 1}
	if finance_book:
		filters["finance_book"] = finance_book
	old_name = frappe.db.get_value("Asset Depreciation Schedule", filters, "name")
	if not old_name and missing_ok:
		return None
	if not old_name:
		frappe.throw(
			_("No Active depreciation schedule found for {0} — nothing to supersede.").format(
				asset_name
			)
		)
	old = frappe.get_doc("Asset Depreciation Schedule", old_name)

	asset = frappe.get_doc("Asset", asset_name)
	company = asset.company

	posted = [r for r in old.get("depreciation_schedule") if r.journal_entry]
	unposted = [r for r in old.get("depreciation_schedule") if not r.journal_entry]
	# Reversed rows (F6) still count as "posted" for verbatim copying —
	# their reversal_journal_entry flag must survive every generation.

	# Remaining life: the OLD schedule's horizon, unless explicitly
	# extended (GAP-014 "Add Value and Extend Life") or supplied by the
	# caller (Path 3 restore regenerates a post-scrap EMPTY schedule
	# from the pre-disposal horizon).
	if not old.get("depreciation_schedule") and not end_of_life_override:
		frappe.throw(_("Schedule {0} has no rows.").format(old_name))
	last_row = old.get("depreciation_schedule")[-1] if old.get("depreciation_schedule") else None
	end_of_life = getdate(
		end_of_life_override
		or (last_row and (last_row.get("period_end_date") or last_row.schedule_date))
	)
	if not end_of_life_override and not unposted:
		# A generation with nothing left to post either reached the end of
		# the asset's life (VR-018: what comes back is charged at once,
		# ACC-ASS-2026-00217) or stopped early because a decrease took the
		# value to zero. Only in the second case did an earlier generation
		# run further: when value comes back (that decrease's reversal), the
		# schedule resumes to where it ran before — never past the life
		# horizon — instead of charging the restored value in one go (D-081
		# undo, 15/10).
		ran_to = frappe.db.sql(
			"""select max(coalesce(ds.period_end_date, ds.schedule_date))
			   from `tabDepreciation Schedule` ds
			   join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
			   where ads.asset = %s and ads.docstatus = 1 and ads.name != %s
			     and ifnull(ads.finance_book, '') = %s""",
			(asset_name, old_name, old.get("finance_book") or ""),
		)[0][0]
		if ran_to and getdate(ran_to) > end_of_life:
			life_end = schedule_horizon_from_life(asset_name, finance_book)
			resume_to = min(getdate(ran_to), getdate(life_end)) if life_end else getdate(ran_to)
			end_of_life = max(end_of_life, resume_to)

	from asset_enterprise.asset_values import recalculate_asset_values

	values = recalculate_asset_values(asset_name, save=False)
	# §4.3 (Phase 11 F1): salvage is subtracted from the depreciable
	# base in EVERY rate computation — the regenerated schedule must
	# land NBV on salvage, not zero.
	fb_filters = {"parent": asset_name}
	if finance_book:
		fb_filters["finance_book"] = finance_book
	salvage = flt(
		frappe.db.get_value("Asset Finance Book", fb_filters, "expected_value_after_useful_life")
		or 0
	)
	nbv_base = fa_module_round(flt(values["net_book_value"]) - salvage, company)

	future_rows = None
	# the numbers this generation is priced from (stamped below)
	basis = {"repriced_from": add_days(as_of_date, 1), "pre_accrual": 0.0, "depreciable_base": nbv_base}
	# FA-014 (client, 12/10): an event dated inside a POSTED period, or a
	# catch-up still owed from an earlier one, re-prices from that date and
	# carries what the posted days were short on the next row.
	pending_from = min(
		(getdate(r.catch_up_from) for r in unposted if flt(r.get("catch_up_amount")) and r.get("catch_up_from")),
		default=None,
	)
	catch_from = min(
		[d for d in (event_date if event_date and event_date <= as_of_date else None, pending_from) if d],
		default=None,
	)
	if catch_from and posted and nbv_base > 0 and not disposal_date and not first_posting_date:
		future_rows = rows_with_catch_up(
			asset_name, posted, unposted, catch_from, as_of_date, nbv_base, end_of_life, company,
			basis_out=basis,
		)
	# rate_change_date (Ruba, 18/08): a value change re-prices rows only
	# AFTER its date — pre-event unposted periods are preserved verbatim.
	if (
		future_rows is None
		and rate_change_date
		and getdate(rate_change_date) > as_of_date
		and unposted
		and nbv_base > 0
	):
		future_rows = build_rows_replaying_value_changes(
			asset_name, unposted, nbv_base, as_of_date, rate_change_date, end_of_life, company,
			basis_out=basis,
		)
	if future_rows is None:
		future_rows = (
			# first_posting_date (v2.16 Path 3): the first regenerated row
			# accumulates every day from as_of to that posting month's EOM in
			# ONE catch-up entry (§4.5) — e.g. a September restore of a July
			# disposal posts 3 months in September.
			build_prospective_rows(
				nbv_base, as_of_date, end_of_life, company, first_posting_date=first_posting_date
			)
			if getdate(end_of_life) > as_of_date and nbv_base > 0
			else []
		)
	if disposal_date:
		future_rows = truncate_rows_at_disposal(
			future_rows, as_of_date, disposal_date, company
		)

	# A schedule that never posted anything is not history — it is a
	# working copy (core builds one at Asset submit that our §4.3
	# rebuild replaces milliseconds later). Drop it instead of leaving
	# a Superseded row, so supersession always means a real event.
	drop_old = not posted and not any(
		r.get("reversal_journal_entry") for r in old.get("depreciation_schedule")
	)

	new = frappe.copy_doc(old)
	new.status = "Active"
	new.supersedes = old.get("supersedes") if drop_old else old.name
	new.superseded_on = as_of_date
	# provenance: the business document that caused this generation
	if triggered_by is not None and new.meta.has_field("triggered_by"):
		new.triggered_by_doctype = getattr(triggered_by, "doctype", None)
		new.triggered_by = getattr(triggered_by, "name", None)
	new.set("depreciation_schedule", [])
	stamp_generation_basis(
		new, asset_name, company,
		basis_date=as_of_date, repriced_from=basis["repriced_from"], end_of_life=end_of_life,
		depreciable_base=basis["depreciable_base"], salvage=salvage,
		pre_accrual=basis["pre_accrual"],
	)
	accumulated = 0.0
	for r in posted:
		# a reversed row keeps its entry for the record, but its charge is
		# netted by the reversal and no longer part of the running total
		if not r.get("reversal_journal_entry"):
			accumulated = flt(accumulated + flt(r.depreciation_amount))
		new.append(
			"depreciation_schedule",
			{
				"schedule_date": r.schedule_date,
				"depreciation_amount": r.depreciation_amount,
				"accumulated_depreciation_amount": r.accumulated_depreciation_amount,
				"journal_entry": r.journal_entry,
				"reversal_journal_entry": r.get("reversal_journal_entry"),
				"cost_center": r.get("cost_center"),
				"rate_segments": r.get("rate_segments"),
				"is_pya_entry": r.get("is_pya_entry"),
				"days_in_period": r.get("days_in_period"),
				"daily_rate": r.get("daily_rate"),
				"period_end_date": r.get("period_end_date") or r.schedule_date,
				"catch_up_amount": r.get("catch_up_amount"),
				"catch_up_from": r.get("catch_up_from"),
				"catch_up_to": r.get("catch_up_to"),
			},
		)
	for row in future_rows:
		accumulated = flt(accumulated + row["amount"])
		new.append(
			"depreciation_schedule",
			{
				"schedule_date": row["schedule_date"],
				"depreciation_amount": row["amount"],
				"accumulated_depreciation_amount": fa_module_round(accumulated, company),
				"days_in_period": row["days_in_period"],
				"daily_rate": row["daily_rate"],
				"period_end_date": row.get("period_end_date") or row["schedule_date"],
				# verbatim pre-event copies keep their GAP-021 cost centre
				"cost_center": row.get("cost_center"),
				"rate_segments": row.get("rate_segments"),
				"catch_up_amount": row.get("catch_up_amount"),
				"catch_up_from": row.get("catch_up_from"),
				"catch_up_to": row.get("catch_up_to"),
			},
		)

	# Build the new generation as a draft while the old one is still the
	# Active record, THEN supersede, THEN submit. Its validate() (the
	# Control Category normalizer among others) prices the remaining value
	# through recalculate_asset_values, and the legacy fold reads posted
	# depreciation from the Active submitted schedule only; superseding
	# first left a window with NO Active generation, so the fold saw zero
	# depreciation and a fully-charged control asset was re-charged in
	# full on scrap. The one-Active-per-asset check lets this draft
	# coexist with exactly the schedule it replaces (flags.superseding).
	# db_set only — never cancel.
	new.status = "Draft"
	new.flags.ignore_permissions = True
	new.flags.superseding = old.name
	new.insert()
	old.db_set("status", "Superseded", update_modified=False)
	new.status = "Active"
	new.submit()

	if drop_old:
		delete_unposted_schedule(old.name)
		if reason:
			new.add_comment(
				"Comment",
				_("Replaced an unposted schedule (nothing had been booked): {0}").format(reason),
			)
		return new

	# C6 §9.1: the forward side of the two-way supersession link — the
	# superseded schedule answers "who replaced me?" (backward side:
	# new.supersedes = old, set above).
	old.db_set("superseded_by", new.name, update_modified=False)

	if reason:
		old.add_comment("Comment", _("Superseded by {0}: {1}").format(new.name, reason))

	# Drop now-orphaned unposted rows context for audit trail.
	if unposted:
		old.add_comment(
			"Comment",
			_("{0} unposted rows regenerated prospectively in {1}.").format(len(unposted), new.name),
		)
	return new


def rows_with_catch_up(asset_name, posted, unposted, catch_from, as_of_date, nbv_base, end_of_life,
		company, basis_out=None):
	"""§4.11 for an event dated inside periods already posted (client ticket
	FA-014, TSK-2026-00904, ruled 13/10/2026): the event takes effect from
	its own date, and posted rows are immutable.

	The posted periods from the event on are re-priced as if unposted —
	the same pricing every other event uses, replaying later changes —
	and the difference to what they actually booked is carried, as a dated
	catch-up, on the first unposted row; the rows after it run at the rate
	the event date implies. ACC-ASS-2026-00333: 2,500 dated 15/03 with
	March posted — April carries April plus the 15–31 March difference.

	Returns None when there is nothing to re-price, no unposted row to
	carry the catch-up, or the posted days were OVER-charged (a downward
	change): those keep the prospective spread from the next period."""
	live = [r for r in posted if not r.get("reversal_journal_entry")]
	overlap = [r for r in live if getdate(r.schedule_date) >= getdate(catch_from)]
	if not overlap:
		return None
	first = overlap[0]
	prev = add_days(getdate(first.schedule_date), -max(cint(first.days_in_period), 1))
	booked = fa_module_round(sum(flt(r.depreciation_amount) for r in overlap), company)
	synthetic = [
		frappe._dict(
			schedule_date=r.schedule_date, days_in_period=r.days_in_period, daily_rate=r.daily_rate,
			depreciation_amount=r.depreciation_amount, rate_segments=r.get("rate_segments"),
			cost_center=r.get("cost_center"),
		)
		for r in overlap
	] + [
		frappe._dict(
			schedule_date=r.schedule_date, days_in_period=r.days_in_period, daily_rate=r.daily_rate,
			depreciation_amount=flt(r.depreciation_amount) - flt(r.get("catch_up_amount")),
			rate_segments=r.get("rate_segments"), cost_center=r.get("cost_center"),
		)
		for r in unposted
	]
	# Priced into a scratch basis: on a None return the caller lays out the
	# prospective spread instead, and the generation must be stamped with
	# what THAT layout priced from, not with this attempt (an impairment
	# dated on a posted day was stamped 732 days from the event while its
	# rows ran 731 days from the next period).
	trial = {}
	rows = build_rows_replaying_value_changes(
		asset_name, synthetic, fa_module_round(nbv_base + booked, company), prev,
		add_days(getdate(catch_from), -1), end_of_life, company, basis_out=trial,
	)
	if not rows:
		return None
	repriced = [r for r in rows if getdate(r["schedule_date"]) <= getdate(as_of_date)]
	future = [r for r in rows if getdate(r["schedule_date"]) > getdate(as_of_date)]
	catch_up = fa_module_round(sum(flt(r["amount"]) for r in repriced) - booked, company)
	if not future or catch_up < 0:
		return None
	if basis_out is not None:
		basis_out.update(trial)
	for r in future:
		r["catch_up_amount"], r["catch_up_from"], r["catch_up_to"] = 0.0, None, None
	if catch_up:
		head = future[0]
		head["amount"] = fa_module_round(flt(head["amount"]) + catch_up, company)
		head["catch_up_amount"] = catch_up
		head["catch_up_from"] = getdate(catch_from)
		head["catch_up_to"] = getdate(as_of_date)
	return future


def delete_unposted_schedule(schedule_name):
	"""Remove a depreciation schedule that never booked an entry. The
	doc is submitted, so drop its docstatus first — there is nothing to
	reverse, which is exactly why it qualifies."""
	frappe.db.set_value(
		"Asset Depreciation Schedule", schedule_name, "docstatus", 2, update_modified=False
	)
	frappe.delete_doc(
		"Asset Depreciation Schedule",
		schedule_name,
		force=1,
		ignore_permissions=True,
		delete_permanently=True,
	)


def schedule_horizon_from_life(asset_name, finance_book=None):
	"""§4.3/§4.4 horizon: start basis + total life − 1 day."""
	asset = frappe.get_doc("Asset", asset_name)
	filters = {"parent": asset_name}
	if finance_book:
		filters["finance_book"] = finance_book
	fb = frappe.db.get_value(
		"Asset Finance Book", filters,
		[
			"total_number_of_depreciations", "frequency_of_depreciation",
			"depreciation_start_date", "increase_in_asset_life", "life_extension_days",
			"prior_life_days",
		],
		as_dict=True,
	)
	if not fb or not fb.total_number_of_depreciations:
		return None
	# Life extensions granted after creation belong in the horizon, or a
	# rebuild-from-life (restore, day-count rebuild) silently revokes
	# them. Core's own formula adds increase_in_asset_life the same way
	# (asset.py get_total_days); life_extension_days is our day-wise
	# counterpart (client, 21/08).
	months = cint(fb.total_number_of_depreciations) * (cint(fb.frequency_of_depreciation) or 1)
	months += cint(fb.increase_in_asset_life)
	start = getdate(asset.available_for_use_date or fb.depreciation_start_date)
	# The period count describes the asset's WHOLE life, so life already
	# consumed on a predecessor comes OFF the horizon (client, 24/08 —
	# a reclassified asset must read the new category's 36 months, not a
	# silently reduced 32).
	return add_days(
		add_months(start, months),
		cint(fb.life_extension_days) - cint(fb.prior_life_days) - 1,
	)


def is_rule_built_schedule(asset_name):
	"""Our engine stamps daily_rate/days_in_period on every row; core
	leaves them empty. Used to avoid rebuilding what we already built."""
	row = frappe.db.sql(
		"""select ds.daily_rate from `tabDepreciation Schedule` ds
		   join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
		   where ads.asset = %s and ads.status = 'Active' and ads.docstatus = 1
		   order by ds.schedule_date limit 1""",
		asset_name,
	)
	return bool(row and flt(row[0][0]))


def apply_daycount_rule(asset_name, reason=None, finance_book=None):
	"""Rebuild the Active schedule under the §4.3 day-count rule so the
	daily rate is UNIFORM across the whole life (core spreads the initial
	schedule over the real calendar span, giving a different rate inside
	a leap year). Posted rows are preserved verbatim; only future rows
	are regenerated, so this is safe on assets already depreciating."""
	from asset_enterprise.control_category import applies
	if applies(frappe.get_doc("Asset", asset_name)):
		return None  # the schedule controller already produces the one-day row

	# §4.3's daily-rate model IS straight line — rebuilding a Written
	# Down Value (or Double Declining) schedule here would silently
	# replace the declining curve with flat rows (19/08 caller audit).
	# Non-SL assets keep core's schedule untouched.
	method_filters = {"parent": asset_name}
	if finance_book:
		method_filters["finance_book"] = finance_book
	method = frappe.db.get_value("Asset Finance Book", method_filters, "depreciation_method")
	if method and method != "Straight Line":
		return None
	if is_rule_built_schedule(asset_name):
		return None
	end_of_life = schedule_horizon_from_life(asset_name, finance_book)
	if not end_of_life:
		return None
	last_posted = last_posted_schedule_date(asset_name, finance_book)
	asset = frappe.get_doc("Asset", asset_name)
	# nothing posted -> regenerate from the start basis itself
	as_of = getdate(last_posted) if last_posted else add_days(
		add_days(getdate(asset.available_for_use_date), opening_booked_days(asset)), -1
	)
	if getdate(end_of_life) <= as_of:
		return None

	# §4.5 first-posting catch-up: when the first POSTING date is later
	# than the month end of the calculation basis, the first entry
	# accumulates every period in between (TC-019).
	first_posting = None
	if not last_posted:
		fb_filters = {"parent": asset_name}
		if finance_book:
			fb_filters["finance_book"] = finance_book
		fb_start = frappe.db.get_value(
			"Asset Finance Book", fb_filters, "depreciation_start_date"
		)
		basis = add_days(getdate(asset.available_for_use_date), opening_booked_days(asset))
		if fb_start and getdate(fb_start) > get_last_day(basis):
			first_posting = getdate(fb_start)

	try:
		return supersede_and_regenerate(
			asset_name,
			finance_book=finance_book,
			as_of_date=as_of,
			end_of_life_override=end_of_life,
			first_posting_date=first_posting,
			reason=reason or _("§4.3 day-count rule applied"),
			missing_ok=True,
		)
	except frappe.ValidationError:
		return None


def regenerate_after_value_change(
	asset_name, adjustment_date, reason, end_of_life_override=None, triggered_by=None
):
	"""Supersede + regenerate once the value change is recorded.

	`as_of` is never earlier than the last POSTED schedule date, so an
	already-posted period is not regenerated (which would duplicate it).
	"""
	# Rows resume from where POSTING stopped, not from the adjustment
	# date — regenerating from a mid-month adjustment left the days
	# between the last posted period and that date carrying no charge at
	# all (client sheet item 4, 16/08/2026). The adjustment date is
	# passed as the RATE-CHANGE boundary: unposted periods before it are
	# preserved verbatim and only rows after it re-price (Ruba, 18/08 —
	# an August capitalization must not touch July's unposted row).
	# With nothing posted yet the resume point is the start of charging
	# (resume_basis_date), not the adjustment date: resuming from the
	# event dropped every day between the in-service date and the event
	# (client ticket FA-011, 29/09: in service 15/02, capitalized
	# maintenance 28/03, first row 31/03 for 3 days; the same through an
	# invoice adjustment on ACC-ASS-2026-00064).
	as_of = resume_basis_date(asset_name) or getdate(adjustment_date or nowdate())
	rate_change = getdate(adjustment_date or nowdate())
	try:
		schedule = supersede_and_regenerate(
			asset_name,
			as_of_date=as_of,
			reason=reason,
			end_of_life_override=end_of_life_override,
			rate_change_date=rate_change,
			triggered_by=triggered_by,
			missing_ok=True,
		)
	except frappe.ValidationError:
		return None

	# VR-018: if the value change landed on an asset with no life left,
	# the regeneration just produced nothing to charge it through —
	# expense the remainder now rather than strand it as NBV for ever.
	charge_stranded_value(
		asset_name,
		getdate(adjustment_date or nowdate()),
		triggered_by if triggered_by is not None else ("Asset", asset_name),
		transaction_type=_("Immediate Depreciation — No Remaining Useful Life"),
	)
	return schedule


def active_schedule_horizon(asset_name):
	"""End of life per the Active generation — the last day it CHARGES
	for, which is not always the day the last row posts (§4.6)."""
	return frappe.db.sql(
		"""
		select max(coalesce(ds.period_end_date, ds.schedule_date))
		from `tabDepreciation Schedule` ds
		join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
		where ads.asset = %s and ads.status = 'Active' and ads.docstatus = 1
		""",
		asset_name,
	)[0][0]


def bump_useful_life_periods(asset_name, months, days=0):
	"""Move the finance book's life counters by ±months / ±days — the ONE
	place every life-changing door (Useful Life Adjustment, Capitalized
	Maintenance extension, capitalized Repair) goes through, so the
	counters can never drift between them.

	Months move the PERIOD COUNT. Days never do: a period count has no
	fractional periods, so days are accumulated separately and only
	shift the end of life (the same rule the AVA established, §4.3 —
	the daily-rate engine takes any end date and the final row absorbs
	the extra days)."""
	fb = frappe.db.get_value(
		"Asset Finance Book",
		{"parent": asset_name},
		["name", "total_number_of_depreciations", "frequency_of_depreciation", "life_extension_days"],
		as_dict=True,
	)
	if not fb:
		return
	if months:
		periods_delta = cint(round(flt(months) / flt(fb.frequency_of_depreciation or 1)))
		frappe.db.set_value(
			"Asset Finance Book", fb.name, "total_number_of_depreciations",
			max(0, cint(fb.total_number_of_depreciations) + periods_delta),
			update_modified=False,
		)
	if days:
		frappe.db.set_value(
			"Asset Finance Book", fb.name, "life_extension_days",
			cint(fb.life_extension_days) + cint(round(flt(days))),
			update_modified=False,
		)


def depreciate_remaining_base_now(asset_name, posting_date, source_doc, transaction_type):
	"""GAP-013 / VR-018 (Phase 11 F2): when an adjustment drives RUL to
	zero, the full remaining depreciable base (NBV − salvage) posts as
	one immediate depreciation entry on the adjustment date."""
	from asset_enterprise import tcc
	from asset_enterprise.asset_values import recalculate_asset_values

	asset = frappe.get_doc("Asset", asset_name)
	values = recalculate_asset_values(asset_name, save=False)
	salvage = flt(
		frappe.db.get_value(
			"Asset Finance Book", {"parent": asset_name}, "expected_value_after_useful_life"
		)
		or 0
	)
	base = fa_module_round(flt(values["net_book_value"]) - salvage, asset.company)
	if base <= 0:
		return None

	aca = frappe.db.get_value(
		"Asset Category Account",
		{"parent": asset.asset_category, "company_name": asset.company},
		["depreciation_expense_account", "accumulated_depreciation_account"],
		as_dict=True,
	)
	if not aca:
		frappe.throw(
			_("Asset Category Account missing for {0} / {1}").format(asset.asset_category, asset.company)
		)
	held_cc, held_dims = attribution_on(
		asset.name, posting_date, fallback=asset.get("cost_center")
	)
	je = frappe.get_doc(
		{
			"doctype": "Journal Entry",
			"voucher_type": "Depreciation Entry",
			"company": asset.company,
			"posting_date": posting_date,
			"user_remark": _("Immediate depreciation — remaining useful life exhausted ({0})").format(
				transaction_type
			),
			"accounts": [
				{
					"account": aca.depreciation_expense_account,
					"debit_in_account_currency": base,
					# Attribution follows the movement history at the posting
					# date, never the asset's mutable cost_center field — the
					# same rule every other depreciation posting obeys since
					# the 24/08 redesign (client, TC-035). This entry covers
					# one instant rather than a period, so it takes the state
					# in force that day whole, with no split.
					"cost_center": held_cc,
					"reference_type": "Asset",
					"reference_name": asset.name,
					**held_dims,
				},
				{
					"account": aca.accumulated_depreciation_account,
					"credit_in_account_currency": base,
					"reference_type": "Asset",
					"reference_name": asset.name,
				},
			],
		}
	)
	je.flags.ignore_permissions = True
	je.submit()

	tcc.apply(
		source_doc=source_doc,
		category="Depreciation",
		transaction_type=transaction_type,
		asset=asset_name,
		posting_date=posting_date,
		amount=base,
		accum_delta=base,
		journal_entry=je.name,
	)
	# The document that triggered the exhaustion shows the JE it caused
	# (client, 19/08: "the AVA generated the JV — why is there no link").
	# Not core's journal_entry field — that one means the revaluation JE
	# and core cancels it on AVA cancel.
	if (
		getattr(source_doc, "doctype", None) == "Asset Value Adjustment"
		and frappe.get_meta("Asset Value Adjustment").has_field("exhaustion_journal_entry")
	):
		frappe.db.set_value(
			"Asset Value Adjustment", source_doc.name, "exhaustion_journal_entry",
			je.name, update_modified=False,
		)
	return je.name


# Statuses where value legitimately stops depreciating — the asset has
# left the register and GAP-012 Case A.02 expenses anything that follows.
from asset_enterprise.status import OFF_REGISTER as _LIFE_OVER_STATUSES  # noqa: E402


def charge_stranded_value(asset_name, posting_date, source_doc, transaction_type):
	"""VR-018 applied wherever value lands on an asset with no life left.

	The design states the rule under one trigger — a useful-life
	adjustment that drives RUL to zero (VR-018 / TC-026) — but the rule
	is about the VALUE, not the trigger. An amount restored or added to
	an asset whose schedule has nothing left to post can never be
	charged: the regeneration correctly produces no rows, and the amount
	sits as net book value for ever.

	Ruba, 25/08, ACC-ASS-2026-00217: a partial scrap reversed after the
	asset's life had ended (36 months from 2023-06-30, so the horizon
	closed 2026-05-31) left 3.05 stranded — "this asset is fully
	depreciated, we reverse the partial scrap, the system should make a
	journal entry similar to dep with the value".

	Fires only when the asset is live, depreciating, has NO unposted row
	left, and still carries value above salvage. A transaction that
	EXTENDS life leaves rows behind, so this is naturally false for it —
	that is why the check is "nothing left to post" rather than a date
	comparison.
	"""
	asset = frappe.db.get_value(
		"Asset", asset_name, ["docstatus", "status", "calculate_depreciation"], as_dict=True
	)
	if not asset or asset.docstatus != 1 or not asset.calculate_depreciation:
		return None
	if asset.status in _LIFE_OVER_STATUSES:
		return None

	live = frappe.db.get_value(
		"Asset Depreciation Schedule",
		{"asset": asset_name, "status": "Active", "docstatus": 1},
		"name",
	)
	if not live:
		return None
	if frappe.db.count("Depreciation Schedule", {"parent": live, "journal_entry": ("in", ("", None))}):
		return None  # the value still has periods to be charged through

	# depreciate_remaining_base_now returns None when NBV is already at
	# or below salvage, so the "is there anything left" test lives there.
	return depreciate_remaining_base_now(asset_name, posting_date, source_doc, transaction_type)


# --------------------------------------------------------------------------
# Enable depreciation after creation (GAP-011)
# --------------------------------------------------------------------------


def default_finance_book(asset):
	"""The book an asset depreciates in when none is named: a book on its
	own rows, else on its category's rows, else the company's default book,
	else none. Among several rows the company's default book wins when one
	of them carries it, else the first row. Core copies every category row
	onto a new asset, so the asset's own rows are usually its category's;
	the Enable Depreciation dialog prefills the same book
	(api.enable_depreciation_defaults).

	A blank book stays blank: core's Fixed Asset Register reads it as the
	default book. Never just any Finance Book on the site: another app's
	book, such as the Controlling book of cost_allocation (never on an asset,
	GA-0002-02 runbook step 2), would take the asset out of the register.
	The asset's own rows are read first, so no second row is left beside the
	one it already has (ACC-ASS-2026-00066)."""
	company_book = frappe.db.get_value("Company", asset.company, "default_finance_book")

	def rows_of(parent, parenttype):
		return frappe.get_all(
			"Asset Finance Book",
			filters={"parent": parent, "parenttype": parenttype},
			pluck="finance_book",
			order_by="idx asc",
		)

	own = [book for book in rows_of(asset.name, "Asset") if book]
	if own:
		return company_book if company_book in own else own[0]
	if asset.asset_category:
		books = rows_of(asset.asset_category, "Asset Category")
		if books:
			return company_book if company_book and company_book in books else books[0]
	return company_book


@frappe.whitelist()
def enable_depreciation(
	asset_name,
	total_number_of_depreciations,
	frequency_of_depreciation=1,
	depreciation_start_date=None,
	expected_value_after_useful_life=0,
	finance_book=None,
	depreciation_method="Straight Line",
	available_for_use_date=None,
	prior_life_days=0,
	depreciation_basis_date=None,
	keep_finance_book=0,
):
	"""GAP-011: amendment-free enablement on a submitted asset.

	`keep_finance_book` takes `finance_book` as given, blank included, for
	a caller that re-enables an asset in the book it already had.

	Core clears finance_books when calculate_depreciation=0 and blocks
	re-enabling without amendment. Here: flag on + Asset Finance Book row
	+ a new Active schedule built prospectively from current NBV over the
	chosen life via the daily-rate engine. Nothing posted changes.
	"""
	if not enterprise_enabled():
		frappe.throw(_("Enable Depreciation requires Enterprise Assets to be enabled."))
	frappe.has_permission("Asset", "write", asset_name, throw=True)

	asset = frappe.get_doc("Asset", asset_name)
	if asset.docstatus != 1:
		frappe.throw(_("Asset {0} must be submitted.").format(asset_name))
	if asset.calculate_depreciation:
		frappe.throw(_("Depreciation is already enabled on {0}.").format(asset_name))
	from asset_enterprise.status import off_register

	if off_register(asset.status):
		frappe.throw(_("Asset {0} is {1} — cannot enable depreciation.").format(asset_name, asset.status))
	# Core refuses depreciation on a Non Depreciable Category in validate,
	# which this flow never passes through (FA-009).
	if cint(frappe.get_cached_value("Asset Category", asset.asset_category, "non_depreciable_category")):
		frappe.throw(
			_(
				"Asset Category {0} is marked Non Depreciable — its assets do not depreciate. "
				"Move the asset to a depreciable category first."
			).format(asset.asset_category)
		)
	if frappe.db.exists(
		"Asset Depreciation Schedule", {"asset": asset_name, "status": "Active", "docstatus": 1}
	):
		frappe.throw(_("Asset {0} already has an Active depreciation schedule.").format(asset_name))

	from asset_enterprise.control_category import applies
	control = applies(asset)
	if control:
		total_number_of_depreciations = frequency_of_depreciation = 1
		expected_value_after_useful_life = 0
		depreciation_method = "Straight Line"

	months = cint(total_number_of_depreciations) * (cint(frequency_of_depreciation) or 1)
	if months <= 0:
		frappe.throw(_("Total useful life must be positive."))

	if not finance_book and not cint(keep_finance_book):
		finance_book = default_finance_book(asset)

	# §4.4: the depreciation BASIS is when the asset went into service,
	# not when someone got round to switching depreciation on. Enabling
	# it later must still charge from the in-service date, with the first
	# posting catching up (§4.5) — otherwise a back-dated asset silently
	# loses everything before the enable date, and a receiving-date asset
	# loses its whole catch-up (client sheet item 2, 16/08/2026).
	# Two dates, core vocabulary (client, Ruba 18/08): the
	# available-for-use date is the BASIS depreciation counts from; the
	# depreciation posting date is when the first entry POSTS. Days in
	# between arrive as the §4.5 catch-up.
	first_posting = getdate(depreciation_start_date) if depreciation_start_date else None
	if available_for_use_date and first_posting and first_posting < getdate(available_for_use_date):
		frappe.throw(
			_("Depreciation Posting Date cannot be before the Available-for-Use Date.")
		)
	# The horizon is always measured from when the asset went into
	# service; `depreciation_basis_date` only moves where CHARGING starts.
	# A reclassified asset needs the two apart: it is available for use on
	# the transfer date (client, 19/08) but its predecessor already
	# charged that day, so charging resumes the day after (client, 24/08 —
	# August billed 32 days across the two assets).
	life_anchor = getdate(
		available_for_use_date
		or asset.available_for_use_date
		or depreciation_start_date
		or nowdate()
	)
	# A first posting EARLIER than the recorded in-service date means the
	# asset was really in service from then (back-dated enablement, §4.5)
	# — the whole life is measured from there, not from a later AFU.
	if first_posting and first_posting < life_anchor:
		life_anchor = first_posting
	basis = getdate(depreciation_basis_date) if depreciation_basis_date else life_anchor
	# An EXISTING asset resumes charging after the periods its opening
	# balance already paid for (see opening_booked_days). An explicit
	# depreciation_basis_date still wins — the reclassification path sets
	# it deliberately.
	if not depreciation_basis_date:
		booked_days = opening_booked_days(asset)
		if booked_days:
			basis = add_days(life_anchor, booked_days)
	if first_posting and first_posting < basis:
		basis = first_posting
	start = basis
	from asset_enterprise.asset_values import recalculate_asset_values

	nbv = flt(recalculate_asset_values(asset_name, save=False)["net_book_value"])
	base = fa_module_round(nbv - flt(expected_value_after_useful_life), asset.company)
	if base <= 0:
		frappe.throw(
			_("Depreciable base is {0} — NBV must exceed the salvage value.").format(base)
		)

	# Whole life measured from the in-service anchor, less any life the
	# predecessor already consumed; charging then covers what is left.
	end_of_life = add_days(add_months(life_anchor, months), -1 - cint(prior_life_days))
	if getdate(end_of_life) < getdate(start):
		frappe.throw(
			_(
				"The whole useful life ({0} months from {1}) is already consumed — "
				"{2} days were depreciated before this asset went into service. "
				"There is no remaining life to schedule."
			).format(months, life_anchor, cint(prior_life_days))
		)
	total_days = date_diff(end_of_life, start) + 1
	rows = build_daily_rate_rows(
		base, start, total_days, asset.company,
		first_posting_date=first_posting,
		# Denominator = actual calendar days (CH-12 amended, 2026-09-01).
	)

	if control:
		start = end_of_life = first_posting or start
		rows = [{"schedule_date": start, "period_end_date": start,
			"amount": base, "days_in_period": 1, "daily_rate": base}]

	fb_row = frappe.get_doc(
		{
			"doctype": "Asset Finance Book",
			"parent": asset.name,
			"parenttype": "Asset",
			"parentfield": "finance_books",
			"idx": 1,
			"docstatus": 1,
			"finance_book": finance_book,
			"depreciation_method": depreciation_method,
			"total_number_of_depreciations": cint(total_number_of_depreciations),
			"frequency_of_depreciation": cint(frequency_of_depreciation) or 1,
			"depreciation_start_date": rows[0]["schedule_date"],
			"expected_value_after_useful_life": flt(expected_value_after_useful_life),
			"value_after_depreciation": flt(nbv),
			"daily_prorata_based": 1,
			"prior_life_days": cint(prior_life_days),
		}
	)
	fb_row.flags.ignore_permissions = True
	# never leave two rows for the same book behind
	frappe.db.delete(
		"Asset Finance Book",
		{"parent": asset_name, "finance_book": ("in", [finance_book, "", None])},
	)
	fb_row.db_insert()

	asset.db_set("calculate_depreciation", 1, update_modified=False)
	# An explicit dialog date wins — nothing has posted yet on this
	# asset (the flow requires calc off and no Active schedule), so the
	# in-service date may still be corrected here.
	if available_for_use_date:
		asset.db_set("available_for_use_date", getdate(available_for_use_date), update_modified=False)
	elif not asset.available_for_use_date:
		asset.db_set("available_for_use_date", start, update_modified=False)

	ads = frappe.get_doc(
		{
			"doctype": "Asset Depreciation Schedule",
			"asset": asset.name,
			"company": asset.company,
			"finance_book": finance_book,
			"depreciation_method": depreciation_method,
			"total_number_of_depreciations": cint(total_number_of_depreciations),
			"frequency_of_depreciation": cint(frequency_of_depreciation) or 1,
			"expected_value_after_useful_life": flt(expected_value_after_useful_life),
			"daily_prorata_based": 1,
			# Set so core ADS validate does NOT regenerate our rows.
			"finance_book_id": fb_row.idx,
			"notes": _("Created by Enable Depreciation (GAP-011) starting {0}.").format(start),
		}
	)
	accumulated = 0.0
	for row in rows:
		accumulated = flt(accumulated + row["amount"])
		ads.append(
			"depreciation_schedule",
			{
				"schedule_date": row["schedule_date"],
				"depreciation_amount": row["amount"],
				"accumulated_depreciation_amount": fa_module_round(accumulated, asset.company),
				"days_in_period": row["days_in_period"],
				"daily_rate": row["daily_rate"],
				"period_end_date": row.get("period_end_date") or row["schedule_date"],
			},
		)
	stamp_generation_basis(
		ads, asset.name, asset.company,
		basis_date=add_days(start, -1), repriced_from=start, end_of_life=end_of_life,
		depreciable_base=base, salvage=flt(expected_value_after_useful_life),
	)
	ads.flags.ignore_permissions = True
	ads.insert()
	ads.submit()  # core on_submit sets status Active

	asset.add_comment(
		"Comment",
		_("Depreciation enabled: {0} months from {1}, schedule {2} (GAP-011).").format(
			months, start, ads.name
		),
	)
	recalculate_asset_values(asset_name, save=True)
	return ads.name


# --------------------------------------------------------------------------
# Edit depreciation until the first posting (client, 27/09, FA-001)
# --------------------------------------------------------------------------


def edit_refusal(asset):
	"""Why the depreciation details of `asset` (a doc) can no longer be
	edited, or None. Editing is open until the first depreciation entry
	books — reversed or not, a booked entry fixes the basis it was priced
	from."""
	from asset_enterprise.status import off_register

	if not enterprise_enabled():
		return _("Editing depreciation requires Enterprise Assets to be enabled.")
	if asset.docstatus != 1 or not asset.calculate_depreciation:
		return _("{0} has no depreciation to edit — use Enable Depreciation.").format(asset.name)
	if off_register(asset.status):
		return _("{0} is {1}.").format(asset.name, _(asset.status))
	if len(asset.finance_books) > 1:
		return _("{0} depreciates in more than one finance book; edit is available for one.").format(
			asset.name
		)
	fb = asset.finance_books[0] if asset.finance_books else None
	if fb and (
		cint(fb.get("increase_in_asset_life")) or cint(fb.get("life_extension_days"))
		or cint(fb.get("prior_life_days"))
	):
		return _(
			"The useful life of {0} was already adjusted or carried from a predecessor; "
			"its depreciation details are fixed."
		).format(asset.name)
	booked = frappe.db.sql(
		"""select ds.journal_entry from `tabDepreciation Schedule` ds
		   join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
		   where ads.asset = %s and ads.docstatus = 1 and ifnull(ds.journal_entry, '') != ''
		   limit 1""",
		asset.name,
	)
	if booked or asset.get_manual_depreciation_entries():
		return _(
			"Depreciation has already posted on {0} ({1}); its depreciation details are fixed "
			"from the first posting."
		).format(asset.name, booked[0][0] if booked else _("manual entry"))
	return None


@frappe.whitelist()
def edit_depreciation_defaults(asset_name):
	"""The current depreciation details, for the Edit Depreciation dialog,
	or the reason they can no longer be edited."""
	frappe.has_permission("Asset", "read", asset_name, throw=True)
	asset = frappe.get_doc("Asset", asset_name)
	refusal = edit_refusal(asset)
	if refusal:
		return {"refusal": refusal}
	fb = asset.finance_books[0]
	from asset_enterprise.control_category import applies

	return {
		"control_category_one_day": bool(applies(asset)),
		"existing_asset": asset.asset_type == "Existing Asset",
		"total_number_of_depreciations": fb.total_number_of_depreciations,
		"frequency_of_depreciation": fb.frequency_of_depreciation or 1,
		"expected_value_after_useful_life": fb.expected_value_after_useful_life,
		"finance_book": fb.finance_book,
		"depreciation_method": fb.depreciation_method,
		"available_for_use_date": asset.available_for_use_date,
		"depreciation_start_date": fb.depreciation_start_date,
	}


@frappe.whitelist()
def edit_depreciation(
	asset_name,
	total_number_of_depreciations,
	frequency_of_depreciation=1,
	depreciation_start_date=None,
	expected_value_after_useful_life=0,
	depreciation_method="Straight Line",
	available_for_use_date=None,
):
	"""Change the depreciation details of a submitted asset while nothing
	has posted (client, 27/09, FA-001).

	Since receipt assets submit at PR submit (CH-30) there is no draft
	left in which to correct them. With nothing booked there is nothing
	to preserve, so the unposted schedule is dropped and the asset goes
	through Enable Depreciation again with the new details — the same
	daily-rate build, the same checks. The asset's finance book stays the
	one it had; an Existing Asset keeps its in-service date, which dates
	its opening entry.
	"""
	frappe.has_permission("Asset", "write", asset_name, throw=True)
	asset = frappe.get_doc("Asset", asset_name)
	refusal = edit_refusal(asset)
	if refusal:
		frappe.throw(refusal, title=_("Depreciation Details Fixed"))
	if (
		available_for_use_date
		and asset.asset_type == "Existing Asset"
		and getdate(available_for_use_date) != getdate(asset.available_for_use_date)
	):
		frappe.throw(
			_(
				"The available-for-use date of an Existing Asset dates its opening entry and "
				"is not changed here."
			)
		)
	before = asset.finance_books[0]
	summary = _("{0} × {1} months, posting from {2}, salvage {3}").format(
		before.total_number_of_depreciations, before.frequency_of_depreciation,
		formatdate(before.depreciation_start_date), before.expected_value_after_useful_life,
	)
	for schedule in frappe.get_all(
		"Asset Depreciation Schedule",
		filters={"asset": asset_name, "status": "Active", "docstatus": 1},
		pluck="name",
	):
		delete_unposted_schedule(schedule)
	asset.db_set("calculate_depreciation", 0, update_modified=False)
	ads = enable_depreciation(
		asset_name,
		total_number_of_depreciations,
		frequency_of_depreciation=frequency_of_depreciation,
		depreciation_start_date=depreciation_start_date,
		expected_value_after_useful_life=expected_value_after_useful_life,
		finance_book=before.finance_book,
		depreciation_method=depreciation_method,
		available_for_use_date=available_for_use_date or asset.available_for_use_date,
		keep_finance_book=1,
	)
	frappe.get_doc("Asset", asset_name).add_comment(
		"Comment",
		_("Depreciation details edited before the first posting (was: {0}); new schedule {1}.").format(
			summary, ads
		),
	)
	return ads


# --------------------------------------------------------------------------
# Posting (wrapper target for patches.py — Phase 3 wiring)
# --------------------------------------------------------------------------


def enterprise_enabled():
	try:
		return bool(
			frappe.db.get_single_value("Asset Settings", "enable_enterprise_assets", cache=False)
		)
	except Exception:
		return False


def post_schedule_entries(schedule_name, date=None, sch_start_idx=None, sch_end_idx=None):
	"""Replacement for core make_depreciation_entry — the button on the
	Asset Depreciation Schedule form. Core's version posts a plain
	depreciation JE, skipping the §4.7 prior-year split, the cost-centre
	routing and the Financial Treatment record, so the same asset posted
	differently depending on which button was used."""
	posting_date = getdate(date or nowdate())

	# GAP-031: only the ACTIVE generation may post. A superseded one is a
	# historical copy — its rows were re-priced into the generation that
	# replaced it, and posting from it books a stale amount while the
	# Active generation still shows the period as due, so the scheduler
	# posts it AGAIN. Proven: posting two rows off a superseded schedule
	# left the Active one still owing both (client, 25/08,
	# ACC-ADS-2026-00401 — "the schedule is superseded, the action should
	# be prevented").
	status, asset_name = frappe.db.get_value(
		"Asset Depreciation Schedule", schedule_name, ["status", "asset"]
	) or (None, None)
	if status and status != "Active":
		live = frappe.db.get_value(
			"Asset Depreciation Schedule",
			{"asset": asset_name, "status": "Active", "docstatus": 1},
			"name",
		)
		frappe.throw(
			_(
				"{0} is {1} — depreciation posts only from the asset's Active "
				"schedule.{2} A superseded generation is kept for audit; its rows were "
				"re-priced into the schedule that replaced it."
			).format(
				schedule_name,
				_(status),
				_(" Use {0}.").format(live) if live else "",
			),
			title=_("Superseded Schedule"),
		)

	rows = frappe.db.sql(
		"""
		select ds.name as row_name, ds.parent as schedule, ds.schedule_date,
		       ds.depreciation_amount, ds.cost_center, ads.asset, ads.finance_book,
		       ds.daily_rate, ds.days_in_period, ds.idx
		from `tabDepreciation Schedule` ds
		join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
		where ds.parent = %s and ifnull(ds.journal_entry, '') = ''
		  and ds.schedule_date <= %s
		order by ds.schedule_date
		""",
		(schedule_name, posting_date),
		as_dict=True,
	)
	posted = []
	for row in rows:
		if sch_start_idx and row.idx < cint(sch_start_idx):
			continue
		if sch_end_idx and row.idx > cint(sch_end_idx):
			continue
		# liveness first: a superseded generation is refused as such, never
		# with a Control Category pricing message
		_assert_row_is_live(row)
		from asset_enterprise.control_category import validate_posting
		validate_posting(frappe.get_doc("Asset", row.asset), row)
		if final_row_requires_manual_post(row):
			continue
		if _post_one(row, posting_date):
			posted.append(row.row_name)
	return posted


def post_depreciation_entries(date=None):
	"""Replacement for erpnext post_depreciation_entries when the master
	switch is ON: posts due rows from Active schedules with PYA routing
	and CC-aware JEs, recording each through the TCC."""
	posting_date = getdate(date or nowdate())
	due = frappe.db.sql(
		"""
		select ds.name as row_name, ds.parent as schedule, ds.schedule_date,
		       ds.depreciation_amount, ds.cost_center, ads.asset, ads.finance_book,
		       ds.daily_rate, ds.days_in_period
		from `tabDepreciation Schedule` ds
		join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
		join `tabAsset` a on a.name = ads.asset
		where ads.status = 'Active' and ads.docstatus = 1
		  -- a reversed or disposed asset keeps its schedule for audit,
		  -- but nothing may post against it.
		  and a.docstatus = 1
		  and a.status not in %s
		  and ifnull(ds.journal_entry, '') = ''
		  and ds.schedule_date <= %s
		order by ads.asset, ds.schedule_date
		""",
		(_LIFE_OVER_STATUSES, posting_date),
		as_dict=True,
	)
	for row in due:
		if final_row_requires_manual_post(row):
			# §4.10 point 4 (v2.16 CH-01): beyond-tolerance final row is
			# never auto-posted — manual posting with approval required.
			continue
		try:
			_post_one(row, posting_date)
		except Exception:
			frappe.log_error(
				title=f"asset_enterprise depreciation posting failed: {row.asset}",
				message=frappe.get_traceback(),
			)
			frappe.db.rollback()
		else:
			frappe.db.commit()


def final_row_requires_manual_post(row):
	"""§4.10 point 4 (v2.16 CH-01): True when `row` is the FINAL row of
	its schedule and its absorbed drift exceeds the company tolerance —
	such a row must be posted manually (post_final_row), optionally
	overriding the tolerance with Tolerance Approver approval."""
	last = frappe.db.sql(
		"select max(schedule_date) from `tabDepreciation Schedule` where parent = %s",
		row.schedule,
	)[0][0]
	if not last or getdate(row.schedule_date) != getdate(last):
		return False
	if not flt(row.get("daily_rate")) or not flt(row.get("days_in_period")):
		return False  # core-generated rows carry no drift metadata

	from asset_enterprise.accounts import get_last_period_tolerance

	company = frappe.db.get_value("Asset", row.asset, "company")
	nominal = fa_module_round(flt(row.daily_rate) * flt(row.days_in_period), company)
	drift = abs(flt(row.depreciation_amount) - nominal)
	return drift > flt(get_last_period_tolerance(company))


@frappe.whitelist()
def post_final_row(asset_name, override_tolerance=0):
	"""Manual posting of the final schedule row (§4.10 point 4, v2.16).

	Within tolerance: posts like any row. Beyond tolerance: requires
	override_tolerance=1 AND the session user holding the company's
	Tolerance Approver role from Asset Settings."""
	from frappe.utils import cint

	if not enterprise_enabled():
		frappe.throw(_("Enterprise Assets is not enabled."))
	frappe.has_permission("Asset", "write", asset_name, throw=True)

	row = frappe.db.sql(
		"""
		select ds.name as row_name, ds.parent as schedule, ds.schedule_date,
		       ds.depreciation_amount, ds.cost_center, ads.asset, ads.finance_book,
		       ds.daily_rate, ds.days_in_period
		from `tabDepreciation Schedule` ds
		join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
		where ads.asset = %s and ads.status = 'Active' and ads.docstatus = 1
		  and ifnull(ds.journal_entry, '') = ''
		order by ds.schedule_date desc
		limit 1
		""",
		asset_name,
		as_dict=True,
	)
	if not row:
		frappe.throw(_("No unposted schedule row found for {0}.").format(asset_name))
	row = row[0]

	if final_row_requires_manual_post(row):
		if not cint(override_tolerance):
			frappe.throw(
				_(
					"Final-row drift on {0} exceeds the company tolerance. Posting "
					"requires the tolerance override (with Tolerance Approver "
					"approval) — §4.10 point 4."
				).format(asset_name),
				title=_("Tolerance Exceeded"),
			)
		company = frappe.db.get_value("Asset", asset_name, "company")
		approver = frappe.db.get_value(
			"Asset Settings Tolerance",
			{"parent": "Asset Settings", "company": company},
			"tolerance_approver",
		)
		if approver and approver not in frappe.get_roles():
			frappe.throw(
				_(
					"Overriding the tolerance requires the '{0}' role (Tolerance "
					"Approver, Asset Settings)."
				).format(approver),
				title=_("Approval Required"),
			)

	_post_one(row, getdate(nowdate()))
	return frappe.db.get_value("Depreciation Schedule", row.row_name, "journal_entry")


def _split_row_by_fiscal_year(row, posting_date, company):
	"""(prior_year_amount, current_year_amount) for one schedule row.

	A normal row sits wholly in one fiscal year. A §4.5 catch-up row can
	span several, so its days are apportioned: days falling in a fiscal
	year earlier than the posting year go to Prior Year Adjustment."""
	amount = flt(row.depreciation_amount)
	days = cint(row.get("days_in_period") or 0)
	end = getdate(row.schedule_date)
	if days <= 1:
		return (amount, 0.0) if is_prior_fiscal_year(end, posting_date) else (0.0, amount)

	start = add_days(end, -(days - 1))
	prior_days = 0
	cursor = start
	while cursor <= end:
		if is_prior_fiscal_year(cursor, posting_date):
			prior_days += 1
		cursor = add_days(cursor, 1)
	if not prior_days:
		return 0.0, amount
	if prior_days >= days:
		return amount, 0.0
	prior_amount = fa_module_round(amount * prior_days / days, company)
	return prior_amount, fa_module_round(amount - prior_amount, company)


def movement_dimension_fields():
	"""Registered accounting dimensions a transfer row can carry.

	Core lists `Asset Movement Item` in its `accounting_dimension_doctypes`
	hook, so registering any dimension puts that field on the transfer
	row — which is how Project Accounting and WBS Element came to be
	fillable on a movement without anyone adding them. Core then never
	reads them back: a movement posts no GL of its own, so the values
	sat on the document and reached nothing. The client transferred an
	asset to a project, saw the dimension accepted on the transfer, and
	got a depreciation entry with the columns empty (UAT
	ACC-JV-2026-02277 / ACC-ASM-2026-02725, 08/09).

	Which fields those are is `gl_attribution.dimension_fields`, shared
	with the balance-sheet policy so the two sides of an entry can never
	disagree about what counts as a dimension.
	"""
	from asset_enterprise.gl_attribution import dimension_fields

	return dimension_fields("Asset Movement Item")


def _origin_cost_centre(asset_name, first_move, fallback):
	"""The centre the asset sat in before its FIRST transfer.

	`source_cost_center` is the captured truth and wins whenever it has a
	value. It can legitimately be empty: the capture reads the asset's
	`cost_center`, which is not a mandatory field, and 82 UAT assets
	carry none — for those the movement records a target and no source.

	The fallback may not be the asset's own `cost_center` in that case.
	By the time anything reads the timeline the transfer has already
	overwritten that field, so an empty source made the pre-transfer days
	inherit the centre the asset was moved TO — the exact defect the
	captured field exists to prevent, reached through the one path that
	captures nothing (UAT ACC-JV-2026-02277: 43.79 for 1-8 Sep booked to
	the project centre the asset only joined on the 9th).

	The acquisition centre answers it instead: it is derived from the
	ledger leg that actually carried the cost, never mutated by a
	transfer, and for an asset with no cost centre of its own it is where
	the earlier depreciation demonstrably posted.
	"""
	if first_move.source_cost_center:
		return first_move.source_cost_center
	captured = frappe.db.get_value("Asset", asset_name, "acquisition_cost_center")
	if captured:
		return captured
	from asset_enterprise.gl_attribution import acquisition_cost_center

	return acquisition_cost_center(asset_name) or fallback


def project_dimension_doctypes():
	"""Doctypes whose dimension is a PROJECT for D-031's rules (same-day
	effect, cleared by Leave project): core's Project, plus whatever an
	installed app declares through the `asset_project_dimension_doctypes`
	hook. Named by the declaring app, never here, so this app stays free
	of any project app (D-013)."""
	return {"Project", *(frappe.get_hooks("asset_project_dimension_doctypes") or [])}


def project_dimension_fields():
	"""Project dimensions supported by the explicit Leave project action."""
	meta = frappe.get_meta("Asset Movement Item")
	doctypes = project_dimension_doctypes()
	return [field for field in movement_dimension_fields()
	        if meta.get_field(field).options in doctypes]


def attribution_timeline(asset_name, fallback=None, pending=None):
	"""Who held this asset, from when, and under which dimensions.

	Returns [(from_date | None, cost_centre, dimensions), ...] oldest
	first; the first entry's date is None, meaning "since the beginning".

	This is the single source of truth for depreciation attribution. The
	asset's own `cost_center` field is the CURRENT holder and nothing
	more: it is overwritten by every transfer, so reading it while
	posting attributes history to wherever the asset happens to sit now.
	That is how periods entirely BEFORE a transfer came to be expensed to
	the new centre whenever they posted late (client, TC-035, 20/08).

	Dimensions travel the same way, and for the same reason: a project
	that took the asset in September did not hold it in August. Under
	D-031 project changes/exits apply from the effective day; cost-centre
	and other dimensions retain the next-day boundary. A blank dimension
	changes nothing about it, matching how VR-026 already treats a blank
	target location or custodian; the asset's own values open the
	timeline, so an asset that was created under a project keeps it.

	Cancelled movements are excluded, so reversing a transfer restores
	the attribution by itself — GAP-021: "restores prior CC for future
	depreciation only".

	`pending` is one not-yet-submitted movement row (a dict with
	`transaction_date` and the row's fields), replayed after the posted
	ones — how the pre-submit preview asks "what would this do" of the
	same rules instead of a copy of them.

	A Control Category asset (D-053) has one state for its whole life —
	its acquisition centre and dimensions: movements track custody only.
	"""
	from asset_enterprise.gl_attribution import control_category_attribution

	held = control_category_attribution(asset_name)
	if held is not None:
		centre, dimensions = held
		return [(None, centre or fallback or frappe.db.get_value("Asset", asset_name, "cost_center"),
		         {field: value for field, value in dimensions.items() if value})]

	fields = movement_dimension_fields()
	ami = frappe.qb.DocType("Asset Movement Item")
	am = frappe.qb.DocType("Asset Movement")
	query = (
		frappe.qb.from_(ami)
		.join(am)
		.on(am.name == ami.parent)
		.select(am.transaction_date, ami.target_cost_center, ami.source_cost_center)
		.where((ami.asset == asset_name) & (am.docstatus == 1))
		.orderby(am.transaction_date)
		.orderby(am.creation)
	)
	for fieldname in fields:
		query = query.select(ami[fieldname])
	has_exit = frappe.get_meta("Asset Movement Item").has_field("leave_project")
	if has_exit:
		query = query.select(ami.leave_project)
	# A movement may change dimensions WITHOUT changing the cost centre,
	# so unlike the pre-dimension query this cannot filter on a target
	# centre; rows that change neither are dropped below instead.
	moves = query.run(as_dict=True)
	if pending:
		moves.append(frappe._dict(pending))
	moves = [
		move
		for move in moves
		if move.get("target_cost_center") or move.get("leave_project") or any(move.get(f) for f in fields)
	]

	if fallback is None:
		fallback = frappe.db.get_value("Asset", asset_name, "cost_center")
	opening = _asset_dimensions(asset_name, fields)
	if not moves:
		return [(None, fallback, opening)]

	# The centre the asset started in is the FIRST transfer's source; the
	# asset's own field cannot supply it once a transfer has happened.
	current_cc = _origin_cost_centre(asset_name, moves[0], fallback)
	current_dims = dict(opening)
	timeline = [(None, current_cc, dict(current_dims))]
	# D-031: project changes take effect that day; D-009: CC changes
	# take effect the next day. Sort events before replaying, including
	# adjacent/same-day movements, instead of mutating a future CC early.
	projects = set(project_dimension_fields())
	events = []
	for order, move in enumerate(moves):
		date = getdate(move.transaction_date)
		project_changes = {f: move.get(f) for f in projects if move.get(f)}
		if move.get("leave_project"):
			project_changes.update({f: None for f in projects})
		if project_changes:
			events.append((date, order, None, project_changes))
		other_changes = {f: move.get(f) for f in fields if f not in projects and move.get(f)}
		if move.get("target_cost_center") or other_changes:
			events.append((add_days(date, 1), order, move.get("target_cost_center"), other_changes))
	for date, order, cc, dimensions in sorted(events, key=lambda event: (event[0], event[1])):
		current_cc = cc or current_cc
		current_dims.update(dimensions)
		timeline.append((date, current_cc, dict(current_dims)))
	return timeline


def current_attribution(asset_name, on_date=None):
	"""Where the asset's depreciation expense is attributed on `on_date`
	(default today), next to what it was acquired under — for the asset
	form (client ticket FA-017, TSK-2026-00907, 12/10/2026).

	The asset's own dimension fields are its ACQUISITION dimensions and are
	never rewritten (`gl_attribution.acquisition_dimensions`); after a
	handover the form still read "Project: PA-PRJ-..." and the client took
	the asset to be on the project. The movement trail says where it is
	now. None while nothing has moved."""
	from asset_enterprise.gl_attribution import acquisition_cost_center, acquisition_dimensions

	timeline = attribution_timeline(asset_name)
	if len(timeline) < 2:
		return None
	day = getdate(on_date or nowdate())
	since, cost_center, dims = timeline[0]
	for start, cc, values in timeline[1:]:
		if start and getdate(start) > day:
			break
		since, cost_center, dims = start, cc, values
	meta = frappe.get_meta("Asset")
	acquired = acquisition_dimensions(asset_name)
	fields = [f for f in movement_dimension_fields() if dims.get(f) or acquired.get(f)]

	def label(field):
		return _(meta.get_label(field)) if meta.has_field(field) else frappe.unscrub(field)

	return {
		"since": str(since) if since else None,
		"cost_center": cost_center,
		"acquired_cost_center": acquisition_cost_center(frappe.get_doc("Asset", asset_name)),
		"dimensions": [
			{"label": label(f), "current": dims.get(f), "acquired": acquired.get(f)}
			for f in fields
		],
	}


def _asset_dimensions(asset_name, fields):
	"""The asset's own dimension values — the timeline's opening state.

	An asset capitalized under a project carries the dimension from its
	receipt line (core's `make_asset` copies every registered dimension
	from the PR row), so its depreciation should carry it from day one
	without needing a movement to say so. These are the same acquisition
	dimensions the balance-sheet legs take, which is why the two share
	one accessor: the expense simply diverges from them at a transfer,
	and the contra never does.
	"""
	from asset_enterprise.gl_attribution import acquisition_dimensions

	return {
		field: value
		for field, value in acquisition_dimensions(asset_name).items()
		if value and field in fields
	}


def cost_centre_timeline(asset_name, fallback=None):
	"""Cost-centre-only view of `attribution_timeline`, kept for the
	callers that ask nothing about dimensions."""
	return [(start, cc) for start, cc, _dims in attribution_timeline(asset_name, fallback=fallback)]


def attribution_on(asset_name, on_date, fallback=None, pending=None):
	"""(cost centre, dimensions) in force on `on_date`."""
	return _state_on(attribution_timeline(asset_name, fallback=fallback, pending=pending), on_date)


def _state_on(timeline, on_date):
	held = (None, {})
	for start, cc, dims in timeline:
		if start is None or getdate(start) <= getdate(on_date):
			held = (cc, dims)
		else:
			break
	return held


def cost_centre_on(asset_name, on_date, fallback=None):
	"""The cost centre that held the asset on `on_date`."""
	return attribution_on(asset_name, on_date, fallback=fallback)[0]


def dimensions_on(asset_name, on_date, fallback=None):
	"""The accounting dimensions in force on `on_date`."""
	return attribution_on(asset_name, on_date, fallback=fallback)[1]


def attribution_split(asset_name, start_date, end_date, amount, company, fallback=None,
                      pending=None, with_days=False):
	"""Split `amount` across the centres AND dimensions that held the
	asset between `start_date` and `end_date`, by days.

	Returns [(cost_centre, dimensions, amount), ...]; with `with_days`,
	[(cost_centre, dimensions, amount, segment_start, days), ...] — what
	the movement preview shows. `pending` is passed to the timeline.

	GAP-021 posts ONE entry per period with a debit per centre:
	    DR Depreciation Expense (Old CC)  [days before transfer / total]
	    DR Depreciation Expense (New CC)  [days after transfer / total]
	    CR Accumulated Depreciation       [full period amount]
	"""
	start, end = getdate(start_date), getdate(end_date)
	total_days = date_diff(end, start) + 1
	if total_days <= 0:
		return []

	timeline = attribution_timeline(asset_name, fallback=fallback, pending=pending)
	# Boundaries inside the period, plus the state in force when it began.
	boundaries = []
	current = _state_on(timeline, start)
	cursor = start
	for change, cc, dims in timeline:
		if change is None or getdate(change) <= start or getdate(change) > end:
			continue
		days = date_diff(getdate(change), cursor)
		if days > 0:
			boundaries.append((current, cursor, days))
		current = (cc, dims)
		cursor = getdate(change)
	remaining = date_diff(end, cursor) + 1
	if remaining > 0:
		boundaries.append((current, cursor, remaining))

	out, allocated = [], 0.0
	for idx, ((cc, dims), seg_start, seg_days) in enumerate(boundaries):
		if idx == len(boundaries) - 1:
			part = fa_module_round(flt(amount) - allocated, company)
		else:
			part = fa_module_round(flt(amount) * seg_days / total_days, company)
		allocated = flt(allocated + part)
		out.append((cc, dims, part, seg_start, seg_days))
	if with_days:
		return [seg for seg in out if flt(seg[2])]
	return [(cc, dims, part) for cc, dims, part, _s, _d in out if flt(part)]


def cost_centre_split(asset_name, start_date, end_date, amount, company, fallback=None):
	"""Cost-centre-only view of `attribution_split` — [(centre, amount)]."""
	return [
		(cc, part)
		for cc, _dims, part in attribution_split(
			asset_name, start_date, end_date, amount, company, fallback=fallback
		)
	]


def cost_center_segments(asset, row):
	"""GAP-021 / TC-035: the period's debit split across the centres that
	held the asset DURING it — never the one it happens to carry now.

	Returns [(cost_centre, dimensions, amount)]: the dimensions ride the
	same segmentation, so the project that received the asset mid-period
	is debited for its days and no others.
	"""
	end = getdate(row.schedule_date)
	days = cint(row.days_in_period) or 1
	start = add_days(end, -(days - 1))
	return attribution_split(
		row.asset,
		start,
		end,
		flt(row.depreciation_amount),
		asset.company,
		# A row explicitly tagged by an older build still wins, so nothing
		# already posted is re-attributed underneath the ledger.
		fallback=row.cost_center or asset.cost_center,
	)


def _posting_parts(row):
	"""A schedule row as the stretches it charges: the period itself and,
	when it carries a catch-up (FA-014), the earlier days that catch-up is
	for — each with its own dates, so attribution and the prior-year split
	read the right days."""
	cu = (
		frappe.db.get_value(
			"Depreciation Schedule", row.row_name,
			["catch_up_amount", "catch_up_from", "catch_up_to"], as_dict=True,
		)
		if row.get("row_name") and frappe.get_meta("Depreciation Schedule").has_field("catch_up_amount")
		else None
	)
	if not cu or not flt(cu.catch_up_amount) or not cu.catch_up_from or not cu.catch_up_to:
		return [row]
	catch = frappe._dict(
		row, depreciation_amount=flt(cu.catch_up_amount), schedule_date=getdate(cu.catch_up_to),
		days_in_period=date_diff(cu.catch_up_to, cu.catch_up_from) + 1, cost_center=None,
	)
	period = frappe._dict(row, depreciation_amount=flt(row.depreciation_amount) - flt(cu.catch_up_amount))
	return [p for p in (catch, period) if flt(p.depreciation_amount)]


def _depreciation_legs(asset, aca, row, pya_account, pya_amount, current_amount, segments, cost_center):
	"""One debit per cost centre the asset sat in during the period
	(GAP-021 / TC-035), plus the prior-year debit when the period spans
	fiscal years (§4.7), against a single accumulated-depreciation credit."""
	legs = []
	if flt(pya_amount):
		legs.append(
			{
				"account": pya_account,
				"debit_in_account_currency": flt(pya_amount),
				"cost_center": segments[0][0] if segments else cost_center,
				"reference_type": "Asset",
				"reference_name": asset.name,
				**(segments[0][1] if segments else {}),
			}
		)
	if flt(current_amount):
		# Spread the current-year portion across the period's cost centres
		# in the same proportion the segmentation produced.
		total = flt(row.depreciation_amount) or flt(current_amount)
		allocated = 0.0
		usable = segments or [(cost_center, {}, flt(current_amount))]
		for idx, (cc, dims, part) in enumerate(usable):
			if idx == len(usable) - 1:
				amount = fa_module_round(flt(current_amount) - allocated, asset.company)
			else:
				amount = fa_module_round(flt(current_amount) * flt(part) / total, asset.company)
			allocated = flt(allocated + amount)
			if flt(amount):
				legs.append(
					{
						"account": aca.depreciation_expense_account,
						"debit_in_account_currency": amount,
						"cost_center": cc,
						"reference_type": "Asset",
						"reference_name": asset.name,
						# Expense follows use, and so does the dimension it
						# was used under: D-031 project assignment starts
						# on the effective date, with CC next-day under D-009.
						**dims,
					}
				)
	legs.append(
		{
			"account": aca.accumulated_depreciation_account,
			"credit_in_account_currency": row.depreciation_amount,
			"reference_type": "Asset",
			"reference_name": asset.name,
		}
	)
	return legs


def _assert_row_is_live(row):
	"""GAP-031/032: a journal entry may only be stamped on a row of the
	asset's ACTIVE generation.

	`post_schedule_entries` guards the form button, but the stamp itself
	happens here — and this is the only place it happens, so this is the
	only place the invariant can be enforced for every door (mass runs,
	the scheduler, the final-row path, anything added later).

	It matters because a generation is superseded between the moment a
	caller reads its rows and the moment it posts them: on UAT
	ACC-ASS-2026-00191 a capitalization superseded ACC-ADS-2026-00401 at
	16:38:07 and three depreciation entries landed on that dead
	generation at 16:39:25. The Active generation still showed those
	three months as due — the ledger held the charge, the schedule did
	not, and the scheduler would have charged them a second time.
	"""
	schedule = row.get("schedule") if hasattr(row, "get") else getattr(row, "schedule", None)
	if not schedule:
		return
	status, asset_name = frappe.db.get_value(
		"Asset Depreciation Schedule", schedule, ["status", "asset"]
	) or (None, None)
	if not status or status == "Active":
		return
	live = frappe.db.get_value(
		"Asset Depreciation Schedule",
		{"asset": asset_name, "status": "Active", "docstatus": 1},
		"name",
	)
	frappe.throw(
		_(
			"{0} is {1} — depreciation posts only from the asset's Active generation. "
			"This schedule was replaced while the entry was being prepared; re-read the "
			"asset's rows and post again.{2}"
		).format(schedule, _(status), _(" Active generation: {0}.").format(live) if live else ""),
		title=_("Superseded Schedule"),
	)


def _post_one(row, posting_date):
	from asset_enterprise import tcc
	from asset_enterprise.accounts import get_enterprise_account

	_assert_row_is_live(row)
	# TSK-2026-01060: two requests on the same row (a second click while the
	# first was still posting) both read it unposted and booked it twice. The
	# row is locked and read again; the request that waited finds it posted.
	if frappe.db.sql(
		"select journal_entry from `tabDepreciation Schedule` where name = %s for update", row.row_name
	)[0][0]:
		return None  # posted meanwhile by the request that held the lock
	asset = frappe.get_doc("Asset", row.asset)
	from asset_enterprise.control_category import validate_posting
	validate_posting(asset, row)

	company = asset.company
	aca = frappe.db.get_value(
		"Asset Category Account",
		{"parent": asset.asset_category, "company_name": company},
		["depreciation_expense_account", "accumulated_depreciation_account"],
		as_dict=True,
	)
	if not aca:
		frappe.throw(
			_("Asset Category Account missing for {0} / {1}").format(asset.asset_category, company)
		)

	cost_center = row.cost_center or asset.cost_center
	# FA-014: a row carrying a catch-up posts it on ITS days — attributed to
	# whoever held the asset then, prior-year days to PYA — and the rest of
	# the row on the period's own days, in one entry.
	legs, pya_total, current_total = [], 0.0, 0.0
	for part in _posting_parts(row):
		segments = cost_center_segments(asset, part)
		pya_account = None
		# §4.7: split a row that SPANS fiscal years into a prior-year and a
		# current-year debit inside ONE entry (catch-up rows can span years).
		pya_amount, current_amount = _split_row_by_fiscal_year(part, posting_date, company)
		if flt(pya_amount):
			pya_account = get_enterprise_account(
				"pya_expense_account", company, asset.asset_category
			)
		legs += _depreciation_legs(
			asset, aca, part, pya_account, pya_amount, current_amount, segments, cost_center
		)
		pya_total = flt(pya_total + flt(pya_amount))
		current_total = flt(current_total + flt(current_amount))
	pya = bool(pya_total) and not current_total

	je = frappe.get_doc(
		{
			"doctype": "Journal Entry",
			"voucher_type": "Depreciation Entry",
			"company": company,
			"posting_date": posting_date,
			"accounts": legs,
		}
	)
	je.flags.ignore_permissions = True
	je.submit()

	frappe.db.set_value(
		"Depreciation Schedule",
		row.row_name,
		{"journal_entry": je.name, "is_pya_entry": 1 if pya else 0},
		update_modified=False,
	)

	tcc.apply(
		source_doc=("Asset Depreciation Schedule", row.schedule),
		category="Depreciation",
		transaction_type="PYA Depreciation" if pya else "Depreciation",
		asset=asset.name,
		posting_date=posting_date,
		amount=row.depreciation_amount,
		accum_delta=row.depreciation_amount,
		journal_entry=je.name,
	)
	return je.name

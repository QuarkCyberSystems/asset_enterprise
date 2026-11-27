# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""Right-of-use assets (IFRS 16), raised for a lease through the
RIGHT_OF_USE handover (lease spec §11, v1.3 §8.6).

A lease owns its liability and the legs on its clearing account; this
module owns every asset leg. The lease pushes positions it holds on the
clearing account through `qcs_platform.handover.raise_documents`, inside
its own transaction, and this receiver raises, submits and consumes
exactly those lines on this module's existing posting paths:

    recognition      an opening-balance Asset (GAP-001) whose opening
                     entry credits the clearing account, depreciating
                     from the day after commencement to the end of the
                     right of use
    remeasurement    an Asset Value Adjustment of type Lease Remeasurement
                     against the clearing account; life fields when the
                     end moves; the reset of accumulated depreciation when
                     the lease restarts the asset on a fresh cost base
    scope_decrease   a Partial Scrap Transaction by percentage, disposed
                     to the clearing account
    termination      a Full Scrap Transaction, disposed to the clearing
                     account

`reverse_document` undoes one of them by this module's own route (the
asset reversal, the counter-AVA, the restore) and gives its lines back.
Nothing here knows what a lease is beyond the generic line it is handed.
"""

import frappe
from frappe import _
from frappe.utils import add_days, add_months, date_diff, flt, get_last_day, getdate

RECEIVER_TYPE = "RIGHT_OF_USE"
TYPE = "Lease Remeasurement"
SCRAPPING_TYPE = "Right-of-use Derecognition"
RAISED_BY_FIELD = "raised_by_document"
DISPOSAL_FLAG = "ae_right_of_use_disposal"


# ---------------------------------------------------------------- reads
def is_right_of_use_category(category):
	return bool(category and frappe.get_cached_value("Asset Category", category, "is_right_of_use"))


def is_right_of_use_asset(asset):
	return is_right_of_use_category(frappe.db.get_value("Asset", asset, "asset_category"))


def life_to(start, end):
	"""(months, days) so that AE's horizon from life - start + months + days
	- 1 day (`schedule_horizon_from_life`) - is `end`."""
	start, stop = getdate(start), add_days(getdate(end), 1)
	months = 0
	while getdate(add_months(start, months + 1)) <= stop:
		months += 1
	return months, date_diff(stop, add_months(start, months))


def _raising(reference):
	"""Only a push raises or reverses a right-of-use document."""
	from qcs_platform import handover

	context = handover.raising()
	return context and tuple(context[1:]) == tuple(reference)


def _dimensions(doc, line):
	from asset_enterprise.gl_attribution import dimension_fields

	allowed = set(dimension_fields(doc.doctype))
	for field, value in (line.context.get("dimensions") or {}).items():
		if field in allowed:
			doc.set(field, value)


def _take(doc, line):
	from qcs_platform import handover
	from qcs_platform.contracts import HandoverLine

	handover.consume(doc, [HandoverLine(RECEIVER_TYPE, line.key, flt(line.amount))])


# ---------------------------------------------------------------- recognition
def _raise_asset(company, line, posting_date, reference):
	ctx = line.context
	category = ctx.get("asset_category")
	if not is_right_of_use_category(category):
		frappe.throw(_("Asset Category {0} is not a right-of-use category; flag it Right-of-use Assets.").format(category),
			title=_("Not a Right-of-use Category"))
	if flt(line.amount) <= 0:
		frappe.throw(_("A right-of-use asset is recognised at a positive cost, not {0}.").format(line.amount))
	start = getdate(ctx.get("available_for_use_date") or add_days(posting_date, 1))
	months, days = life_to(start, ctx["depreciation_end"])
	asset = frappe.get_doc({
		"doctype": "Asset",
		"company": company,
		"item_code": ctx["item"],
		"asset_name": ctx.get("asset_name") or ctx["item"],
		"asset_category": category,
		"location": ctx["location"],
		"asset_type": "Existing Asset",
		"purchase_date": getdate(posting_date),
		"available_for_use_date": start,
		"purchase_amount": flt(line.amount),
		"net_purchase_amount": flt(line.amount),
		"opening_accumulated_depreciation": 0,
		"cost_center": line.cost_center,
		"calculate_depreciation": 1,
		RAISED_BY_FIELD: f"{reference[0]} {reference[1]}",
		"right_of_use_clearing_account": line.account,
		"finance_books": [{
			"depreciation_method": "Straight Line",
			"total_number_of_depreciations": months,
			"frequency_of_depreciation": 1,
			"depreciation_start_date": get_last_day(start),
			"daily_prorata_based": 1,
			"life_extension_days": days,
		}],
	})
	_dimensions(asset, line)
	asset.flags.ignore_permissions = True
	asset.flags.right_of_use_push = True
	asset.insert()
	_take(asset, line)
	asset.submit()
	return asset


# ---------------------------------------------------------------- remeasurement
def _raise_adjustment(company, line, posting_date, reference):
	from erpnext.assets.doctype.asset.asset import get_asset_value_after_depreciation

	from asset_enterprise.depreciation import active_schedule_horizon

	ctx = line.context
	asset = line.object_name
	current = flt(get_asset_value_after_depreciation(asset))
	ava = frappe.get_doc({
		"doctype": "Asset Value Adjustment",
		"company": company,
		"asset": asset,
		"date": getdate(posting_date),
		"transaction_type": TYPE,
		"difference_account": line.account,
		"cost_center": line.cost_center,
		"current_asset_value": current,
		"new_asset_value": flt(current + flt(line.amount), 2),
		"reset_accumulated_depreciation": 1 if ctx.get("fresh_cost_base") else 0,
		RAISED_BY_FIELD: f"{reference[0]} {reference[1]}",
	})
	new_end = ctx.get("depreciation_end")
	horizon = active_schedule_horizon(asset)
	if new_end and horizon and getdate(new_end) != getdate(horizon):
		months, days = _life_delta(getdate(horizon), getdate(new_end))
		ava.adjusted_life_months = months or None
		ava.adjusted_life_days = days or None
	_dimensions(ava, line)
	ava.flags.ignore_permissions = True
	ava.insert()
	_take(ava, line)
	ava.submit()
	return ava


def _life_delta(horizon, new_end):
	"""Months and days that move AE's horizon from `horizon` to `new_end`
	(`_apply_life_adjustment`: months calendar-wise, then days)."""
	months = (new_end.year - horizon.year) * 12 + (new_end.month - horizon.month)
	while getdate(add_months(horizon, months)) > new_end and months > -1200:
		months -= 1
	return months, date_diff(new_end, add_months(horizon, months))


def validate_remeasurement(ava):
	"""v1.3 §8.6 validate, points 1-7 (point 2 as the lease spec reads it:
	the difference account is the lease's balance-sheet clearing account)."""
	if ava.get("transaction_type") != TYPE:
		return
	asset = frappe.db.get_value("Asset", ava.asset, ["asset_category", "company"], as_dict=True) if ava.asset else None
	if not asset or not is_right_of_use_category(asset.asset_category):
		frappe.throw(_("A Lease Remeasurement adjusts a right-of-use asset; {0} is not in a right-of-use category.").format(
			ava.asset), title=_("Not a Right-of-use Asset"))
	if not ava.get(RAISED_BY_FIELD) and not ava.get("reversal_of_ava"):
		frappe.throw(_("A Lease Remeasurement is raised by its lease, never keyed by hand."), title=_("Raised by the Lease"))
	account = frappe.db.get_value("Account", ava.difference_account, ["report_type", "company"], as_dict=True) if ava.get(
		"difference_account") else None
	aca = frappe.db.get_value("Asset Category Account", {"parent": asset.asset_category, "company_name": asset.company},
		["fixed_asset_account", "accumulated_depreciation_account"], as_dict=True) or frappe._dict()
	if not account or account.report_type != "Balance Sheet" or ava.difference_account in (
			aca.fixed_asset_account, aca.accumulated_depreciation_account):
		frappe.throw(_("A Lease Remeasurement moves value against the lease's balance-sheet clearing account, not {0}.").format(
			ava.get("difference_account") or _("(none)")), title=_("Wrong Difference Account"))
	if ava.get("reversal_of_ava"):
		return
	from asset_enterprise.depreciation import last_posted_schedule_date

	last = last_posted_schedule_date(ava.asset)
	if last and getdate(last) > getdate(ava.date):
		frappe.throw(_("{0} has depreciation posted to {1}; a remeasurement on {2} would change posted history.").format(
			ava.asset, last, ava.date), title=_("Depreciation Posted After"))
	later = frappe.db.get_value("Financial Treatment", {"asset": ava.asset, "status": "Posted", "posting_date": (">", ava.date),
		"source_name": ("!=", ava.name or "")}, "name")
	if later:
		frappe.throw(_("{0} has a later financial treatment ({1}); remeasure on or after it.").format(ava.asset, later),
			title=_("Later Treatment"))
	ava.accumulated_depreciation_reset = accumulated_on(ava.asset, ava.date) if ava.get("reset_accumulated_depreciation") else 0
	if flt(ava.new_asset_value) < 0:
		frappe.throw(_("The reduction is larger than the carrying amount of {0}; the excess belongs to the lease's gain or loss "
			"(VR-032).").format(ava.asset), title=_("Reduction Beyond Carrying Amount"))
	if not flt(ava.new_asset_value) - flt(ava.current_asset_value) and not flt(ava.accumulated_depreciation_reset) and not (
			flt(ava.get("adjusted_life_months")) or flt(ava.get("adjusted_life_days"))):
		frappe.throw(_("The remeasurement changes nothing on {0}.").format(ava.asset))


def accumulated_on(asset, on):
	from asset_enterprise.asset_values import recalculate_asset_values

	return flt(recalculate_asset_values(asset, save=False).get("accumulated_depreciation_value"), 2)


def _reset_entry(ava, amount, remark):
	asset = frappe.get_doc("Asset", ava.asset)
	aca = frappe.db.get_value("Asset Category Account", {"parent": asset.asset_category, "company_name": asset.company},
		["fixed_asset_account", "accumulated_depreciation_account"], as_dict=True)
	debit, credit = (aca.accumulated_depreciation_account, aca.fixed_asset_account) if amount > 0 else (
		aca.fixed_asset_account, aca.accumulated_depreciation_account)
	rows = [{"account": debit, "debit_in_account_currency": abs(amount), "reference_type": "Asset", "reference_name": asset.name},
		{"account": credit, "credit_in_account_currency": abs(amount), "reference_type": "Asset", "reference_name": asset.name}]
	je = frappe.get_doc({"doctype": "Journal Entry", "voucher_type": "Journal Entry", "company": asset.company,
		"posting_date": ava.date, "user_remark": remark, "accounts": rows})
	je.flags.ignore_permissions = True
	je.submit()
	ava.db_set("reset_journal_entry", je.name, update_modified=False)
	return je.name


RESET_TYPE = "Lease Remeasurement — Fresh Cost Base"


def post_reset(ava):
	"""Submit of a Lease Remeasurement: the fresh cost base closes
	accumulated depreciation into cost (Dr Accumulated Depreciation / Cr
	Fixed Asset), NBV unchanged. The reset is its own treatment, carrying
	its own entry, so the value fold counts it once. Returns the amount."""
	from asset_enterprise import tcc

	amount = flt(ava.get("accumulated_depreciation_reset"))
	if amount <= 0:
		return 0
	je = _reset_entry(ava, amount, _("Fresh cost base for {0} by {1}: accumulated depreciation closed into cost").format(
		ava.asset, ava.name))
	tcc.apply(source_doc=("Journal Entry", je), category="Remeasurement", transaction_type=RESET_TYPE, asset=ava.asset,
		posting_date=ava.date, amount=amount, hav_delta=-amount, accum_delta=-amount, journal_entry=je)
	return amount


def mirror_reset(reversal):
	"""Submit of a Reversal of a Lease Remeasurement: the reset given back,
	its treatment paired with the mirror entry."""
	from asset_enterprise import tcc

	amount = flt(reversal.get("accumulated_depreciation_reset"))
	if not amount:
		return 0
	original = frappe.db.get_value("Asset Value Adjustment", reversal.reversal_of_ava, "reset_journal_entry")
	je = _reset_entry(reversal, amount, _("Reversal {0}: the fresh cost base of {1} given back").format(
		reversal.name, reversal.reversal_of_ava))
	ft = frappe.db.get_value("Financial Treatment", {"source_doctype": "Journal Entry", "source_name": original,
		"status": "Posted"}, "name") if original else None
	if ft:
		tcc.reverse(ft, ("Journal Entry", je), posting_date=reversal.date, journal_entry=je)
	return amount


# ---------------------------------------------------------------- derecognition
def _scrapping_type(company, account):
	"""The scrapping type a lease derecognition is recorded under; the
	disposal itself posts to the clearing account handed over."""
	if not frappe.db.exists("Scrapping Type", SCRAPPING_TYPE):
		frappe.get_doc({"doctype": "Scrapping Type", "scrapping_type_name": SCRAPPING_TYPE}).insert(ignore_permissions=True)
	return SCRAPPING_TYPE


def _raise_scrap(company, line, posting_date, reference, full):
	ctx = line.context
	asset = line.object_name
	if not is_right_of_use_asset(asset):
		frappe.throw(_("{0} is not a right-of-use asset.").format(asset))
	doc = frappe.get_doc({
		"doctype": "Scrap Transaction",
		"company": company,
		"asset": asset,
		"transaction_date": getdate(posting_date),
		"scrap_type": "Full Scrap" if full else "Partial Scrap",
		"scrapping_type": _scrapping_type(company, line.account),
		"percentage": None if full else flt(ctx.get("percentage")),
		RAISED_BY_FIELD: f"{reference[0]} {reference[1]}",
	})
	doc.flags.ignore_permissions = True
	doc.flags.right_of_use_clearing = line.account
	doc.flags.right_of_use_dimensions = ctx.get("dimensions") or {}
	doc.insert()
	_take(doc, line)
	frappe.flags[DISPOSAL_FLAG] = (asset, line.account, line.cost_center, dict(ctx.get("dimensions") or {}))
	try:
		doc.submit()
	finally:
		frappe.flags[DISPOSAL_FLAG] = None
	# the NBV this module disposed is what the lease derecognises: the lease
	# reads it back from this document's entry (spec §9, "clearing nets to zero")
	return doc


def disposal_override(asset_name):
	"""(account, cost centre, dimensions) a right-of-use disposal posts its
	NBV with, while the receiver submits it; None otherwise."""
	flag = frappe.flags.get(DISPOSAL_FLAG)
	if flag and flag[0] == asset_name:
		return flag[1:]
	return None


def validate_scrap(doc):
	"""A right-of-use asset leaves the books only with its lease: a scrap of
	one is raised by the lease (its liability goes with it). True when the
	document is a right-of-use derecognition (its accounts are set here)."""
	if not doc.get("asset") or not is_right_of_use_asset(doc.asset):
		return False
	if doc.docstatus == 1 or not doc.is_new():
		return True
	if not doc.get(RAISED_BY_FIELD) or not doc.flags.get("right_of_use_clearing"):
		frappe.throw(_("{0} is a right-of-use asset; it is derecognised by a change to its lease, not scrapped by hand.").format(
			doc.asset), title=_("Derecognised With the Lease"))
	doc.disposal_account = doc.flags.right_of_use_clearing
	doc.cost_center = doc.cost_center or frappe.db.get_value("Asset", doc.asset, "cost_center")
	return True


# ---------------------------------------------------------------- the receiver
class RightOfUseReceiver:
	app = "asset_enterprise"
	id = "asset_enterprise.right_of_use"
	receiver_type = RECEIVER_TYPE
	doctypes = ("Asset", "Asset Value Adjustment", "Scrap Transaction")

	def raise_documents(self, company, lines, posting_date, reference):
		raised = []
		for line in lines:
			kind = (line.context or {}).get("kind")
			if kind == "recognition":
				doc = _raise_asset(company, line, posting_date, reference)
			elif kind == "remeasurement":
				doc = _raise_adjustment(company, line, posting_date, reference)
			elif kind in ("scope_decrease", "termination"):
				doc = _raise_scrap(company, line, posting_date, reference, full=kind == "termination")
			else:
				frappe.throw(_("Right-of-use line {0} has no kind this module raises ({1}).").format(line.key, kind))
			raised.append((doc.doctype, doc.name))
		return raised

	def reverse_document(self, doctype, name, reference):
		from qcs_platform import handover

		doc = frappe.get_doc(doctype, name)
		if doctype == "Asset":
			out = _reverse_asset(doc)
		elif doctype == "Asset Value Adjustment":
			from asset_enterprise.reversal import reverse

			out = reverse(doctype, name, posting_date=doc.date, check_permission=False, date_gated=True)
		elif doctype == "Scrap Transaction":
			out = _restore(doc)
		else:
			frappe.throw(_("{0} is not a right-of-use document.").format(doctype))
		handover.release(frappe.get_doc(doctype, name))
		return out


def _reverse_asset(asset):
	"""A recognition is undone while nothing has depreciated: the asset's
	own reversal mirrors its opening entry (GAP-001 §12.2)."""
	asset.flags.ignore_permissions = True
	asset.flags.right_of_use_push = True
	asset.cancel()
	return asset.name


def _restore(scrap):
	from asset_enterprise import restore

	if scrap.scrap_type == "Full Scrap":
		try:
			return restore.restore_asset(scrap.asset)
		except frappe.ValidationError:
			frappe.clear_last_message()
			return restore.cross_period_restore(scrap.asset, restore_date=scrap.transaction_date)
	ft = frappe.db.get_value("Financial Treatment", {"asset": scrap.asset, "journal_entry": scrap.journal_entry,
		"status": "Posted"}, "name")
	if not ft:
		frappe.throw(_("{0} has no posted treatment to restore.").format(scrap.name))
	try:
		return restore.restore_partial_scrap(scrap.asset, ft)
	except frappe.ValidationError:
		frappe.clear_last_message()
		return restore.restore_partial_scrap(scrap.asset, ft, cross_period=1)

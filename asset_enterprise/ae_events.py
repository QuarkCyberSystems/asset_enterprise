# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""asset_enterprise on accounting events (lease spec §11.3; SDF step 5
design R5-2, R5-3).

Three paths post as events under the business document that causes them
(`voucher="source"`) instead of a Journal Entry:

    H / J   an Asset Value Adjustment, every type        under the AVA
    E / F   a scrap, full or partial, and its restore    under the Scrap Transaction
    I       a right-of-use asset's acquisition           under the Asset

Scheduled depreciation and the immediate charge when a life is exhausted
stay Journal Entries (R5-1).

An event is built from the very journal rows this module built before -
core's AVA entry builders and dimension copy, the disposal and opening rows
- run through the same attribution the Journal Entry validate hooks applied
(the asset stamp, the acquisition cost centre). Every side is against the
asset, as each journal row referenced it. So the ledger rows are the
journal's, under another voucher (R5-6: identical net positions per
voucher-masked key). Accounts are the module's own choice, pinned as
supplied keys, as Treasury does.

A reversal (a Reversal AVA, a restore, an asset reversal) is the engine
reversal of the document's events, under the reversing document, on its
date. A document posted as a Journal Entry before this change keeps its
journal and is reversed by its mirror, as before.
"""

from datetime import date
from decimal import Decimal

import frappe
from frappe.utils import flt, getdate

APP = "asset_enterprise"
START = date(2000, 1, 1)

VALUE_ADJUSTMENT = "asset.value_adjustment"
DISPOSAL = "asset.disposal"
ACQUISITION = "asset.acquisition"
# the ledger voucher of each event type: its source document, or the event itself
EVENT_VOUCHER = {VALUE_ADJUSTMENT: "source", DISPOSAL: "source", ACQUISITION: "event"}

FIXED = "AE_FIXED_ASSET"
ACCUMULATED = "AE_ACCUMULATED_DEPRECIATION"
DIFFERENCE = "AE_VALUE_DIFFERENCE"
DISPOSED = "AE_DISPOSAL"
OFFSET = "AE_ACQUISITION_OFFSET"
KEYS = (FIXED, ACCUMULATED, DIFFERENCE, DISPOSED, OFFSET)


def registration():
	from finkernel import EventType, Move, Registration, Template

	def move(amount, debit, credit, debit_dims, credit_dims):
		return Move(amount, debit, credit, debit_dims=debit_dims, credit_dims=credit_dims, optional=True,
			debit_against=True, credit_against=True)

	return Registration(
		app=APP,
		event_types=(
			EventType(VALUE_ADJUSTMENT, ("increase", "decrease", "reset")),
			EventType(DISPOSAL, ("accumulated", "loss")),
			EventType(ACQUISITION, ("accumulated", "nbv")),
		),
		keys=KEYS,
		templates=(
			# an increase: Dr Fixed Asset / Cr difference account; a decrease the other way;
			# a fresh cost base: Dr Accumulated Depreciation / Cr Fixed Asset
			Template(VALUE_ADJUSTMENT, "1", START, (
				move("increase", FIXED, DIFFERENCE, "fixed", "difference"),
				move("decrease", DIFFERENCE, FIXED, "difference", "fixed"),
				move("reset", ACCUMULATED, FIXED, "accumulated", "fixed_reset"),
			), supplied_keys={FIXED, DIFFERENCE, ACCUMULATED}),
			# Dr Accumulated Depreciation and Dr the disposal account / Cr Fixed Asset
			Template(DISPOSAL, "1", START, (
				move("accumulated", ACCUMULATED, FIXED, "accumulated", "fixed"),
				move("loss", DISPOSED, FIXED, "disposal", "fixed"),
			), supplied_keys={FIXED, ACCUMULATED, DISPOSED}),
			# Dr Fixed Asset / Cr opening accumulated depreciation and Cr the offset (a lease's clearing account)
			Template(ACQUISITION, "1", START, (
				move("accumulated", FIXED, ACCUMULATED, "fixed", "accumulated"),
				move("nbv", FIXED, OFFSET, "fixed", "offset"),
			), supplied_keys={FIXED, ACCUMULATED, OFFSET}),
		),
	)


def enabled():
	"""Events need the platform's posting engine on this site."""
	try:
		from qcs_platform import posting  # noqa: F401
		import finkernel  # noqa: F401
	except ImportError:
		return False
	return True


# ---------------------------------------------------------------- rows -> event
class _Row(frappe._dict):
	def set(self, key, value):
		self[key] = value


def _dimension_fields():
	from asset_enterprise.gl_attribution import dimension_fields

	return ["cost_center", "project", *[f for f in dimension_fields("Journal Entry Account") if f != "project"], "asset"]


def attribute(company, rows):
	"""The rows as the Journal Entry validate hooks left them: a row without a
	cost centre takes the company's (frappe's `:Company` default), the asset
	stamp, the acquisition cost centre and dimensions on the asset's own
	accounts (`stamp_asset_dimension`, `apply_asset_cost_centre_policy`)."""
	from asset_enterprise.gl_attribution import apply_asset_cost_centre_policy
	from asset_enterprise.invoice_diff import stamp_asset_dimension

	default_centre = frappe.get_cached_value("Company", company, "cost_center")
	doc = frappe._dict(doctype="Journal Entry", company=company, accounts=[_Row(r) for r in rows])
	for row in doc.accounts:
		row.cost_center = row.get("cost_center") or default_centre
	stamp_asset_dimension(doc)
	apply_asset_cost_centre_policy(doc)
	return doc.accounts


def _dims(row):
	return {f: row.get(f) for f in _dimension_fields() if row.get(f)}


def _amount(name, value, asset):
	from finkernel import Amount

	from asset_enterprise.rounding import fa_module_round

	company = frappe.get_cached_value("Asset", asset, "company")
	return Amount(name, Decimal(str(fa_module_round(flt(value), company))), against=("Asset", asset))


def event_id(doctype, name, kind, part=None):
	return "/".join(str(p) for p in ("asset", frappe.scrub(doctype), name, kind, part) if p)


def _emit(event, voucher="source"):
	from qcs_platform import posting

	posting.emit([event], voucher=voucher)
	from qcs_platform.posting.store import name_for

	return name_for(event.id)


def _event(event_type, doc, kind, occurred_on, amounts, dims, pinned, book=None, narration=None, part=None):
	from finkernel import Event

	return Event(
		id=event_id(doc.doctype, doc.name, kind, part),
		type=event_type,
		company=doc.company,
		occurred_on=getdate(occurred_on),
		source=(doc.doctype, doc.name, None),
		amounts=tuple(a for a in amounts if a is not None and a.company_amount),
		dimensions=dims,
		book=book or None,
		pinned_accounts=pinned,
		narration=narration or f"{doc.doctype} {doc.name}",
	)


# ---------------------------------------------------------------- H / J: value adjustment
def post_value_adjustment(ava, reset=0.0):
	"""The AVA's own posting (R5-2), in place of core's revaluation journal:
	the difference on the asset against the difference account, built by
	core's own entry builders and the module's dimension copy, and the fresh
	cost base reset when there is one."""
	from erpnext.assets.doctype.asset.depreciation import get_depreciation_accounts

	asset = frappe.get_doc("Asset", ava.asset)
	fixed_account, accumulated_account, _expense = get_depreciation_accounts(asset.asset_category, asset.company)
	centre = frappe.get_cached_value("Company", asset.company, "depreciation_cost_center")
	template = {"cost_center": ava.cost_center or centre, "reference_type": "Asset", "reference_name": asset.name}
	diff = flt(ava.difference_amount)
	rows, roles = [], []
	if diff:
		if diff < 0:
			credit, debit = ava.get_entry_for_asset_value_decrease(fixed_account, dict(template))
			roles += ["difference", "fixed"]
		else:
			credit, debit = ava.get_entry_for_asset_value_increase(fixed_account, dict(template))
			roles += ["fixed", "difference"]
		ava.update_accounting_dimensions(credit, debit)
		rows += [debit, credit]
	if flt(reset):
		rows += [{"account": accumulated_account, "debit_in_account_currency": flt(reset), "reference_type": "Asset",
			"reference_name": asset.name},
			{"account": fixed_account, "credit_in_account_currency": flt(reset), "reference_type": "Asset",
			"reference_name": asset.name}]
		roles += ["accumulated", "fixed_reset"]
	if not rows:
		return None
	attributed = attribute(asset.company, rows)
	dims = {role: _dims(row) for role, row in zip(roles, attributed, strict=True)}
	amounts = [_amount("increase" if diff > 0 else "decrease", abs(diff), asset.name) if diff else None,
		_amount("reset", reset, asset.name) if flt(reset) else None]
	event = _event(VALUE_ADJUSTMENT, ava, "value", ava.date, amounts, dims,
		{FIXED: fixed_account, DIFFERENCE: ava.difference_account, ACCUMULATED: accumulated_account},
		book=ava.get("finance_book"), narration=f"Revaluation Entry against {asset.name} worth {ava.difference_amount}")
	return _emit(event)


# ---------------------------------------------------------------- E: disposal
def post_disposal(scrap_name, asset, posting_date, accumulated_account, accumulated, loss_account, loss, fixed_account,
		fixed_credit, cost_center=None, loss_dims=None, remark=None):
	"""A scrap's posting under its Scrap Transaction (R5-3): the rows
	`disposal._post_disposal_je` built, attributed as its journal was."""
	if abs(flt(accumulated) + flt(loss) - flt(fixed_credit)) > 0.005:
		frappe.throw(f"Disposal of {asset.name} does not balance: {accumulated} + {loss} != {fixed_credit}")
	rows, roles = [], []
	if flt(accumulated):
		rows.append({"account": accumulated_account, "debit_in_account_currency": flt(accumulated), "reference_type": "Asset",
			"reference_name": asset.name})
		roles.append("accumulated")
	if flt(loss):
		rows.append({"account": loss_account, "debit_in_account_currency": flt(loss), "cost_center": cost_center,
			"reference_type": "Asset", "reference_name": asset.name, **(loss_dims or {})})
		roles.append("disposal")
	rows.append({"account": fixed_account, "credit_in_account_currency": flt(fixed_credit), "reference_type": "Asset",
		"reference_name": asset.name})
	roles.append("fixed")
	attributed = attribute(asset.company, rows)
	dims = {role: _dims(row) for role, row in zip(roles, attributed, strict=True)}
	scrap = frappe.get_doc("Scrap Transaction", scrap_name)
	amounts = [_amount("accumulated", accumulated, asset.name) if flt(accumulated) else None,
		_amount("loss", loss, asset.name) if flt(loss) else None]
	event = _event(DISPOSAL, scrap, "disposal", posting_date, amounts, dims,
		{FIXED: fixed_account, ACCUMULATED: accumulated_account, DISPOSED: loss_account}, narration=remark)
	return _emit(event)


# ---------------------------------------------------------------- I: acquisition
def post_acquisition(asset, gross, opening_accumulated, fixed_account, accumulated_account, offset_account, posting_date,
		offset_dims=None, remark=None):
	"""A right-of-use asset booked as acquired from its lease's clearing
	account (lease spec §11.2, the opening rows GAP-001 built). The event is
	the Asset's, and is its own voucher, as the opening journal was: core's
	cancel of the Asset reverses every row under the Asset voucher, so the
	acquisition must not post there or the asset's reversal (`reverse`, an
	event voucher too) would be reversed a second time by core."""
	nbv = flt(gross) - flt(opening_accumulated)
	rows = [{"account": fixed_account, "debit_in_account_currency": flt(gross), "cost_center": asset.get("cost_center"),
		"reference_type": "Asset", "reference_name": asset.name}]
	roles = ["fixed"]
	if flt(opening_accumulated):
		rows.append({"account": accumulated_account, "credit_in_account_currency": flt(opening_accumulated),
			"reference_type": "Asset", "reference_name": asset.name})
		roles.append("accumulated")
	if nbv:
		rows.append({"account": offset_account, "credit_in_account_currency": nbv, "cost_center": asset.get("cost_center"),
			"reference_type": "Asset", "reference_name": asset.name, **(offset_dims or {})})
		roles.append("offset")
	attributed = attribute(asset.company, rows)
	dims = {role: _dims(row) for role, row in zip(roles, attributed, strict=True)}
	amounts = [_amount("accumulated", opening_accumulated, asset.name) if flt(opening_accumulated) else None,
		_amount("nbv", nbv, asset.name) if nbv else None]
	event = _event(ACQUISITION, asset, "acquisition", posting_date, amounts, dims,
		{FIXED: fixed_account, ACCUMULATED: accumulated_account, OFFSET: offset_account}, narration=remark)
	return _emit(event, voucher=EVENT_VOUCHER[ACQUISITION])


# ---------------------------------------------------------------- reversal
def standing(doctype, name):
	"""The events a document posted that are not reversed, oldest first."""
	rows = frappe.get_all("Accounting Event", filters={"source_doctype": doctype, "source_name": name,
		"reverses": ("is", "not set")}, fields=["name", "event_id"], order_by="creation asc")
	return [r for r in rows if not frappe.db.exists("Accounting Event", {"reverses": r.name})]


def posted_by_events(doctype, name):
	return bool(standing(doctype, name)) or bool(frappe.db.exists("Accounting Event",
		{"source_doctype": doctype, "source_name": name}))


def reverse(doctype, name, by_doctype, by_name, on_date, narration=None):
	"""The engine reversal of a document's standing events, posted under the
	reversing document on its date (an acquisition's reversal under its own
	reversal event, as the acquisition was). Returns the reversal events' names."""
	from qcs_platform import posting
	from qcs_platform.posting.store import name_for

	events = standing(doctype, name)
	if not events:
		return []
	ids = [e.event_id for e in events]
	reversal_ids = [f"{i}/reversal/{frappe.scrub(by_doctype)}/{by_name}" for i in ids]
	voucher = EVENT_VOUCHER[ACQUISITION] if doctype == "Asset" else "source"
	posting.reverse(ids, reversal_id=reversal_ids, occurred_on=getdate(on_date), source=(by_doctype, by_name, None),
		voucher=voucher, narration=narration or f"{by_doctype} {by_name}")
	return [name_for(i) for i in reversal_ids]

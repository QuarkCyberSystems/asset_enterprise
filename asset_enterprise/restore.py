"""Two-path disposal recovery — GA-0005-01 v2.14 GAP-016 / GAP-029 / VR-033.

Path 1 — same-period accidental-disposal restore (per 2026-07-14
meeting): allowed ONLY when the restore falls in the same depreciation
period (calendar month under the EOM model) as the disposal AND no
depreciation has been posted since. A mirror JE reverses the disposal
(the original stays posted); `scrap_reversal_journal_entry` stores the
mirror; the FT pair nets; future depreciation resumes prospectively.
Applies to full scrap AND partial scrap.

Path 2 — beyond the window: Create Replacement Asset — a new Asset
with a two-way link to the disposed source. No GL is re-posted on the
disposed Asset.

Path 3 (v2.16 CH-08, 2026-07-23 review) — cross-period restore with
catch-up: a Scrapped asset may be restored directly after the window.
The disposal JE is mirrored (value as of the disposal date), the
disposal FT pairs off, and the schedule regenerates from the disposal
date with first_posting_date = restore date, so the FIRST post-restore
depreciation entry accumulates the disposed periods in one posting
(§4.5 mechanics). Finance chooses between Path 2 and Path 3 per case.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, get_first_day, get_last_day, getdate, nowdate

from asset_enterprise.api import assert_reversal_not_before_source
from asset_enterprise.status import live_status



RECEIVER_REVERSAL = "ae_receiver_reversal"


def _reversal_on():
	"""The date a restore posts on: the date a handover source reverses its
	own side on, while the right-of-use receiver runs it (lease LDR-26);
	otherwise today."""
	return getdate(frappe.flags.get(RECEIVER_REVERSAL) or nowdate())


def _check_write(asset_name):
	"""A user restores an asset they may write. The right-of-use receiver
	reverses on the lease's authority, as its AVA route does (the lease
	checked its own roles before it asked)."""
	if frappe.flags.get(RECEIVER_REVERSAL):
		return
	frappe.has_permission("Asset", "write", asset_name, throw=True)


def _standing_scrap(asset_name, scrap_type="Full Scrap"):
	"""R5-3: the Scrap Transaction whose events are the asset's standing
	disposal (posted under it, not reversed), newest first."""
	from asset_enterprise import ae_events

	for name in frappe.get_all("Scrap Transaction", filters={"asset": asset_name, "docstatus": 1, "scrap_type": scrap_type},
			pluck="name", order_by="creation desc"):
		if ae_events.standing("Scrap Transaction", name):
			return name
	return None


def _undo(journal_entry, voucher, remark, posting_date=None):
	"""Undo one disposal posting: the mirror of its journal (a scrap posted
	before events), or the engine reversal of its Scrap Transaction's events
	under that Scrap Transaction (R5-3). Returns (mirror journal or None,
	voucher pair or (None, None), the label the bookkeeping names)."""
	if journal_entry:
		mirror = _mirror_je(journal_entry, remark, posting_date=posting_date)
		return mirror, (None, None), mirror
	from asset_enterprise import ae_events

	doctype, name = voucher
	ae_events.reverse(doctype, name, doctype, name, posting_date or nowdate(), narration=remark)
	return None, (doctype, name), name


def _disposal_ft(asset_name, journal_entry, voucher):
	filters = {"asset": asset_name, "transaction_category": "Disposal", "status": "Posted"}
	if journal_entry:
		filters["journal_entry"] = journal_entry
	else:
		filters.update({"voucher_type": voucher[0], "voucher_no": voucher[1]})
	return frappe.db.get_value("Financial Treatment", filters, "name")


def _charge_if_life_exhausted(asset_name, mirror):
	"""A restore puts value back; if the asset's life is already over the
	regeneration has nothing to charge it through, so VR-018 applies —
	expense the remainder on the restore date instead of leaving it as
	net book value for ever (client, 25/08, ACC-ASS-2026-00217).
	"""
	from asset_enterprise.depreciation import charge_stranded_value

	return charge_stranded_value(
		asset_name,
		getdate(nowdate()),
		("Asset", asset_name),
		transaction_type=_("Immediate Depreciation — Value Restored After End of Life"),
	)


@frappe.whitelist()
def restore_asset(asset_name):
	"""Whitelisted replacement for core restore_asset (build plan §2.2)."""
	from asset_enterprise.depreciation import enterprise_enabled

	if not enterprise_enabled():
		from erpnext.assets.doctype.asset.depreciation import restore_asset as core_restore

		return core_restore(asset_name)

	asset = frappe.get_doc("Asset", asset_name)
	scrap_je = asset.get("journal_entry_for_scrap")
	scrap = None if scrap_je else _standing_scrap(asset.name)
	if asset.status != "Scrapped" or not (scrap_je or scrap):
		frappe.throw(_("Asset {0} is not scrapped — nothing to restore.").format(asset_name))

	_same_period_gate(asset, asset.disposal_date)
	# The same-period gate keeps this inside the disposal's own period,
	# but a disposal dated LATER in that period would still be reversed
	# before it happened — the mirror posts today (VR-022).
	on_date = _reversal_on()
	assert_reversal_not_before_source(asset.disposal_date, on_date, _("disposal"))

	mirror, voucher, label = _undo(scrap_je, ("Scrap Transaction", scrap),
		_("Same-period restore of Asset {0}").format(asset.name), posting_date=on_date)

	asset.db_set("scrap_reversal_journal_entry", mirror)
	asset.db_set("status", live_status(asset))
	asset.db_set("disposal_date", None)

	# Pair the disposal FT; values re-derive to pre-disposal.
	from asset_enterprise import tcc

	disposal_ft = _disposal_ft(asset.name, scrap_je, ("Scrap Transaction", scrap))
	if disposal_ft:
		tcc.reverse(disposal_ft, ("Asset", asset.name), posting_date=on_date, journal_entry=mirror,
			voucher_type=voucher[0], voucher_no=voucher[1])

	# Future depreciation resumes prospectively. Two traps found in the
	# 19/08 caller audit: (a) as_of must be the last POSTED row, not
	# today, or the gap days get no row; (b) the schedule being
	# superseded was TERMINATED at the disposal date, so the default
	# horizon (its last row) generated NO future rows at all — the asset
	# came back with NBV but a dead schedule. The horizon is re-derived
	# from the finance book, as Path 3 does.
	from asset_enterprise.depreciation import (
		last_posted_schedule_date,
		schedule_horizon_from_life,
		supersede_and_regenerate,
	)

	last_posted = last_posted_schedule_date(asset.name)
	try:
		supersede_and_regenerate(
			asset.name,
			as_of_date=getdate(last_posted) if last_posted else None,
			end_of_life_override=schedule_horizon_from_life(asset.name),
			reason=_("Restored via {0}").format(label),
			missing_ok=True,
		)
	except frappe.ValidationError:
		pass
	_charge_if_life_exhausted(asset.name, label)

	from asset_enterprise.tcc import add_snapshot_activity

	add_snapshot_activity(
		asset.name,
		_("Same-period restore: disposal reversed via {0}; original scrap JE remains posted.").format(
			label
		),
		transaction_type="Restore (Same Period)",
		journal_entry=mirror,
	)
	return label


@frappe.whitelist()
def restore_partial_scrap(asset_name, financial_treatment, cross_period=0):
	"""Reverse ONE partial scrap by mirroring its disposal JE
	proportionally. The original entry stays posted.

	A partial scrap gets the same pair of routes a full scrap has
	(client ruling, 25/08 — "treat it same like full scrap reversal"):

	  * inside the window — same period, nothing posted since (VR-033);
	  * `cross_period=1` — after the window, the Path 3 treatment. The
	    mirror posts TODAY and the schedule re-prices from the restored
	    value; periods already posted at the reduced base stay as they
	    are, which is what the immutable ledger requires.

	Until now only the first existed, and the design's stated fallback
	("use Create Replacement Asset") was written for a full scrap: after
	a partial scrap nothing was disposed, so there is no disposed record
	to replace and a new asset would not put the value back.
	"""
	from asset_enterprise.depreciation import enterprise_enabled

	if not enterprise_enabled():
		frappe.throw(_("Partial scrap restore requires Enterprise Assets."))
	_check_write(asset_name)

	ft = frappe.get_doc("Financial Treatment", financial_treatment)
	if ft.asset != asset_name or ft.transaction_category != "Disposal":
		frappe.throw(_("{0} is not a disposal treatment of {1}.").format(ft.name, asset_name))
	if ft.status != "Posted":
		frappe.throw(_("{0} is {1} — only Posted treatments can be restored.").format(ft.name, ft.status))

	asset = frappe.get_doc("Asset", asset_name)
	if not cint(cross_period):
		_same_period_gate(asset, ft.posting_date, partial=True)
	# VR-022 applies to the partial path too: the mirror posts today, and
	# a scrap dated ahead of today would be reversed before it happened.
	on_date = _reversal_on()
	assert_reversal_not_before_source(ft.posting_date, on_date, _("partial scrap"))

	mirror, voucher, label = _undo(
		ft.journal_entry,
		(ft.get("voucher_type"), ft.get("voucher_no")),
		_("Partial scrap restore of Asset {0}{1}").format(
			asset_name, _(" (cross-period)") if cint(cross_period) else ""
		),
		posting_date=on_date,
	)

	from asset_enterprise import tcc

	tcc.reverse(ft.name, ("Asset", asset_name), posting_date=on_date, journal_entry=mirror, voucher_type=voucher[0],
		voucher_no=voucher[1])

	# Resume from the last posted row; the restore date is the
	# rate-change boundary (value comes back today — days before it stay
	# at the post-scrap rate that was in force).
	from asset_enterprise.depreciation import (
		last_posted_schedule_date,
		supersede_and_regenerate,
	)

	# With nothing posted yet, resume from the start of charging, not
	# today: resuming from today dropped every day before the restore
	# (same defect as client ticket FA-011, 29/09).
	last_posted = last_posted_schedule_date(asset_name)
	try:
		supersede_and_regenerate(
			asset_name,
			as_of_date=getdate(last_posted) if last_posted else None,
			rate_change_date=on_date,
			reason=_("Partial scrap restored via {0}").format(label),
			missing_ok=True,
		)
	except frappe.ValidationError:
		pass
	_charge_if_life_exhausted(asset_name, label)

	# Say so on the scrap record itself, or it keeps reading as live —
	# the same record-versus-ledger mismatch that bit the movement fix.
	scrap = frappe.db.get_value(
		"Scrap Transaction",
		{"journal_entry": ft.journal_entry, "docstatus": 1} if ft.journal_entry else {"name": voucher[1], "docstatus": 1},
		["name", "composite_component"],
		as_dict=True,
	)
	component_note = ""
	if scrap:
		# A COMPONENT scrap also consumed a Merge Log row (CH-09,
		# disposal.py marks it "Scrapped"). Reversing the money without
		# reversing that leaves the composite showing a component it still
		# owns as gone — and blocks scrapping it again, because the picker
		# only offers Active rows (client, 25/08: "should take the
		# component scrap in consideration").
		if scrap.composite_component:
			row = frappe.db.get_value(
				"Composite Merge Log Entry",
				{
					"parent": asset_name,
					"parenttype": "Asset",
					"merged_source_asset": scrap.composite_component,
					"status": "Scrapped",
				},
				"name",
			)
			if row:
				frappe.db.set_value(
					"Composite Merge Log Entry", row, "status", "Active",
					update_modified=False,
				)
				component_note = _(" Component {0} is back on the Merge Log as Active.").format(
					scrap.composite_component
				)
		if mirror:
			frappe.db.set_value(
				"Scrap Transaction", scrap.name, "reversal_journal_entry", mirror,
				update_modified=False,
			)
		frappe.get_doc("Scrap Transaction", scrap.name).add_comment(
			"Comment",
			_("Reversed via {0}{1}. The original entry stays posted.{2}").format(
				label, _(" (cross-period)") if cint(cross_period) else "", component_note
			),
		)

	from asset_enterprise.tcc import add_snapshot_activity

	add_snapshot_activity(
		asset_name,
		_("Partial scrap reversed via {0}{1}; the original entry stays posted.{2}").format(
			label, _(" — cross-period") if cint(cross_period) else "", component_note
		),
		transaction_type="Restore (Partial Scrap)",
		journal_entry=mirror,
	)
	return label


@frappe.whitelist()
def cross_period_restore(asset_name, restore_date=None):
	"""GAP-016 Path 3 (v2.16): restore a Scrapped asset after the
	same-period window, with catch-up depreciation on the first
	post-restore posting."""
	from asset_enterprise.depreciation import enterprise_enabled

	if not enterprise_enabled():
		frappe.throw(_("Cross-period restore requires Enterprise Assets to be enabled."))
	_check_write(asset_name)

	asset = frappe.get_doc("Asset", asset_name)
	scrap_je = asset.get("journal_entry_for_scrap")
	scrap = None if scrap_je else _standing_scrap(asset.name)
	if asset.status != "Scrapped" or not (scrap_je or scrap):
		frappe.throw(_("Asset {0} is not scrapped — nothing to restore.").format(asset_name))

	restore_date = getdate(restore_date or _reversal_on())
	disposal_date = getdate(asset.disposal_date)
	# VR-022: the restore may be in a LATER period — that is what Path 3
	# is for — but never in an earlier one than the disposal it reverses.
	assert_reversal_not_before_source(disposal_date, restore_date, _("disposal"))

	mirror, voucher, label = _undo(
		scrap_je, ("Scrap Transaction", scrap),
		_("Cross-period restore (Path 3) of Asset {0} — value as of disposal {1}").format(
			asset.name, disposal_date
		),
		# the receiver's reversal posts on its date (LDR-26); a user's on the day it is made
		posting_date=restore_date if frappe.flags.get(RECEIVER_REVERSAL) else None,
	)

	asset.db_set("scrap_reversal_journal_entry", mirror)
	asset.db_set("status", live_status(asset))
	asset.db_set("disposal_date", None)

	from asset_enterprise import tcc

	disposal_ft = _disposal_ft(asset.name, scrap_je, ("Scrap Transaction", scrap))
	if disposal_ft:
		tcc.reverse(disposal_ft, ("Asset", asset.name), posting_date=restore_date if frappe.flags.get(RECEIVER_REVERSAL)
			else None, journal_entry=mirror, voucher_type=voucher[0], voucher_no=voucher[1])

	# Schedule resumes FROM THE DISPOSAL DATE; the first regenerated row
	# catches up every disposed period in one entry (posted on the next
	# depreciation run at/after the restore date). A full scrap left an
	# EMPTY Active schedule, so the pre-disposal horizon is re-derived
	# from the superseded generations.
	from asset_enterprise.depreciation import schedule_horizon_from_life, supersede_and_regenerate

	# End of life comes from the FINANCE BOOK, not from leftover rows.
	# Reading it back off the schedules only ever worked because core's
	# cancel-and-recreate left the full-horizon generation behind as a
	# cancelled document; under supersession a scrap that had booked
	# nothing legitimately drops that generation, and the max() went
	# NULL — the restore then regenerated no rows at all.
	horizon = schedule_horizon_from_life(asset.name) or frappe.db.sql(
		"""
		select max(ds.schedule_date)
		from `tabDepreciation Schedule` ds
		join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
		where ads.asset = %s
		""",
		asset.name,
	)[0][0]
	try:
		supersede_and_regenerate(
			asset.name,
			as_of_date=disposal_date,
			first_posting_date=restore_date,
			end_of_life_override=horizon,
			reason=_("Cross-period restore (Path 3) via {0}").format(label),
			missing_ok=True,
		)
	except frappe.ValidationError:
		pass
	_charge_if_life_exhausted(asset.name, label)

	from asset_enterprise.tcc import add_snapshot_activity

	add_snapshot_activity(
		asset.name,
		_(
			"Cross-period restore (Path 3): disposal reversed via {0}; first "
			"depreciation after restore catches up periods since {1}."
		).format(label, disposal_date),
		transaction_type="Restore (Cross-Period)",
		journal_entry=mirror,
	)
	return label


@frappe.whitelist()
def create_replacement_asset(source_asset):
	"""Path 2: draft a new Asset pre-filled from the disposed source with
	the two-way replacement link. User adjusts values and submits."""
	source = frappe.get_doc("Asset", source_asset)
	if source.status not in ("Scrapped", "Sold", "Capitalized"):
		frappe.throw(
			_("Create Replacement Asset applies to disposed assets; {0} is {1}.").format(
				source.name, source.status
			)
		)

	replacement = frappe.get_doc(
		{
			"doctype": "Asset",
			"company": source.company,
			"item_code": source.item_code,
			"asset_name": _("{0} (Replacement)").format(source.asset_name),
			"asset_category": source.asset_category,
			"location": source.location,
			"cost_center": source.get("cost_center"),
			"purchase_date": nowdate(),
			"available_for_use_date": nowdate(),
			# Seeded from the source (core validate rejects zero net
			# purchase); finance adjusts to the recovered value before
			# submitting — per the signed design, values are theirs to set.
			"purchase_amount": source.purchase_amount or source.net_purchase_amount,
			"net_purchase_amount": source.net_purchase_amount or source.purchase_amount,
			"replacement_of_asset": source.name,
		}
	)
	replacement.flags.ignore_permissions = True
	replacement.flags.ignore_links = True  # source may be status-disposed
	replacement.flags.ignore_mandatory = True  # user fills values before submit
	replacement.insert()
	from asset_enterprise.tcc import add_snapshot_activity

	add_snapshot_activity(
		source.name,
		_("Replacement asset {0} drafted (GAP-016 Path 2).").format(replacement.name),
		transaction_type="Replacement Drafted",
	)
	return replacement.name


def in_same_period_window(asset_name, disposal_date):
	"""VR-033 as a question: is a disposal on `disposal_date` still inside
	the same-period restore window - the reversal's own month (today, or the
	receiver's reversal date) and no depreciation posted since? A caller that
	chooses the route asks this, rather than catching the gate's refusal (CE r2 S2-8)."""
	disposal_date = getdate(disposal_date)
	on = _reversal_on()
	if not get_first_day(on) <= disposal_date <= get_last_day(on):
		return False
	return not frappe.db.sql(
		"""select count(*) from `tabDepreciation Schedule` ds
		join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
		join `tabJournal Entry` je on je.name = ds.journal_entry
		where ads.asset = %s and ads.docstatus = 1 and ifnull(ds.journal_entry, '') != '' and je.posting_date > %s""",
		(asset_name, disposal_date),
	)[0][0]


def _same_period_gate(asset, disposal_date, partial=False):
	"""VR-033: same calendar month (EOM period model) + zero depreciation
	posted since the disposal. "Today" is the reversal's own date: the
	receiver's, while it reverses a lease's document (LDR-26), else today."""
	disposal_date = getdate(disposal_date)
	today = _reversal_on()
	in_period = get_first_day(today) <= disposal_date <= get_last_day(today)

	posted_since = frappe.db.sql(
		"""
		select count(*) from `tabDepreciation Schedule` ds
		join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
		join `tabJournal Entry` je on je.name = ds.journal_entry
		where ads.asset = %s and ads.docstatus = 1
		  and ifnull(ds.journal_entry, '') != ''
		  and je.posting_date > %s
		""",
		(asset.name, disposal_date),
	)[0][0]

	if not in_period or posted_since:
		if partial:
			# Create Replacement Asset is meaningless here: nothing was
			# disposed, so there is no record to replace.
			frappe.throw(
				_(
					"Restore window has passed (partial scrap {0}; same-period reversals "
					"only, with no depreciation posted since). Use 'Cross-Period Reverse "
					"Partial Scrap' — the value returns today and the schedule re-prices "
					"from there. See GAP-016."
				).format(disposal_date)
			)
		frappe.throw(
			_(
				"Restore window has passed (disposal {0}; same-period restores only, "
				"with no depreciation posted since). Use 'Create Replacement Asset' "
				"(Path 2) or 'Cross-Period Restore' with catch-up depreciation "
				"(Path 3). See GAP-016."
			).format(disposal_date)
		)


def _mirror_je(source_je_name, remark, posting_date=None):
	# Use the fork's mapper: it preserves dimensions, references, currencies
	# and locked header fields, and declares is_reversal/reversal_of (D-026).
	from qcs_platform.core.journal_entry import make_reverse_journal_entry

	mirror = make_reverse_journal_entry(source_je_name)
	mirror.posting_date = posting_date or nowdate()
	mirror.user_remark = remark
	mirror.flags.ignore_permissions = True
	mirror.flags.ignore_links = True
	# the caller does its own schedule and treatment bookkeeping; the
	# user-reversal hooks (depreciation_reversal) must leave this one alone
	from asset_enterprise.depreciation_reversal import SYSTEM_REVERSAL_FLAG

	mirror.flags[SYSTEM_REVERSAL_FLAG] = True
	mirror.submit()
	return mirror.name

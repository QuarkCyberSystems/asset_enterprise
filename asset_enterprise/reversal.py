"""Reversal by counter-document — GAP-030 (AVA), GAP-014 (Capitalized
Maintenance), GAP-033 (capitalized Asset Repair).

A posted asset transaction is never cancelled. It is reversed: a
counter-document of the same doctype posts the mirror on a chosen date
and pairs the Financial Treatments, and the original STAYS SUBMITTED,
flagged Reversed (GAP-030 step 4: "Both stay docstatus=1; the source is
not cancelled in the framework sense"). Its ledger entries stay posted —
the immutable ledger, GA-0001-01.

Until 19/10/2026 the reversal was triggered from on_cancel, so the
framework left the original Cancelled even though nothing in its ledger
was (client, ACC-AVA-2026-00046). The trigger is now this contract, on
qcs_platform's reversal model (§5.7): the module's adapter refuses native
cancel WITH a route (Reverse; platform.AssetLedgerAdapter.can_cancel),
and the counter-document carries the platform's pair
(`is_cancellation` / `cancellation_against`) next to this module's own
links, so the platform's banner, veto and "Reversed by" read it too.

A controller mixes in CounterDocumentReversal and supplies:

    reversal_link_field       the source's "reversed by" link field
    reversal_of_field         the counter-document's back-link field
    reversal_label            how the document is named in messages
    reversal_eligible()       None, or why this document is not reversed
                              this way (then a plain cancel applies)
    reversal_gates()          refusals that depend on the asset (VR-042...)
    build_reversal(date)      the unsaved counter-document
    reversal_note()           what the Reverse prompt says it does

and the shared steps — date gate, permission, insert/submit, the
Reversed stamp — live here, once. The desk's Reverse is the module's
platform action (platform.AssetLedgerAdapter._reverse_action): the
platform renders it and asks the posting date before it calls
api.reverse_document.
"""

import frappe
from frappe import _
from frappe.utils import cstr, getdate, nowdate

# Is a document its original's Cancellation, not merely one carrying the
# pair's two values (any request may carry them)? The platform answers, once,
# for every app; this module's counter-documents are such Cancellations.
try:
	from qcs_platform.core.reversal import is_mirror
except ImportError:  # a platform before the shared test (its migrate is refused: REQUIRES cancellation_mirror)

	def is_mirror(doc):
		"""Without the platform's test no document is taken for a
		Cancellation where one would leave a control aside."""
		return False


class CounterDocumentReversal:
	reversal_link_field = None
	reversal_of_field = None
	reversal_label = None

	# ------------------------------------------------------------ contract
	def reversal_eligible(self):
		return None

	def reversal_gates(self):
		pass

	def build_reversal(self, posting_date):
		raise NotImplementedError

	def reversal_source_date(self):
		return self.get("posting_date") or self.get("date")

	def reversal_note(self):
		"""One sentence the Reverse prompt adds: what the reversal does to
		this document's asset."""
		return ""

	# -------------------------------------------------------------- shared
	def is_counter_document(self):
		return bool(self.get(self.reversal_of_field))

	def refuse_unmade_counter(self, submitting=False):
		"""validate and before_submit of the three doctypes: a document that
		names an original - by this module's back-link or by the platform's
		pair - is that original's reversal entry only when `reverse` made it.

		The platform takes a document of these doctypes for its original's
		Cancellation when the pair names a submitted original of the same
		doctype (`is_mirror`); whether the document is the original's mirror
		is the owner's to say, and any request may carry the pair and the
		back-link. So:
		- on save and on submit, the document itself is reversed by nobody
		  (`_refuse_reversal_stamp`);
		- on save, the back-link and both halves of the pair name the same
		  original (on a doctype the platform gave the pair's fields);
		- on submit, the original names this document as its reversal
		  (`reversal_link_field`), which `reverse` stamps by db_set on the
		  submitted original before it submits the counter-document. No
		  request can set it: the original carried it through no save of
		  its own (the first rule), and a submitted document takes no change
		  to it. Refused here, before anything posts: the GL and every
		  reader of the posted pair come at on_submit."""
		self._refuse_reversal_stamp()
		original = self.get(self.reversal_of_field)
		has_pair = self.meta.has_field("is_cancellation") and self.meta.has_field("cancellation_against")
		flagged = has_pair and self.get("is_cancellation")
		against = self.get("cancellation_against") if has_pair else None
		if not (original or flagged or against):
			return
		label = _(self.reversal_label or self.doctype)
		named = original or against
		if has_pair and not (flagged and against and against == original):
			self._refuse_unmade(label, named)
		if submitting and frappe.db.get_value(self.doctype, original, self.reversal_link_field) != self.name:
			self._refuse_unmade(label, named)

	def _refuse_reversal_stamp(self):
		"""A document being saved or submitted is reversed by nobody. Its
		"reversed by" link and Reversed On are `reverse`'s to write, by
		db_set on the submitted original, never through a save; read-only is
		not enforced on the server, so a request may carry them. A draft
		that kept a planted link through its submit would name a forged
		draft as its reversal entry, and that draft's submit would then pass
		the original's own stamp. Admitted only where the stored row is
		submitted and already carries the same values: the stamp `reverse`
		wrote, validated again by server code."""
		carried = [
			f for f in (self.reversal_link_field, "reversed_on") if f and self.meta.has_field(f) and self.get(f)
		]
		if not carried:
			return
		stored = None if self.is_new() else frappe.db.get_value(
			self.doctype, self.name, ["docstatus", *carried], as_dict=True
		)
		if stored and stored.docstatus == 1 and all(
			_stamp_value(f, stored.get(f)) == _stamp_value(f, self.get(f)) for f in carried
		):
			return
		fields = ", ".join(_(self.meta.get_label(f)) for f in carried)
		frappe.throw(
			_(
				"{0} carries {1}, which only Reverse writes: it marks a submitted document reversed as it posts "
				"the reversal entry, and a document being saved or submitted is reversed by nobody. Leave {1} empty."
			).format(self.name, fields),
			title=_("Reversed Only by Reverse"),
		)

	def _refuse_unmade(self, label, original):
		frappe.throw(
			_(
				"This {0} says it reverses {1}, but it is not {1}'s reversal entry: {1} is reversed only with "
				"Reverse on it, which makes and posts its reversal entry."
			).format(label, original),
			title=_("Not a Reversal Entry"),
		)

	def reverse(self, posting_date=None, check_permission=True, date_gated=False):
		"""Reverse this document on `posting_date` (default today) and
		return the counter-document's name.

		Who may and which date are separate questions. `check_permission`
		asks the session for the cancel right. The date: today needs
		nothing; another date needs the company's Reversal Date Edit Role,
		judged when the date is chosen - here, unless the caller already
		gated it when its user chose it (`date_gated`: Project Accounting's
		Reversal run, whose approver may post a day later). VR-022 (never
		before the source) holds for every caller."""
		from asset_enterprise.api import assert_reversal_date, assert_reversal_not_before_source

		label = _(self.reversal_label or self.doctype)
		if self.docstatus != 1:
			frappe.throw(_("Only a submitted {0} can be reversed.").format(label))
		if self.is_counter_document():
			frappe.throw(
				_("{0} is itself a reversal and cannot be reversed. Submit a fresh {1} instead.").format(
					self.name, label
				),
				title=_("Reversal Entry"),
			)
		if self.get(self.reversal_link_field):
			frappe.throw(
				_("{0} is already reversed by {1}.").format(self.name, self.get(self.reversal_link_field)),
				title=_("Already Reversed"),
			)
		reason = self.reversal_eligible()
		if reason:
			frappe.throw(reason, title=_("Not Reversible"))
		if check_permission:
			# the same right that could cancel it before
			frappe.has_permission(self.doctype, "cancel", self, throw=True)
		if date_gated:
			date = getdate(assert_reversal_not_before_source(self.reversal_source_date(), posting_date, label))
		else:
			date = getdate(assert_reversal_date(self.company, self.reversal_source_date(), posting_date, label))
		self.reversal_gates()

		counter = self.build_reversal(date)
		counter.set(self.reversal_of_field, self.name)
		if counter.meta.has_field("cancellation_against"):
			# qcs_platform's reversal pair (§5.7): its veto, banner and
			# reversed_by read this
			counter.is_cancellation = 1
			counter.cancellation_against = self.name
		counter.flags.ignore_permissions = True
		counter.insert()
		# stamped before the counter-document submits: its on_submit undoes
		# what this document posted (a journal, a merge), and the readers
		# that guard those (standing_condition) must already see this one
		# as reversed - same transaction, so a failed submit takes it back
		self.db_set({self.reversal_link_field: counter.name, "reversed_on": date}, update_modified=False)
		counter.submit()
		self.after_reversal(counter)
		return counter.name

	def reversal_asset(self):
		return self.get("asset") or self.get("target_asset")

	def after_reversal(self, counter):
		"""The asset's history says what happened (a counter-document that
		records its own row overrides this)."""
		from asset_enterprise.tcc import add_snapshot_activity

		add_snapshot_activity(
			self.reversal_asset(),
			_("{0} {1} reversed by {2} on {3}; its ledger entries remain posted.").format(
				_(self.reversal_label or self.doctype), self.name, counter.name,
				frappe.utils.formatdate(self.get("reversed_on") or counter.get("posting_date") or counter.get("date")),
			),
			transaction_type="Reversal",
		)

	def on_cancel(self):
		"""Unreachable for a document reversed this way: the platform's
		cancel guard (dispatcher.before_cancel -> AssetLedgerAdapter.
		can_cancel) refuses it first. Should that door ever be bypassed,
		core's on_cancel - which unposts the ledger - must not run."""
		if self.cancel_refusal():
			frappe.throw(
				_(
					"{0} {1} reached cancel although it is reversed, never cancelled: the platform's "
					"cancel guard did not run. Nothing was changed."
				).format(_(self.doctype), self.name),
				title=_("Cancel Guard Bypassed"),
			)
		return super().on_cancel()

	def cancel_refusal(self):
		"""Why native cancel is refused, for the platform adapter:
		(title, message, offers_reverse) — or None when this document is
		not reversed this way and cancels natively (reversal_eligible)."""
		if self.reversal_eligible():
			return None
		label = _(self.reversal_label or self.doctype)
		if self.is_counter_document():
			return (
				_("Reversal Entry"),
				_("{0} is a reversal entry and is final. To redo the transaction, submit a fresh {1}.").format(
					self.name, label
				),
				False,
			)
		reversed_by = self.get(self.reversal_link_field)
		if reversed_by:
			return (
				_("Already Reversed"),
				_("{0} has been reversed by {1}; both stay on the record and its ledger entries remain posted.").format(
					self.name, reversed_by
				),
				False,
			)
		return (
			_("Use Reverse"),
			_(
				"{0} cannot be cancelled: its ledger entries are immutable. Reverse it — a reversal "
				"entry posts the mirror on the date you choose, and {0} stays on the record, marked "
				"Reversed."
			).format(self.name),
			True,
		)


def _stamp_value(fieldname, value):
	"""A reversal stamp as stored: Reversed On a date, the link a name."""
	return getdate(value) if fieldname == "reversed_on" else cstr(value)


# The source's "reversed by" link per doctype — the one place the fact
# "this document has been reversed" is read from (a reversed document is
# still docstatus 1).
REVERSAL_LINKS = {
	"Asset Value Adjustment": "reversed_by_ava",
	"Asset Capitalization": "reversed_by_capitalization",
	"Asset Repair": "reversed_by_repair",
}
REVERSIBLE_DOCTYPES = tuple(REVERSAL_LINKS)


def standing_condition(doctype, alias):
	"""SQL: the row aliased `alias` (of `doctype`) stands — submitted and
	not reversed. Every reader that used docstatus = 1 for "still in force"
	uses this instead."""
	return f"({alias}.docstatus = 1 and ifnull({alias}.`{REVERSAL_LINKS[doctype]}`, '') = '')"


def standing_filters(doctype):
	"""frappe filters for the same rule."""
	return {"docstatus": 1, REVERSAL_LINKS[doctype]: ("is", "not set")}


def is_standing(doctype, name):
	return bool(frappe.db.exists(doctype, {"name": name, **standing_filters(doctype)}))


def reverse(doctype, name, posting_date=None, check_permission=True, date_gated=False):
	"""Reverse a posted asset document by its counter-document. The one
	entry point — the desk, the asset module and other apps all come here
	(CounterDocumentReversal.reverse for `check_permission` / `date_gated`)."""
	if doctype not in REVERSIBLE_DOCTYPES:
		frappe.throw(_("{0} is not reversed by counter-document.").format(doctype))
	doc = frappe.get_doc(doctype, name)
	if not isinstance(doc, CounterDocumentReversal):
		frappe.throw(_("{0} is not set up for reversal on this site.").format(doctype))
	return doc.reverse(posting_date=posting_date or nowdate(), check_permission=check_permission, date_gated=date_gated)

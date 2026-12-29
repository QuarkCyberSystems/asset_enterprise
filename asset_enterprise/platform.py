# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""What asset_enterprise registers with qcs_platform (Build 0.1 §8, step 4).

One adapter answers for the four asset transactions this app posts and
for a Stock Entry that a capitalization raised. The refusals it used to
throw from `immutability.py` and `overrides/stock_entry.py` are the same
words, returned as values. An Asset Value Adjustment, a Capitalized
Maintenance and a capitalized Asset Repair are never cancelled: native
cancel is refused WITH a route, Reverse (reversal.CounterDocumentReversal),
and their counter-documents carry the platform's reversal pair - this
module is their author (`reversal_doctypes`, §5.7). A Scrap Transaction
refuses in its controller.
`invoice_diff.pr_before_cancel` does invoice-diff work on a receipt's
cancel and stays a hook, declared here as a legacy effect hook.
"""

import frappe
from frappe import _

from asset_enterprise.reversal import REVERSIBLE_DOCTYPES
from qcs_platform.contracts import API_VERSION, Action, Refusal, Registration

try:  # Build 0.2 step 4
	from qcs_platform.contracts import CapabilityUse
except ImportError:  # a platform before step 4: get_registration fails naming the contract
	CapabilityUse = None

OWN = ("Asset Capitalization", "Asset Repair", "Asset Value Adjustment", "Scrap Transaction")

# doctype -> how to undo it instead of deleting (immutable ledger: a posted
# asset transaction is never removed - each has a reversal path that leaves
# both sides on the record; UAT 16/08/2026 deleted a capitalization and left
# the supersession trail naming a document that no longer existed)
REVERSAL_ROUTE = {
	"Asset Capitalization": _("use Reverse - a Reversal of Capitalized Maintenance posts the mirror"),
	"Asset Repair": _("use Reverse - a Reversal Repair posts the mirror"),
	"Asset Value Adjustment": _("use Reverse - a Reversal AVA posts the mirror"),
	"Scrap Transaction": _("restore the asset, or create a replacement asset"),
	# NOT Asset: frappe already refuses to delete a submitted one, and
	# cancelling a Purchase Receipt legitimately deletes the draft or
	# reversed assets it created
}


def _enterprise():
	from asset_enterprise.depreciation import enterprise_enabled

	return enterprise_enabled()


class AssetLedgerAdapter:
	app = "asset_enterprise"
	id = "asset.ledger"
	# a Journal Entry only when it was posted for an Asset Capitalization; a
	# Purchase Invoice only while a submitted repair or capitalization
	# consumes its cost (cross-app r4 X2)
	doctypes = OWN + ("Stock Entry", "Journal Entry", "Purchase Invoice")
	ledger_doctypes = ()
	# the platform installs its reversal pair here; this module authors it
	reversal_doctypes = REVERSIBLE_DOCTYPES

	def governs(self, doc):
		if not _enterprise():
			return False
		if doc.doctype in OWN:
			return True
		if doc.doctype == "Journal Entry":
			from asset_enterprise.merge import standing_capitalization

			return not doc.is_new() and bool(standing_capitalization(doc.name))
		if doc.doctype == "Purchase Invoice":
			from asset_enterprise.consumption import standing_consumers

			return not doc.is_new() and bool(standing_consumers(doc.name))
		# a Material Issue raised by an Asset Capitalization - or by a
		# capitalized Asset Repair - is an artefact of it, not an independent
		# document: only that transaction's reversal returns its stock
		if doc.get("asset_capitalization"):
			return True
		return bool(doc.get("asset_repair")) and _capitalized_repair(doc.asset_repair)

	def can_cancel(self, doc):
		if doc.doctype == "Journal Entry":
			from asset_enterprise.merge import standalone_reversal_refusal

			blocked = standalone_reversal_refusal(doc.name)
			return Refusal(title=blocked[0], message=blocked[1], owner=self.app) if blocked else None
		if doc.doctype == "Purchase Invoice":
			return self._consumed_invoice_refusal(doc)
		if doc.doctype in REVERSIBLE_DOCTYPES:
			return self._reverse_instead(doc)
		if doc.doctype != "Stock Entry":
			return None  # a Scrap Transaction refuses in its controller
		if not doc.get("asset_capitalization"):
			# a capitalized repair's issue (governs): the same rule, its
			# repair's reversal returns the stock (stock_return)
			return Refusal(
				title=_("Reverse the Repair"),
				message=_(
					"{0} was raised by Asset Repair {1} and cannot be cancelled or reversed on its own - "
					"the stock is returned by reversing that repair, which leaves both movements on the "
					"record."
				).format(doc.name, doc.asset_repair),
				owner=self.app,
			)
		# no route on purpose: the issue is not reversible by itself - the
		# capitalization's reversal returns the materials (through the
		# issue's own reversal document where its valuation offers one, else
		# a Material Receipt; stock_return.return_consumed_stock), and
		# cancelling the issue would return them a second time
		return Refusal(
			title=_("Reverse the Capitalization"),
			message=_(
				"{0} was raised by Asset Capitalization {1} and cannot be cancelled on its own - the "
				"materials are returned by reversing that capitalization, which leaves both movements "
				"on the record."
			).format(doc.name, doc.asset_capitalization),
			owner=self.app,
		)

	def _reverse_instead(self, doc):
		"""A posted asset transaction is reversed, never cancelled (GAP-030):
		the refusal carries Reverse as its route; a reversal entry or an
		already-reversed original refuses with none."""
		refusal = doc.cancel_refusal() if hasattr(doc, "cancel_refusal") else None
		if not refusal:
			return None  # not reversed this way: cancels natively
		title, message, offers_reverse = refusal
		route = self._reverse_action(doc) if offers_reverse else None
		return Refusal(title=title, message=message, owner=self.app, route=route)

	def _reverse_action(self, doc):
		"""Reverse, with its posting date asked first (contracts.Prompt):
		today by default; editable only for the company's Reversal Date
		Edit Role, decided here per user - reverse_document checks it again
		(assert_reversal_date)."""
		from frappe.utils import nowdate
		from qcs_platform.contracts import Prompt  # required as `action_prompt` (REQUIRES)

		from asset_enterprise.api import reversal_date_editable

		gate = reversal_date_editable(doc.company)
		if gate["editable"]:
			locked = ""
		elif gate["role"]:
			locked = _("Only the {0} role may change this date - the reversal posts today.").format(gate["role"])
		else:
			locked = _("No role is configured to change this date - the reversal posts today.")
		message = _(
			"A reversal entry posts the mirror of {0} on this date. {0} stays on the record, marked "
			"Reversed; its ledger entries remain posted."
		).format(doc.name)
		return Action(
			label=_("Reverse"),
			method="asset_enterprise.api.reverse_document",
			prompt=Prompt(
				title=_("Reverse {0}").format(_(doc.reversal_label or doc.doctype)),
				message=" ".join(filter(None, (message, doc.reversal_note()))),
				fields=(
					{
						"fieldname": "posting_date",
						"fieldtype": "Date",
						"label": _("Reversal Posting Date"),
						"reqd": 1,
						"default": nowdate(),
						"read_only": 0 if gate["editable"] else 1,
						"description": locked,
					},
				),
			),
		)

	def _consumed_invoice_refusal(self, doc):
		"""Core refuses cancelling an invoice a standing repair names
		(LinkExistsError); a reversal document of it (valuation's Create
		Cancellation) is refused the same way, with no route, so the
		platform vetoes it (D-038 shape): the repair or capitalization is
		reversed first, which gives the cost back to the invoice."""
		from asset_enterprise.consumption import standing_consumers

		consumers = standing_consumers(doc.name)
		if not consumers:
			return None
		return Refusal(
			title=_("Invoice Cost Capitalized"),
			message=_(
				"Purchase Invoice {0} cannot be cancelled or reversed while its cost stays capitalized by {1}. "
				"Reverse {2} first - its reversal gives the cost back to the invoice - then reverse the invoice."
			).format(
				doc.name,
				", ".join(f"{_(dt)} {name}" for dt, name in consumers),
				", ".join(name for _dt, name in consumers),
			),
			owner=self.app,
		)

	def can_delete(self, doc):
		if doc.doctype not in REVERSAL_ROUTE or doc.docstatus.is_draft():
			return None  # a draft posted nothing; a capitalization's issue is the stock owners' to judge
		return Refusal(
			title=_("Posted Documents Are Not Deleted"),
			message=_(
				"{0} {1} has been submitted and is part of the ledger - it cannot be deleted. To undo "
				"it, {2}. Deleting it would leave journal entries and depreciation schedules pointing "
				"at a document that no longer exists."
			).format(_(doc.doctype), doc.name, REVERSAL_ROUTE[doc.doctype]),
			owner=self.app,
		)

	def dependents(self, doc):
		return ()

	def actions(self, doc):
		if doc.doctype in REVERSIBLE_DOCTYPES:
			# the refusal's route is the first action (one dialog shape); the
			# form kit renders actions on a submitted document only
			refusal = doc.cancel_refusal() if hasattr(doc, "cancel_refusal") else None
			return (self._reverse_action(doc),) if refusal and refusal[2] else ()
		if doc.doctype == "Purchase Invoice":
			from asset_enterprise.consumption import standing_consumers

			return tuple(
				Action(label=_("Open {0} {1}").format(_(dt), name),
					route_to=f"/app/{frappe.scrub(dt).replace('_', '-')}/{name}", primary=False)
				for dt, name in standing_consumers(doc.name)[:3]
			)
		if doc.doctype == "Stock Entry" and doc.get("asset_capitalization"):
			return (
				Action(
					label=_("Open Asset Capitalization"),
					route_to=f"/app/asset-capitalization/{doc.asset_capitalization}",
					primary=False,
				),
			)
		if doc.doctype == "Stock Entry" and doc.get("asset_repair"):
			return (
				Action(
					label=_("Open Asset Repair"),
					route_to=f"/app/asset-repair/{doc.asset_repair}",
					primary=False,
				),
			)
		return ()

	def locked_fields(self, doc):
		return ()

	def views(self, doc):
		return ()

	def rows_may_change(self, row_doc):
		return False

	def posts_rows(self, doc):
		return False  # the capitalization posts; the issue's rows are core's or valuation's



def _capitalized_repair(name):
	"""A capitalized Asset Repair (not a Reversal Repair): its Material
	Issue's stock comes back only through the repair's reversal."""
	row = frappe.db.get_value("Asset Repair", name, ["docstatus", "capitalize_repair_cost", "transaction_type"], as_dict=True)
	return bool(row and row.docstatus == 1 and row.capitalize_repair_cost and row.get("transaction_type") != "Reversal")

# qcs_platform Build 0.2 step 4 (§4.10, §4.12): the purchase GL
# attribution, the receipt-asset keep rule and the depreciation-link rule
# are this app's functions on the platform's sockets (platform_sockets.py);
# the methods are the platform's.
PLATFORM_CONTRACT = "0.2"
PURCHASE_GL = "purchase_gl_post_processors"
RECEIPT_ASSETS = "receipt_asset_delete_policy"
# D-095: a receipt's Cancellation reverses the assets the receipt created
RECEIPT_REVERSAL = "receipt_reversal_assets"
DEPRECIATION_LINK = "depreciation_journal_link_policy"
# P8, the platform's GL voucher row: gl_attribution finds a purchase leg's
# line through the GL row's voucher_detail_no, which core leaves blank on
# the asset legs - without P8 the attribution finds no line and posts the
# leg unattributed, silently (seen on a site whose get_gl_dict drifted);
# and consumption reads every invoice line by it (end review 0.2 M-1).
GL_VOUCHER_ROW = "P8"
# the form kit's Action prompt: Reverse asks its posting date (D-086)
ACTION_PROMPT = "action_prompt"
# D-079: the Cost Allocation Handover reads and takes pending Asset positions
# through qcs_platform.handover (GA-0002-02 GAP-030)
HANDOVER_SOURCE = "handover_source"
# CAR-38 / D-111: a cost allocation run pushes Asset positions to this module's own handover
HANDOVER_RECEIVER = "handover_receiver"
# the platform's one test of a Cancellation (core.reversal.is_mirror): the
# fixed-asset unit rule, the refusal of a journal reversing a capitalization's
# and the receipt-reversal socket's use take a document for one only by it
CANCELLATION_MIRROR = "cancellation_mirror"
REQUIRES = (PURCHASE_GL, RECEIPT_ASSETS, RECEIPT_REVERSAL, DEPRECIATION_LINK, GL_VOUCHER_ROW, ACTION_PROMPT, HANDOVER_SOURCE,
	HANDOVER_RECEIVER, CANCELLATION_MIRROR)

PLATFORM_TOO_OLD = (
	"asset_enterprise is written against qcs_platform contract {0} (Build 0.2 step 4 or later: the purchase GL, "
	"receipt-asset and depreciation-link sockets); this qcs_platform predates it. Upgrade qcs_platform together "
	"with this app and project_accounting of the same step, then migrate (Build 0.2 §6.3)."
)


def capability_uses():
	"""Which postings rely on which socket (step-0 review S-1), answered on
	the document being posted or cancelled - new ones included. The rule
	(end review 0.2 M-1): a use covers every document whose ledger rows this
	app later READS through the capability, not only the ones it writes or
	attributes at submit, and every rebuilder of those rows.
	- every receipt / invoice on an Enterprise Assets site: P8 (submit) -
	  `consumption` keys each invoice line on its GL row's
	  `voucher_detail_no` (a capitalizing repair or maintenance consumes
	  the line, a debit note nets against it), and without P8 a two-row
	  service invoice posts one merged row with no line;
	- a receipt / invoice with a fixed-asset row: its GL's asset legs
	  (submit: the purchase GL socket), its assets on cancel;
	- a receipt's Cancellation with a fixed-asset row: the original's
	  assets, reversed as it is submitted (D-095);
	- a Depreciation Entry journal with an asset row: its schedule-row link
	  (submit);
	- a repost on an Enterprise Assets site: it rebuilds reached receipts'
	  and invoices' GL through `get_gl_entries` and `get_gl_dict` (submit);
	- a Landed Cost Voucher with the Immutable Ledger off on an Enterprise
	  Assets site: it rebuilds its receipts' GL inside its own submit and
	  cancel (upstream `update_landed_cost` -> `make_gl_entries`; with the
	  ledger on it goes through a repost, gated above) (end review 0.2 S-1)."""
	from asset_enterprise import platform_sockets as ps

	purchases = ("Purchase Receipt", "Purchase Invoice")
	return (
		CapabilityUse(doctypes=purchases, names=(GL_VOUCHER_ROW,), events=("submit",), applies=ps.enterprise_site),
		CapabilityUse(doctypes=purchases, names=(PURCHASE_GL,), events=("submit",), applies=ps.purchase_with_asset_rows),
		CapabilityUse(doctypes=purchases, names=(RECEIPT_ASSETS,), events=("cancel",), applies=ps.purchase_with_asset_rows),
		CapabilityUse(doctypes=("Purchase Receipt",), names=(RECEIPT_REVERSAL,), events=("submit",), applies=ps.receipt_cancellation_with_asset_rows),
		CapabilityUse(doctypes=("Journal Entry",), names=(DEPRECIATION_LINK,), events=("submit",), applies=ps.depreciation_journal),
		CapabilityUse(
			doctypes=("Repost Item Valuation", "Repost Accounting Ledger"),
			names=(PURCHASE_GL, GL_VOUCHER_ROW),
			events=("submit",),
			applies=ps.enterprise_site,
		),
		CapabilityUse(
			doctypes=("Landed Cost Voucher",),
			names=(PURCHASE_GL, GL_VOUCHER_ROW),
			events=("submit", "cancel"),
			applies=ps.landed_cost_rebuilds_gl,
		),
	)


def _posting():
	from asset_enterprise import ae_events

	return ae_events.registration() if ae_events.enabled() else None


def get_registration():
	from asset_enterprise.allocation_handover import AssetReceiver
	from asset_enterprise.right_of_use import RightOfUseReceiver

	try:
		return Registration(
			app="asset_enterprise",
			api_version=API_VERSION,
			ledger_adapters=(AssetLedgerAdapter(),),
			legacy_hooks=(("Purchase Receipt", "before_cancel"),),
			requires=REQUIRES,
			platform_contract=PLATFORM_CONTRACT,
			capability_uses=capability_uses(),
			handover_receivers=(AssetReceiver(), RightOfUseReceiver()),
			# lease spec §11.3 (R5-2, R5-3): the AVA, the scrap and the right-of-use
			# acquisition post as accounting events under their own document
			posting=_posting(),
			gl_vouchers=(("Asset Value Adjustment", None), ("Scrap Transaction", None), ("Asset", "Asset")),
		)
	except TypeError as exc:
		# a platform before Build 0.2 step 4 has no capability_uses (before
		# step 0, no requires / platform_contract either): the registration
		# fails - the site fails closed (D-036) - naming why
		raise frappe.ValidationError(PLATFORM_TOO_OLD.format(PLATFORM_CONTRACT)) from exc

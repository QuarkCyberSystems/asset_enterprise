import frappe
from frappe import _
from frappe.utils import flt, getdate

from asset_enterprise.overrides.asset_category import is_control_category

from erpnext.assets.doctype.asset.asset import Asset


class EnterpriseAsset(Asset):
	"""GA-0005-01 v2.14 Asset overrides.

	- GAP-001: suspense JE on submit of an existing asset (TCC Addition,
	  Existing-Asset Opening) — DR FA cost / CR Accum opening / CR Asset
	  Suspense NBV.
	- GAP-002: available-for-use date required only when depreciation is
	  on AND the category is not on the receiving-date basis.
	- GAP-003: category flag `calculate_from_receiving_date` makes the
	  linked PR posting date the depreciation start basis.
	- GAP-009: parent_asset tree must stay acyclic (VR-009).
	- GAP-016 Path 2: two-way replacement link on submit.
	- GAP-027 / VR-031: reversal of an Asset with posted depreciation is
	  blocked — the user reverses each depreciation JE via GA-0001-01
	  first. No auto-cascade, per the 2026-07-14 meeting.
	"""

	def _validate_group_node(self):
		"""GAP-036: a grouping asset is a container, not a machine."""
		if not self.get("is_group_node"):
			return
		if self.get("calculate_depreciation"):
			frappe.throw(
				_(
					"{0} is a Grouping Asset — it holds no value, so it cannot "
					"depreciate. Untick Calculate Depreciation."
				).format(self.name or self.asset_name)
			)
		if flt(self.get("net_purchase_amount")) or flt(self.get("purchase_amount")):
			frappe.throw(
				_(
					"{0} is a Grouping Asset — leave the purchase amount empty. The "
					"value belongs to the physical assets grouped underneath it."
				).format(self.name or self.asset_name)
			)
		if self.get("purchase_receipt") or self.get("purchase_invoice"):
			frappe.throw(
				_("A Grouping Asset is not purchased — clear the receipt and invoice.")
			)
		# Zero, never None: core arithmetic adds these fields straight into
		# totals and a None blows up with "unsupported operand type(s)".
		self.net_purchase_amount = 0
		self.purchase_amount = 0
		self.gross_purchase_amount = 0
		self.opening_accumulated_depreciation = 0
		self.asset_quantity = self.get("asset_quantity") or 1
		self.set("finance_books", [])

	def validate_asset_values(self):
		"""GAP-036: core throws "Net Purchase Amount is mandatory" for every
		non-composite asset — a hard-coded Python check, not a form rule, so
		no property setter reaches it. A grouping asset holds no value by
		definition; the rest of core's checks concern purchase documents and
		depreciation, neither of which a container has."""
		if self.get("is_group_node"):
			if not self.asset_category and self.item_code:
				self.asset_category = frappe.get_cached_value(
					"Item", self.item_code, "asset_category"
				)
			return
		return super().validate_asset_values()

	def get_status(self):
		"""CH-26: a source merged into a composite stays submitted with
		status "Disposed". Core re-derives the status from the depreciation
		counters on every set_status() — an Asset Value Adjustment calls it
		— and turned the source back into "Submitted", after which an
		invoice difference was capitalized onto it instead of being
		expensed (client, 27/09, ACC-ASS-2026-00043). The merge link is
		the fact; the status follows it."""
		if self.docstatus == 1 and self.get("merged_into_asset"):
			return "Disposed"
		status = super().get_status()
		# Client, 28/09 (FA-009): core says "Submitted" for a submitted
		# asset with depreciation off, whether it is waiting for its
		# depreciation to be set up (a receipt asset, CH-30) or belongs to
		# a class that never depreciates. Only core's plain "Submitted"
		# is refined — Scrapped and the depreciated statuses stand.
		if status == "Submitted" and not self.calculate_depreciation and self._enterprise():
			from asset_enterprise.status import not_depreciating_status

			return not_depreciating_status(self.asset_category)
		return status

	def validate_cancellation(self):
		"""Core allows a cancel only from "Submitted", "Partially
		Depreciated" or "Fully Depreciated". The two not-depreciating
		statuses (FA-009) are "Submitted" in core's terms, so they are
		checked as that — otherwise the receipt-cancel cascade (GAP-004.4)
		and the cancel of an asset with nothing posted (GAP-027) would be
		refused for a status, not a reason."""
		from asset_enterprise.status import NOT_DEPRECIATING

		if self.status not in NOT_DEPRECIATING:
			return super().validate_cancellation()
		status, self.status = self.status, "Submitted"
		try:
			super().validate_cancellation()
		finally:
			self.status = status

	def validate(self):
		from asset_enterprise.control_category import configure_asset
		configure_asset(self)
		self._validate_group_node()
		if self._enterprise():
			self._apply_receiving_date_basis()
			self._default_first_posting_dates()
			# Depreciation without a start basis: core's draft-schedule
			# build crashes on an empty AFU, so the VR-002 error fires
			# here. AFU stays optional in the two designed cases (no
			# depreciation; receiving-date basis, derived above).
			if (
				self.calculate_depreciation
				and not self.available_for_use_date
				and self.asset_type != "Composite Component"
				and not self._receiving_date_basis()
			):
				frappe.throw(_("Available for use date is required (VR-002)."))
			self._validate_tree_acyclic()
			self._validate_pr_row_allocation()
			self._capture_acquisition_cost_center()
		super().validate()

	def _capture_acquisition_cost_center(self):
		"""Freeze where the gross cost was booked, once.

		`cost_center` is the centre the asset sits in TODAY — Asset
		Movement rewrites it on every transfer. The balance-sheet legs
		need the centre the cost actually landed in, so it is captured
		here while the two still agree and never rewritten afterwards.
		"""
		if not self.get("acquisition_cost_center"):
			from asset_enterprise.gl_attribution import acquisition_cost_center

			self.acquisition_cost_center = acquisition_cost_center(self)

	def _validate_pr_row_allocation(self):
		"""VR-004 (Phase 11b): over-allocation check at the Asset level —
		covers assets linked or revalued after PR submit. TC-006 states
		the rule in UNITS ("total asset quantity (6) exceeds purchased
		quantity (5)"); the amount side catches revaluation cases the
		unit count cannot see. Both are enforced. The value ceiling is what
		the row capitalised — charges and landed cost included, as core
		values the assets (client, 28/09, FA-010)."""
		row_name = self.get("purchase_receipt_item")
		if not row_name or self.docstatus == 2:
			return
		row = frappe.db.get_value(
			"Purchase Receipt Item",
			row_name,
			["base_net_amount", "item_tax_amount", "landed_cost_voucher_amount", "idx", "qty"],
			as_dict=True,
		)
		if not row:
			return

		# --- unit side (TC-006 / VR-004 as worded)
		if flt(row.qty):
			other_units = flt(
				frappe.db.sql(
					"""select coalesce(sum(case when ifnull(asset_quantity, 0) = 0 then 1
					                            else asset_quantity end), 0)
					   from `tabAsset`
					   where purchase_receipt_item = %s and docstatus < 2 and name != %s""",
					(row_name, self.name or ""),
				)[0][0]
			)
			total_units = other_units + (flt(self.get("asset_quantity")) or 1)
			if total_units > flt(row.qty):
				frappe.throw(
					_(
						"Total asset quantity ({0}) linked to Purchase Receipt Item "
						"exceeds purchased quantity ({1}) (VR-004)."
					).format(flt(total_units), flt(row.qty))
				)

		from asset_enterprise.invoice_diff import pr_row_capitalised_value

		row_value = pr_row_capitalised_value(row)
		if not row_value:
			return
		others = flt(
			frappe.db.sql(
				"""select coalesce(sum(net_purchase_amount), 0) from `tabAsset`
				   where purchase_receipt_item = %s and docstatus < 2 and name != %s""",
				(row_name, self.name or ""),
			)[0][0]
		)
		from asset_enterprise.invoice_diff import value_tolerance

		count = 1 + frappe.db.count(
			"Asset",
			{"purchase_receipt_item": row_name, "docstatus": ("<", 2), "name": ("!=", self.name or "")},
		)
		if others + flt(self.net_purchase_amount) > row_value + value_tolerance(count):
			frappe.throw(
				_(
					"Total value of assets linked to Purchase Receipt row {0} "
					"({1}) exceeds the row's value {2}, amount plus charges and "
					"landed cost (VR-004)."
				).format(row.idx, others + flt(self.net_purchase_amount), row_value)
			)

	def validate_update_after_submit(self):
		from asset_enterprise.control_category import configure_asset
		configure_asset(self)
		# Submitted-doc saves skip validate() — re-run the tree check so
		# a parent_asset edit after submit cannot create a cycle (VR-009).
		super().validate_update_after_submit()
		if self._enterprise():
			self._validate_tree_acyclic()
			self._guard_merge_log()

	def on_update(self):
		previous_submission = frappe.flags.get("ae_asset_submission")
		if self._action == "submit":
			frappe.flags.ae_asset_submission = self.name
		try:
			super().on_update()
		finally:
			frappe.flags.ae_asset_submission = previous_submission
		self._sync_asset_tree()

	def on_update_after_submit(self):
		parent_hook = getattr(super(), "on_update_after_submit", None)
		if parent_hook:
			parent_hook()
		self._sync_asset_tree()

	def _sync_asset_tree(self):
		"""GAP-009: the Asset Tree doctype mirrors parent_asset links
		for the native Tree View."""
		if not self._enterprise() or not (
			self.get("parent_asset")
			or frappe.db.exists("Asset Tree", {"child_asset": self.name})
		):
			return
		try:
			from asset_enterprise.asset_enterprise.doctype.asset_tree.asset_tree import (
				sync_asset_tree,
			)

			sync_asset_tree(self.name)
		except Exception:
			frappe.log_error(
				title=f"asset_tree sync failed: {self.name}", message=frappe.get_traceback()
			)

	def _guard_merge_log(self):
		"""VR-039 (Phase 11b): Merge Log rows change only through
		Capitalization submit/reverse and component scrap — direct edits
		via UI/API are rejected server-side."""
		if self.flags.get("via_capitalization"):
			return
		db_rows = {
			r.name: (r.merged_source_asset, r.merged_via_capitalization, r.status)
			for r in frappe.get_all(
				"Composite Merge Log Entry",
				filters={"parent": self.name},
				fields=["name", "merged_source_asset", "merged_via_capitalization", "status"],
			)
		}
		doc_rows = {
			r.name: (r.merged_source_asset, r.merged_via_capitalization, r.status)
			for r in (self.get("merge_log") or [])
			if r.name
		}
		added = [r for r in (self.get("merge_log") or []) if not r.name]
		if added or db_rows != doc_rows:
			frappe.throw(
				_(
					"Composite Merge Log rows are system-maintained (VR-039) — they "
					"change only via Asset Capitalization submit/reversal or component "
					"scrap, never by direct edit."
				)
			)

	def validate_in_use_date(self):
		"""GAP-002: optional on save; on submit required only when
		calculate_depreciation=1 AND not receiving-date basis."""
		if not self._enterprise():
			return super().validate_in_use_date()

		if not self.available_for_use_date:
			if (
				self.calculate_depreciation
				and self.asset_type != "Composite Component"
				and not self._receiving_date_basis()
			):
				frappe.throw(_("Available for use date is required (VR-002)."))
			return

		for d in self.finance_books:
			if getdate(d.depreciation_start_date) < getdate(self.available_for_use_date):
				frappe.throw(
					_(
						"Depreciation Row {0}: Depreciation Posting Date cannot be before "
						"Available-for-use Date"
					).format(d.idx),
					title=_("Incorrect Date"),
				)

	def _default_first_posting_dates(self):
		"""The first depreciation posts at the end of the month the asset
		went into service (client, 27/09, FA-007). Core seeds the row from
		the Asset Category's stored date — one calendar date for every
		asset of the category — so an asset in service in February first
		posted in whatever month that date fell. That seed, or an empty
		date, is replaced here. Core's other seed, today (a category with
		no date), cannot be told apart from a date the caller chose on
		purpose, so the server keeps it; the form replaces it when the
		finance book is filled (public/js/asset.js)."""
		if self.docstatus != 0 or not self.calculate_depreciation or not self.available_for_use_date:
			return
		from frappe.utils import get_last_day

		seeded = {}
		if self.asset_category:
			for d in frappe.get_cached_doc("Asset Category", self.asset_category).finance_books:
				seeded[d.finance_book or ""] = d.depreciation_start_date and getdate(d.depreciation_start_date)
		month_end = get_last_day(self.available_for_use_date)
		for row in self.finance_books:
			current = row.depreciation_start_date and getdate(row.depreciation_start_date)
			if not current or current == seeded.get(row.finance_book or ""):
				row.depreciation_start_date = month_end

	def validate_depreciation_start_date(self, row):
		"""Core also refuses a first posting before the PURCHASE date. An
		existing asset may be in service before the date its purchase was
		recorded; its depreciation counts from the in-service date, so
		core's floor pushed the first posting into the purchase month and
		folded the earlier days into it (client, 27/09, ACC-ASS-2026-00040:
		in service 15/02, purchase 31/03, first row 31/03). Here the floor
		is the available-for-use date — for every other asset core already
		keeps that on or after the purchase date."""
		if not self._enterprise() or not self.available_for_use_date or not row.depreciation_start_date:
			return super().validate_depreciation_start_date(row)
		if getdate(row.depreciation_start_date) < getdate(self.available_for_use_date):
			frappe.throw(
				_("Row #{0}: Next Depreciation Date cannot be before Available-for-use Date").format(
					row.idx
				)
			)

	def _receiving_date_basis(self):
		return self.get("asset_category") and frappe.db.get_value(
			"Asset Category", self.asset_category, "calculate_from_receiving_date"
		)

	def _apply_receiving_date_basis(self):
		"""GAP-003: PR posting date becomes the start basis when the
		category flag is on and the user left the AFU date empty."""
		if (
			self.available_for_use_date
			or not self.get("purchase_receipt")
			or not self._receiving_date_basis()
		):
			return
		pr = frappe.db.get_value(
			"Purchase Receipt", self.purchase_receipt, ["posting_date", "docstatus"], as_dict=True
		)
		# VR-003 (Phase 11b): only a SUBMITTED receipt provides the basis.
		if pr and pr.docstatus != 1:
			frappe.throw(
				_(
					"Receiving-date depreciation basis requires the linked Purchase "
					"Receipt {0} to be submitted (VR-003)."
				).format(self.purchase_receipt)
			)
		if pr and pr.posting_date:
			self.available_for_use_date = pr.posting_date

	def _validate_tree_acyclic(self):
		"""GAP-009 / VR-009: parent_asset must not point into the asset's
		own descendant chain."""
		parent = self.get("parent_asset")
		seen = {self.name}
		while parent:
			if parent in seen:
				frappe.throw(
					_(
						"Parent Asset {0} is a descendant of {1} — the asset tree must "
						"stay acyclic (VR-009)."
					).format(self.parent_asset, self.name)
				)
			seen.add(parent)
			parent = frappe.db.get_value("Asset", parent, "parent_asset")

	def validate_make_gl_entry(self):
		"""Client ticket TSK-2026-00735, reopened 08/10: a Control Category
		asset is expensed by its receipt, so there is nothing to move at
		submit. Core still moves cost from the CWIP account to the Fixed
		Asset account whenever the receipt posted to the category's CWIP
		account, CWIP accounting on or off; on a control category whose
		columns all hold the same expense account that is Dr X / Cr X, which
		nets to nothing and fails with "Incorrect number of General Ledger
		Entries" (ACC-ASS-2026-00327)."""
		if is_control_category(self.asset_category):
			return False
		return super().validate_make_gl_entry()

	def on_submit(self):
		super().on_submit()
		# §3.2: core's booking GL is absorbed by the TCC like every other
		# financial event (must follow super(), which posts it).
		self._record_acquisition_treatment()
		if self._enterprise():
			# Monetary schedule bases must see the posted opening GL.
			self._post_existing_asset_opening()
		# VR-005 / TC-006: the receipt row is flagged as soon as a live
		# asset references it. The PR-submit hook only sees assets that
		# already existed, so an asset created against the row later
		# (the manual path) left the flag off.
		if self._enterprise() and self.get("purchase_receipt_item"):
			frappe.db.set_value(
				"Purchase Receipt Item",
				self.purchase_receipt_item,
				"asset_linked",
				1,
				update_modified=False,
			)
		if self._enterprise() and self.calculate_depreciation:
			# §4.3 (v2.16 CH-12): core spreads the initial schedule over the
			# real calendar span, so rows inside a leap year get a different
			# daily rate. Rebuild under the normative rule (uniform rate,
			# matching the client xlsx). Posted rows are preserved.
			from asset_enterprise.depreciation import apply_daycount_rule

			apply_daycount_rule(
				self.name, reason=_("§4.3 day-count rule applied at submit")
			)
		if self.get("replacement_of_asset"):
			# GAP-016 Path 2: two-way link once the replacement goes live.
			frappe.db.set_value(
				"Asset",
				self.replacement_of_asset,
				"replaced_by_asset",
				self.name,
				update_modified=False,
			)
			# §5.2 (Phase 11b): both sides of the recovery trail get a
			# history row.
			from asset_enterprise.tcc import add_snapshot_activity

			add_snapshot_activity(
				self.name,
				_("Created as replacement of disposed Asset {0} (GAP-016 Path 2).").format(
					self.replacement_of_asset
				),
				transaction_type="Replacement",
			)
			add_snapshot_activity(
				self.replacement_of_asset,
				_("Replaced by Asset {0} (GAP-016 Path 2).").format(self.name),
				transaction_type="Replacement",
			)

	def _is_opening_balance_asset(self):
		if self.get("is_group_node"):
			return False  # GAP-036: a container has nothing to open
		"""GAP-001 scope in ERPNext v16.

		v15's `is_existing_asset` checkbox was REPLACED in v16 by
		`asset_type = "Existing Asset"` (core forbids a Purchase Invoice
		against one, skips purchase-document mapping, and exempts it from
		the CWIP "create a PR/PI" requirement). That is the primary
		signal.

		An asset with NO asset_type and NO purchase document is also an
		opening-balance asset in substance: core books no GL for it
		(`validate_make_gl_entry` returns False), so without GAP-001 it
		would sit on the register with no accounting at all.

		Excluded either way: composite assets/components (core posts
		their capitalization GL), purchase-document-backed assets (the
		PR/PI books the value), reclassification targets (our §12.13 JE
		is the booking), and anything core already booked.
		"""
		asset_type = self.get("asset_type")
		if asset_type in ("Composite Asset", "Composite Component"):
			return False
		if (
			self.get("purchase_receipt")
			or self.get("purchase_invoice")
			or self.get("reclassified_from")
			or self.get("booked_fixed_asset")
		):
			return False
		return asset_type == "Existing Asset" or not asset_type

	def _record_acquisition_treatment(self):
		"""§3.2 Scope of TCC Absorption: "Asset submit (booking) ->
		Addition handler".

		A PURCHASED asset books its GL through core's
		`asset.py:make_gl_entries`, and the design routes that booking
		through the TCC like every other financial event. Only the
		opening-balance path (GAP-001) recorded a treatment, so an asset
		acquired through a Purchase Receipt carried NONE: no acquisition
		row in its history, and nothing for a receipt reversal to pair
		(client, 24/08 — surfaced by GAP-004.4 / TC-007).

		The trigger is the PURCHASE DOCUMENT, not core's own booking JE:
		that JE is only the CWIP -> Fixed Asset transfer, so with CWIP
		accounting off (as here) it never fires and the acquisition GL
		sits on the receipt itself. Either way the acquisition happened
		and the TCC has to carry it, so the treatment points at the
		purchase document as its voucher.

		Assets that acquire value another way are skipped: an
		opening-balance asset has GAP-001's treatment, a reclassification
		target has "Reclassification — In", a composite gets its Addition
		from the capitalization.

		Derived values already read net_purchase_amount, so this is an
		audit record + voucher link and its deltas stay zero, the same
		shape GAP-001 uses.
		"""
		if not self._enterprise():
			return
		voucher_type, voucher_no = None, None
		for dt, field in (("Purchase Receipt", "purchase_receipt"),
		                  ("Purchase Invoice", "purchase_invoice")):
			if self.get(field):
				voucher_type, voucher_no = dt, self.get(field)
				break
		if not voucher_no:
			return
		if self._is_opening_balance_asset() or self.get("reclassified_from"):
			return
		if frappe.db.exists(
			"Financial Treatment",
			{"asset": self.name, "transaction_category": "Addition", "status": "Posted"},
		):
			return

		from asset_enterprise import tcc

		tcc.apply(
			source_doc=("Asset", self.name),
			category="Addition",
			transaction_type="Asset Acquisition",
			asset=self.name,
			posting_date=self.get("available_for_use_date") or self.get("purchase_date"),
			amount=flt(self.net_purchase_amount),
			# The acquisition GL lives on the purchase document, not on a
			# Journal Entry, so the treatment points at that voucher.
			voucher_type=voucher_type,
			voucher_no=voucher_no,
		)

	def _reverse_acquisition_treatment(self):
		"""Pair the acquisition treatment when the asset is reversed.
		Core reverses the booking GL itself (make_reverse_gl_entries), so
		this only closes the TCC side."""
		ft = frappe.db.get_value(
			"Financial Treatment",
			{
				"asset": self.name,
				"transaction_type": "Asset Acquisition",
				"status": "Posted",
			},
			"name",
		)
		if not ft:
			return
		from asset_enterprise import tcc

		self.ignore_linked_doctypes = tuple(
			set(tuple(self.get("ignore_linked_doctypes") or ()))
			| {"GL Entry", "Journal Entry", "Financial Treatment", "Asset Activity"}
		)
		tcc.reverse(ft, ("Asset", self.name))

	def _post_existing_asset_opening(self):
		"""GAP-001: auto-JE via TCC Addition (Existing-Asset Opening).

		Only for existing assets brought in without purchase documents —
		purchased assets get their booking GL from the PR/PI flow.
		"""
		if not self._is_opening_balance_asset():
			return

		from asset_enterprise import tcc
		from asset_enterprise.accounts import get_enterprise_account
		from asset_enterprise.rounding import fa_module_round

		gross = flt(self.net_purchase_amount)
		if gross <= 0:
			return
		opening_accum = flt(self.opening_accumulated_depreciation)
		nbv = fa_module_round(gross - opening_accum, self.company)

		aca = frappe.db.get_value(
			"Asset Category Account",
			{"parent": self.asset_category, "company_name": self.company},
			["fixed_asset_account", "accumulated_depreciation_account"],
			as_dict=True,
		)
		if not aca:
			frappe.throw(
				_("Asset Category Account missing for {0} / {1}").format(
					self.asset_category, self.company
				)
			)
		# IFRS 16 (lease spec §11.2): a right-of-use asset is booked as
		# acquired from the lease's clearing account, on the commencement
		# date (its purchase date), carrying the lease's dimensions
		rou_clearing = self.get("right_of_use_clearing_account")
		# Throws VR-001-style when unconfigured (TC-002).
		suspense = rou_clearing or get_enterprise_account("asset_suspense_account", self.company, self.asset_category)
		from asset_enterprise.gl_attribution import dimension_fields

		rou_dims = {f: self.get(f) for f in dimension_fields("Journal Entry Account") if rou_clearing and self.get(f)}

		accounts = [
			{
				"account": aca.fixed_asset_account,
				"debit_in_account_currency": gross,
				"cost_center": self.get("cost_center"),
				"reference_type": "Asset",
				"reference_name": self.name,
			}
		]
		if opening_accum:
			accounts.append(
				{
					"account": aca.accumulated_depreciation_account,
					"credit_in_account_currency": opening_accum,
					"reference_type": "Asset",
					"reference_name": self.name,
				}
			)
		if nbv:
			accounts.append(
				{
					"account": suspense,
					"credit_in_account_currency": nbv,
					"cost_center": self.get("cost_center"),
					"reference_type": "Asset",
					"reference_name": self.name,
					**rou_dims,
				}
			)

		from asset_enterprise import ae_events

		if rou_clearing and ae_events.enabled():
			# lease spec §11.3: a right-of-use asset's acquisition posts as an
			# event under the Asset, on the commencement date; not an opening balance
			posting_date = self.get("purchase_date") or self.get("available_for_use_date")
			event = ae_events.post_acquisition(self, gross, opening_accum, aca.fixed_asset_account,
				aca.accumulated_depreciation_account, rou_clearing, posting_date, offset_dims=rou_dims,
				remark=_("Right-of-use recognition of {0} from {1}").format(self.name, self.get("raised_by_document")))
			tcc.apply(source_doc=("Asset", self.name), category="Addition", transaction_type="Existing-Asset Opening",
				asset=self.name, posting_date=posting_date, amount=gross, voucher_type="Accounting Event", voucher_no=event)
			return

		je = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"voucher_type": "Journal Entry",
				# opening-style booking: excluded from the Fixed Asset
				# Register's adjustment map (it is not a revaluation)
				# A control category's booking IS the expense charge, not an
				# opening balance — and core refuses P&L accounts in an
				# Opening Entry (GAP-037, found by E-28).
				"is_opening": "No" if is_control_category(self.asset_category) else "Yes",
				"company": self.company,
				"posting_date": (self.get("purchase_date") if rou_clearing else None)
				or self.get("available_for_use_date") or frappe.utils.nowdate(),
				"user_remark": _("Right-of-use recognition of {0} from {1}").format(self.name, self.get("raised_by_document"))
				if rou_clearing else _("Existing-Asset Opening for {0} (GAP-001)").format(self.name),
				"accounts": accounts,
			}
		)
		je.flags.ignore_permissions = True
		je.submit()

		# Values already carry net_purchase_amount and the opening accum —
		# the FT is the audit record + JE link, so deltas stay zero.
		tcc.apply(
			source_doc=("Asset", self.name),
			category="Addition",
			transaction_type="Existing-Asset Opening",
			asset=self.name,
			posting_date=je.posting_date,
			amount=gross,
			journal_entry=je.name,
		)

	def on_cancel(self):
		if self._enterprise():
			self._block_when_depreciation_posted()
			self._reverse_existing_asset_opening()
			self._reverse_acquisition_treatment()
		# The asset reversal is the ONE flow allowed to cancel this
		# asset's schedules (core does it inside on_cancel); the
		# schedule guard reads this flag.
		frappe.flags.ae_asset_reversal = self.name
		try:
			super().on_cancel()
		finally:
			frappe.flags.ae_asset_reversal = None
		if self._enterprise():
			# Core just overwrote ignore_linked_doctypes with its own
			# tuple — re-extend it so the mirror JE / FT / Activity rows
			# created above don't trip the post-cancel link check. The
			# superseded schedule generations stay submitted as the
			# asset's history (GAP-031); a depreciation reversal leaves
			# one behind (§4.9.1).
			self.ignore_linked_doctypes = tuple(
				set(tuple(self.get("ignore_linked_doctypes") or ()))
				| {"GL Entry", "Journal Entry", "Financial Treatment", "Asset Activity",
				   "Scrap Transaction", "Asset Depreciation Schedule", "Accounting Event"}
			)
			# VR-005 (Phase 11b): clear the PR row flag once no live
			# assets remain against it.
			row_name = self.get("purchase_receipt_item")
			if row_name and not frappe.db.exists(
				"Asset", {"purchase_receipt_item": row_name, "docstatus": ("<", 2)}
			):
				frappe.db.set_value(
					"Purchase Receipt Item", row_name, "asset_linked", 0, update_modified=False
				)

	def _reverse_existing_asset_opening(self):
		"""§12.2 reversal (Phase 11 F4): the GAP-001 opening JE is a
		standalone Journal Entry that core's asset-cancel reversal never
		touches — mirror it and pair the Addition FT."""
		ft = frappe.db.get_value(
			"Financial Treatment",
			{
				"asset": self.name,
				"transaction_type": "Existing-Asset Opening",
				"status": "Posted",
			},
			["name", "journal_entry"],
			as_dict=True,
		)
		if not ft:
			return
		from asset_enterprise import tcc

		if not ft.journal_entry:
			# an acquisition posted as an event (its own voucher, never the
			# Asset's, which core's cancel reverses wholesale): the engine
			# reversal, on the day of the reversal (LDR-26), under its own
			# reversal event; the treatments pair on it
			from asset_enterprise import ae_events

			self.ignore_linked_doctypes = tuple(
				set(tuple(self.get("ignore_linked_doctypes") or ()))
				| {"GL Entry", "Journal Entry", "Financial Treatment", "Asset Activity", "Accounting Event"}
			)
			on_date = frappe.flags.get("ae_reversal_date") or frappe.utils.nowdate()
			reversed_by = ae_events.reverse("Asset", self.name, "Asset", self.name, on_date,
				narration=_("Reversal of the acquisition of {0} (asset reversal)").format(self.name))
			if reversed_by:
				tcc.reverse(ft.name, ("Asset", self.name), posting_date=on_date, voucher_type="Accounting Event",
					voucher_no=reversed_by[0])
			return
		from asset_enterprise.restore import _mirror_je

		self.ignore_linked_doctypes = tuple(
			set(tuple(self.get("ignore_linked_doctypes") or ()))
			| {"GL Entry", "Journal Entry", "Financial Treatment", "Asset Activity"}
		)
		mirror = _mirror_je(
			ft.journal_entry,
			_("Reversal of Existing-Asset Opening for {0} (asset reversal)").format(self.name),
		)
		tcc.reverse(ft.name, ("Asset", self.name), journal_entry=mirror)
		self.add_comment(
			"Comment",
			_("Existing-Asset Opening JE {0} reversed via {1}; original stays posted.").format(
				ft.journal_entry, mirror
			),
		)

	def onload(self):
		if hasattr(super(), "onload"):
			super().onload()
		# FA-012 (client, 29/09): the desk's Cancel first offers "Cancel
		# All" for the linked invoice, movement and value adjustment and
		# cancels those in a request of its own — only then is the asset
		# refused. The form reads this and refuses Cancel up front.
		if self.docstatus == 1 and self._enterprise():
			self.set_onload("ae_cancel_refusal", self.cancel_refusal())
		# FA-735 (client, 06/10): a Control Category asset is expensed on
		# purchase and never depreciates; the form says so
		if self._enterprise() and is_control_category(self.asset_category):
			self.set_onload("ae_expensed", 1)
		# FA-017 (client, 12/10): the asset's Project field is the project it
		# was ACQUIRED under; the form also says where it sits now
		elif self.docstatus == 1 and self._enterprise():
			from asset_enterprise.depreciation import current_attribution

			self.set_onload("ae_attribution", current_attribution(self.name))

	def cancel_refusal(self):
		"""Why this asset may not be cancelled (GAP-027 / VR-031), or None."""
		try:
			self._block_when_depreciation_posted()
		except frappe.ValidationError as e:
			frappe.clear_last_message()
			return str(e)
		return None

	def _block_when_depreciation_posted(self):
		"""GAP-027 / VR-031: block reversal while LIVE depreciation
		exists — schedule-linked JEs AND manual depreciation JEs
		(Phase 11 F3). A JE already reversed per GA-0001-01 (a live JE
		points back via reversal_of) no longer counts (TC-042c)."""
		from asset_enterprise.api import live_depreciation_entries

		live = live_depreciation_entries(self.name)
		if live:
			frappe.throw(
				_(
					"Asset has {0} posted depreciation entries. Asset reversal under the "
					"immutable ledger requires reversal of these depreciation entries first. "
					"Reverse the linked depreciation JEs (via Reversal Journal Entry per "
					"GA-0001-01) before retrying asset reversal, OR contact accounts to "
					"handle the cleanup."
				).format(len(live))
			)

	@staticmethod
	def _je_is_reversed(je_name):
		"""True when a live GA-0001-01 Reversal JE points at this JE.
		Sites without the reversal_of field treat every JE as live."""
		if not frappe.get_meta("Journal Entry").has_field("reversal_of"):
			return False
		return bool(
			frappe.db.exists("Journal Entry", {"reversal_of": je_name, "docstatus": 1})
		)

	def delete_depreciation_entries(self):
		"""GAP-027 / VR-031 (B5): retired under v1 — there is nothing to
		delete.

		The user reverses each depreciation JE via GA-0001-01 BEFORE
		cancelling the asset — the block-and-error gate enforces the
		ordering. Core's implementation then re-finds those ORIGINALS
		(schedule rows still carry journal_entry; manual JEs are still
		matched by get_manual_depreciation_entries — a reversal posts a
		counter-JE, it never unposts the original, so their GL stays
		is_cancelled=0) and .cancel()s them, unposting their GL while the
		GA-0001-01 reversal JEs stay posted; the manual branch also runs
		the VR-031-forbidden db_set("value_after_depreciation", ...).

		The gate already guarantees no LIVE depreciation exists when
		on_cancel proceeds, so both core branches are either empty or
		forbidden — a no-op is the design's "retired and never reached
		under v1" (GAP-027), and the destructive db_set is removed
		(VR-031)."""
		if not self._enterprise():
			return super().delete_depreciation_entries()
		return None

	def _enterprise(self):
		from asset_enterprise.depreciation import enterprise_enabled

		return enterprise_enabled()

"""Custom fields on erpnext doctypes — GA-0005-01 v2.14 build plan §2.4.

Applied idempotently on after_install and after_migrate via
frappe.custom.doctype.custom_field.custom_field.create_custom_fields.
"""

ACCOUNT = {"fieldtype": "Link", "options": "Account"}


def _acc(fieldname, label, insert_after, description=None):
	f = dict(ACCOUNT, fieldname=fieldname, label=label, insert_after=insert_after)
	if description:
		f["description"] = description
	return f


CUSTOM_FIELDS = {
	# -------------------------------------------------------------------- UOM
	# FA-013 (client, 01/10/2026): which units a fixed-asset item may be held
	# and received in — replaces the single Asset Settings > Asset Item UOM.
	"UOM": [
		{
			"fieldname": "allowed_for_fa",
			"fieldtype": "Check",
			"label": "Allowed For FA",
			"insert_after": "must_be_whole_number",
			"description": "Fixed-asset items may use this unit: one unit is one asset.",
		},
	],
	# ------------------------------------------------------------------ Asset
	"Asset": [
		# IFRS 16 (lease spec §11.2): a right-of-use asset is raised by a
		# lease through the RIGHT_OF_USE receiver; its opening entry credits
		# the lease's clearing account instead of the asset suspense account
		{
			"fieldname": "raised_by_document",
			"fieldtype": "Data",
			"label": "Raised By",
			"read_only": 1,
			"no_copy": 1,
			"depends_on": "raised_by_document",
			"insert_after": "asset_type",
		},
		{
			"fieldname": "right_of_use_clearing_account",
			"fieldtype": "Link",
			"label": "Right-of-use Clearing Account",
			"options": "Account",
			"read_only": 1,
			"no_copy": 1,
			"depends_on": "right_of_use_clearing_account",
			"insert_after": "raised_by_document",
		},
		# GAP-036 (client request 17/08/2026): a container that groups
		# physical assets without being one itself. Carries no value, never
		# depreciates, cannot be disposed — it exists to give the tree a
		# parent that is not a machine.
		{
			"fieldname": "is_group_node",
			"fieldtype": "Check",
			"label": "Grouping Asset (Non-Physical)",
			"insert_after": "asset_type",
			"description": "Groups physical assets in the Asset Tree. Holds no value, is never depreciated and cannot be disposed.",
		},
		{
			"fieldname": "enterprise_tab",
			"fieldtype": "Tab Break",
			"label": "Enterprise",
			"insert_after": "column_break_yeds",
		},
		{
			"fieldname": "ledger_values_section",
			"fieldtype": "Section Break",
			"label": "Ledger-Derived Values",
			"insert_after": "enterprise_tab",
		},
		{
			"fieldname": "historical_asset_value",
			"fieldtype": "Currency",
			"label": "Historical Asset Value",
			"read_only": 1,
			"insert_after": "ledger_values_section",
		},
		{
			"fieldname": "accumulated_depreciation_value",
			"fieldtype": "Currency",
			"label": "Accumulated Depreciation Value",
			"read_only": 1,
			"insert_after": "historical_asset_value",
		},
		{
			"fieldname": "net_book_value",
			"fieldtype": "Currency",
			"label": "Net Book Value",
			"read_only": 1,
			"insert_after": "accumulated_depreciation_value",
		},
		{
			"fieldname": "ledger_values_cb",
			"fieldtype": "Column Break",
			"insert_after": "net_book_value",
		},
		{
			"fieldname": "remaining_useful_life_months",
			"fieldtype": "Float",
			"label": "Remaining Useful Life (Months)",
			"precision": "2",
			"read_only": 1,
			"insert_after": "ledger_values_cb",
		},
		{
			"fieldname": "remaining_useful_life_years",
			"fieldtype": "Float",
			"label": "Remaining Useful Life (Years)",
			"precision": "2",
			"read_only": 1,
			"insert_after": "remaining_useful_life_months",
		},
		{
			"fieldname": "traceability_section",
			"fieldtype": "Section Break",
			"label": "Traceability",
			"insert_after": "remaining_useful_life_years",
		},
		{
			"fieldname": "parent_asset",
			"fieldtype": "Link",
			"label": "Parent Asset",
			"options": "Asset",
			"insert_after": "traceability_section",
			"description": "Groups this asset under a parent in the Asset Tree. No GL impact.",
		},
		{
			"fieldname": "acquisition_cost_center",
			"fieldtype": "Link",
			"label": "Acquisition Cost Center",
			"options": "Cost Center",
			"read_only": 1,
			"insert_after": "parent_asset",
			"description": "The cost centre the asset's gross cost was booked to. Fixed for life — a transfer moves depreciation expense, never the balance-sheet position.",
		},
		{
			"fieldname": "replacement_of_asset",
			"fieldtype": "Link",
			"label": "Replacement Of Asset",
			"options": "Asset",
			"read_only": 1,
			"insert_after": "acquisition_cost_center",
			"description": "Set when this Asset was created via Create Replacement Asset on a disposed Asset.",
		},
		{
			"fieldname": "replaced_by_asset",
			"fieldtype": "Link",
			"label": "Replaced By Asset",
			"options": "Asset",
			"read_only": 1,
			"insert_after": "replacement_of_asset",
		},
		{
			"fieldname": "traceability_cb",
			"fieldtype": "Column Break",
			"insert_after": "replaced_by_asset",
		},
		{
			"fieldname": "scrap_reversal_journal_entry",
			"fieldtype": "Link",
			"label": "Scrap Reversal Journal Entry",
			"options": "Journal Entry",
			"read_only": 1,
			"insert_after": "traceability_cb",
			"description": "Mirror journal entry posted when this asset was restored after disposal.",
		},
		{
			"fieldname": "merged_into_asset",
			"fieldtype": "Link",
			"label": "Merged Into Asset",
			"options": "Asset",
			"read_only": 1,
			"insert_after": "scrap_reversal_journal_entry",
			"description": "Composite this Asset was merged into via Capitalized Maintenance.",
		},
		{
			"fieldname": "reclassified_from",
			"fieldtype": "Link",
			"label": "Reclassified From",
			"options": "Asset",
			"read_only": 1,
			"insert_after": "merged_into_asset",
			# Suppresses the GAP-001 opening JE — the reclassification JE
			# carries the booking.
			"description": "Source asset this one was created from on category transfer.",
		},
		{
			"fieldname": "merge_log_section",
			"fieldtype": "Section Break",
			"label": "Composite Merge Log",
			"insert_after": "merged_into_asset",
			# GAP-035 visibility: CM targets ANY submitted asset (asset_type
			# agnostic) — show the parts whenever merges exist.
			"depends_on": "eval:doc.asset_type==='Composite Asset' || (doc.merge_log && doc.merge_log.length)",
		},
		{
			"fieldname": "merge_log",
			"fieldtype": "Table",
			"label": "Merge Log",
			"options": "Composite Merge Log Entry",
			"read_only": 1,
			"insert_after": "merge_log_section",
		},
	],
	# ------------------------------------------------- Asset Category Account
	"Asset Category Account": [
		_acc("asset_suspense_account", "Asset Suspense Account", "capital_work_in_progress_account"),
		_acc("pya_expense_account", "Prior Year Adjustment Expense Account", "asset_suspense_account"),
		_acc(
			"asset_invoice_difference_account",
			"Asset Invoice Difference / Clearing Account",
			"pya_expense_account",
		),
		_acc(
			"post_disposal_invoice_diff_account",
			"Post-Disposal Invoice Difference Expense Account",
			"asset_invoice_difference_account",
		),
		_acc("impairment_loss_account", "Impairment Loss Account", "post_disposal_invoice_diff_account"),
		_acc(
			"revaluation_surplus_oci_account",
			"Revaluation Surplus Account (OCI)",
			"impairment_loss_account",
		),
		_acc("fa_count_discovery_account", "FA Count Discovery Account", "revaluation_surplus_oci_account"),
		_acc(
			"disposal_account_override",
			"Disposal Account Override",
			"fa_count_discovery_account",
			description="Category-level override of the Company disposal account.",
		),
		_acc(
			"capitalization_clearing_account",
			"Capitalization Clearing Account",
			"disposal_account_override",
			description="Intermediary for the Capitalized Maintenance merge entries. Nets to zero per merge.",
		),
	],
	# ---------------------------------------------------------- Asset Category
	"Asset Category": [
		# Client, 14/09/2026: a stable identifier for the category. The
		# record is keyed by its NAME, so a rename is a re-key of every
		# asset, item and filter that points at it; the number survives
		# that, sorts sensibly, and carries a legacy asset-class code.
		# Reference and reporting only — it plays no part in asset
		# numbering or posting.
		{
			"fieldname": "category_number",
			"fieldtype": "Data",
			"label": "Category Number",
			"unique": 1,
			"in_list_view": 1,
			"in_standard_filter": 1,
			"insert_after": "asset_category_name",
			"description": "Stable code for reference and reporting (e.g. the legacy asset-class number). Text, so leading zeros and letters are kept.",
		},
		{
			"fieldname": "calculate_from_receiving_date",
			"fieldtype": "Check",
			"label": "Depreciation Start From Receiving Date",
			"insert_after": "enable_cwip_accounting",
			"description": "When set, depreciation counts from the Purchase Receipt posting date for assets in this category.",
		},
		{
			"fieldname": "subject_to_impairment_review",
			"fieldtype": "Check",
			"label": "Subject to Impairment Review",
			"insert_after": "calculate_from_receiving_date",
			"description": "Reporting flag only — no automatic GL impact.",
		},
		# GAP-037 (client, 14/09/2026): assets tracked for control but
		# never capitalised. Every account on the category — including
		# the fixed asset and accumulated depreciation accounts — must be
		# an expense account, so nothing in the category ever reaches the
		# balance sheet.
		{
			"fieldname": "is_control_category",
			"fieldtype": "Check",
			"label": "Control Category",
			"insert_after": "subject_to_impairment_review",
			"description": "Assets in this category are expensed, not capitalised. All accounts below — Fixed Asset and Accumulated Depreciation included — must be Expense accounts. Locked once the category has a submitted asset.",
		},
		# CH-47 lets a submitted asset that is not depreciating (Pending
		# Depreciation Setup, Non-Depreciable) take a manual value
		# adjustment; a category that wants its value fixed until
		# depreciation is set up says so here (Vivek, 21/10/2026).
		{
			"fieldname": "forbid_value_adjustment_without_depreciation",
			"fieldtype": "Check",
			"label": "Forbid Value Adjustment Without Depreciation",
			"insert_after": "non_depreciable_category",
			"description": "When set, a manual Asset Value Adjustment is refused for an asset of this category that is not depreciating. Adjustments raised by an invoice or a project settlement, and reversals, are not affected.",
		},
		# IFRS 16 (lease spec §11.2): the category of right-of-use assets a
		# lease raises through the RIGHT_OF_USE receiver; a Lease
		# Remeasurement is accepted only on an asset of such a category
		{
			"fieldname": "is_right_of_use",
			"fieldtype": "Check",
			"label": "Right-of-use Assets",
			"insert_after": "forbid_value_adjustment_without_depreciation",
			"description": "Assets of this category are right-of-use assets a lease raises (IFRS 16). Lease remeasurements and lease derecognitions apply only to them.",
		},
	],
	# ---------------------------------------------------- Asset Capitalization
	"Asset Capitalization": [
		{
			# D-054 (Vivek 26 Sep, "it consumes the line"): the invoice cost
			# lines the service rows capitalize, one GL credit each.
			"fieldname": "consumed_cost_lines",
			"fieldtype": "Table",
			"label": "Consumed Cost Lines",
			"options": "Asset Consumed Cost Line",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "service_items",
			"depends_on": "eval:(doc.consumed_cost_lines || []).length",
		},
		{
			"fieldname": "transaction_type",
			"fieldtype": "Select",
			"label": "Transaction Type",
			"options": "Standard Capitalization\nCapitalized Maintenance\nReversal of Capitalized Maintenance",
			"default": "Standard Capitalization",
			"reqd": 1,
			"insert_after": "title",
		},
		{
			"fieldname": "transaction_sub_type",
			"fieldtype": "Select",
			"label": "Transaction Sub Type",
			"options": "\nStandard Maintenance\nReclassification / Asset Category Transfer",
			"depends_on": "eval:doc.transaction_type==='Capitalized Maintenance'",
			"insert_after": "transaction_type",
		},
		{
			# Reclassification names the NEW material directly — the asset
			# is created by the transaction, like purchasing, with
			# available-for-use = the posting date (client, 19/08). A
			# pre-created draft target_asset still works as before.
			"fieldname": "target_item",
			"fieldtype": "Link",
			"label": "Target Item (New Category)",
			"options": "Item",
			"insert_after": "transaction_sub_type",
			"depends_on": "eval:doc.transaction_sub_type==='Reclassification / Asset Category Transfer'",
			"description": "The new-category material. The reclassification creates the new asset from it; available-for-use is the posting date.",
		},
		{
			"fieldname": "reversal_of_capitalization",
			"fieldtype": "Link",
			"label": "Reversal Of Capitalization",
			"options": "Asset Capitalization",
			"read_only": 1,
			"depends_on": "eval:doc.transaction_type==='Reversal of Capitalized Maintenance'",
			"mandatory_depends_on": "eval:doc.transaction_type==='Reversal of Capitalized Maintenance'",
			"insert_after": "transaction_sub_type",
		},
		{
			"fieldname": "reversed_by_capitalization",
			"fieldtype": "Link",
			"label": "Reversed By Capitalization",
			"options": "Asset Capitalization",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "reversal_of_capitalization",
		},
		# GAP-030 step 4 (19/10/2026): a reversed document stays submitted;
		# the date its reversal entry posted
		{
			"fieldname": "reversed_on",
			"fieldtype": "Date",
			"label": "Reversed On",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "reversed_by_capitalization",
		},
		{
			"fieldname": "source_asset_category",
			"fieldtype": "Link",
			"label": "Source Asset Category",
			"options": "Asset Category",
			"read_only": 1,
			"depends_on": "eval:doc.transaction_sub_type==='Reclassification / Asset Category Transfer'",
			"insert_after": "reversed_by_capitalization",
		},
		{
			"fieldname": "target_asset_category",
			"fieldtype": "Link",
			"label": "Target Asset Category",
			"options": "Asset Category",
			"read_only": 1,
			"depends_on": "eval:doc.transaction_sub_type==='Reclassification / Asset Category Transfer'",
			"insert_after": "source_asset_category",
		},
		{
			"fieldname": "fully_depreciated_treatment",
			"fieldtype": "Select",
			"label": "Fully Depreciated Target Treatment",
			"options": "\nExpense Immediately\nAdd Value and Extend Life",
			"insert_after": "target_asset_category",
			"description": "Required when the target composite is fully depreciated.",
		},
		{
			# Living target: extends the CURRENT end of life, like a Useful
			# Life Adjustment folded into the merge (client, 19/08 — an
			# overhaul that prolongs service life). Fully-depreciated
			# target: a fresh life from the merge date.
			"fieldname": "extended_life_months",
			"fieldtype": "Float",
			"label": "Extended Life (Months)",
			"precision": "2",
			"depends_on": "eval:doc.transaction_type==='Capitalized Maintenance' && doc.transaction_sub_type!=='Reclassification / Asset Category Transfer'",
			# Days alone are a valid grant, so months stop being mandatory
			# once days are filled (client, 21/08).
			"mandatory_depends_on": "eval:doc.fully_depreciated_treatment==='Add Value and Extend Life' && !doc.extended_life_days",
			"insert_after": "fully_depreciated_treatment",
			"description": "Extends the target's remaining useful life by this many months. On a fully-depreciated target, the added value depreciates over this life from the merge date.",
		},
		{
			# The asset a Reclassification CREATES — an output, not an
			# input, which is why the Target Asset picker is hidden on
			# this sub-type (client, 24/08). Keeps the trail to the new
			# asset visible on the document that made it.
			"fieldname": "created_asset",
			"fieldtype": "Link",
			"label": "New-Category Asset",
			"options": "Asset",
			"read_only": 1,
			"no_copy": 1,
			"depends_on": "eval:doc.created_asset",
			"insert_after": "target_asset_name",
			"description": "The asset now carrying the value in the new category — created by this reclassification from the Target Item.",
		},
		{
			# Same rule as the AVA's Adjusted Life (Days) (client, 21/08 —
			# "as AVA, could we add days"): days combine with months and
			# shift the end of life, they do not change the period count.
			"fieldname": "extended_life_days",
			"fieldtype": "Int",
			"label": "Extended Life (Days)",
			"depends_on": "eval:doc.transaction_type==='Capitalized Maintenance' && doc.transaction_sub_type!=='Reclassification / Asset Category Transfer'",
			"insert_after": "extended_life_months",
			"description": "Combines with Extended Life (Months): +18 months +10 days moves the end of life by both.",
		},
	],
	# ------------------------------------------------------ Asset Finance Book
	"Asset Finance Book": [
		{
			# Cumulative day-wise life extensions, mirroring core's
			# months-wise `increase_in_asset_life`. Without a stored
			# counter the days would live only in the horizon of the
			# generation that granted them, and any later rebuild from
			# life (restore, day-count rebuild) would silently drop them.
			"fieldname": "life_extension_days",
			"fieldtype": "Int",
			"label": "Increase In Asset Life (Days)",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "increase_in_asset_life",
			"description": "Cumulative day-wise extensions granted by value adjustments, capitalized maintenance and repairs.",
		},
		{
			# Client, 24/08: on a reclassification the period count must
			# describe the asset's WHOLE life (the new category's), so the
			# life already used up on the predecessor has to be recorded
			# rather than netted off the count. The horizon subtracts it.
			"fieldname": "prior_life_days",
			"fieldtype": "Int",
			"label": "Life Consumed Before Transfer (Days)",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "life_extension_days",
			"description": "Days of useful life already depreciated on a predecessor asset before this one went into service. Counts against the total life above.",
		},
	],
	# ------------------------------------------------------------ Stock Entry
	"Stock Entry": [
		{
			# Core gives Stock Entry an `asset_repair` link but none for a
			# capitalization. A Capitalized Maintenance consumes stock the
			# same way a repair does — through a Material Issue — so the
			# issue has to say which capitalization it belongs to, and the
			# reversal has to find it again (client, 25/08).
			"fieldname": "asset_capitalization",
			"fieldtype": "Link",
			"label": "Asset Capitalization",
			"options": "Asset Capitalization",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "asset_repair",
			"description": "The capitalization that consumed these materials.",
		},
	],
	# ------------------------------------- Asset Capitalization Service Item
	"Asset Capitalization Service Item": [
		{
			# The invoice the service was bought on: its cost line is what
			# the capitalization consumes (D-054), the way a repair's
			# invoice row names it.
			"fieldname": "purchase_invoice",
			"fieldtype": "Link",
			"label": "Purchase Invoice",
			"options": "Purchase Invoice",
			"insert_after": "expense_account",
			"description": "The invoice the service cost was booked on. Its cost line is capitalized and no longer counts as expense.",
		},
	],
	# ----------------------------------------------------------- Asset Repair
	"Asset Repair": [
		{
			# D-054 (B-1 r4): the invoice cost lines a capitalized repair
			# consumes, one GL credit each (asset_enterprise.consumption) -
			# an invoice row names only the invoice and the account, and
			# one credit per row landed wholly on one of its lines.
			"fieldname": "consumed_cost_lines",
			"fieldtype": "Table",
			"label": "Consumed Cost Lines",
			"options": "Asset Consumed Cost Line",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "invoices",
			"depends_on": "eval:(doc.consumed_cost_lines || []).length",
		},
		{
			# Core's Increase In Asset Life is months-only; days follow the
			# AVA rule — they move the end of life, not the period count.
			"fieldname": "increase_in_asset_life_days",
			"fieldtype": "Int",
			"label": "Increase In Asset Life (Days)",
			"no_copy": 1,
			"insert_after": "increase_in_asset_life",
			"description": "Combines with Increase In Asset Life (Months).",
		},
		{
			"fieldname": "transaction_type",
			"fieldtype": "Select",
			"label": "Transaction Type",
			"options": "Standard\nReversal",
			"default": "Standard",
			"reqd": 1,
			"insert_after": "naming_series",
		},
		{
			"fieldname": "reversal_of_repair",
			"fieldtype": "Link",
			"label": "Reversal Of Repair",
			"options": "Asset Repair",
			"read_only": 1,
			"depends_on": "eval:doc.transaction_type==='Reversal'",
			"mandatory_depends_on": "eval:doc.transaction_type==='Reversal'",
			"insert_after": "transaction_type",
		},
		{
			"fieldname": "reversed_by_repair",
			"fieldtype": "Link",
			"label": "Reversed By Repair",
			"options": "Asset Repair",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "reversal_of_repair",
		},
		# GAP-030 step 4 (19/10/2026): a reversed document stays submitted;
		# the date its reversal entry posted
		{
			"fieldname": "reversed_on",
			"fieldtype": "Date",
			"label": "Reversed On",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "reversed_by_repair",
		},
	],
	# ------------------------------------------------- Asset Value Adjustment
	"Asset Value Adjustment": [
		{
			# No "Downward Revaluation" option on purpose: value drops
			# below carrying value are Impairment (IAS 16).
			"fieldname": "transaction_type",
			"fieldtype": "Select",
			"label": "Transaction Type",
			"options": "\nInitial Impairment\nUpward Revaluation\nInvoice Adjustment\nUseful Life Adjustment\nValue + Life Adjustment\nProject Settlement\nCost Allocation Handover\nLease Remeasurement",
			"insert_after": "company",
		},
		# GAP-030 (GA-0002-02): the pending allocation positions a Cost
		# Allocation Handover takes, and the app it took them from (the
		# platform resolver stamps handover_source)
		{
			"fieldname": "handover_lines",
			"fieldtype": "Long Text",
			"label": "Handover Lines",
			"hidden": 1,
			"no_copy": 1,
			"insert_after": "transaction_type",
		},
		{
			"fieldname": "handover_source",
			"fieldtype": "Data",
			"label": "Allocated By",
			"read_only": 1,
			"no_copy": 1,
			"depends_on": "eval:doc.transaction_type==='Cost Allocation Handover'",
			"insert_after": "handover_lines",
		},
		# CAR-38 (GA-0002-02 v2.6): the cost allocation run that raised this
		# handover as it posted; such an adjustment is reversed with its run
		{
			"fieldname": "raised_by_document",
			"fieldtype": "Data",
			"label": "Raised By",
			"read_only": 1,
			"no_copy": 1,
			"depends_on": "raised_by_document",
			"insert_after": "handover_source",
		},
		{
			# C6 §9.1: optional free-text sub-type (e.g. a value-and-life
			# adjustment's scenario); carried onto the Financial Treatment.
			"fieldname": "transaction_sub_type",
			"fieldtype": "Data",
			"label": "Transaction Sub-Type",
			"insert_after": "transaction_type",
		},
		{
			# GAP-013: positive extends, negative shortens; prospective recalc.
			# §3.2/§3.4: life fields belong only to the two life-bearing types.
			"fieldname": "adjusted_life_months",
			"fieldtype": "Float",
			"label": "Adjusted Life (Months)",
			"precision": "2",
			"insert_after": "new_asset_value",
			"depends_on": "eval:['Useful Life Adjustment','Value + Life Adjustment'].includes(doc.transaction_type)",
		},
		{
			# Combines with months: +3 months +15 days moves the end of
			# life by both. Days shift the horizon, not the period count.
			"fieldname": "adjusted_life_days",
			"fieldtype": "Int",
			"label": "Adjusted Life (Days)",
			"insert_after": "adjusted_life_months",
			"depends_on": "eval:['Useful Life Adjustment','Value + Life Adjustment'].includes(doc.transaction_type)",
		},
		{
			# GAP-013 exhaustion: the immediate depreciation this AVA
			# triggered. Distinct from core's journal_entry (the
			# revaluation JE, which core cancels on AVA cancel).
			"fieldname": "exhaustion_journal_entry",
			"fieldtype": "Link",
			"label": "Depreciation Entry (Life Exhausted)",
			"options": "Journal Entry",
			"read_only": 1,
			"insert_after": "adjusted_life_days",
			"depends_on": "eval:doc.exhaustion_journal_entry",
		},
		{
			"fieldname": "reversal_of_ava",
			"fieldtype": "Link",
			"label": "Reversal Of AVA",
			"options": "Asset Value Adjustment",
			"read_only": 1,
			"insert_after": "exhaustion_journal_entry",
		},
		# IFRS 16 (v1.3 §8.6, lease spec LM-AD-13): a Lease Remeasurement may
		# restart the asset on a fresh cost base - accumulated depreciation
		# closed into cost, net book value unchanged
		{
			"fieldname": "reset_accumulated_depreciation",
			"fieldtype": "Check",
			"label": "Reset Accumulated Depreciation",
			"read_only": 1,
			"insert_after": "reversal_of_ava",
			"depends_on": "eval:doc.transaction_type==='Lease Remeasurement'",
		},
		{
			"fieldname": "accumulated_depreciation_reset",
			"fieldtype": "Currency",
			"label": "Accumulated Depreciation Reset",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "reset_accumulated_depreciation",
			"depends_on": "eval:doc.reset_accumulated_depreciation",
		},
		{
			"fieldname": "reset_journal_entry",
			"fieldtype": "Link",
			"label": "Reset Entry",
			"options": "Journal Entry",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "accumulated_depreciation_reset",
			"depends_on": "eval:doc.reset_journal_entry",
		},
		# D-081 (15/10): a reduction raised for another module's document
		# (Project Accounting's Negative Settlement line) — the document it
		# was raised for, so undo_asset_value_reduction finds it
		{
			"fieldname": "reduction_source_doctype",
			"fieldtype": "Link",
			"label": "Reduction Source Type",
			"options": "DocType",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "reversal_of_ava",
		},
		{
			"fieldname": "reduction_source_name",
			"fieldtype": "Dynamic Link",
			"label": "Reduction Source",
			"options": "reduction_source_doctype",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "reduction_source_doctype",
		},
		{
			"fieldname": "reversed_by_ava",
			"fieldtype": "Link",
			"label": "Reversed By AVA",
			"options": "Asset Value Adjustment",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "reversal_of_ava",
		},
		# GAP-030 step 4 (19/10/2026): a reversed document stays submitted;
		# the date its reversal entry posted
		{
			"fieldname": "reversed_on",
			"fieldtype": "Date",
			"label": "Reversed On",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "reversed_by_ava",
		},
	],
	# ------------------------------------- Asset Depreciation Schedule (parent)
	"Asset Depreciation Schedule": [
		{
			"fieldname": "supersedes",
			"fieldtype": "Link",
			"label": "Supersedes",
			"options": "Asset Depreciation Schedule",
			"read_only": 1,
			"insert_after": "status",
			"description": "The schedule this one replaced. The old schedule stays submitted with status Superseded; its posted rows are copied here verbatim.",
		},
		{
			"fieldname": "superseded_on",
			"fieldtype": "Date",
			"label": "Superseded On",
			"read_only": 1,
			"insert_after": "supersedes",
		},
		{
			# C6 §9.1: the forward side of the two-way link — "who
			# replaced me". Set by supersede_and_regenerate alongside the
			# backward `supersedes`.
			"fieldname": "superseded_by",
			"fieldtype": "Link",
			"label": "Superseded By",
			"options": "Asset Depreciation Schedule",
			"read_only": 1,
			"insert_after": "superseded_on",
		},
		{
			# which business document caused this generation — makes the
			# "why does this asset have N superseded schedules" question
			# self-answering on screen (client, 19/08).
			"fieldname": "triggered_by_doctype",
			"fieldtype": "Link",
			"label": "Triggered By Type",
			"options": "DocType",
			"read_only": 1,
			"hidden": 1,
			"insert_after": "superseded_by",
		},
		{
			"fieldname": "triggered_by",
			"fieldtype": "Dynamic Link",
			"label": "Triggered By",
			"options": "triggered_by_doctype",
			"read_only": 1,
			"insert_after": "triggered_by_doctype",
			"depends_on": "eval:doc.triggered_by",
		},
		# Client, 16/09/2026: the numbers this generation was priced from,
		# stamped by the engine at the moment it generates so they can
		# never drift from the rows. Each maps to a cell of the finance
		# team's own worksheet (Asset Value / Accumulated / NBV /
		# Remaining Useful Life / Depreciation Per Day), and
		#     daily rate x remaining days = depreciable base
		# checks a generation in one multiplication.
		{
			"fieldname": "generation_basis_section",
			"fieldtype": "Section Break",
			"label": "Generation Basis",
			"insert_after": "triggered_by",
			"collapsible": 0,
		},
		{
			"fieldname": "basis_date",
			"fieldtype": "Date",
			"label": "Basis Date",
			"read_only": 1,
			"insert_after": "generation_basis_section",
			"description": "Last day priced by the previous generation. Rows are re-priced from the day after.",
		},
		{
			"fieldname": "repriced_from",
			"fieldtype": "Date",
			"label": "Re-priced From",
			"read_only": 1,
			"insert_after": "basis_date",
			"description": "First day charged at this generation's daily rate.",
		},
		{
			"fieldname": "basis_hav",
			"fieldtype": "Currency",
			"label": "Asset Value at Basis",
			"read_only": 1,
			"insert_after": "repriced_from",
		},
		{
			"fieldname": "basis_accumulated",
			"fieldtype": "Currency",
			"label": "Accumulated Depreciation at Basis",
			"read_only": 1,
			"insert_after": "basis_hav",
			"description": "Posted accumulated depreciation plus the days accrued up to the day before Re-priced From.",
		},
		{
			"fieldname": "basis_nbv",
			"fieldtype": "Currency",
			"label": "NBV at Basis",
			"read_only": 1,
			"insert_after": "basis_accumulated",
		},
		{
			"fieldname": "generation_basis_cb",
			"fieldtype": "Column Break",
			"insert_after": "basis_nbv",
		},
		{
			"fieldname": "basis_salvage",
			"fieldtype": "Currency",
			"label": "Salvage Value",
			"read_only": 1,
			"insert_after": "generation_basis_cb",
		},
		{
			"fieldname": "basis_depreciable_base",
			"fieldtype": "Currency",
			"label": "Depreciable Base",
			"read_only": 1,
			"insert_after": "basis_salvage",
			"description": "NBV at Basis less Salvage — what the rows from Re-priced From add up to.",
		},
		{
			"fieldname": "basis_remaining_days",
			"fieldtype": "Int",
			"label": "Remaining Days",
			"read_only": 1,
			"insert_after": "basis_depreciable_base",
			"description": "Re-priced From through End of Life, inclusive.",
		},
		{
			"fieldname": "basis_daily_rate",
			"fieldtype": "Float",
			"label": "Daily Rate",
			"precision": "9",
			"read_only": 1,
			"insert_after": "basis_remaining_days",
			"description": "Depreciable Base ÷ Remaining Days.",
		},
		{
			"fieldname": "basis_end_of_life",
			"fieldtype": "Date",
			"label": "End of Life",
			"read_only": 1,
			"insert_after": "basis_daily_rate",
		},
	],
	# ------------------------------------------- Depreciation Schedule (child)
	"Depreciation Schedule": [
		{
			"fieldname": "cost_center",
			"fieldtype": "Link",
			"label": "Cost Center",
			"options": "Cost Center",
			"insert_after": "journal_entry",
			"description": "Cost centre carrying this row after a mid-period transfer split.",
		},
		# A row built from more than one rate (an event inside its period)
		# keeps the per-day composition, so a LATER event in the same
		# period can price the days before it exactly. Reading the row's
		# single blended rate instead under-charged March on the client's
		# ACC-ASS-2026-00019 by 16,151.25 (scrap on the 20th, invoice
		# difference on the 25th, month unposted).
		{
			"fieldname": "rate_segments",
			"fieldtype": "Small Text",
			"label": "Rate Segments",
			"read_only": 1,
			"hidden": 1,
			"insert_after": "cost_center",
			"description": "JSON [{from, to, rate}] when the row spans more than one daily rate.",
		},
		{
			"fieldname": "is_pya_entry",
			"fieldtype": "Check",
			"label": "Is Prior Year Adjustment",
			"read_only": 1,
			"insert_after": "cost_center",
		},
		{
			"fieldname": "days_in_period",
			"fieldtype": "Int",
			"label": "Days in Period",
			"read_only": 1,
			"insert_after": "is_pya_entry",
		},
		{
			"fieldname": "daily_rate",
			"fieldtype": "Float",
			"label": "Daily Rate (Effective)",
			"precision": "9",
			"read_only": 1,
			"insert_after": "days_in_period",
			"description": "Amount ÷ days. On a row that spans an event this is a blend of the "
			"rates actually used — see Rate Breakdown for the rates themselves.",
		},
		# Client, 16/09: "save the 19-day rate in the schedule … make it
		# visible to the user". The composition IS saved (rate_segments,
		# hidden JSON); this is the same fact rendered for a person, on
		# the grid, so a split row reads the way the finance worksheet
		# does — one line per rate — instead of as a single average that
		# appears nowhere on that worksheet. Filled by the schedule
		# controller on every save from rate_segments; never typed.
		{
			"fieldname": "rate_breakdown",
			"fieldtype": "Small Text",
			"label": "Rate Breakdown",
			"read_only": 1,
			"in_list_view": 1,
			"columns": 2,  # with the reversal column the grid fits its 12 units
			"insert_after": "daily_rate",
			"description": "The daily rate for each stretch of days in this period, when an event "
			"changed the rate mid-period. Blank when the whole period was at one rate.",
		},
		# FA-014 (client, 12/10): a value event dated inside a posted period
		# re-prices from its own date; what the posted days were under-charged
		# rides on the next row as a dated catch-up (§4.11)
		{
			"fieldname": "catch_up_amount",
			"fieldtype": "Currency",
			"label": "Catch-up Amount",
			"read_only": 1,
			"insert_after": "rate_breakdown",
			"description": "Included in this row's depreciation: the difference owed for days in "
			"already-posted periods, from a value change dated inside them.",
		},
		{
			"fieldname": "catch_up_from",
			"fieldtype": "Date",
			"label": "Catch-up From",
			"read_only": 1,
			"insert_after": "catch_up_amount",
		},
		{
			"fieldname": "catch_up_to",
			"fieldtype": "Date",
			"label": "Catch-up To",
			"read_only": 1,
			"insert_after": "catch_up_from",
		},
		{
			"fieldname": "period_end_date",
			"fieldtype": "Date",
			"label": "Period Covered To",
			"read_only": 1,
			"insert_after": "daily_rate",
			"description": "The last day this row actually charges for. Normally the "
			"same as the schedule date; on the TERMINAL row of a life that ends "
			"mid-month it is the end-of-life date, while the row posts at that "
			"month's end (§4.6 / VR-015, client ruling 26/08). The asset's horizon "
			"is read from here, never from the posting date.",
		},
		{
			"fieldname": "reversal_journal_entry",
			"fieldtype": "Link",
			"label": "Reversal Journal Entry",
			"options": "Journal Entry",
			"read_only": 1,
			# shown in the rows grid: a reversed period appears again below
			# it, and the grid has to say which row was reversed (FA-005
			# follow-up, client 30/09)
			"in_list_view": 1,
			"columns": 1,
			"insert_after": "period_end_date",
			"description": "Mirror journal entry that reversed this posted row "
			"(e.g. straddling depreciation reversed at merge). Row drops out of "
			"the accumulated fold; original JE stays posted.",
		},
	],
	# ------------------------------------------------- Asset Movement Item
	"Asset Movement Item": [
		{
			"fieldname": "leave_project",
			"fieldtype": "Check",
			"label": "Leave Project",
			"insert_after": "target_cost_center",
			"description": "Clear project assignment from this date. Blank project fields otherwise keep the current project. Cannot be combined with a destination project.",
		},
		{
			"fieldname": "source_cost_center",
			"fieldtype": "Link",
			"label": "Source Cost Center",
			"options": "Cost Center",
			"read_only": 1,
			"fetch_from": "asset.cost_center",
			"insert_after": "to_employee",
		},
		{
			"fieldname": "target_cost_center",
			"fieldtype": "Link",
			"label": "Target Cost Center",
			"options": "Cost Center",
			"insert_after": "source_cost_center",
			"description": "Future depreciation routes to this cost centre after the transfer.",
		},
	],
	# ------------------------------------------------------- PR / PI item flags
	"Purchase Receipt Item": [
		{
			"fieldname": "asset_linked",
			"fieldtype": "Check",
			"label": "Asset Linked",
			"read_only": 1,
			"insert_after": "is_fixed_asset",
			"description": "Set when an Asset references this row. Reverse the asset before cancelling the receipt.",
		},
	],
	"Purchase Invoice Item": [
		{
			"fieldname": "asset_linked",
			"fieldtype": "Check",
			"label": "Asset Linked",
			"read_only": 1,
			"insert_after": "is_fixed_asset",
		},
	],
	# --------------------------------------------------------- Purchase Invoice
	"Purchase Invoice": [
		{
			"fieldname": "pi_asset_allocation_section",
			"fieldtype": "Section Break",
			"label": "Asset Allocation",
			"insert_after": "items",
			"depends_on": "eval:doc.update_stock!==1",
			"collapsible": 1,
		},
		{
			"fieldname": "pi_asset_allocation",
			"fieldtype": "Table",
			"label": "PI Asset Allocation",
			"options": "PI Asset Allocation",
			"insert_after": "pi_asset_allocation_section",
			"description": "Maps this (partial) invoice to specific received Assets. Fully-invoiced assets are filtered out.",
		},
	],
	# ------------------------------------------------------------ Asset Activity
	# §5.2 Asset History enrichment — 13 fields written by the TCC
	# post-process with the post-treatment financial snapshot.
	"Asset Activity": [
		{
			"fieldname": "financial_section",
			"fieldtype": "Section Break",
			"label": "Financial Context",
			"insert_after": "column_break_kkxv",
		},
		{
			"fieldname": "financial_effect",
			"fieldtype": "Check",
			"label": "Financial Effect",
			"read_only": 1,
			"insert_after": "financial_section",
		},
		{
			"fieldname": "transaction_category",
			"fieldtype": "Link",
			"label": "Transaction Category",
			"options": "Transaction Category",
			"read_only": 1,
			"insert_after": "financial_effect",
		},
		{
			"fieldname": "transaction_type",
			"fieldtype": "Data",
			"label": "Transaction Type",
			"read_only": 1,
			"insert_after": "transaction_category",
		},
		{
			"fieldname": "transaction_amount",
			"fieldtype": "Currency",
			"label": "Transaction Amount",
			"read_only": 1,
			"insert_after": "transaction_type",
		},
		{
			"fieldname": "snapshot_cb",
			"fieldtype": "Column Break",
			"insert_after": "transaction_amount",
		},
		{
			"fieldname": "historical_asset_value_after",
			"fieldtype": "Currency",
			"label": "HAV After",
			"read_only": 1,
			"insert_after": "snapshot_cb",
		},
		{
			"fieldname": "accumulated_depreciation_after",
			"fieldtype": "Currency",
			"label": "Accum. Depreciation After",
			"read_only": 1,
			"insert_after": "historical_asset_value_after",
		},
		{
			"fieldname": "net_book_value_after",
			"fieldtype": "Currency",
			"label": "NBV After",
			"read_only": 1,
			"insert_after": "accumulated_depreciation_after",
		},
		{
			"fieldname": "useful_life_after",
			"fieldtype": "Float",
			"label": "Useful Life After (Months)",
			"precision": "2",
			"read_only": 1,
			"insert_after": "net_book_value_after",
		},
		{
			"fieldname": "remaining_useful_life_after",
			"fieldtype": "Float",
			"label": "Remaining Useful Life After (Months)",
			"precision": "2",
			"read_only": 1,
			"insert_after": "useful_life_after",
		},
		{
			"fieldname": "refs_section",
			"fieldtype": "Section Break",
			"label": "References",
			"insert_after": "remaining_useful_life_after",
		},
		{
			"fieldname": "linked_journal_entry",
			"fieldtype": "Link",
			"label": "Linked Journal Entry",
			"options": "Journal Entry",
			"read_only": 1,
			"insert_after": "refs_section",
		},
		{
			"fieldname": "source_doctype",
			"fieldtype": "Link",
			"label": "Source DocType",
			"options": "DocType",
			"read_only": 1,
			"insert_after": "linked_journal_entry",
		},
		{
			"fieldname": "source_name",
			"fieldtype": "Dynamic Link",
			"label": "Source Document",
			"options": "source_doctype",
			"read_only": 1,
			"insert_after": "source_doctype",
		},
		{
			"fieldname": "reversal_reference",
			"fieldtype": "Link",
			"label": "Reversal Reference",
			"options": "Financial Treatment",
			"read_only": 1,
			"insert_after": "source_name",
		},
	],
	# ------------------------------------------------------------------ Company
	"Company": [
		{
			"fieldname": "enterprise_asset_defaults_section",
			"fieldtype": "Section Break",
			"label": "Enterprise Asset Defaults",
			"insert_after": "capital_work_in_progress_account",
			"collapsible": 1,
		},
		_acc(
			"default_asset_suspense_account",
			"Default Asset Suspense Account",
			"enterprise_asset_defaults_section",
		),
		_acc("default_pya_expense_account", "Default PYA Expense Account", "default_asset_suspense_account"),
		_acc(
			"default_asset_invoice_difference_account",
			"Default Asset Invoice Difference / Clearing Account",
			"default_pya_expense_account",
		),
		_acc(
			"default_post_disposal_invoice_diff_account",
			"Default Post-Disposal Invoice Difference Account",
			"default_asset_invoice_difference_account",
		),
		_acc(
			"default_impairment_loss_account",
			"Default Impairment Loss Account",
			"default_post_disposal_invoice_diff_account",
		),
		_acc(
			"default_revaluation_surplus_oci_account",
			"Default Revaluation Surplus Account (OCI)",
			"default_impairment_loss_account",
		),
		_acc(
			"default_fa_count_discovery_account",
			"Default FA Count Discovery Account",
			"default_revaluation_surplus_oci_account",
		),
		_acc(
			"default_capitalization_clearing_account",
			"Default Capitalization Clearing Account",
			"default_fa_count_discovery_account",
		),
	],
}

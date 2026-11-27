"""Phase 1 verification — run: bench --site <site> execute asset_enterprise.setup.verify_phase1.run"""

import frappe


def run():
	ok = True

	# 1. New doctypes exist
	for dt in [
		"Transaction Category",
		"Scrapping Type",
		"Scrapping Type Account",
		"Asset Settings",
		"Asset Settings Authority Role",
		"Asset Settings Tolerance",
		"Composite Merge Log Entry",
		"PI Asset Allocation",
	]:
		exists = frappe.db.exists("DocType", dt)
		print(f"doctype {dt:35s} {'OK' if exists else 'MISSING'}")
		ok = ok and bool(exists)

	# 2. Seeds
	from asset_enterprise.setup.install import SCRAPPING_TYPES, TRANSACTION_CATEGORIES

	tc = frappe.db.count("Transaction Category")
	st = frappe.db.count("Scrapping Type")
	want_tc, want_st = len(TRANSACTION_CATEGORIES), len(SCRAPPING_TYPES)
	print(f"seeds   Transaction Category={tc} (want {want_tc})  Scrapping Type={st} (want {want_st})")
	ok = ok and tc == want_tc and st == want_st

	# 3. Custom fields spot checks
	checks = [
		("Asset", "merge_log"),
		("Asset", "remaining_useful_life_months"),
		("Asset", "replacement_of_asset"),
		("Asset Category Account", "capitalization_clearing_account"),
		("Asset Category Account", "disposal_account_override"),
		("Asset Capitalization", "transaction_type"),
		("Asset Capitalization", "fully_depreciated_treatment"),
		("Asset Repair", "reversal_of_repair"),
		("Asset Value Adjustment", "adjusted_life_months"),
		("Depreciation Schedule", "daily_rate"),
		("Asset Movement Item", "target_cost_center"),
		("Purchase Invoice", "pi_asset_allocation"),
		("Purchase Receipt Item", "asset_linked"),
		("Company", "default_capitalization_clearing_account"),
	]
	for dt, fieldname in checks:
		exists = frappe.db.exists("Custom Field", {"dt": dt, "fieldname": fieldname})
		print(f"field   {dt}.{fieldname:40s} {'OK' if exists else 'MISSING'}")
		ok = ok and bool(exists)

	# 4. Float types on life fields (C116/C119)
	for dt, fieldname in [
		("Asset", "remaining_useful_life_months"),
		("Asset Value Adjustment", "adjusted_life_months"),
		("Asset Capitalization", "extended_life_months"),
	]:
		ft = frappe.db.get_value("Custom Field", {"dt": dt, "fieldname": fieldname}, "fieldtype")
		print(f"float   {dt}.{fieldname:40s} {ft} {'OK' if ft == 'Float' else 'WRONG'}")
		ok = ok and ft == "Float"

	# 5. Property setter — Superseded status
	options = frappe.db.get_value(
		"Property Setter",
		{"doc_type": "Asset Depreciation Schedule", "field_name": "status", "property": "options"},
		"value",
	)
	has_superseded = options and "Superseded" in options
	print(f"psetter Asset Depreciation Schedule.status -> {options!r} {'OK' if has_superseded else 'MISSING'}")
	ok = ok and has_superseded

	# 5b. …and the status has to be VISIBLE — core hides it, which left
	# nothing on screen saying which schedule is the live one.
	status_field = frappe.get_meta("Asset Depreciation Schedule").get_field("status")
	visible = not status_field.hidden and status_field.in_list_view
	print(
		f"psetter status visible={not status_field.hidden} in_list_view={bool(status_field.in_list_view)} "
		f"{'OK' if visible else 'FAIL'}"
	)
	ok = ok and bool(visible)

	# 6. GAP-023 Asset accounting dimension — registered AND fielded.
	# Core only enqueues the field creation, so a dimension row with no
	# fields is a real install outcome, and it breaks every GL posting:
	# the budget controller selects `asset` out of tabBudget.
	dim = frappe.db.get_value(
		"Accounting Dimension", {"document_type": "Asset"}, ["name", "fieldname"], as_dict=True
	)
	print(f"dim     Accounting Dimension 'Asset' -> {dim and dim.name} {'OK' if dim else 'MISSING'}")
	ok = ok and bool(dim)
	if dim:
		# every doctype the framework claims the dimension for must carry
		# the field — asked of the meta, since a few Asset doctypes supply
		# `asset` natively and so get no Custom Field of their own
		from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
			get_doctypes_with_dimensions,
		)

		doctypes = get_doctypes_with_dimensions()
		missing = [dt for dt in doctypes if not frappe.get_meta(dt).has_field(dim.fieldname)]
		print(
			f"dim     {dim.fieldname} field on {len(doctypes) - len(missing)}/{len(doctypes)} "
			f"dimension doctypes {'OK' if not missing else 'MISSING on ' + ', '.join(missing[:6])}"
		)
		ok = ok and not missing
		# and the column itself, not just the Custom Field row — this is
		# what budget_controller.get_budget_records() selects on every GL
		# posting, so its absence takes the whole ledger down
		in_table = dim.fieldname in frappe.db.get_table_columns("Budget")
		print(f"dim     tabBudget column {dim.fieldname:33s} {'OK' if in_table else 'MISSING'}")
		ok = ok and in_table

	# 7. Account resolution chain smoke (expect controlled throw, not crash)
	from asset_enterprise.accounts import get_disposal_account, get_last_period_tolerance

	from asset_enterprise.setup.test_fixtures import pick_company
	company = pick_company()
	try:
		acct = get_disposal_account(company, scrapping_type="Damage")
		print(f"chain   disposal (Damage, {company}) -> {acct}")
	except frappe.ValidationError as e:
		print(f"chain   disposal (Damage, {company}) -> controlled throw OK ({str(e)[:60]}...)")
	tol = get_last_period_tolerance(company)
	print(f"chain   last-period tolerance ({company}) -> {tol}")

	print("PHASE 1:", "PASS" if ok else "FAIL")

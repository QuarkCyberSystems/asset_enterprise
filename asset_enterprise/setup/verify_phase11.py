"""Phase 11a verification (audit gap closure) — run:
bench --site <site> execute asset_enterprise.setup.verify_phase11.run

F0 accum single-count · F1 salvage in reschedule base · F2 UL horizon
+ RUL exhaustion · F3 manual-depreciation cancel gate · F4 opening-JE
reversal on asset cancel · F5 reclassification model · F6 straddling
depreciation reversal at merge · F7 SI disposal gate.
"""

import traceback

import frappe

from asset_enterprise.setup.test_fixtures import original_posted, posting_rows
from frappe.utils import (
	add_days,
	add_months,
	cint,
	date_diff,
	flt,
	get_first_day,
	get_last_day,
	getdate,
	nowdate,
)


def run():
	try:
		_run()
	except Exception:
		traceback.print_exc()
		raise


def _run():
	ok = True
	from asset_enterprise.setup.test_fixtures import pick_company, pick_plain_account
	company = pick_company()

	from asset_enterprise.asset_values import recalculate_asset_values
	from asset_enterprise.depreciation import (
		_post_one,
		active_schedule_horizon,
		enable_depreciation,
	)
	from asset_enterprise.setup.test_fixtures import make_test_asset

	switch_before = frappe.db.get_single_value("Asset Settings", "enable_enterprise_assets", cache=False)
	frappe.db.savepoint("phase11_verify")
	try:
		frappe.db.set_single_value("Asset Settings", "enable_enterprise_assets", 1)
		if not frappe.db.get_value("Company", company, "disposal_account"):
			expense = pick_plain_account(company, "Expense")
			frappe.db.set_value("Company", company, "disposal_account", expense, update_modified=False)

		def first_unposted_row(asset_name):
			r = frappe.db.sql(
				"""select ds.name as row_name, ds.parent as schedule, ds.schedule_date,
				   ds.depreciation_amount, ds.cost_center, ads.asset, ads.finance_book,
				   ds.daily_rate, ds.days_in_period
				from `tabDepreciation Schedule` ds
				join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
				where ads.asset = %s and ads.status='Active' and ads.docstatus=1
				  and ifnull(ds.journal_entry,'')='' order by ds.schedule_date limit 1""",
				asset_name, as_dict=True,
			)
			return r[0] if r else None

		# ------------------------------------------- F0: accum single-count
		a0 = make_test_asset(company, gross=24_000, submit=True)
		enable_depreciation(
			a0.name, total_number_of_depreciations=24, frequency_of_depreciation=1,
			depreciation_start_date=get_first_day(add_months(nowdate(), -1)),
		)
		row = first_unposted_row(a0.name)
		_post_one(row, getdate(nowdate()))
		amt = flt(row.depreciation_amount)
		accum = flt(recalculate_asset_values(a0.name, save=False)["accumulated_depreciation_value"])
		f0_ok = abs(accum - amt) < 0.02
		print(f"f0     posted {amt}; derived accum {accum} (want single-count) {'OK' if f0_ok else 'FAIL'}")
		ok = ok and f0_ok

		# ------------------------------- F1: salvage in the reschedule base
		s1 = make_test_asset(company, gross=50_000, submit=True)
		enable_depreciation(
			s1.name, total_number_of_depreciations=24, frequency_of_depreciation=1,
			depreciation_start_date=nowdate(), expected_value_after_useful_life=5_000,
		)
		from asset_enterprise.depreciation import supersede_and_regenerate

		supersede_and_regenerate(s1.name, as_of_date=nowdate(), reason="f1 probe")
		regen_sum = flt(frappe.db.sql(
			"""select coalesce(sum(ds.depreciation_amount),0)
			from `tabDepreciation Schedule` ds
			join `tabAsset Depreciation Schedule` ads on ds.parent=ads.name
			where ads.asset=%s and ads.status='Active' and ads.docstatus=1""",
			s1.name)[0][0])
		f1_ok = regen_sum == 45_000  # NBV 50k − salvage 5k
		print(f"f1     regenerated base = {regen_sum} (want 45000, salvage kept) {'OK' if f1_ok else 'FAIL'}")
		ok = ok and f1_ok

		# ---------------------- F2: UL adjustment moves the horizon; RUL<=0
		u1 = make_test_asset(company, gross=36_000, submit=True)
		enable_depreciation(
			u1.name, total_number_of_depreciations=24, frequency_of_depreciation=1,
			depreciation_start_date=nowdate(),
		)
		h_before = getdate(active_schedule_horizon(u1.name))
		ava = frappe.get_doc({
			"doctype": "Asset Value Adjustment", "asset": u1.name, "company": company,
			"date": nowdate(), "transaction_type": "Useful Life Adjustment",
			"current_asset_value": 36_000, "new_asset_value": 36_000,
			"adjusted_life_months": 12,
			"difference_account": frappe.db.get_value(
				"Account", {"company": company, "root_type": "Liability", "is_group": 0}, "name"),
		})
		ava.flags.ignore_permissions = True
		ava.insert()
		ava.submit()
		h_after = getdate(active_schedule_horizon(u1.name))
		fb_total = frappe.db.get_value(
			"Asset Finance Book", {"parent": u1.name}, "total_number_of_depreciations")
		f2_ok = h_after == getdate(add_months(h_before, 12)) and int(fb_total) == 36
		print(
			f"f2     horizon {h_before} -> {h_after} (want +12mo) fb periods={fb_total} (want 36) "
			f"{'OK' if f2_ok else 'FAIL'}"
		)
		ok = ok and f2_ok

		# RUL exhaustion: shorten far below today.
		u2 = make_test_asset(company, gross=12_000, submit=True)
		enable_depreciation(
			u2.name, total_number_of_depreciations=24, frequency_of_depreciation=1,
			depreciation_start_date=nowdate(),
		)
		ava2 = frappe.get_doc({
			"doctype": "Asset Value Adjustment", "asset": u2.name, "company": company,
			"date": nowdate(), "transaction_type": "Useful Life Adjustment",
			"current_asset_value": 12_000, "new_asset_value": 12_000,
			"adjusted_life_months": -36,
			"difference_account": frappe.db.get_value(
				"Account", {"company": company, "root_type": "Liability", "is_group": 0}, "name"),
		})
		ava2.flags.ignore_permissions = True
		ava2.insert()
		ava2.submit()
		v2 = recalculate_asset_values(u2.name, save=False)
		imm_ft = frappe.db.exists(
			"Financial Treatment",
			{"asset": u2.name, "transaction_category": "Depreciation",
			 "transaction_type": ("like", "Immediate Depreciation%"), "status": "Posted"},
		)
		ava2.reload()
		f2b_ok = (
			flt(v2["net_book_value"]) == 0
			and bool(imm_ft)
			# the AVA links the depreciation JE it caused (client, 19/08)
			and bool(ava2.get("exhaustion_journal_entry"))
		)
		print(f"f2b    RUL exhausted -> NBV {v2['net_book_value']} (want 0) immediate-FT={bool(imm_ft)} "
		      f"JE-link={ava2.get('exhaustion_journal_entry')} {'OK' if f2b_ok else 'FAIL'}")
		ok = ok and f2b_ok

		# F2c (client, 18/08): life adjusts by DAYS as well as months —
		# +2 months +15 days moves the horizon by exactly that.
		u3 = make_test_asset(company, gross=24_000, submit=True)
		enable_depreciation(
			u3.name, total_number_of_depreciations=24, frequency_of_depreciation=1,
			depreciation_start_date=nowdate(),
		)
		h3_before = getdate(active_schedule_horizon(u3.name))
		ava3 = frappe.get_doc({
			"doctype": "Asset Value Adjustment", "asset": u3.name, "company": company,
			"date": nowdate(), "transaction_type": "Useful Life Adjustment",
			"current_asset_value": 24_000, "new_asset_value": 24_000,
			"adjusted_life_months": 2, "adjusted_life_days": 15,
		})
		ava3.flags.ignore_permissions = True
		ava3.insert()
		ava3.submit()
		h3_after = getdate(active_schedule_horizon(u3.name))
		h3_want = getdate(add_days(add_months(h3_before, 2), 15))
		f2c_ok = h3_after == h3_want
		print(
			f"f2c    +2 months +15 days: horizon {h3_before} -> {h3_after} "
			f"(want {h3_want}) {'OK' if f2c_ok else 'FAIL'}"
		)
		ok = ok and f2c_ok

		# --------------------- F3: manual depreciation blocks asset cancel
		m1 = make_test_asset(company, gross=10_000, submit=True)  # calc off
		aca = frappe.db.get_value(
			"Asset Category Account",
			{"parent": "AE Smoke Category", "company_name": company},
			["depreciation_expense_account", "accumulated_depreciation_account"], as_dict=True)
		je = frappe.get_doc({
			"doctype": "Journal Entry", "voucher_type": "Depreciation Entry",
			"company": company, "posting_date": nowdate(),
			"accounts": [
				{"account": aca.depreciation_expense_account, "debit_in_account_currency": 500,
				 "reference_type": "Asset", "reference_name": m1.name,
				 "cost_center": frappe.db.get_value("Company", company, "cost_center")},
				{"account": aca.accumulated_depreciation_account, "credit_in_account_currency": 500,
				 "reference_type": "Asset", "reference_name": m1.name},
			],
		})
		je.flags.ignore_permissions = True
		je.submit()
		try:
			m1.reload()
			m1.cancel()
			print("f3     FAIL (manually-depreciated asset cancelled)")
			ok = False
		except frappe.ValidationError as e:
			g = "posted depreciation" in str(e)
			print(f"f3     manual depreciation blocks cancel: {'OK' if g else 'FAIL: ' + str(e)}")
			ok = ok and g

		# ------ F3b: TC-042c — reversed manual JE, then asset cancel. The
		# gate passes (GA-0001-01 reversal), and core's destructive
		# delete_depreciation_entries must NOT re-cancel the original or
		# run the VR-031 db_set (B5: retired under v1).
		m2 = make_test_asset(company, gross=10_000, submit=True)  # calc off
		je2 = frappe.get_doc({
			"doctype": "Journal Entry", "voucher_type": "Depreciation Entry",
			"company": company, "posting_date": nowdate(),
			"accounts": [
				{"account": aca.depreciation_expense_account, "debit_in_account_currency": 500,
				 "reference_type": "Asset", "reference_name": m2.name,
				 "cost_center": frappe.db.get_value("Company", company, "cost_center")},
				{"account": aca.accumulated_depreciation_account, "credit_in_account_currency": 500,
				 "reference_type": "Asset", "reference_name": m2.name},
			],
		})
		je2.flags.ignore_permissions = True
		je2.submit()
		rev2 = frappe.get_doc({
			# core requires Depreciation Entry whenever rows reference an
			# Asset (validate_depr_account_and_depr_entry_voucher_type)
			"doctype": "Journal Entry", "voucher_type": "Depreciation Entry",
			"company": company, "posting_date": nowdate(),
			"reversal_of": je2.name,
			"user_remark": "GA-0001-01 reversal of manual depreciation (F3b)",
			"accounts": [
				{"account": aca.accumulated_depreciation_account, "debit_in_account_currency": 500,
				 "reference_type": "Asset", "reference_name": m2.name},
				{"account": aca.depreciation_expense_account, "credit_in_account_currency": 500,
				 "reference_type": "Asset", "reference_name": m2.name},
			],
		})
		rev2.flags.ignore_permissions = True
		rev2.submit()
		frappe.db.set_value("Asset", m2.name, "value_after_depreciation", 12_345,
			update_modified=False)  # sentinel: the VR-031 db_set would clobber it
		m2.reload()
		m2.cancel()
		orig_je_doc = frappe.db.get_value("Journal Entry", je2.name, "docstatus")
		orig_gl_live = frappe.db.count("GL Entry", {"voucher_no": je2.name, "is_cancelled": 0})
		rev_ok = (
			frappe.db.get_value("Asset", m2.name, "docstatus") == 2
			and orig_je_doc == 1
			and orig_gl_live == 2  # both legs still posted — nothing unposted
			and frappe.db.get_value("Journal Entry", rev2.name, "docstatus") == 1
			and frappe.db.get_value("Asset", m2.name, "value_after_depreciation") == 12_345
		)
		print(
			f"f3b    TC-042c manual-JE reversed then asset cancel: original "
			f"docstatus={orig_je_doc} gl-live-rows={orig_gl_live} sentinel-kept="
			f"{frappe.db.get_value('Asset', m2.name, 'value_after_depreciation') == 12_345} "
			f"{'OK' if rev_ok else 'FAIL'}"
		)
		ok = ok and rev_ok

		# F3c: never-depreciated calc=0 asset — cancel succeeds and the
		# VR-031 db_set never runs (same sentinel).
		m3 = make_test_asset(company, gross=8_000, submit=True)
		frappe.db.set_value("Asset", m3.name, "value_after_depreciation", 54_321,
			update_modified=False)
		m3.reload()
		m3.cancel()
		f3c_ok = (
			frappe.db.get_value("Asset", m3.name, "docstatus") == 2
			and frappe.db.get_value("Asset", m3.name, "value_after_depreciation") == 54_321
		)
		print(
			f"f3c    never-depreciated asset cancel: docstatus="
			f"{frappe.db.get_value('Asset', m3.name, 'docstatus')} sentinel-kept="
			f"{frappe.db.get_value('Asset', m3.name, 'value_after_depreciation') == 54_321} "
			f"{'OK' if f3c_ok else 'FAIL'}"
		)
		ok = ok and f3c_ok

		# ------------------- F4: opening JE reversed on clean asset cancel
		c1 = make_test_asset(company, gross=8_000, submit=True)  # opening JE fires
		ft = frappe.db.get_value(
			"Financial Treatment",
			{"asset": c1.name, "transaction_type": "Existing-Asset Opening", "status": "Posted"},
			"name")
		c1.reload()
		c1.cancel()
		ft_status = frappe.db.get_value("Financial Treatment", ft, "status")
		mirror = frappe.db.get_value(
			"Financial Treatment",
			{"asset": c1.name, "reversal_reference": ft}, "journal_entry")
		f4_ok = ft_status == "Reversed" and bool(mirror) and frappe.db.get_value(
			"Journal Entry", mirror, "docstatus") == 1
		print(f"f4     opening FT {ft_status} (want Reversed), mirror JE {mirror} {'OK' if f4_ok else 'FAIL'}")
		ok = ok and f4_ok

		# --------------------------------- F5: reclassification model
		cat2 = "AE Smoke Category 2"
		if not frappe.db.exists("Asset Category", cat2):
			src_aca = frappe.db.get_value(
				"Asset Category Account", {"parent": "AE Smoke Category", "company_name": company},
				["fixed_asset_account", "accumulated_depreciation_account", "depreciation_expense_account"],
				as_dict=True)
			frappe.get_doc({
				"doctype": "Asset Category", "asset_category_name": cat2,
				"accounts": [{
					"company_name": company,
					"fixed_asset_account": src_aca.fixed_asset_account,
					"accumulated_depreciation_account": src_aca.accumulated_depreciation_account,
					"depreciation_expense_account": src_aca.depreciation_expense_account,
				}],
			}).insert(ignore_permissions=True)

		item2 = "AE-SMOKE-ITEM-2"
		if not frappe.db.exists("Item", item2):
			frappe.get_doc({
				"doctype": "Item", "item_code": item2,
				"item_name": "AE Smoke Fixed Asset Item 2",
				"item_group": frappe.db.get_value("Item Group", {"is_group": 0}, "name"),
				"is_fixed_asset": 1, "is_stock_item": 0, "asset_category": cat2,
			}).insert(ignore_permissions=True)

		r_src = make_test_asset(company, gross=20_000, submit=True)
		r_tgt = frappe.get_doc({
			"doctype": "Asset", "company": company, "item_code": item2,
			"asset_name": "AE Smoke Reclass Target", "asset_category": cat2,
			"location": r_src.location,
			"purchase_amount": 1, "net_purchase_amount": 1,
			"purchase_date": nowdate(), "available_for_use_date": nowdate(),
			"calculate_depreciation": 0,
		})
		r_tgt.flags.ignore_permissions = True
		r_tgt.insert()  # DRAFT target in the new category

		cap = frappe.get_doc({
			"doctype": "Asset Capitalization",
			"transaction_type": "Capitalized Maintenance",
			"transaction_sub_type": "Reclassification / Asset Category Transfer",
			"target_asset": r_tgt.name, "company": company,
			"posting_date": nowdate(), "posting_time": frappe.utils.nowtime(),
			"entry_type": "Capitalization",
			"asset_items": [{"asset": r_src.name}],
		})
		cap.flags.ignore_permissions = True
		cap.flags.ignore_mandatory = True
		cap.insert()
		cap.submit()

		src_after = frappe.db.get_value("Asset", r_src.name, ["docstatus"], as_dict=True)
		tgt_after = frappe.db.get_value(
			"Asset", r_tgt.name,
			["docstatus", "net_purchase_amount", "reclassified_from"], as_dict=True)
		tgt_vals = recalculate_asset_values(r_tgt.name, save=False)
		reclass_je = frappe.db.get_value(
			"Journal Entry", {"user_remark": ("like", f"%Reclassification of {r_src.name}%"),
			 "docstatus": 1}, "name")
		# no clearing account leg; no merge log rows; no suspense JE on target
		clearing_hits = frappe.db.sql(
			"""select count(*) from `tabJournal Entry Account`
			   where parent = %s and account like '%%Clearing%%'""", reclass_je)[0][0] if reclass_je else 99
		mlog = frappe.db.count("Composite Merge Log Entry", {"parent": r_tgt.name})
		suspense_ft = frappe.db.exists(
			"Financial Treatment",
			{"asset": r_tgt.name, "transaction_type": "Existing-Asset Opening"})
		f5_ok = (
			src_after.docstatus == 2
			and tgt_after.docstatus == 1
			and flt(tgt_after.net_purchase_amount) == 20_000
			and tgt_after.reclassified_from == r_src.name
			and flt(tgt_vals["historical_asset_value"]) == 20_000
			and reclass_je and clearing_hits == 0 and mlog == 0 and not suspense_ft
		)
		print(
			f"f5     reclass: src cancelled={src_after.docstatus == 2} tgt submitted gross={tgt_after.net_purchase_amount} "
			f"HAV={tgt_vals['historical_asset_value']} JE={reclass_je} clearing-legs={clearing_hits} "
			f"merge-log={mlog} suspense-suppressed={not suspense_ft} {'OK' if f5_ok else 'FAIL'}"
		)
		ok = ok and bool(f5_ok)

		# ------------------ F6: straddling depreciation reversed at merge
		g1 = make_test_asset(company, gross=36_500, submit=True)
		enable_depreciation(
			g1.name, total_number_of_depreciations=24, frequency_of_depreciation=1,
			depreciation_start_date=get_first_day(nowdate()),
		)
		row6 = first_unposted_row(g1.name)  # EOM of current month
		_post_one(row6, getdate(nowdate()))  # posted "full month" row
		accum_before = flt(recalculate_asset_values(g1.name, save=False)["accumulated_depreciation_value"])

		if not frappe.db.get_value("Company", company, "default_capitalization_clearing_account"):
			clearing = frappe.db.get_value(
				"Account", {"company": company, "root_type": "Liability", "is_group": 0}, "name"
			)
			frappe.db.set_value(
				"Company", company, "default_capitalization_clearing_account", clearing,
				update_modified=False,
			)
		gt = make_test_asset(company, gross=60_000, submit=True)
		merge_date = add_days(get_first_day(nowdate()), 6)  # mid-period, before the posted EOM row
		cap6 = frappe.get_doc({
			"doctype": "Asset Capitalization",
			"transaction_type": "Capitalized Maintenance",
			"transaction_sub_type": "Standard Maintenance",
			"target_asset": gt.name, "company": company,
			"posting_date": merge_date, "posting_time": frappe.utils.nowtime(),
			"entry_type": "Capitalization",
			"asset_items": [{"asset": g1.name}],
		})
		cap6.flags.ignore_permissions = True
		cap6.flags.ignore_mandatory = True
		cap6.insert()
		cap6.submit()
		reversed_row = frappe.db.sql(
			"""select count(*) from `tabDepreciation Schedule` ds
			join `tabAsset Depreciation Schedule` ads on ds.parent=ads.name
			where ads.asset=%s and ifnull(ds.reversal_journal_entry,'') != ''""",
			g1.name)[0][0]

		# A6 / GAP-015 step 2 (§12.21): the straddle must re-expense
		# period start -> merge date in ONE prorated row dated the merge
		# date, at the SAME daily rate the reversed row used; the Merge
		# Log snapshots the post-proration accum/NBV and the composite
		# absorbs that NBV. (The source's DERIVED accum reads 0 after the
		# merge — the disposal leg legitimately cleared it.)
		from asset_enterprise.rounding import fa_module_round

		prorated = frappe.db.sql(
			"""select ds.schedule_date, ds.depreciation_amount, ds.days_in_period
			from `tabDepreciation Schedule` ds
			join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
			where ads.asset = %s and ads.status = 'Active' and ads.docstatus = 1
			  and ifnull(ds.journal_entry, '') != ''
			  and ds.schedule_date = %s""",
			(g1.name, merge_date),
			as_dict=True,
		)
		basis = add_days(getdate(row6.schedule_date), -(cint(row6.days_in_period) - 1))
		want_days = date_diff(merge_date, add_days(basis, -1))
		want_amount = fa_module_round(flt(row6.daily_rate) * want_days, company)
		nbv_after = flt(36_500 - want_amount)  # post-proration NBV absorbed
		mlog = frappe.db.get_value(
			"Composite Merge Log Entry",
			{"parent": gt.name, "merged_source_asset": g1.name},
			["accumulated_depreciation_at_merge", "net_book_value_at_merge"],
			as_dict=True,
		)
		tgt_hav = flt(recalculate_asset_values(gt.name, save=False)["historical_asset_value"])
		f6_ok = (
			reversed_row >= 1
			and accum_before > 0
			and len(prorated) == 1
			and flt(prorated[0].depreciation_amount) == want_amount
			and cint(prorated[0].days_in_period) == want_days
			and mlog
			and flt(mlog.accumulated_depreciation_at_merge) == want_amount
			# Money to the cent, never raw float equality: `nbv_after` is
			# a subtraction done here (36,500 - 1,448.02 = 35,051.98000...3)
			# while the stored figure is rounded, so `==` turned on which
			# day the fixture happened to run — green on a 30-day straddle,
			# red on a 29-day one (method note 2 of the invariant register).
			and abs(flt(mlog.net_book_value_at_merge) - nbv_after) < 0.01
			and abs(tgt_hav - flt(60_000 + nbv_after)) < 0.01
		)
		print(
			f"f6     straddling row reversed at merge: flagged-rows={reversed_row} "
			f"prorated-rows={len(prorated)} "
			f"days={cint(prorated[0].days_in_period) if prorated else 0}/{want_days} "
			f"amount={flt(prorated[0].depreciation_amount) if prorated else 0:,.2f}/{want_amount:,.2f} "
			f"merge-log accum={flt(mlog.accumulated_depreciation_at_merge) if mlog else 0:,.2f} "
			f"NBV={flt(mlog.net_book_value_at_merge) if mlog else 0:,.2f}/{nbv_after:,.2f} "
			f"target-HAV {tgt_hav:,.2f} (want {60_000 + nbv_after:,.2f}) "
			f"{'OK' if f6_ok else 'FAIL'}"
		)
		ok = ok and f6_ok

		# F6b: the CATCH-UP straddle — the reversed row spans several
		# months (basis -> EOM of a later posting month, §4.5). The
		# prorated re-post must STILL be ONE row covering basis -> merge
		# date (first_posting_date coalescing in the merge flow), not one
		# JE per sub-period month-end.
		g2 = make_test_asset(company, gross=8_500_000, submit=True)
		enable_depreciation(
			g2.name, total_number_of_depreciations=36, frequency_of_depreciation=1,
			depreciation_start_date=nowdate(),
			available_for_use_date=add_months(nowdate(), -3),
		)
		row6b = first_unposted_row(g2.name)  # catch-up row: basis -> EOM of this month
		_post_one(row6b, getdate(nowdate()))
		gt2 = make_test_asset(company, gross=60_000, submit=True)
		cap6b = frappe.get_doc({
			"doctype": "Asset Capitalization",
			"transaction_type": "Capitalized Maintenance",
			"transaction_sub_type": "Standard Maintenance",
			"target_asset": gt2.name, "company": company,
			"posting_date": merge_date, "posting_time": frappe.utils.nowtime(),
			"entry_type": "Capitalization",
			"asset_items": [{"asset": g2.name}],
		})
		cap6b.flags.ignore_permissions = True
		cap6b.flags.ignore_mandatory = True
		cap6b.insert()
		cap6b.submit()
		prorated_b = frappe.db.sql(
			"""select ds.schedule_date, ds.depreciation_amount, ds.days_in_period
			from `tabDepreciation Schedule` ds
			join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
			where ads.asset = %s and ads.status = 'Active' and ads.docstatus = 1
			  and ifnull(ds.journal_entry, '') != ''
			  and ds.schedule_date = %s""",
			(g2.name, merge_date),
			as_dict=True,
		)
		basis_b = add_days(getdate(row6b.schedule_date), -(cint(row6b.days_in_period) - 1))
		want_days_b = date_diff(merge_date, add_days(basis_b, -1))
		want_amount_b = fa_module_round(flt(row6b.daily_rate) * want_days_b, company)
		nbv_after_b = flt(8_500_000 - want_amount_b)
		mlog_b = frappe.db.get_value(
			"Composite Merge Log Entry",
			{"parent": gt2.name, "merged_source_asset": g2.name},
			["accumulated_depreciation_at_merge", "net_book_value_at_merge"],
			as_dict=True,
		)
		tgt_hav_b = flt(recalculate_asset_values(gt2.name, save=False)["historical_asset_value"])
		f6b_ok = (
			len(prorated_b) == 1
			and flt(prorated_b[0].depreciation_amount) == want_amount_b
			and cint(prorated_b[0].days_in_period) == want_days_b
			and mlog_b
			and abs(flt(mlog_b.accumulated_depreciation_at_merge) - want_amount_b) < 0.005
			# float noise, not money: 8,500,000 - 550,638.69 is
			# 7,949,361.3100000005 in binary (29/09 fixture dates)
			and abs(flt(mlog_b.net_book_value_at_merge) - nbv_after_b) < 0.005
			and abs(tgt_hav_b - flt(60_000 + nbv_after_b)) < 0.005
		)
		print(
			f"f6b    catch-up straddle coalesced: prorated-rows={len(prorated_b)} "
			f"days={cint(prorated_b[0].days_in_period) if prorated_b else 0}/{want_days_b} "
			f"amount={flt(prorated_b[0].depreciation_amount) if prorated_b else 0:,.2f}/{want_amount_b:,.2f} "
			f"merge-log NBV={flt(mlog_b.net_book_value_at_merge) if mlog_b else 0:,.2f}/{nbv_after_b:,.2f} "
			f"target-HAV {tgt_hav_b:,.2f} (want {60_000 + nbv_after_b:,.2f}) "
			f"{'OK' if f6b_ok else 'FAIL'}"
		)
		ok = ok and f6b_ok

		# ----------------------------------------- F7: SI disposal gate
		frappe.db.set_single_value("Asset Settings", "prevent_disposal_before_full_invoicing", 1)
		from asset_enterprise.invoice_diff import si_validate

		fake_asset = make_test_asset(company, gross=5_000, submit=True)
		frappe.db.set_value("Asset", fake_asset.name, "purchase_receipt", "PR-FAKE-001",
			update_modified=False)
		class _FakeSI:
			items = [frappe._dict(asset=fake_asset.name, idx=1)]

			def get(self, key, default=None):  # si_validate reads is_return
				return getattr(self, key, default)

		fake_si = _FakeSI()
		try:
			si_validate(fake_si)
			print("f7     FAIL (uninvoiced asset sale passed)")
			ok = False
		except frappe.ValidationError as e:
			g = "VR-011" in str(e)
			print(f"f7     SI disposal gated: {'OK' if g else 'FAIL: ' + str(e)}")
			ok = ok and g
		frappe.db.set_single_value("Asset Settings", "prevent_disposal_before_full_invoicing", 0)

		# ---------- F8: GAP-036 grouping asset — zero financial footprint
		# (N1: the container must be unreachable by every value-touching
		# transaction — AVA, capitalized repair, Capitalized Maintenance
		# as TARGET or SOURCE — and the built-in create/scrap rules hold.)
		gn = frappe.get_doc({
			"doctype": "Asset",
			"company": company,
			"item_code": "AE-SMOKE-ITEM",
			"asset_name": "AE Smoke Group Node",
			"asset_category": "AE Smoke Category",
			"location": frappe.db.get_value("Location", {}, "name"),
			"purchase_date": nowdate(),
			"purchase_amount": 0,
			"net_purchase_amount": 0,
			"available_for_use_date": nowdate(),
			"calculate_depreciation": 0,
			"is_group_node": 1,
		})
		gn.flags.ignore_permissions = True
		gn.insert()
		gn.submit()

		def _group_refused(fn):
			try:
				fn()
			except frappe.ValidationError as e:
				return "Grouping Asset" in str(e)
			return False

		# 1. A non-zero value on a group node is rejected at Asset validate.
		gn_bad = frappe.get_doc({
			"doctype": "Asset",
			"company": company,
			"item_code": "AE-SMOKE-ITEM",
			"asset_name": "AE Smoke Bad Group Node",
			"asset_category": "AE Smoke Category",
			"location": frappe.db.get_value("Location", {}, "name"),
			"purchase_amount": 5_000,
			"net_purchase_amount": 5_000,
			"available_for_use_date": nowdate(),
			"calculate_depreciation": 0,
			"is_group_node": 1,
		})
		gn_bad.flags.ignore_permissions = True
		f8_val = _group_refused(lambda: gn_bad.insert())

		# 2. Never depreciates: no finance book, no schedule.
		f8_nodep = (
			not frappe.db.exists("Asset Finance Book", {"parent": gn.name})
			and not frappe.db.exists("Asset Depreciation Schedule", {"asset": gn.name})
		)

		# 3. Cannot be disposed (existing disposal.py guard).
		from asset_enterprise.disposal import scrap_asset

		f8_scrap = _group_refused(lambda: scrap_asset(gn.name))

		# 4. AVA on the node refused (N1 guard 1).
		ava_g = frappe.get_doc({
			"doctype": "Asset Value Adjustment",
			"company": company,
			"asset": gn.name,
			"date": nowdate(),
			"transaction_type": "Upward Revaluation",
			"current_asset_value": 0,
			"new_asset_value": 100_000,
			"difference_amount": 100_000,
			"difference_account": pick_plain_account(company, "Asset"),
		})
		ava_g.flags.ignore_permissions = True
		f8_ava = _group_refused(lambda: ava_g.insert())

		# 5. Capitalized repair on the node refused (N1 guard 2).
		rep_g = frappe.get_doc({
			"doctype": "Asset Repair",
			"company": company,
			"asset": gn.name,
			"failure_date": nowdate(),
			"capitalize_repair_cost": 1,
			"repair_cost": 10_000,
			"repair_status": "Completed",
		})
		rep_g.flags.ignore_permissions = True
		f8_repair = _group_refused(lambda: rep_g.insert())

		# 6. Capitalized Maintenance with the node as TARGET refused
		#    (N1 guard 3a).
		cap_g_t = frappe.get_doc({
			"doctype": "Asset Capitalization",
			"transaction_type": "Capitalized Maintenance",
			"target_asset": gn.name,
			"company": company,
			"posting_date": nowdate(),
			"posting_time": frappe.utils.nowtime(),
			"entry_type": "Capitalization",
		})
		cap_g_t.flags.ignore_permissions = True
		cap_g_t.flags.ignore_mandatory = True
		f8_cap_t = _group_refused(lambda: cap_g_t.insert())

		# 7. Capitalized Maintenance with the node as merge/reclass SOURCE
		#    refused (N1 guard 3b) — even before the target is validated.
		cap_g_s = frappe.get_doc({
			"doctype": "Asset Capitalization",
			"transaction_type": "Capitalized Maintenance",
			"company": company,
			"posting_date": nowdate(),
			"posting_time": frappe.utils.nowtime(),
			"entry_type": "Capitalization",
			"asset_items": [{"asset": gn.name}],
		})
		cap_g_s.flags.ignore_permissions = True
		cap_g_s.flags.ignore_mandatory = True
		f8_cap_s = _group_refused(lambda: cap_g_s.insert())

		# 8. Posts nothing: no GL and no Financial Treatment against the
		#    node after every refusal above.
		f8_nogl = (
			frappe.db.count("GL Entry", {"against_voucher": gn.name}) == 0
			and not frappe.db.exists("Financial Treatment", {"asset": gn.name})
		)

		f8_ok = (
			f8_val and f8_nodep and f8_scrap and f8_ava
			and f8_repair and f8_cap_t and f8_cap_s and f8_nogl
		)
		print(
			f"f8     grouping asset zero-footprint: value-rejected={f8_val} "
			f"no-depr={f8_nodep} scrap-refused={f8_scrap} ava-refused={f8_ava} "
			f"repair-refused={f8_repair} cap-target-refused={f8_cap_t} "
			f"cap-source-refused={f8_cap_s} zero-GL={f8_nogl} "
			f"{'OK' if f8_ok else 'FAIL'}"
		)
		ok = ok and f8_ok

		# ---------- F9: C3 — reversal posting date (dialog + role gate)
		# Default is always TODAY; a different date requires the per-
		# company Reversal Date Edit Role (Asset Settings > Reversals).
		# The endpoints enforce server-side; Administrator passes.
		from asset_enterprise.api import (
			reversal_date_editable,
			reverse_document,
		)
		from asset_enterprise import reversal

		f9_role = "AE Reversal Date Editor"
		if not frappe.db.exists("Role", f9_role):
			frappe.get_doc({"doctype": "Role", "role_name": f9_role}).insert(
				ignore_permissions=True
			)
		as9 = frappe.get_doc("Asset Settings")
		as9.append("reversal_roles", {"company": company, "reversal_date_edit_role": f9_role})
		as9.flags.ignore_permissions = True
		as9.save()

		# A temp user who can cancel AVAs and repairs but holds NO
		# reversal-date role (Accounts Manager / Manufacturing Manager).
		norole_user = frappe.get_doc({
			"doctype": "User",
			"email": "ae_c3_norole@example.com",
			"first_name": "AE C3 NoRole",
			"send_welcome_email": 0,
			"roles": [{"role": "Accounts Manager"}, {"role": "Manufacturing Manager"}],
		})
		norole_user.flags.ignore_permissions = True
		norole_user.insert(ignore_permissions=True)

		src_date = add_days(nowdate(), -3)
		other_date = add_days(nowdate(), -1)
		too_early = add_days(nowdate(), -4)

		def _mk_ava():
			a = make_test_asset(company, gross=1_000_000, submit=True)
			ava = frappe.get_doc({
				"doctype": "Asset Value Adjustment",
				"company": company,
				"asset": a.name,
				"date": src_date,
				"transaction_type": "Upward Revaluation",
				"current_asset_value": 1_000_000,
				"new_asset_value": 1_200_000,
				"difference_amount": 200_000,
				"difference_account": pick_plain_account(company, "Asset"),
			})
			ava.flags.ignore_permissions = True
			ava.insert()
			ava.submit()
			return ava

		def _rev_date_of(source_name):
			return frappe.db.get_value(
				"Asset Value Adjustment",
				{"reversal_of_ava": source_name, "docstatus": 1},
				"date",
			)

		def _refused(fn, needle):
			try:
				fn()
			except frappe.ValidationError as e:
				return needle in str(e)
			return False

		def _as_user(user, fn):
			prev = frappe.session.user
			try:
				frappe.set_user(user)
				return fn()
			finally:
				frappe.set_user(prev)

		# (a) today needs no role: non-holder cancels via the endpoint.
		ava_a = _mk_ava()
		f9_today = bool(
			_as_user(
				norole_user.name,
				lambda: reverse_document("Asset Value Adjustment", ava_a.name, posting_date=nowdate()),
			)
		)
		f9_today = f9_today and _rev_date_of(ava_a.name) == getdate(nowdate())

		# (b) another date + Administrator (has the role): date flows to
		# the Reversal AVA AND the mirror FT.
		ava_b = _mk_ava()
		f9_other = bool(reverse_document("Asset Value Adjustment", ava_b.name, posting_date=other_date))
		f9_other = f9_other and _rev_date_of(ava_b.name) == getdate(other_date)
		ft_b = frappe.db.get_value(
			"Financial Treatment",
			{"asset": frappe.db.get_value("Asset Value Adjustment", ava_b.name, "asset"),
			 "reversal_reference": ("is", "set")},
			"posting_date",
		)
		f9_other = f9_other and getdate(ft_b) == getdate(other_date)

		# (c) another date + non-holder: refused; source stays submitted.
		ava_c = _mk_ava()
		f9_gate = _as_user(
			norole_user.name,
			lambda: _refused(
				lambda: reverse_document("Asset Value Adjustment", ava_c.name, posting_date=other_date),
				"requires the",
			),
		)
		f9_gate = f9_gate and reversal.is_standing("Asset Value Adjustment", ava_c.name)

		# (d) a date before the source posting date: refused even for
		# Administrator.
		ava_d = _mk_ava()
		f9_early = _refused(
			lambda: reverse_document("Asset Value Adjustment", ava_d.name, posting_date=too_early),
			"before the Asset Value Adjustment posting date",
		)
		f9_early = f9_early and reversal.is_standing("Asset Value Adjustment", ava_d.name)

		# (e) no role configured for the company: another date refused
		# even for Administrator; today still fine.
		ava_e = _mk_ava()
		frappe.db.sql(
			"delete from `tabAsset Settings Reversal Role` where parent = 'Asset Settings'"
		)
		f9_noconf = _refused(
			lambda: reverse_document("Asset Value Adjustment", ava_e.name, posting_date=other_date),
			"No Reversal Date Edit Role is configured",
		)
		as9 = frappe.get_doc("Asset Settings")
		as9.append("reversal_roles", {"company": company, "reversal_date_edit_role": f9_role})
		as9.flags.ignore_permissions = True
		as9.save()

		# (f) repair: another date + Administrator flows to the Reversal
		# Repair completion_date AND the mirror FT posting date.
		def _mk_repair(asset):
			r = frappe.get_doc({
				"doctype": "Asset Repair",
				"asset": asset.name,
				"company": company,
				"failure_date": src_date,
				"repair_status": "Completed",
				"completion_date": src_date,
				"capitalize_repair_cost": 1,
				"repair_cost": 25_000,
				"cost_center": frappe.db.get_value("Asset", asset.name, "cost_center"),
				"purchase_invoice": None,
				"capital_work_in_progress_account": pick_plain_account(company, "Liability"),
			})
			r.flags.ignore_permissions = True
			r.insert()
			r.submit()
			return r

		r1_asset = make_test_asset(company, gross=500_000, submit=True)
		repair1 = _mk_repair(r1_asset)
		f9_rep = bool(reverse_document("Asset Repair", repair1.name, posting_date=other_date))
		rev_rep1 = frappe.db.get_value(
			"Asset Repair", {"reversal_of_repair": repair1.name, "docstatus": 1}, "name"
		)
		f9_rep = (
			f9_rep
			and bool(rev_rep1)
			# completion_date is a Datetime field — normalize before comparing
			and getdate(frappe.db.get_value("Asset Repair", rev_rep1, "completion_date"))
			== getdate(other_date)
		)
		f9_rep = f9_rep and getdate(
			frappe.db.get_value(
				"Financial Treatment",
				{"asset": r1_asset.name, "reversal_reference": ("is", "set")},
				"posting_date",
			)
		) == getdate(other_date)

		# (g) repair: another date + non-holder refused.
		r2_asset = make_test_asset(company, gross=500_000, submit=True)
		repair2 = _mk_repair(r2_asset)
		f9_rep_gate = _as_user(
			norole_user.name,
			lambda: _refused(
				lambda: reverse_document("Asset Repair", repair2.name, posting_date=other_date),
				"requires the",
			),
		)

		# (h) UX helper mirrors the enforcement.
		ed_norole = _as_user(norole_user.name, lambda: reversal_date_editable(company)["editable"] is False)
		ed_admin = reversal_date_editable(company)["editable"] is True

		f9_ok = (
			f9_today and f9_other and f9_gate and f9_early and f9_noconf
			and f9_rep and f9_rep_gate and ed_norole and ed_admin
		)
		print(
			f"f9     reversal date: today-no-role={f9_today} other-date-admin={f9_other} "
			f"non-holder-refused={f9_gate} before-source-refused={f9_early} "
			f"no-role-config-refused={f9_noconf} repair-date={f9_rep} "
			f"repair-non-holder-refused={f9_rep_gate} ux-helper={ed_norole and ed_admin} "
			f"{'OK' if f9_ok else 'FAIL'}"
		)
		ok = ok and f9_ok

		# ---------- F10: C6 — §9 schema fields present and populated
		# FT: transaction_sub_type / is_reversal / reverses / account_set.
		# TC: enabled (enforced) + handler_module. ADS: superseded_by.
		# AVA: transaction_sub_type.
		from asset_enterprise import tcc as tcc_mod
		from asset_enterprise.depreciation import supersede_and_regenerate

		# (1) Transaction Category seeds carry enabled + handler_module.
		tc_ok = True
		for cat in ("Addition", "Disposal", "Impairment", "Revaluation",
					"Useful Life Adjustment", "Depreciation"):
			row = frappe.db.get_value(
				"Transaction Category", cat, ["enabled", "handler_module"], as_dict=True
			)
			tc_ok = tc_ok and bool(row) and row.enabled == 1 and row.handler_module == "asset_enterprise.tcc"

		# (2) a disabled category is refused by the TCC (restored after).
		frappe.db.set_value("Transaction Category", "Revaluation", "enabled", 0, update_modified=False)
		disabled_ok = False
		try:
			tcc_mod.apply(source_doc=("Asset", "NOPE"), category="Revaluation", asset="NOPE")
		except frappe.ValidationError as e:
			disabled_ok = "disabled" in str(e)
		frappe.db.set_value("Transaction Category", "Revaluation", "enabled", 1, update_modified=False)

		# (3) forward FT: account_set snapshot, is_reversal falsy, the
		# source's transaction_sub_type carried onto the treatment.
		a10 = make_test_asset(company, gross=1_000_000, submit=True)
		ava10 = frappe.get_doc({
			"doctype": "Asset Value Adjustment",
			"company": company,
			"asset": a10.name,
			"date": add_days(nowdate(), -3),
			"transaction_type": "Upward Revaluation",
			"transaction_sub_type": "F10 Sub",
			"current_asset_value": 1_000_000,
			"new_asset_value": 1_200_000,
			"difference_amount": 200_000,
			"difference_account": pick_plain_account(company, "Asset"),
		})
		ava10.flags.ignore_permissions = True
		ava10.insert()
		ava10.submit()
		fwd_ft = frappe.db.get_value(
			"Financial Treatment",
			{"source_doctype": "Asset Value Adjustment", "source_name": ava10.name, "status": "Posted"},
			["name", "account_set", "is_reversal", "transaction_sub_type"], as_dict=True,
		)
		fwd_ok = (
			bool(fwd_ft)
			and bool(fwd_ft.account_set)  # JSON list of account legs
			and not fwd_ft.is_reversal
			and fwd_ft.transaction_sub_type == "F10 Sub"
		)

		# (4) mirror FT: is_reversal=1, reverses -> original, account_set,
		# sub-type carried from the original.
		reverse_document("Asset Value Adjustment", ava10.name, posting_date=nowdate())
		mirror_ft = frappe.db.get_value(
			"Financial Treatment",
			{"asset": a10.name, "is_reversal": 1, "status": "Posted"},
			["name", "reverses", "account_set", "transaction_sub_type"], as_dict=True,
		)
		mirror_ok = (
			bool(mirror_ft)
			and mirror_ft.reverses == fwd_ft.name
			and bool(mirror_ft.account_set)
			and mirror_ft.transaction_sub_type == "F10 Sub"
		)

		# (5) supersession two-way link: old.superseded_by = new, and
		# new.supersedes = old (backward side).
		s10 = make_test_asset(company, gross=10_000, submit=True)
		enable_depreciation(
			s10.name, total_number_of_depreciations=24, frequency_of_depreciation=1,
			depreciation_start_date=get_first_day(add_months(nowdate(), -1)),
		)
		row_s = first_unposted_row(s10.name)
		_post_one(row_s, getdate(nowdate()))
		supersede_and_regenerate(s10.name, as_of_date=nowdate(), reason="F10 probe")
		sched_old = frappe.db.get_value(
			"Asset Depreciation Schedule",
			{"asset": s10.name, "status": "Superseded", "docstatus": 1}, "name",
		)
		sched_new = frappe.db.get_value(
			"Asset Depreciation Schedule",
			{"asset": s10.name, "status": "Active", "docstatus": 1}, "name",
		)
		sb_ok = (
			bool(sched_old)
			and bool(sched_new)
			and frappe.db.get_value("Asset Depreciation Schedule", sched_old, "superseded_by") == sched_new
			and frappe.db.get_value("Asset Depreciation Schedule", sched_new, "supersedes") == sched_old
		)

		f10_ok = tc_ok and disabled_ok and fwd_ok and mirror_ok and sb_ok
		print(
			f"f10    C6 schema: tc-seeds={tc_ok} disabled-refused={disabled_ok} "
			f"forward-FT(account_set/sub-type)={fwd_ok} mirror-FT(is_reversal/reverses)={mirror_ok} "
			f"superseded-by-link={sb_ok} "
			f"{'OK' if f10_ok else 'FAIL'}"
		)
		ok = ok and f10_ok

		# ================= Phase 11b guard/enrichment checks =================

		# T3/T4 (VR-010 / VR-025): movement guards.
		p1 = make_test_asset(company, gross=9_000, submit=True)
		child = make_test_asset(company, gross=4_000, submit=True)
		frappe.db.set_value("Asset", child.name, "parent_asset", p1.name, update_modified=False)
		loc2 = frappe.db.get_value("Location", {"name": ["!=", p1.location]}, "name") or p1.location
		mv = frappe.get_doc({
			"doctype": "Asset Movement", "company": company, "purpose": "Transfer",
			"transaction_date": frappe.utils.now(),
			"assets": [{"asset": p1.name, "target_location": loc2}],
		})
		mv.flags.ignore_permissions = True
		try:
			mv.insert()
			print("t3     FAIL (parent with children moved)")
			ok = False
		except frappe.ValidationError as e:
			g = "VR-010" in str(e)
			print(f"t3     parent-with-children transfer blocked: {'OK' if g else 'FAIL: ' + str(e)}")
			ok = ok and g

		group_cc = frappe.db.get_value("Cost Center", {"company": company, "is_group": 1}, "name")
		if group_cc:
			mv2 = frappe.get_doc({
				"doctype": "Asset Movement", "company": company, "purpose": "Transfer",
				"transaction_date": frappe.utils.now(),
				"assets": [{"asset": child.name, "target_cost_center": group_cc}],
			})
			mv2.flags.ignore_permissions = True
			try:
				mv2.insert()
				print("t4     FAIL (group cost center accepted)")
				ok = False
			except frappe.ValidationError as e:
				g = "VR-025" in str(e)
				print(f"t4     group cost center blocked: {'OK' if g else 'FAIL: ' + str(e)}")
				ok = ok and g

		# T5 (VR-039): direct merge-log edit rejected.
		comp2 = make_test_asset(company, gross=15_000, submit=True)
		frappe.get_doc({
			"doctype": "Composite Merge Log Entry", "parenttype": "Asset",
			"parent": comp2.name, "parentfield": "merge_log", "idx": 1,
			"merged_source_asset": p1.name, "merged_date": nowdate(),
			"historical_value_at_merge": 1, "net_book_value_at_merge": 1, "status": "Active",
		}).db_insert()
		doc2 = frappe.get_doc("Asset", comp2.name)
		doc2.merge_log[0].status = "Reversed"
		doc2.flags.ignore_permissions = True
		try:
			doc2.save()
			print("t5     FAIL (direct merge-log edit saved)")
			ok = False
		except frappe.exceptions.ValidationError as e:
			# frappe's non-allow-on-submit protection OR our VR-039 guard —
			# either satisfies the rule.
			g = "VR-039" in str(e) or "Not allowed to change" in str(e)
			print(f"t5     direct merge-log edit blocked: {'OK' if g else 'FAIL: ' + str(e)}")
			ok = ok and g

		# T6 (VR-036): dropping a posted row raises.
		ads_name = frappe.db.get_value(
			"Asset Depreciation Schedule", {"asset": a0.name, "status": "Active"}, "name")
		sched = frappe.get_doc("Asset Depreciation Schedule", ads_name)
		sched.depreciation_schedule = [r for r in sched.depreciation_schedule if not r.journal_entry]
		sched.flags.ignore_permissions = True
		try:
			sched.save()
			print("t6     FAIL (posted row dropped)")
			ok = False
		except frappe.exceptions.ValidationError as e:
			# frappe's row-count protection OR our VR-036 guard — either
			# satisfies the rule.
			g = "VR-036" in str(e) or "Not allowed to change" in str(e)
			print(f"t6     posted-row drop blocked: {'OK' if g else 'FAIL: ' + str(e)}")
			ok = ok and g

		# T7: useful_life_after populated + movement summary row.
		ula = frappe.db.get_value(
			"Asset Activity",
			{"asset": a0.name, "transaction_category": "Depreciation"},
			"useful_life_after",
		)
		t7_ok = flt(ula) == 24
		print(f"t7     useful_life_after on TCC row = {ula} (want 24) {'OK' if t7_ok else 'FAIL'}")
		ok = ok and t7_ok

		# T8: AVA difference account defaults from the chain.
		liab = pick_plain_account(company, "Liability")
		frappe.db.set_value(
			"Company", company, "default_impairment_loss_account", liab, update_modified=False)
		ava_d = frappe.get_doc({
			"doctype": "Asset Value Adjustment", "asset": s1.name, "company": company,
			"date": nowdate(), "transaction_type": "Initial Impairment",
			"current_asset_value": 50_000, "new_asset_value": 49_000,
		})
		ava_d.flags.ignore_permissions = True
		ava_d.insert()
		t8_ok = ava_d.difference_account == liab
		print(f"t8     AVA impairment account defaulted = {ava_d.difference_account} {'OK' if t8_ok else 'FAIL'}")
		ok = ok and t8_ok

		# T9: the client's own Capitalized Maintenance worked example
		# ("FA Test After WP - with calculatioin.xlsx", sheet Dep Calcu):
		# 32,500 in service 25/03/2026 over 36 months = 29.680365/day,
		# posted through 30/06, merged 17/08 with Extended Life 0.
		# Depreciation must run to the MERGE date at the schedule's own
		# daily rate, both catch-up rows must POST, and only what is left
		# may transfer. Core's reschedule used to rebuild these rows on
		# its monthly model (32,500/36 = 902.78) and left the last one
		# unposted, overstating the transferred NBV.
		from asset_enterprise.setup.verify_tc import (
			_category, _cm_merge, _company, _depreciating_asset, _plain, _plain_asset,
			_post_through, _rows,
		)

		cm_company = _company()
		cm_cat = _category(cm_company, "TC IT Equipment", suspense=_plain(cm_company, "Liability"))
		cm_clearing = _plain(cm_company, "Liability")
		frappe.db.set_value(
			"Asset Category Account", {"parent": cm_cat, "company_name": cm_company},
			"capitalization_clearing_account", cm_clearing, update_modified=False)
		cm_target = _plain_asset(cm_company, cm_cat, "T9 COMPOSITE", 112_000)
		cm_target.submit()
		cm_src = _depreciating_asset(
			cm_company, cm_cat, "T9 SOURCE 32500/36m", 32_500, "2026-03-31", 36, "2026-03-25")
		_post_through(cm_src.name, "2026-06-30")
		_cm_merge(cm_company, cm_target.name, cm_src.name, posting_date="2026-08-17")

		_s, t9_rows = _rows(cm_src.name)
		by_date = {str(r.schedule_date): r for r in t9_rows}
		jul, aug = by_date.get("2026-07-31"), by_date.get("2026-08-17")
		accum = flt(sum(flt(r.depreciation_amount) for r in t9_rows), 2)
		t9_ok = (
			jul and aug
			# CH-12 amended 01/09 — actual-day denominator. The client's
			# original example, on the superseded 365-basis, read
			# 920.09 / 504.57 / accum 4,333.33 / NBV 28,166.67.
			and flt(jul.depreciation_amount, 2) == 919.25
			and flt(aug.depreciation_amount, 2) == 504.11
			and flt(aug.days_in_period) == 17
			and jul.journal_entry and aug.journal_entry
			and accum == 4_329.38   # 365-basis: 4,333.33
			and not [r for r in t9_rows if getdate(r.schedule_date) > getdate("2026-08-17")]
		)
		print(
			f"t9     client CM example: Jul={jul and flt(jul.depreciation_amount, 2)} (want 919.25; 365-basis was 920.09) "
			f"Aug17={aug and flt(aug.depreciation_amount, 2)} over "
			f"{aug and aug.days_in_period}d (want 504.11/17), both posted="
			f"{bool(jul and jul.journal_entry and aug and aug.journal_entry)}, accum={accum:,.2f} "
			f"(want 4,333.33), transferred NBV={flt(32_500 - accum, 2):,.2f} (want 28,166.67) "
			f"{'OK' if t9_ok else 'FAIL'}"
		)
		ok = ok and bool(t9_ok)

		# T10: VR-043 requires all prior periods to be posted. Use a
		# current-month event so this fixture does not expire with the calendar.
		from asset_enterprise.depreciation import post_schedule_entries
		from asset_enterprise.rounding import fa_module_round

		t10_event = getdate(nowdate())
		t10_start = getdate(add_months(get_first_day(t10_event), -5))
		t10_end = getdate(add_days(add_months(t10_start, 60), -1))
		t10 = make_test_asset(company, gross=125_000, submit=False)
		t10.purchase_date = t10_start
		t10.available_for_use_date = t10_start
		t10.save()
		t10.submit()
		enable_depreciation(
			t10.name, total_number_of_depreciations=60,
			available_for_use_date=t10_start, depreciation_start_date=t10_start,
		)
		t10_sched = frappe.db.get_value(
			"Asset Depreciation Schedule",
			{"asset": t10.name, "status": "Active", "docstatus": 1}, "name",
		)
		post_schedule_entries(t10_sched, add_days(get_first_day(t10_event), -1))
		before = recalculate_asset_values(t10.name, save=False)
		t10_diff = pick_plain_account(company, "Liability")
		t10_ava = frappe.get_doc({
			"doctype": "Asset Value Adjustment", "asset": t10.name, "company": company,
			"date": t10_event, "transaction_type": "Upward Revaluation",
			"current_asset_value": before["net_book_value"],
			"new_asset_value": before["net_book_value"] + 35_945.21,
			"difference_account": t10_diff,
			"cost_center": frappe.db.get_value("Asset", t10.name, "cost_center"),
		})
		t10_ava.flags.ignore_permissions = True
		t10_ava.insert()
		t10_ava.submit()
		t10_rows = frappe.db.sql(
			"""select ds.schedule_date, ds.depreciation_amount, ds.days_in_period,
			          ds.daily_rate, ifnull(ds.journal_entry, '') je
			   from `tabDepreciation Schedule` ds
			   join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
			   where ads.asset = %s and ads.status = 'Active' and ads.docstatus = 1
			   order by ds.schedule_date""", t10.name, as_dict=True,
		)
		# D-027: the event's own day uses the NEW rate. Earlier days in
		# this month keep the old actual-day rate; prior months stay posted.
		old_rate = 125_000 / (date_diff(t10_end, t10_start) + 1)
		stub = old_rate * (t10_event.day - 1)
		expected_nbv = fa_module_round(before["net_book_value"] + 35_945.21, company)
		new_rate = (expected_nbv - stub) / (date_diff(t10_end, t10_event) + 1)
		event_eom = getdate(get_last_day(t10_event))
		expected_event = fa_module_round(stub + new_rate * (date_diff(event_eom, t10_event) + 1), company)
		event_row = next(r for r in t10_rows if getdate(r.schedule_date) == event_eom)
		future_sum = fa_module_round(sum(flt(r.depreciation_amount) for r in t10_rows if not r.je), company)
		t10_counter = flt(frappe.db.get_value(
			"Asset Finance Book", {"parent": t10.name}, "value_after_depreciation"))
		t10_status = frappe.db.get_value("Asset", t10.name, "status")
		t10_ok = (
			all(r.je for r in t10_rows if getdate(r.schedule_date) < get_first_day(t10_event))
			and abs(flt(event_row.depreciation_amount) - expected_event) <= 0.01
			and future_sum == expected_nbv
			and flt(t10_counter, 2) == expected_nbv
			and t10_status == "Partially Depreciated"
		)
		print(
			f"t10    event-day split: {event_row.depreciation_amount} (want {expected_event}); "
			f"future-sum={future_sum}, counter={t10_counter} (want {expected_nbv}); "
			f"{'OK' if t10_ok else 'FAIL'}"
		)
		ok = ok and bool(t10_ok)

		# T11 (client, ACC-ASS-2026-00127): Extended Life / the fully-
		# depreciated treatment is refused on a target still carrying
		# NBV — it re-anchored the horizon to the posting date and
		# collapsed years of remaining life. Mid-life extension goes
		# through a Useful Life Adjustment instead.
		t11_probe = frappe.get_doc({
			"doctype": "Asset Capitalization",
			"transaction_type": "Capitalized Maintenance",
			"transaction_sub_type": "Standard Maintenance",
			"target_asset": t10.name,  # mid-life, NBV 154,643.85
			"company": company,
			"extended_life_months": 12,
			"fully_depreciated_treatment": "Add Value and Extend Life",
			"asset_items": [{"asset": s1.name}],
		})
		try:
			t11_probe._validate_cm()
			print("t11    FAIL (fully-depreciated TREATMENT accepted on a mid-life target)")
			ok = False
		except frappe.ValidationError as e:
			t11_ok = "Extended Life" in str(e)
			print(f"t11    treatment on mid-life target refused: {'OK' if t11_ok else 'FAIL: ' + str(e)[:120]}")
			ok = ok and t11_ok

		# T11b (client, 19/08): Extended Life months ALONE on a LIVING
		# target extend the CURRENT end of life — an overhaul that
		# prolongs service life, folded into the merge.
		from asset_enterprise.depreciation import active_schedule_horizon as t11_horizon
		from asset_enterprise.setup.verify_tc import (
			_category as t11_cat_fn, _plain as t11_plain, _cm_merge as t11_cm,
			_depreciating_asset as t11_dep_asset,
		)

		t11_company_cat = t11_cat_fn(company, "TC IT Equipment", suspense=t11_plain(company, "Liability"))
		frappe.db.set_value(
			"Asset Category Account", {"parent": t11_company_cat, "company_name": company},
			"capitalization_clearing_account", t11_plain(company, "Liability"), update_modified=False)
		t11_tgt = t11_dep_asset(company, t11_company_cat, "T11B TARGET", 60_000, "2026-02-28", 36, "2026-02-01")
		t11_src = t11_dep_asset(company, t11_company_cat, "T11B SOURCE", 12_000, "2026-02-28", 36, "2026-02-01")
		h11_before = getdate(t11_horizon(t11_tgt.name))
		fb11_before = cint(frappe.db.get_value(
			"Asset Finance Book", {"parent": t11_tgt.name}, "total_number_of_depreciations"))
		cap11 = frappe.get_doc({
			"doctype": "Asset Capitalization", "company": company,
			"transaction_type": "Capitalized Maintenance",
			"transaction_sub_type": "Standard Maintenance",
			"target_asset": t11_tgt.name, "posting_date": nowdate(), "set_posting_time": 1,
			"extended_life_months": 12,
			"asset_items": [{"asset": t11_src.name}]})
		cap11.flags.ignore_permissions = True
		cap11.insert()
		cap11.submit()
		h11_after = getdate(t11_horizon(t11_tgt.name))
		fb11_after = cint(frappe.db.get_value(
			"Asset Finance Book", {"parent": t11_tgt.name}, "total_number_of_depreciations"))
		t11b_ok = (
			h11_after == getdate(add_months(h11_before, 12))
			and fb11_after == fb11_before + 12
		)
		print(f"t11b   living-target Extended Life: horizon {h11_before} -> {h11_after} "
		      f"(want +12mo), fb periods {fb11_before} -> {fb11_after} (want +12) "
		      f"{'OK' if t11b_ok else 'FAIL'}")
		ok = ok and t11b_ok

		# T12–T14 (19/08 caller audit): every path that regenerates a
		# schedule must resume from the last POSTED row, and non-SL
		# curves must survive our §4.3 rebuild.
		from asset_enterprise import disposal as t_disposal
		from asset_enterprise.depreciation import post_schedule_entries as t_post

		# The scrap month, and everything anchored to it. Core refuses a
		# FUTURE scrap date and also refuses one BEFORE the last posted
		# row, so the fixture has to move as a whole: post through the end
		# of the month before the scrap, then scrap on its 15th. Anchoring
		# the scrap to this month while posting through last month only
		# worked from the 15th onwards — before that the suite aborted
		# outright (found 01/09).
		scrap_month = nowdate() if getdate(nowdate()).day >= 15 else add_months(nowdate(), -1)
		mid_month = str(add_days(get_first_day(scrap_month), 14))

		def _mk_posted(gross, through="today"):
			"""Posted through today by default: most tests date their change
			today, and VR-043 refuses a change while an earlier period is due
			(D-069, 05/10 — before the 15th the scrap month is the previous
			month, which stayed unposted). On or after the 15th this posts
			nothing more than the scrap-month cut-off did. The mid-month
			scrap tests pass through=None: they need the scrap month open."""
			x = make_test_asset(company, gross=gross, submit=True)
			start = get_first_day(add_months(scrap_month, -4))
			enable_depreciation(
				x.name, total_number_of_depreciations=36,
				available_for_use_date=str(start), depreciation_start_date=str(start),
			)
			sched = frappe.db.get_value("Asset Depreciation Schedule",
				{"asset": x.name, "status": "Active", "docstatus": 1}, "name")
			t_post(sched, str(add_days(get_first_day(scrap_month), -1)))
			if through:
				t_post(sched, str(nowdate() if through == "today" else through))
			return x

		def _future(asset_name):
			return frappe.db.sql("""
				select ds.schedule_date, ds.depreciation_amount, ds.days_in_period
				from `tabDepreciation Schedule` ds
				join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
				where ads.asset = %s and ads.status='Active' and ads.docstatus=1
				  and ifnull(ds.journal_entry,'') = ''
				order by ds.schedule_date""", asset_name, as_dict=True)

		# T12: mid-month partial scrap — the event month stays one full row.
		p1 = _mk_posted(36_000, through=None)
		t_disposal.partial_scrap_asset(
			p1.name, scrap_value=6_000, scrap_date=mid_month, scrapping_type="Damage")
		f1_rows = _future(p1.name)
		t12_ok = f1_rows and cint(f1_rows[0].days_in_period) >= 28
		print(f"t12    partial scrap mid-month: first future row "
		      f"{f1_rows and (str(f1_rows[0].schedule_date), f1_rows[0].days_in_period)} "
		      f"(want full month) {'OK' if t12_ok else 'FAIL'}")
		ok = ok and bool(t12_ok)

		# T12b (client, 19/08 — ACC-ASS-2026-00139): a full scrap POSTS its
		# proration up to the scrap date. Core's disposal path handed the
		# posting a list instead of a name, the blanket except swallowed
		# it, and the freeze dropped the unposted rows — usage days
		# silently became disposal loss.
		p2 = _mk_posted(24_000, through=None)
		t_disposal.scrap_asset(p2.name, scrap_date=mid_month, scrapping_type="Damage")
		p2_rows = frappe.db.sql("""
			select ds.schedule_date, ds.days_in_period, ifnull(ds.journal_entry,'') je
			from `tabDepreciation Schedule` ds
			join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
			where ads.asset = %s and ads.status = 'Active' and ads.docstatus = 1
			order by ds.schedule_date""", p2.name, as_dict=True)
		unposted_due = [str(r.schedule_date) for r in p2_rows if not r.je]
		stub = p2_rows[-1] if p2_rows else None
		t12b_ok = (
			not unposted_due
			and stub and str(stub.schedule_date) == mid_month
			and cint(stub.days_in_period) == 15
		)
		print(f"t12b   full scrap posts ALL rows incl. the stub: unposted={unposted_due or 'none'}, "
		      f"last row {stub and (str(stub.schedule_date), stub.days_in_period)} "
		      f"(want {mid_month}/15d incl. the scrap day) {'OK' if t12b_ok else 'FAIL'}")
		ok = ok and t12b_ok

		# T13: Path 1 restore — the schedule must come back ALIVE.
		# It needs its OWN asset: the same-period gate only lets a restore
		# undo a disposal in the CURRENT period, and p2 above was scrapped
		# mid-month, which is last month for the first fortnight. Scrapped
		# today so the restore is always in-period.
		from asset_enterprise.restore import restore_asset as t_restore

		p3 = _mk_posted(24_000)
		t_disposal.scrap_asset(p3.name, scrap_date=nowdate(), scrapping_type="Damage")
		t_restore(p3.name)
		f2_rows = _future(p3.name)
		t13_ok = bool(f2_rows) and getdate(f2_rows[-1].schedule_date) > getdate(nowdate())
		print(f"t13    path-1 restore: {len(f2_rows)} future rows, horizon "
		      f"{f2_rows and f2_rows[-1].schedule_date} (want a live schedule) "
		      f"{'OK' if t13_ok else 'FAIL'}")
		ok = ok and t13_ok

		# T14: a WDV asset keeps its declining curve through our on_submit.
		w1 = make_test_asset(company, gross=50_000, submit=False, with_depreciation=True)
		w1.finance_books[0].depreciation_method = "Written Down Value"
		w1.finance_books[0].rate_of_depreciation = 40
		w1.finance_books[0].daily_prorata_based = 0
		w1.flags.ignore_permissions = True
		w1.save()
		w1.submit()
		w_rows = frappe.db.sql("""
			select ds.schedule_date, ds.depreciation_amount from `tabDepreciation Schedule` ds
			join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
			where ads.asset = %s and ads.status='Active' and ads.docstatus=1
			order by ds.schedule_date""", w1.name)
		# WDV declines YEAR over year (equal monthly rows within a year);
		# our flattened rebuild would instead show day-count variation
		# month to month and no year step. Core steps the WDV base at each
		# FISCAL year end, and this asset starts depreciating today, so the
		# rows are grouped by the fiscal year they fall in, not by index (a
		# November start puts row 1 in December and row 2 in the next year).
		# The first row (first-period proration) and the last (it lands the
		# remaining value) are not part of the curve.
		from erpnext.accounts.utils import get_fiscal_year

		by_year = {}
		for when, amount in w_rows[1:-1]:
			by_year.setdefault(get_fiscal_year(when, company=company)[0], []).append(flt(amount))
		years = list(by_year.values())[:2]
		t14_ok = (
			len(years) == 2
			and all(len(set(y)) == 1 for y in years)
			and years[0][0] > years[1][0]
			and max(len(y) for y in years) >= 2
		)
		print(f"t14    WDV curve preserved: by fiscal year {[sorted(set(y)) for y in years]} "
		      f"({[len(y) for y in years]} rows) (want yearly decline, flat within year) "
		      f"{'OK' if t14_ok else 'FAIL'}")
		ok = ok and t14_ok

		# T15–T17 (client, 19/08 — ACC-JV-2026-00661): the transaction
		# type governs the fields. A UL adjustment posts NO JE of its own
		# (exhaustion depreciation aside); mixed intent is refused both
		# ways; the §3.4 combined type carries both legs.
		def _ava_doc(asset_name, ttype, **extra):
			base = {
				"doctype": "Asset Value Adjustment", "asset": asset_name,
				"company": company, "date": nowdate(), "transaction_type": ttype,
			}
			base.update(extra)
			# An adjustment is measured from the carrying amount, so every
			# period due by its date must be posted first (VR-043). Before
			# the 15th, scrap_month is the previous month and _mk_posted
			# stops a month short of today (D-069, 05/10).
			sched = frappe.db.get_value("Asset Depreciation Schedule",
				{"asset": asset_name, "status": "Active", "docstatus": 1}, "name")
			if sched:
				t_post(sched, str(base["date"]))
			doc = frappe.get_doc(base)
			doc.flags.ignore_permissions = True
			return doc

		# T15: the client's exact malformed entry — UL with a value pair.
		g1 = _mk_posted(18_000)
		try:
			_ava_doc(g1.name, "Useful Life Adjustment",
				current_asset_value=17_000, new_asset_value=0,
				adjusted_life_months=-12).insert()
			# new=0 is treated as untouched and neutralised — must yield
			# difference 0 and NO core JE on submit.
			pass
		except frappe.ValidationError:
			pass
		bad = _ava_doc(g1.name, "Useful Life Adjustment",
			current_asset_value=17_000, new_asset_value=9_000,
			adjusted_life_months=-6)
		try:
			bad.insert()
			print("t15    FAIL (UL with conflicting value pair accepted)")
			ok = False
		except frappe.ValidationError as e:
			t15_ok = "Value + Life Adjustment" in str(e)
			print(f"t15    UL with conflicting values refused: {'OK' if t15_ok else 'FAIL: ' + str(e)[:100]}")
			ok = ok and t15_ok

		# T16: a UL adjustment posts exactly ZERO JEs of its own.
		je_before = frappe.db.count("Journal Entry", {"docstatus": 1})
		ul_ok_doc = _ava_doc(g1.name, "Useful Life Adjustment", adjusted_life_months=6)
		ul_ok_doc.insert()
		ul_ok_doc.submit()
		je_after = frappe.db.count("Journal Entry", {"docstatus": 1})
		# provenance: the regenerated schedule names the AVA that caused it,
		# and the document carries a real series name (client, 19/08).
		t16_trigger = frappe.db.get_value("Asset Depreciation Schedule",
			{"asset": g1.name, "status": "Active", "docstatus": 1}, "triggered_by")
		t16_ok = (
			je_after == je_before
			and not ul_ok_doc.get("journal_entry")
			and flt(ul_ok_doc.difference_amount) == 0
			and ul_ok_doc.name.startswith("ACC-AVA-")
			and t16_trigger == ul_ok_doc.name
		)
		print(f"t16    UL adjustment posts no JE (difference normalised to "
		      f"{flt(ul_ok_doc.difference_amount)}); name={ul_ok_doc.name} (want ACC-AVA-*); "
		      f"schedule triggered_by={t16_trigger} {'OK' if t16_ok else 'FAIL'}")
		ok = ok and t16_ok

		# T17: value-only type refuses life fields.
		try:
			_ava_doc(g1.name, "Upward Revaluation",
				current_asset_value=17_000, new_asset_value=20_000,
				adjusted_life_months=6,
				difference_account=pick_plain_account(company, "Liability")).insert()
			print("t17    FAIL (Upward Revaluation with life months accepted)")
			ok = False
		except frappe.ValidationError as e:
			t17_ok = "Value + Life Adjustment" in str(e)
			print(f"t17    value type with life fields refused: {'OK' if t17_ok else 'FAIL: ' + str(e)[:100]}")
			ok = ok and t17_ok

		# T18: the §3.4 combined type carries BOTH legs — one value JE,
		# HAV moves, horizon moves.
		g2 = _mk_posted(20_000)
		h_g2 = getdate(active_schedule_horizon(g2.name))
		combo = _ava_doc(g2.name, "Value + Life Adjustment",
			current_asset_value=flt(recalculate_asset_values(g2.name, save=False)["net_book_value"]),
			new_asset_value=flt(recalculate_asset_values(g2.name, save=False)["net_book_value"]) + 4_000,
			adjusted_life_months=6,
			difference_account=pick_plain_account(company, "Liability"))
		combo.insert()
		combo.submit()
		v_g2 = recalculate_asset_values(g2.name, save=False)
		h_g2_after = getdate(active_schedule_horizon(g2.name))
		t18_ok = (
			bool(posting_rows("Asset Value Adjustment", combo.name))
			and flt(v_g2["historical_asset_value"]) == 24_000
			and h_g2_after == getdate(add_months(h_g2, 6))
		)
		print(f"t18    Value + Life: JE={combo.get('journal_entry')} HAV "
		      f"{flt(v_g2['historical_asset_value']):,.2f} (want 24,000) horizon "
		      f"{h_g2} -> {h_g2_after} (want +6mo) {'OK' if t18_ok else 'FAIL'}")
		ok = ok and t18_ok

		# T19 (client, 19/08): reclassification targets the new MATERIAL —
		# the asset is created by the transaction, like purchasing, with
		# available-for-use = the posting date.
		from asset_enterprise.setup.verify_tc import _category as t19_category, _plain as t19_plain

		r_src = _mk_posted(12_000)
		t19_cat = t19_category(company, "T19 New Category", suspense=t19_plain(company, "Liability"))
		if not frappe.db.exists("Item", "T19 Reclass Item"):
			t19_item = frappe.get_doc({
				"doctype": "Item", "item_code": "T19 Reclass Item", "item_name": "T19 Reclass Item",
				"item_group": "Sub Assemblies", "stock_uom": "Nos", "is_fixed_asset": 1,
				"is_stock_item": 0, "asset_category": t19_cat})
			t19_item.flags.ignore_permissions = True
			t19_item.insert()
		t19_cap = frappe.get_doc({
			"doctype": "Asset Capitalization", "company": company,
			"transaction_type": "Capitalized Maintenance",
			"transaction_sub_type": "Reclassification / Asset Category Transfer",
			"target_item": "T19 Reclass Item", "posting_date": nowdate(),
			"asset_items": [{"asset": r_src.name}]})
		t19_cap.flags.ignore_permissions = True
		t19_cap.insert()
		t19_cap.submit()
		t19_cap.reload()
		new_asset = frappe.db.get_value("Asset", t19_cap.target_asset,
			["asset_category", "available_for_use_date", "net_purchase_amount",
			 "opening_accumulated_depreciation", "docstatus", "reclassified_from"], as_dict=True)
		src_after = frappe.db.get_value("Asset", r_src.name, ["docstatus", "status"], as_dict=True)
		t19_ok = (
			bool(t19_cap.target_asset)
			and new_asset.asset_category == t19_cat
			and getdate(new_asset.available_for_use_date) == getdate(nowdate())
			and new_asset.docstatus == 1
			and flt(new_asset.net_purchase_amount) == 12_000
			and new_asset.reclassified_from == r_src.name
			and src_after.docstatus == 2
			# §3.6: cancelled under the old category — and the Status field
			# must say so, not "Capitalized" (client, 24/08)
			and src_after.status == "Cancelled"
		)
		print(f"t19    reclass by material: created {t19_cap.target_asset} in {new_asset.asset_category} "
		      f"AFU={new_asset.available_for_use_date} (want today) gross "
		      f"{flt(new_asset.net_purchase_amount):,.2f} src cancelled={src_after.docstatus == 2}/{src_after.status} "
		      f"{'OK' if t19_ok else 'FAIL'}")
		ok = ok and t19_ok

		# T19b (client, 24/08 — ACC-ASC-2026-00035): on a Reclassification
		# the Target Asset picker is HIDDEN, because the transaction
		# creates the asset from the Target Item. A value left behind by a
		# sub-type switch must therefore not win: the client named item
		# "ASSET TESTING RUBA#1" and an unrelated asset picked earlier
		# took over, silently ignoring the item.
		r_src2 = _mk_posted(15_000)
		stale = frappe.get_doc({
			"doctype": "Asset", "company": company, "item_code": r_src2.item_code,
			"asset_name": "T19b Stale Picked Target",
			"asset_category": frappe.db.get_value("Asset", r_src2.name, "asset_category"),
			"location": r_src2.location, "purchase_amount": 1, "net_purchase_amount": 1,
			"purchase_date": nowdate(), "available_for_use_date": nowdate(),
			"calculate_depreciation": 0,
		})
		stale.flags.ignore_permissions = True
		stale.insert()  # a draft left over from an earlier attempt
		t19b_cap = frappe.get_doc({
			"doctype": "Asset Capitalization", "company": company,
			"transaction_type": "Capitalized Maintenance",
			"transaction_sub_type": "Reclassification / Asset Category Transfer",
			"target_item": "T19 Reclass Item", "target_asset": stale.name,
			"posting_date": nowdate(), "asset_items": [{"asset": r_src2.name}]})
		t19b_cap.flags.ignore_permissions = True
		t19b_cap.insert()
		t19b_cap.submit()
		t19b_cap.reload()
		made = frappe.db.get_value(
			"Asset", t19b_cap.target_asset, ["item_code", "asset_category"], as_dict=True)
		t19b_ok = (
			t19b_cap.target_asset != stale.name
			and made.item_code == "T19 Reclass Item"
			and made.asset_category == t19_cat
			and t19b_cap.get("created_asset") == t19b_cap.target_asset
			and frappe.db.get_value("Asset", stale.name, "docstatus") == 0  # untouched
		)
		print(
			f"t19b   stale picked target ignored: item won -> {t19b_cap.target_asset} "
			f"({made.item_code} / {made.asset_category}); stale {stale.name} left as draft; "
			f"created_asset={t19b_cap.get('created_asset')} {'OK' if t19b_ok else 'FAIL'}"
		)
		ok = ok and t19b_ok

		# and the picker itself is hidden on this sub-type (the ask)
		dep = frappe.get_meta("Asset Capitalization").get_field("target_asset").depends_on or ""
		t19c_ok = "Reclassification / Asset Category Transfer" in dep
		print(f"t19c   Target Asset hidden on reclassification: depends_on={dep!r} "
		      f"{'OK' if t19c_ok else 'FAIL'}")
		ok = ok and t19c_ok

		# T19d (client, 24/08): the new asset's period count must describe
		# its WHOLE useful life under the NEW category — "no, describe the
		# asset whole life". Life already used on the predecessor is
		# RECORDED (Life Consumed Before Transfer) and taken off the
		# horizon, never netted off the count, which used to read a bare
		# 32 with nothing saying where it came from. The target category
		# here runs 60 months against the source's 36, so a count of 60
		# can only have come from the target category.
		t19d_cat = t19_category(company, "T19D Longer Life", suspense=t19_plain(company, "Liability"))
		cat_doc = frappe.get_doc("Asset Category", t19d_cat)
		if not cat_doc.get("finance_books"):
			cat_doc.append("finance_books", {
				"depreciation_method": "Straight Line",
				"total_number_of_depreciations": 60, "frequency_of_depreciation": 1})
			cat_doc.flags.ignore_permissions = True
			cat_doc.save()
		if not frappe.db.exists("Item", "T19D Reclass Item"):
			it = frappe.get_doc({
				"doctype": "Item", "item_code": "T19D Reclass Item",
				"item_name": "T19D Reclass Item", "item_group": "Sub Assemblies",
				"stock_uom": "Nos", "is_fixed_asset": 1, "is_stock_item": 0,
				"asset_category": t19d_cat})
			it.flags.ignore_permissions = True
			it.insert()

		d_src = _mk_posted(18_000)          # 36-month life, in service 4 months ago
		src_afu = getdate(frappe.db.get_value("Asset", d_src.name, "available_for_use_date"))
		d_cap = frappe.get_doc({
			"doctype": "Asset Capitalization", "company": company,
			"transaction_type": "Capitalized Maintenance",
			"transaction_sub_type": "Reclassification / Asset Category Transfer",
			"target_item": "T19D Reclass Item", "posting_date": nowdate(),
			"asset_items": [{"asset": d_src.name}]})
		d_cap.flags.ignore_permissions = True
		d_cap.insert()
		d_cap.submit()
		d_cap.reload()
		tgt = d_cap.target_asset
		fb = frappe.db.get_value(
			"Asset Finance Book", {"parent": tgt},
			["total_number_of_depreciations", "prior_life_days"], as_dict=True)
		consumed = date_diff(nowdate(), src_afu)
		horizon = getdate(active_schedule_horizon(tgt))
		whole_life_end = getdate(add_days(add_months(src_afu, 60), -1))
		restarted_end = getdate(add_days(add_months(getdate(nowdate()), 60), -1))
		# first charged row must start the day AFTER the transfer: the
		# source's final prorated row already covers the transfer date, so
		# billing it on both assets gave August 32 days (client, 24/08).
		first = frappe.db.sql("""
			select ds.schedule_date, ds.days_in_period from `tabDepreciation Schedule` ds
			join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
			where ads.asset = %s and ads.status = 'Active' and ads.docstatus = 1
			order by ds.idx limit 1""", tgt, as_dict=True)
		src_last = frappe.db.sql("""
			select max(ds.schedule_date) d from `tabDepreciation Schedule` ds
			join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
			where ads.asset = %s and ads.docstatus = 1 and ifnull(ds.journal_entry,'') <> ''
			""", d_src.name)[0][0]
		want_days = date_diff(get_last_day(nowdate()), getdate(nowdate()))
		from asset_enterprise.depreciation import schedule_horizon_from_life

		t19d_ok = (
			cint(fb.total_number_of_depreciations) == 60
			and cint(fb.prior_life_days) == consumed
			# anchored at ORIGINAL service, not restarted at the transfer
			and horizon < restarted_end
			and abs(date_diff(horizon, whole_life_end)) <= 2
			# a rebuild from life lands on the same horizon
			and abs(date_diff(getdate(schedule_horizon_from_life(tgt)), horizon)) <= 1
			and first and cint(first[0].days_in_period) == want_days
			and getdate(src_last) == getdate(nowdate())
		)
		print(
			f"t19d   whole life from target category: periods={fb.total_number_of_depreciations} "
			f"(want 60, source ran 36) consumed={fb.prior_life_days}d (want {consumed}) "
			f"horizon={horizon} (want ~{whole_life_end}, NOT {restarted_end}); "
			f"first row {first[0].schedule_date if first else '-'} "
			f"{first[0].days_in_period if first else '-'}d (want {want_days}, starts day after "
            f"source's last {src_last}) {'OK' if t19d_ok else 'FAIL'}"
		)
		ok = ok and t19d_ok

		# T24 (client, 24/08): the Difference Account is resolved from the
		# Asset Category for the types that own one, and a value typed in
		# does NOT survive — the form shows it read-only, so the document
		# and the ledger can never disagree.
		from asset_enterprise.accounts import get_enterprise_account

		v1 = make_test_asset(company, gross=30_000, submit=True)
		want = get_enterprise_account(
			"impairment_loss_account", company,
			frappe.db.get_value("Asset", v1.name, "asset_category"),
		)
		wrong = pick_plain_account(company, "Expense")
		imp = frappe.get_doc({
			"doctype": "Asset Value Adjustment", "asset": v1.name, "company": company,
			"date": nowdate(), "transaction_type": "Initial Impairment",
			"current_asset_value": 30_000, "new_asset_value": 25_000,
			"difference_account": wrong,   # user tries to route it elsewhere
		})
		imp.flags.ignore_permissions = True
		imp.insert()
		t24_ok = imp.difference_account == want and want != wrong
		print(
			f"t24    impairment account from category: {imp.difference_account} "
			f"(want {want}, user asked for {wrong}) {'OK' if t24_ok else 'FAIL'}"
		)
		ok = ok and t24_ok

		# T24b (client, 24/08 follow-on): the adjustment entry belongs to
		# the centre that held the asset on its date — core would use the
		# company's depreciation cost centre instead.
		ccs11 = frappe.get_all(
			"Cost Center", filters={"company": company, "is_group": 0}, pluck="name", limit=2)
		v3 = make_test_asset(company, gross=30_000, submit=True)
		frappe.db.set_value("Asset", v3.name, "cost_center", ccs11[0], update_modified=False)
		mv11 = frappe.get_doc({
			"doctype": "Asset Movement", "company": company, "purpose": "Transfer",
			"transaction_date": frappe.utils.now(),
			"assets": [{"asset": v3.name, "target_cost_center": ccs11[1]}]})
		mv11.flags.ignore_permissions = True
		mv11.insert()
		mv11.submit()
		# A transfer is effective at the END of its own day (client
		# workbook 02/09): the centre giving the asset up keeps that day,
		# and the receiving centre holds it from the following one. So an
		# adjustment dated ON the transfer day belongs to the OLD centre,
		# and one dated the day after to the NEW. Both are asserted, so
		# the boundary cannot drift unnoticed in either direction.
		def _impair(on_date, before, after):
			doc = frappe.get_doc({
				"doctype": "Asset Value Adjustment", "asset": v3.name, "company": company,
				"date": on_date, "transaction_type": "Initial Impairment",
				"current_asset_value": before, "new_asset_value": after})
			doc.flags.ignore_permissions = True
			doc.insert()
			return doc

		imp2 = _impair(nowdate(), 30_000, 28_000)
		imp3 = _impair(add_days(getdate(nowdate()), 1), 28_000, 27_000)
		t24b_ok = imp2.cost_center == ccs11[0] and imp3.cost_center == ccs11[1]
		print(
			f"t24b   adjustment cost centre from history: on the transfer day "
			f"{imp2.cost_center} (want {ccs11[0]}, the centre giving it up); the day after "
			f"{imp3.cost_center} (want {ccs11[1]}) {'OK' if t24b_ok else 'FAIL'}"
		)
		ok = ok and t24b_ok

		# T25: Invoice Adjustment is raised BY the invoice, never by hand.
		v2 = make_test_asset(company, gross=30_000, submit=True)
		try:
			bad = frappe.get_doc({
				"doctype": "Asset Value Adjustment", "asset": v2.name, "company": company,
				"date": nowdate(), "transaction_type": "Invoice Adjustment",
				"current_asset_value": 30_000, "new_asset_value": 31_000,
			})
			bad.flags.ignore_permissions = True
			bad.insert()
			print("t25    FAIL (manual Invoice Adjustment accepted)")
			ok = False
		except frappe.ValidationError as e:
			t25_ok = "cannot be created by hand" in str(e)
			print(f"t25    manual Invoice Adjustment refused: "
			      f"{'OK' if t25_ok else 'FAIL: ' + str(e)[:120]}")
			ok = ok and t25_ok

		# T26 (client, 25/08 — ACC-ASS-2026-00192): an asset that does not
		# depreciate may be submitted with NO available-for-use date
		# (GAP-002 / TC-003). Core's disposal-date guard compared that
		# field raw against a getdate()'d date, so picking such an asset in
		# a capitalization's Consumed Assets grid raised
		# "TypeError: '>' not supported between 'NoneType' and
		# 'datetime.date'" as a Server Error.
		from erpnext.assets.doctype.asset.depreciation import (
			get_value_after_depreciation_on_disposal_date,
		)

		nodate = make_test_asset(company, gross=35_000, submit=False, with_depreciation=False)
		nodate.available_for_use_date = None
		nodate.flags.ignore_permissions = True
		nodate.save()
		nodate.submit()
		frappe.db.set_value(
			"Asset", nodate.name, "available_for_use_date", None, update_modified=False)
		try:
			value = get_value_after_depreciation_on_disposal_date(nodate.name, nowdate())
			t26_ok = value is not None
			msg = f"returned {value}"
		except TypeError as e:
			t26_ok = False
			msg = f"TypeError: {e}"
		# ...and a BACKDATED disposal on that asset must be accepted too.
		# Coercing the missing date with getdate() alone would read it as
		# TODAY and refuse everything before today — no crash, but the
		# wrong answer. Nothing to compare means nothing to refuse.
		try:
			back = get_value_after_depreciation_on_disposal_date(
				nodate.name, str(add_months(nowdate(), -6)))
			back_ok = back is not None
			back_msg = f"returned {back}"
		except Exception as e:
			back_ok = False
			back_msg = f"{type(e).__name__}: {frappe.utils.strip_html(str(e))[:70]}"
		# and the guard still REFUSES a genuine backdated disposal
		dated = make_test_asset(company, gross=35_000, submit=True)
		try:
			get_value_after_depreciation_on_disposal_date(
				dated.name, str(add_months(nowdate(), -24)))
			guard_ok = False
		except frappe.ValidationError:
			guard_ok = True
		except TypeError:
			guard_ok = False
		# GAP-006: and the VALUE offered for approval must be the ledger's,
		# not core's zeroed value_after_depreciation counter. A
		# non-depreciating asset never has that counter maintained, so the
		# grid showed 0.00 for a 35,000 asset.
		derived = flt(recalculate_asset_values(nodate.name, save=False)["net_book_value"])
		# Zero the counter first: if it happens to agree with the ledger the
		# assertion proves nothing about WHICH one was read. This is the
		# state a real non-depreciating asset is in — nothing maintains it.
		frappe.db.set_value(
			"Asset", nodate.name, "value_after_depreciation", 0, update_modified=False)
		frappe.db.sql(
			"update `tabAsset Finance Book` set value_after_depreciation = 0 where parent = %s",
			nodate.name)
		counter = flt(frappe.db.get_value("Asset", nodate.name, "value_after_depreciation"))
		value = get_value_after_depreciation_on_disposal_date(nodate.name, nowdate())
		value_ok = abs(flt(value) - derived) < 0.01 and derived > 0 and counter == 0
		print(
			f"t26b   consumed value from the ledger: {flt(value):,.2f} (derived NBV "
			f"{derived:,.2f}; core counter reads {counter:,.2f}) "
			f"{'OK' if value_ok else 'FAIL'}"
		)
		ok = ok and value_ok

		# ...and BOTH columns of the consumed row, not just one. The form
		# fills Asset Value and Current Asset Value from two different core
		# functions that take the same counter shortcut; fixing one left
		# the row reading 35,000 next to 0.00 (client, 25/08).
		import erpnext.assets.doctype.asset.asset as _core_asset

		current_val = flt(_core_asset.get_asset_value_after_depreciation(nodate.name))
		both_ok = abs(current_val - derived) < 0.01
		print(
			f"t26d   Current Asset Value column too: {current_val:,.2f} "
			f"(derived {derived:,.2f}, counter {counter:,.2f}) {'OK' if both_ok else 'FAIL'}"
		)
		ok = ok and both_ok

		# t26e: and the values must land on the DOCUMENT, not only in the
		# form's fetch. Core fills them in set_asset_values(), inside the
		# core validate the Capitalized Maintenance branch does not call.
		cm_target = make_test_asset(company, gross=90_000, submit=True)
		cm_cap = frappe.get_doc({
			"doctype": "Asset Capitalization", "company": company,
			"transaction_type": "Capitalized Maintenance",
			"transaction_sub_type": "Standard Maintenance",
			"target_asset": cm_target.name, "posting_date": nowdate(),
			"set_posting_time": 1, "entry_type": "Capitalization",
			"asset_items": [{"asset": nodate.name}]})
		cm_cap.flags.ignore_permissions = True
		cm_cap.flags.ignore_mandatory = True
		cm_cap.insert()
		stored = cm_cap.asset_items[0]
		stored_ok = (
			abs(flt(stored.asset_value) - derived) < 0.01
			and abs(flt(stored.current_asset_value) - derived) < 0.01
		)
		print(
			f"t26e   consumed row stored on the document: current={flt(stored.current_asset_value):,.2f} "
			f"asset={flt(stored.asset_value):,.2f} (want {derived:,.2f} each) "
			f"{'OK' if stored_ok else 'FAIL'}"
		)
		ok = ok and stored_ok

		# whitelisting must survive the wrap — the form calls the dotted path
		from frappe import is_whitelisted

		try:
			is_whitelisted(get_value_after_depreciation_on_disposal_date)
			wl_ok = True
		except Exception:
			wl_ok = False
		print(f"t26c   endpoint still whitelisted after wrapping: {wl_ok} "
		      f"{'OK' if wl_ok else 'FAIL'}")
		ok = ok and wl_ok

		print(
			f"t26    no available-for-use date on a consumed asset: {msg}; "
			f"backdated disposal on it: {back_msg}; "
			f"guard still refuses a disposal before a REAL date: {guard_ok} "
			f"{'OK' if (t26_ok and back_ok and guard_ok) else 'FAIL'}"
		)
		ok = ok and t26_ok and back_ok and guard_ok

		# T27 (client, 25/08): a reversal is raised BY cancelling the
		# original — never chosen from the picker. Same rule as the
		# Invoice Adjustment (t25); the read-only back-link is what
		# separates a system reversal from a hand-typed one.
		try:
			bad_cap = frappe.get_doc({
				"doctype": "Asset Capitalization", "company": company,
				"transaction_type": "Reversal of Capitalized Maintenance",
				"posting_date": nowdate(), "entry_type": "Capitalization"})
			bad_cap.flags.ignore_permissions = True
			bad_cap.flags.ignore_mandatory = True
			bad_cap.insert()
			print("t27    FAIL (manual Reversal of Capitalized Maintenance accepted)")
			ok = False
		except frappe.ValidationError as e:
			t27_ok = "cannot be created by hand" in str(e)
			print(f"t27    manual capitalization reversal refused: "
			      f"{'OK' if t27_ok else 'FAIL: ' + str(e)[:110]}")
			ok = ok and t27_ok

		r27 = make_test_asset(company, gross=20_000, submit=True)
		try:
			bad_rep = frappe.get_doc({
				"doctype": "Asset Repair", "asset": r27.name, "company": company,
				"failure_date": nowdate(), "completion_date": nowdate(),
				"repair_status": "Completed", "transaction_type": "Reversal"})
			bad_rep.flags.ignore_permissions = True
			bad_rep.flags.ignore_mandatory = True
			bad_rep.insert()
			print("t27b   FAIL (manual Reversal Repair accepted)")
			ok = False
		except frappe.ValidationError as e:
			t27b_ok = "cannot be created by hand" in str(e)
			print(f"t27b   manual Reversal Repair refused: "
			      f"{'OK' if t27b_ok else 'FAIL: ' + str(e)[:110]}")
			ok = ok and t27b_ok


		# T28 (client, 25/08 — SCR-2026-01459): a partial scrap is undone by
		# REVERSING it, and gets the same pair of routes a full scrap has
		# (client ruling): same period, or cross-period after the window.
		# The engine existed and TC-043 passed, but nothing reached it —
		# the restore buttons are gated on status "Scrapped", which a
		# partially scrapped asset never carries.
		from asset_enterprise.api import reversible_partial_scraps
		from asset_enterprise.disposal import partial_scrap_asset
		from asset_enterprise.restore import restore_partial_scrap

		ps = _mk_posted(50_000)
		before = flt(recalculate_asset_values(ps.name, save=False)["historical_asset_value"])
		partial_scrap_asset(ps.name, percentage=10, scrapping_type="Damage",
		                    scrap_date=nowdate())
		after_scrap = flt(recalculate_asset_values(ps.name, save=False)["historical_asset_value"])
		offered = reversible_partial_scraps(ps.name)
		t28_ok = len(offered) == 1 and offered[0]["in_window"] and after_scrap < before
		print(f"t28    partial scrap offered for reversal: {len(offered)} row(s), "
		      f"in_window={offered[0]['in_window'] if offered else None}; HAV "
		      f"{before:,.2f} -> {after_scrap:,.2f} {'OK' if t28_ok else 'FAIL'}")
		ok = ok and t28_ok

		mirror = restore_partial_scrap(ps.name, offered[0]["name"])
		restored = flt(recalculate_asset_values(ps.name, save=False)["historical_asset_value"])
		still_posted = original_posted(offered[0]["journal_entry"] or offered[0].get("voucher_no"))
		scrap_doc = offered[0].get("scrap_transaction")
		stamped = frappe.db.get_value(
			"Scrap Transaction", scrap_doc, "reversal_journal_entry") if scrap_doc else None
		t28b_ok = (
			abs(restored - before) < 0.01 and bool(mirror) and still_posted
			and (not scrap_doc or stamped == mirror or (not stamped and mirror == scrap_doc))
		)
		print(f"t28b   reversed via {mirror}: HAV back to {restored:,.2f} (want {before:,.2f}); "
		      f"original entry still posted={still_posted}; scrap record stamped={stamped} "
		      f"{'OK' if t28b_ok else 'FAIL'}")
		ok = ok and t28b_ok

		# out of window: refused with PARTIAL wording, then allowed cross-period
		ps2 = _mk_posted(50_000)
		partial_scrap_asset(ps2.name, percentage=10, scrapping_type="Damage",
		                    scrap_date=nowdate())
		ft2 = reversible_partial_scraps(ps2.name)[0]["name"]
		frappe.db.set_value("Financial Treatment", ft2, "posting_date",
		                    add_months(nowdate(), -5), update_modified=False)
		try:
			restore_partial_scrap(ps2.name, ft2)
			print("t28c   FAIL (out-of-window reversal allowed without the cross-period route)")
			ok = False
		except frappe.ValidationError as e:
			msg = frappe.utils.strip_html(str(e))
			t28c_ok = "Cross-Period Reverse Partial Scrap" in msg and "Replacement" not in msg
			print(f"t28c   out-of-window refusal names the PARTIAL route: "
			      f"{'OK' if t28c_ok else 'FAIL: ' + msg[:120]}")
			ok = ok and t28c_ok
		before2 = flt(recalculate_asset_values(ps2.name, save=False)["historical_asset_value"])
		m2 = restore_partial_scrap(ps2.name, ft2, cross_period=1)
		after2 = flt(recalculate_asset_values(ps2.name, save=False)["historical_asset_value"])
		t28d_ok = bool(m2) and after2 > before2

		print(f"t28d   cross-period reversal: {m2}; HAV {before2:,.2f} -> {after2:,.2f} "
		      f"{'OK' if t28d_ok else 'FAIL'}")
		ok = ok and t28d_ok

		# T28e (client, 25/08): "should take the component scrap in
		# consideration". A COMPONENT scrap consumes a Merge Log row —
		# disposal marks it "Scrapped". Reversing only the money left the
		# composite showing a component it still owns as gone, and blocked
		# scrapping it again: the picker offers Active rows only.
		comp_src = _mk_posted(20_000)
		composite = _mk_posted(80_000)
		frappe.get_doc({
			"doctype": "Composite Merge Log Entry", "parenttype": "Asset",
			"parent": composite.name, "parentfield": "merge_log", "idx": 1,
			"merged_source_asset": comp_src.name,
			"merged_source_asset_name": "AE Smoke Component",
			"merged_date": nowdate(), "historical_value_at_merge": 10_000,
			"accumulated_depreciation_at_merge": 3_000,
			"net_book_value_at_merge": 7_000, "status": "Active",
		}).db_insert()

		comp_scrap = frappe.get_doc({
			"doctype": "Scrap Transaction", "asset": composite.name, "company": company,
			"transaction_date": nowdate(), "scrap_type": "Partial Scrap",
			"scrapping_type": "Damage", "composite_component": comp_src.name,
			"mode": "By Value", "scrap_value": 7_000})
		comp_scrap.flags.ignore_permissions = True
		comp_scrap.insert()
		comp_scrap.submit()

		def row_status():
			return frappe.db.get_value(
				"Composite Merge Log Entry",
				{"parent": composite.name, "merged_source_asset": comp_src.name}, "status")

		after_scrap_status = row_status()
		ft_comp = reversible_partial_scraps(composite.name)[0]["name"]
		restore_partial_scrap(composite.name, ft_comp)
		after_reverse_status = row_status()
		t28e_ok = after_scrap_status == "Scrapped" and after_reverse_status == "Active"
		print(
			f"t28e   component scrap reversed: Merge Log row {after_scrap_status} -> "
			f"{after_reverse_status} (want Scrapped -> Active) {'OK' if t28e_ok else 'FAIL'}"
		)
		ok = ok and t28e_ok

		# and the component can be scrapped again, which the stuck row blocked
		try:
			from asset_enterprise.disposal import partial_scrap_asset as _ps

			_ps(composite.name, scrap_value=7_000, scrapping_type="Damage",
			    scrap_date=nowdate(), composite_component=comp_src.name)
			again_ok = True
			again_msg = "accepted"
		except frappe.ValidationError as e:
			again_ok = False
			again_msg = frappe.utils.strip_html(str(e))[:80]
		print(f"t28f   component scrappable again after the reversal: {again_msg} "
		      f"{'OK' if again_ok else 'FAIL'}")
		ok = ok and again_ok

		# T29 (client, 25/08 — "where do i find this trail?"): every FA
		# document that touched the asset is reachable from its
		# Connections tab. Core lists Asset Movement alone, so a scrap and
		# its reversal left nothing on screen explaining the value moving.
		from frappe.desk.form.linked_with import get_linked_doctypes

		from asset_enterprise.dashboards import asset_dashboard

		dash = asset_dashboard(frappe._dict({"transactions": [
			{"label": "Movement", "items": ["Asset Movement"]}]}))
		listed = {i for g in dash["transactions"] for i in g["items"]}
		want = {"Scrap Transaction", "Financial Treatment", "Asset Value Adjustment",
		        "Asset Repair", "Asset Capitalization", "Asset Depreciation Schedule"}
		t29_ok = want <= listed and "Asset Movement" in listed
		print(f"t29    Asset Connections lists the FA trail: {sorted(listed)} "
		      f"{'OK' if t29_ok else 'FAIL'}")
		ok = ok and t29_ok

		# every listed doctype must actually resolve to a link field, or
		# the Connections tab errors on load
		fieldname = dash.get("fieldname")
		non_standard = dash.get("non_standard_fieldnames") or {}
		bad = []
		for dt in listed:
			fn = non_standard.get(dt, fieldname)
			meta = frappe.get_meta(dt)
			if dt == "Asset Movement":
				continue  # core resolves this through its child table
			if not any(f.fieldtype == "Link" and f.options == "Asset" and f.fieldname == fn
			           for f in meta.fields):
				bad.append(f"{dt}.{fn}")
		print(f"t29b   every listed doctype resolves to a real link field: "
		      f"{'OK' if not bad else 'FAIL: ' + ', '.join(bad)}")
		ok = ok and not bad

		# the dashboard must not widen what cancellation sees — links are
		# schema-driven; frappe.desk.form.linked_with never reads a dashboard
		before = set(get_linked_doctypes("Asset").keys())
		asset_dashboard(frappe._dict({}))
		after = set(get_linked_doctypes("Asset").keys())
		t29c_ok = before == after
		print(f"t29c   link graph unchanged by the dashboard: {len(before)} doctypes "
		      f"before and after {'OK' if t29c_ok else 'FAIL'}")
		ok = ok and t29c_ok

		# T30 (client, 25/08): a Capitalized Maintenance may consume STOCK.
		# §3.4 calls this transaction "Add item/service/asset" and nothing
		# in GAP-014 excludes materials — the refusal that stood here was
		# invented, like the one that used to reject service rows.
		# Consumption goes through a Material Issue, NOT core's raw stock
		# ledger writes: the periodic-valuation engine routes documents,
		# and Asset Capitalization is not one of them.
		from asset_enterprise.setup.verify_tc import _plain as t30_plain

		stock_item = "AE-SMOKE-STOCK-ITEM"
		if not frappe.db.exists("Item", stock_item):
			frappe.get_doc({
				"doctype": "Item", "item_code": stock_item, "item_name": stock_item,
				"item_group": frappe.db.get_value("Item Group", {"is_group": 0}, "name"),
				"is_stock_item": 1, "is_fixed_asset": 0}).insert(ignore_permissions=True)
		wh = frappe.db.get_value("Warehouse", {"company": company, "is_group": 0}, "name")
		receipt = frappe.get_doc({
			"doctype": "Stock Entry", "stock_entry_type": "Material Receipt",
			"company": company, "items": [{"item_code": stock_item, "qty": 40,
			                               "t_warehouse": wh, "basic_rate": 100}]})
		receipt.flags.ignore_permissions = True
		receipt.insert()
		receipt.submit()

		def on_hand():
			return flt(frappe.db.get_value(
				"Bin", {"item_code": stock_item, "warehouse": wh}, "actual_qty"))

		# Assert the FIELD NAME against the doctype, not against what this
		# test happens to set. The first version of t30 built the row with
		# "qty" — which does not exist on Asset Capitalization Stock Item —
		# and frappe kept it as a stray in-memory attribute, so the test
		# passed while every real document consumed nothing.
		acsi = frappe.get_meta("Asset Capitalization Stock Item")
		field_ok = bool(acsi.get_field("stock_qty")) and not acsi.get_field("qty")
		print(f"t30pre quantity field on the child doctype is stock_qty (not qty): "
		      f"{'OK' if field_ok else 'FAIL'}")
		ok = ok and field_ok

		t30_target = _mk_posted(90_000)
		hav_before = flt(recalculate_asset_values(t30_target.name, save=False)["historical_asset_value"])
		qty_before = on_hand()
		cap30 = frappe.get_doc({
			"doctype": "Asset Capitalization", "company": company,
			"transaction_type": "Capitalized Maintenance",
			"transaction_sub_type": "Standard Maintenance",
			"target_asset": t30_target.name, "posting_date": nowdate(),
			"set_posting_time": 1, "entry_type": "Capitalization",
			"stock_items": [{"item_code": stock_item, "stock_qty": 25, "warehouse": wh,
			                 "valuation_rate": 100, "amount": 2_500}]})
		cap30.flags.ignore_permissions = True
		cap30.flags.ignore_mandatory = True
		cap30.insert()
		cap30.submit()
		hav_after = flt(recalculate_asset_values(t30_target.name, save=False)["historical_asset_value"])
		issue = frappe.db.get_value("Stock Entry",
			{"asset_capitalization": cap30.name, "stock_entry_type": "Material Issue",
			 "docstatus": 1}, "name")
		t30_ok = (
			bool(issue)
			and abs(on_hand() - (qty_before - 25)) < 0.01
			and abs((hav_after - hav_before) - 2_500) < 0.01
		)
		print(
			f"t30    CM consumed stock: issue {issue}; on hand {qty_before:,.0f} -> "
			f"{on_hand():,.0f} (want -25); HAV +{hav_after - hav_before:,.2f} (want 2,500.00) "
			f"{'OK' if t30_ok else 'FAIL'}"
		)
		ok = ok and t30_ok

		# TSK-2026-00902 (client, 12/10): the issue debits the Capitalization
		# Clearing account and the journal credits the same one. The issue
		# used to take the row's default expense account and the journal
		# read it back; a Standard Cost issue posts COGS whatever the row
		# says, so the two legs never met.
		from asset_enterprise.accounts import get_enterprise_account

		clearing = get_enterprise_account("capitalization_clearing_account", company, t30_target.asset_category)
		cap_je = frappe.db.get_value("Journal Entry",
			{"user_remark": ("like", f"%{cap30.name}%"), "docstatus": 1}, "name")

		def on_clearing(vouchers):
			return flt(frappe.db.sql("""select sum(debit - credit) from `tabGL Entry`
				where is_cancelled = 0 and account = %s and voucher_no in %s""",
				(clearing, tuple(vouchers)))[0][0])

		issue_dr = flt(frappe.db.sql("""select sum(debit) from `tabGL Entry` where is_cancelled = 0
			and account = %s and voucher_no = %s""", (clearing, issue))[0][0])
		t30f_ok = bool(cap_je) and abs(issue_dr - 2_500) < 0.01 and abs(on_clearing([issue, cap_je])) < 0.01
		print(f"t30f   issue {issue} debits clearing {clearing} {issue_dr:,.2f} (want 2,500.00); "
		      f"journal {cap_je} credits it; clearing nets {on_clearing([issue, cap_je]):,.2f} (want 0) "
		      f"{'OK' if t30f_ok else 'FAIL'}")
		ok = ok and t30f_ok

		# reversing must put the materials BACK, not just the money
		cap30.reload()
		cap30.reverse()
		reversal = frappe.db.get_value("Asset Capitalization",
			{"reversal_of_capitalization": cap30.name, "docstatus": 1}, "name")
		hav_reversed = flt(recalculate_asset_values(t30_target.name, save=False)["historical_asset_value"])
		back = frappe.db.get_value("Stock Entry",
			{"asset_capitalization": reversal, "stock_entry_type": "Material Receipt",
			 "docstatus": 1}, "name")
		t30b_ok = (
			bool(back)
			and abs(on_hand() - qty_before) < 0.01
			and abs(hav_reversed - hav_before) < 0.01
		)
		print(
			f"t30b   reversal returned them: {back}; on hand back to {on_hand():,.0f} "
			f"(want {qty_before:,.0f}); HAV back to {hav_reversed:,.2f} (want {hav_before:,.2f}) "
			f"{'OK' if t30b_ok else 'FAIL'}"
		)
		ok = ok and t30b_ok
		mirror = frappe.db.get_value("Journal Entry",
			{"user_remark": ("like", f"%Reversal of Capitalized Maintenance {cap30.name}%"), "docstatus": 1}, "name")
		t30g_ok = bool(back and mirror) and abs(on_clearing([issue, cap_je, back, mirror])) < 0.01
		print(f"t30g   after the reversal (receipt {back}, mirror {mirror}) clearing nets "
		      f"{on_clearing([issue, cap_je, back or '-', mirror or '-']):,.2f} (want 0) {'OK' if t30g_ok else 'FAIL'}")
		ok = ok and t30g_ok

		# no clearing account on the category or the company: refused before
		# anything posts (no issue, no journal)
		saved_default = frappe.db.get_value("Company", company, "default_capitalization_clearing_account")
		saved_rows = frappe.db.sql("""select name, capitalization_clearing_account from `tabAsset Category Account`
			where parent = %s and company_name = %s""", (t30_target.asset_category, company), as_dict=True)
		frappe.db.set_value("Company", company, "default_capitalization_clearing_account", None)
		for r in saved_rows:
			frappe.db.set_value("Asset Category Account", r.name, "capitalization_clearing_account", None)
		try:
			bare = frappe.get_doc({
				"doctype": "Asset Capitalization", "company": company,
				"transaction_type": "Capitalized Maintenance", "transaction_sub_type": "Standard Maintenance",
				"target_asset": t30_target.name, "posting_date": nowdate(), "set_posting_time": 1,
				"entry_type": "Capitalization",
				"stock_items": [{"item_code": stock_item, "stock_qty": 1, "warehouse": wh,
				                 "valuation_rate": 100, "amount": 100}]})
			bare.flags.ignore_permissions = True
			bare.flags.ignore_mandatory = True
			bare.insert()
			frappe.db.savepoint("t30h")
			refused = ""
			try:
				bare.submit()
			except frappe.ValidationError as e:
				frappe.db.rollback(save_point="t30h")
				frappe.clear_last_message()
				refused = frappe.utils.strip_html(str(e))
			posted = frappe.db.exists("Stock Entry", {"asset_capitalization": bare.name, "docstatus": 1})
			t30h_ok = "Capitalization Clearing" in refused and not posted
			print(f"t30h   no clearing account anywhere: submit refused ({refused[:80]}), nothing issued "
			      f"{'OK' if t30h_ok else 'FAIL'}")
			ok = ok and t30h_ok
		finally:
			frappe.db.set_value("Company", company, "default_capitalization_clearing_account", saved_default)
			for r in saved_rows:
				frappe.db.set_value("Asset Category Account", r.name, "capitalization_clearing_account",
					r.capitalization_clearing_account)

		# T30c (client, 25/08: "we are not supposed to even have that pop
		# up"). The Material Issue a capitalization raises is an artefact
		# of it. The desk's Cancel-All listed it, so accepting would have
		# cancelled the issue AND let the reversal post a Material Receipt
		# — stock back twice; on a routed item the cascade fails part-way
		# instead. Verified against the desk's own resolver, not ours.
		from frappe.desk.form.linked_with import get_submitted_linked_docs

		cm2_target = _mk_posted(50_000)
		cm2 = frappe.get_doc({
			"doctype": "Asset Capitalization", "company": company,
			"transaction_type": "Capitalized Maintenance",
			"transaction_sub_type": "Standard Maintenance",
			"target_asset": cm2_target.name, "posting_date": nowdate(),
			"set_posting_time": 1, "entry_type": "Capitalization",
			"stock_items": [{"item_code": stock_item, "stock_qty": 5, "warehouse": wh,
			                 "valuation_rate": 100, "amount": 500}]})
		cm2.flags.ignore_permissions = True
		cm2.flags.ignore_mandatory = True
		cm2.insert()
		cm2.submit()
		cm2_issue = frappe.db.get_value("Stock Entry",
			{"asset_capitalization": cm2.name, "docstatus": 1}, "name")
		offered = get_submitted_linked_docs("Asset Capitalization", cm2.name)
		offered_types = {d["doctype"] for d in (offered.get("docs") or [])}
		t30c_ok = "Stock Entry" not in offered_types
		print(f"t30c   Cancel-All no longer offers the Material Issue: offered={sorted(offered_types) or 'nothing'} "
		      f"{'OK' if t30c_ok else 'FAIL'}")
		ok = ok and t30c_ok

		# and it cannot be cancelled on its own either
		try:
			frappe.get_doc("Stock Entry", cm2_issue).cancel()
			print("t30d   FAIL (the Material Issue cancelled on its own)")
			ok = False
		except frappe.ValidationError as e:
			msg = frappe.utils.strip_html(str(e))
			t30d_ok = "cannot be cancelled on its own" in msg and cm2.name in msg
			print(f"t30d   direct cancel of the issue refused, naming {cm2.name}: "
			      f"{'OK' if t30d_ok else 'FAIL: ' + msg[:110]}")
			ok = ok and t30d_ok

		# the sanctioned route still works end to end
		cm2.reload()
		cm2.reverse()
		t30e_ok = bool(frappe.db.get_value("Stock Entry",
			{"asset_capitalization": frappe.db.get_value("Asset Capitalization",
				{"reversal_of_capitalization": cm2.name, "docstatus": 1}, "name"),
			 "stock_entry_type": "Material Receipt", "docstatus": 1}, "name"))
		print(f"t30e   reversing the capitalization still returns the materials: "
		      f"{'OK' if t30e_ok else 'FAIL'}")
		ok = ok and t30e_ok

		# T31 (client, 25/08 — ACC-ADS-2026-00401): "the schedule is
		# superseded, the action should be prevented". Posting from a
		# superseded generation booked a stale amount AND left the Active
		# generation still showing the period as due, so the scheduler
		# would post it again — double depreciation.
		from asset_enterprise.depreciation import post_schedule_entries, supersede_and_regenerate

		sup = make_test_asset(company, gross=36_000, submit=True)
		sup_start = get_first_day(add_months(nowdate(), -4))
		enable_depreciation(
			sup.name, total_number_of_depreciations=36, frequency_of_depreciation=1,
			available_for_use_date=str(sup_start), depreciation_start_date=str(sup_start))
		sup_old = frappe.db.get_value("Asset Depreciation Schedule",
			{"asset": sup.name, "status": "Active", "docstatus": 1}, "name")
		for r in frappe.db.sql("""select ds.name as row_name, ds.parent as schedule,
				ds.schedule_date, ds.depreciation_amount, ds.cost_center, ads.asset,
				ads.finance_book, ds.daily_rate, ds.days_in_period
			from `tabDepreciation Schedule` ds
			join `tabAsset Depreciation Schedule` ads on ds.parent=ads.name
			where ds.parent=%s order by ds.schedule_date limit 2""", sup_old, as_dict=True):
			_post_one(r, getdate(nowdate()))
		supersede_and_regenerate(sup.name, as_of_date=str(add_months(nowdate(), -2)),
		                         reason="t31 value change")
		sup_new = frappe.db.get_value("Asset Depreciation Schedule",
			{"asset": sup.name, "status": "Active", "docstatus": 1}, "name")

		def sup_due(sched):
			return frappe.db.sql("""select count(*) from `tabDepreciation Schedule`
				where parent=%s and ifnull(journal_entry,'')='' and schedule_date<=%s""",
				(sched, nowdate()))[0][0]

		due_before = sup_due(sup_new)
		try:
			post_schedule_entries(sup_old, nowdate())
			print("t31    FAIL (posted from a superseded schedule)")
			ok = False
		except frappe.ValidationError as e:
			msg = frappe.utils.strip_html(str(e))
			t31_ok = "Superseded" in msg and sup_new in msg and sup_due(sup_new) == due_before
			print(f"t31    superseded schedule refuses to post, and points at {sup_new}: "
			      f"{'OK' if t31_ok else 'FAIL: ' + msg[:110]}")
			ok = ok and t31_ok

		# the Active generation still posts normally
		posted_active = post_schedule_entries(sup_new, nowdate())
		t31b_ok = len(posted_active) == due_before and due_before > 0
		print(f"t31b   the Active generation still posts: {len(posted_active)} entries "
		      f"(want {due_before}) {'OK' if t31b_ok else 'FAIL'}")
		ok = ok and t31b_ok

		# T20 (client, 19/08 — ACC-AVA-2026-00002): the desk's Cancel All
		# dialog must never offer the depreciation schedule, and a direct
		# schedule cancel is refused; the asset reversal (the one flow
		# that legitimately cancels schedules) keeps working — covered by
		# F4 above.
		exempted = frappe.get_hooks("auto_cancel_exempted_doctypes")
		t20a_ok = "Asset Depreciation Schedule" in exempted
		g3 = _mk_posted(9_000)
		g3_sched = frappe.get_doc("Asset Depreciation Schedule", frappe.db.get_value(
			"Asset Depreciation Schedule", {"asset": g3.name, "status": "Active", "docstatus": 1}, "name"))
		try:
			g3_sched.cancel()
			print("t20    FAIL (direct schedule cancel allowed)")
			ok = False
		except frappe.ValidationError as e:
			t20b_ok = "superseded" in str(e)
			print(f"t20    Cancel-All exemption={t20a_ok}; direct schedule cancel refused: "
			      f"{'OK' if (t20a_ok and t20b_ok) else 'FAIL'}")
			ok = ok and t20a_ok and t20b_ok

		# T21 (client, 21/08 — "as AVA, could we add days"): a capitalized
		# REPAIR grants life in months AND days, and both move the end of
		# life. The months half is a regression in its own right: core
		# grants them on Asset Finance Book.increase_in_asset_life, which
		# only core's own schedule builder reads — under supersession that
		# builder never runs, so the extension was recorded and ignored.
		r1 = make_test_asset(company, gross=36_000, submit=True)
		enable_depreciation(
			r1.name, total_number_of_depreciations=36, frequency_of_depreciation=1,
			depreciation_start_date=nowdate(),
		)
		r1_before = getdate(active_schedule_horizon(r1.name))
		rep = frappe.get_doc({
			"doctype": "Asset Repair", "asset": r1.name, "company": company,
			"failure_date": nowdate(), "completion_date": nowdate(),
			"repair_status": "Completed", "repair_cost": 3_000,
			"capitalize_repair_cost": 1,
			"cost_center": frappe.db.get_value("Cost Center", {"company": company, "is_group": 0}, "name"),
			"increase_in_asset_life": 6, "increase_in_asset_life_days": 10,
		})
		rep.flags.ignore_permissions = True
		rep.insert()
		rep.submit()
		r1_after = getdate(active_schedule_horizon(r1.name))
		r1_want = getdate(add_days(add_months(r1_before, 6), 10))
		# and the reversal hands the life back with the value
		rep.reload()
		rep.reverse()
		r1_rev = getdate(active_schedule_horizon(r1.name))
		fb_after = frappe.db.get_value(
			"Asset Finance Book", {"parent": r1.name},
			["increase_in_asset_life", "life_extension_days"], as_dict=True,
		)
		t21_ok = (
			r1_after == r1_want
			and r1_rev == r1_before
			and cint(fb_after.increase_in_asset_life) == 0
			and cint(fb_after.life_extension_days) == 0
		)
		print(
			f"t21    repair +6 months +10 days: horizon {r1_before} -> {r1_after} "
			f"(want {r1_want}); after reversal {r1_rev} (want {r1_before}); "
			f"counters m={fb_after.increase_in_asset_life} d={fb_after.life_extension_days} "
			f"{'OK' if t21_ok else 'FAIL'}"
		)
		ok = ok and t21_ok

		# T22 (client, 21/08): Extended Life on a Capitalized Maintenance
		# takes days too, and a reversal retracts BOTH — the reversal
		# document carries no grant of its own, so it reads the source's.
		c1 = make_test_asset(company, gross=48_000, submit=True)
		enable_depreciation(
			c1.name, total_number_of_depreciations=48, frequency_of_depreciation=1,
			depreciation_start_date=nowdate(),
		)
		c1_before = getdate(active_schedule_horizon(c1.name))
		from asset_enterprise.setup.test_fixtures import service_expense_account
		from asset_enterprise.setup.verify_tc import _service_item as t22_service

		cap = frappe.get_doc({
			"doctype": "Asset Capitalization", "company": company,
			"transaction_type": "Capitalized Maintenance",
			"transaction_sub_type": "Standard Maintenance",
			"target_asset": c1.name, "posting_date": nowdate(), "set_posting_time": 1,
			"extended_life_months": 18, "extended_life_days": 10,
			"service_items": [{
				"item_code": t22_service(),
				"qty": 1, "rate": 5_000, "amount": 5_000,
				"expense_account": service_expense_account(company),
				"cost_center": frappe.db.get_value(
					"Cost Center", {"company": company, "is_group": 0}, "name"),
			}],
		})
		cap.flags.ignore_permissions = True
		cap.insert()
		cap.submit()
		c1_after = getdate(active_schedule_horizon(c1.name))
		c1_want = getdate(add_days(add_months(c1_before, 18), 10))
		cap.reload()
		cap.reverse()
		c1_rev = getdate(active_schedule_horizon(c1.name))
		t22_ok = c1_after == c1_want and c1_rev == c1_before
		print(
			f"t22    CM +18 months +10 days: horizon {c1_before} -> {c1_after} "
			f"(want {c1_want}); after reversal {c1_rev} (want {c1_before}) "
			f"{'OK' if t22_ok else 'FAIL'}"
		)
		ok = ok and t22_ok

		# T23: a rebuild FROM LIFE (restore, day-count rebuild) must keep
		# both grants — they live on the finance book, not only in the
		# horizon of the generation that granted them.
		from asset_enterprise.depreciation import schedule_horizon_from_life

		t23_ok = getdate(schedule_horizon_from_life(c1.name)) == c1_before
		u3_life = getdate(schedule_horizon_from_life(u3.name))
		t23_ok = t23_ok and u3_life == getdate(add_days(add_months(h3_before, 2), 15))
		print(
			f"t23    horizon-from-life keeps grants: CM target {schedule_horizon_from_life(c1.name)} "
			f"(want {c1_before} after reversal); AVA asset {u3_life} (want {h3_want}) "
			f"{'OK' if t23_ok else 'FAIL'}"
		)
		ok = ok and t23_ok

		# T32: a journal entry may NEVER be stamped on a superseded
		# generation. On UAT a capitalization superseded
		# ACC-ADS-2026-00401 at 16:38:07 and three depreciation entries
		# landed on that dead generation at 16:39:25 — the GL held the
		# charge, the Active schedule still showed the months as due, and
		# the scheduler would have charged them again. The form button was
		# already guarded; the stamp itself was not.
		g1 = make_test_asset(company, gross=36_000, submit=True)
		enable_depreciation(
			g1.name, total_number_of_depreciations=36, frequency_of_depreciation=1,
			depreciation_start_date=get_first_day(add_months(nowdate(), -2)),
		)
		stale_row = first_unposted_row(g1.name)
		_post_one(first_unposted_row(g1.name), getdate(nowdate()))
		supersede_and_regenerate(g1.name, as_of_date=nowdate(), reason="t32 probe")
		# stale_row still points at the now-superseded generation, exactly
		# as a caller holding rows read before the supersession would.
		try:
			_post_one(stale_row, getdate(nowdate()))
			t32_ok = False
			t32_msg = "posting on a superseded generation was ALLOWED"
		except frappe.ValidationError as e:
			t32_ok = "superseded" in str(e).lower() or "Superseded" in str(e)
			t32_msg = str(e)[:60]
		print(f"t32    stale-generation posting refused: {t32_msg} {'OK' if t32_ok else 'FAIL'}")
		ok = ok and t32_ok

		# T33: the repair carries already-stranded rows back onto the
		# Active generation and respreads the rest.
		from asset_enterprise import repair as repair_mod

		r1 = make_test_asset(company, gross=60_000, submit=True)
		enable_depreciation(
			r1.name, total_number_of_depreciations=60, frequency_of_depreciation=1,
			depreciation_start_date=get_first_day(add_months(nowdate(), -2)),
		)
		_post_one(first_unposted_row(r1.name), getdate(nowdate()))
		posted_je = frappe.db.sql(
			"""select ds.journal_entry, ds.name, ds.schedule_date
			   from `tabDepreciation Schedule` ds
			   join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
			   where ads.asset = %s and ads.status = 'Active'
			     and ifnull(ds.journal_entry, '') <> '' limit 1""",
			r1.name, as_dict=True,
		)[0]
		supersede_and_regenerate(r1.name, as_of_date=nowdate(), reason="t33 probe")
		# Strand it: the posted row exists on the superseded generation
		# only, which is the state the race leaves behind.
		live_row = frappe.db.get_value(
			"Depreciation Schedule",
			{"parent": frappe.db.get_value("Asset Depreciation Schedule",
				{"asset": r1.name, "status": "Active", "docstatus": 1}, "name"),
			 "journal_entry": posted_je.journal_entry},
			"name",
		)
		frappe.db.set_value("Depreciation Schedule", live_row, "journal_entry", None,
			update_modified=False)
		stranded = repair_mod.find_orphaned_posted_rows(asset=r1.name)

		real_commit = frappe.db.commit
		frappe.db.commit = lambda *a, **k: None
		try:
			repair_mod.repair_orphaned_posted_rows(asset=r1.name, dry_run=1)
			dry_clean = bool(repair_mod.find_orphaned_posted_rows(asset=r1.name))
			repair_mod.repair_orphaned_posted_rows(asset=r1.name, dry_run=0)
		finally:
			frappe.db.commit = real_commit

		left = repair_mod.find_orphaned_posted_rows(asset=r1.name)
		vals = recalculate_asset_values(r1.name, save=False)
		unposted = flt(frappe.db.sql(
			"""select coalesce(sum(ds.depreciation_amount), 0)
			   from `tabDepreciation Schedule` ds
			   join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
			   where ads.asset = %s and ads.status = 'Active' and ads.docstatus = 1
			     and ifnull(ds.journal_entry, '') = ''""",
			r1.name)[0][0])
		t33_ok = (
			len(stranded) == 1 and dry_clean and not left
			and abs(unposted - flt(vals["net_book_value"])) < 0.02
		)
		print(
			f"t33    stranded rows recovered: detected={len(stranded)} dry-run-left-it={dry_clean} "
			f"remaining={len(left)} schedule unposted {unposted:,.2f} vs NBV "
			f"{flt(vals['net_book_value']):,.2f} {'OK' if t33_ok else 'FAIL'}"
		)
		ok = ok and t33_ok

		# T34: VR-018 where the client hit it — a partial scrap reversed
		# on an asset whose life has already ended. The regeneration has
		# no rows to charge the restored value through, so it must post
		# one immediate depreciation entry instead of leaving the amount
		# as net book value for ever (ACC-ASS-2026-00217: 3.05 stranded).
		from asset_enterprise import disposal, restore as restore_mod

		def post_all_rows(asset_name, limit=None):
			rows = frappe.db.sql(
				"""select ds.name as row_name, ds.parent as schedule, ds.schedule_date,
				   ds.depreciation_amount, ds.cost_center, ads.asset, ads.finance_book,
				   ds.daily_rate, ds.days_in_period
				from `tabDepreciation Schedule` ds
				join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
				where ads.asset = %s and ads.status = 'Active' and ads.docstatus = 1
				  and ifnull(ds.journal_entry, '') = '' order by ds.schedule_date""",
				asset_name, as_dict=True,
			)
			for r in rows[:limit] if limit else rows:
				_post_one(r, getdate(nowdate()))

		e1 = make_test_asset(company, gross=2_000, submit=True)
		enable_depreciation(
			e1.name, total_number_of_depreciations=12, frequency_of_depreciation=1,
			depreciation_start_date=get_first_day(add_months(nowdate(), -6)),
		)
		# Scrap MID-LIFE, which is what leaves a residual: the scrap takes
		# more cost than accumulated depreciation, and the difference is
		# booked as a disposal loss. Her asset then depreciated to zero on
		# the reduced base, so reversing the scrap handed back exactly that
		# difference with no life left to charge it through.
		e1_schedule = frappe.db.get_value("Asset Depreciation Schedule",
			{"asset": e1.name, "status": "Active", "docstatus": 1}, "name")
		post_schedule_entries(e1_schedule, add_days(get_first_day(nowdate()), -1))
		disposal.partial_scrap_asset(e1.name, scrap_value=200, scrap_date=nowdate())
		post_all_rows(e1.name)          # asset now has nothing left to post
		exhausted = flt(recalculate_asset_values(e1.name, save=False)["net_book_value"])
		scrap_ft = frappe.get_all(
			"Financial Treatment",
			filters={"asset": e1.name, "transaction_category": "Disposal", "status": "Posted"},
			order_by="creation desc", limit=1, pluck="name",
		)[0]
		# What the reversal hands back that cannot be depreciated is the
		# scrap's LOSS portion — cost removed less accumulated depreciation
		# removed. That exact figure must be the immediate charge.
		scrap_row = frappe.db.get_value(
			"Financial Treatment", scrap_ft, ["hav_delta", "accum_delta"], as_dict=True
		)
		stranded = flt(abs(flt(scrap_row.hav_delta)) - abs(flt(scrap_row.accum_delta)), 2)
		je_before = frappe.db.count("Journal Entry", {"voucher_type": "Depreciation Entry"})
		restore_mod.restore_partial_scrap(e1.name, scrap_ft)
		vals = recalculate_asset_values(e1.name, save=False)
		je_after = frappe.db.count("Journal Entry", {"voucher_type": "Depreciation Entry"})
		status_now = frappe.db.get_value("Asset", e1.name, "status")
		charged = flt(frappe.db.sql(
			"""select coalesce(sum(jea.debit), 0) from `tabJournal Entry Account` jea
			   join `tabJournal Entry` je on je.name = jea.parent
			   where je.voucher_type = 'Depreciation Entry' and je.docstatus = 1
			     and jea.reference_type = 'Asset' and jea.reference_name = %s
			     and je.user_remark like %s""",
			(e1.name, "%remaining useful life exhausted%"))[0][0], 2)
		t34_ok = (
			je_after == je_before + 1                       # exactly one entry
			and abs(charged - stranded) < 0.01              # for exactly the stranded amount
			and abs(flt(vals["net_book_value"])) < 0.01     # nothing left behind
			and status_now == "Fully Depreciated"
		)
		print(
			f"t34    restored value charged at once: nothing left to post at NBV "
			f"{exhausted:,.2f}; reversal hands back {stranded:,.2f}, charged {charged:,.2f}; "
			f"NBV after {flt(vals['net_book_value']):,.2f} (want 0.00); depreciation JEs "
			f"+{je_after - je_before} (want +1); status {status_now} {'OK' if t34_ok else 'FAIL'}"
		)
		ok = ok and t34_ok

		# T35: the rule is about value with nowhere to go, NOT about the
		# asset's age — a transaction that EXTENDS life leaves rows to
		# charge through, and must NOT be short-circuited into a one-shot
		# entry.
		e2 = make_test_asset(company, gross=2_000, submit=True)
		enable_depreciation(
			e2.name, total_number_of_depreciations=12, frequency_of_depreciation=1,
			depreciation_start_date=get_first_day(add_months(nowdate(), -24)),
		)
		post_all_rows(e2.name)
		from asset_enterprise import tcc as tcc_e2
		from asset_enterprise.depreciation import (
			bump_useful_life_periods,
			regenerate_after_value_change,
			schedule_horizon_from_life,
		)

		bump_useful_life_periods(e2.name, 12)
		je_before2 = frappe.db.count("Journal Entry", {"voucher_type": "Depreciation Entry"})
		# A treatment records the addition; only its posted GL creates value.
		e2_fa = frappe.db.get_value("Asset Category Account",
			{"parent": e2.asset_category, "company_name": company}, "fixed_asset_account")
		addition_je = frappe.get_doc({
			"doctype": "Journal Entry", "voucher_type": "Journal Entry", "company": company,
			"posting_date": nowdate(), "accounts": [
				{"account": e2_fa, "debit_in_account_currency": 1_200,
				 "reference_type": "Asset", "reference_name": e2.name},
				{"account": pick_plain_account(company, "Liability"), "credit_in_account_currency": 1_200},
			],
		})
		addition_je.flags.ignore_permissions = True
		addition_je.submit()
		tcc_e2.apply(
			source_doc=("Asset", e2.name), category="Addition",
			transaction_type="t35 value with extended life", asset=e2.name,
			posting_date=nowdate(), amount=1_200, hav_delta=1_200, journal_entry=addition_je.name,
		)
		regenerate_after_value_change(
			e2.name, nowdate(), "t35 extension",
			end_of_life_override=schedule_horizon_from_life(e2.name),
		)
		je_after2 = frappe.db.count("Journal Entry", {"voucher_type": "Depreciation Entry"})
		unposted2 = flt(frappe.db.sql(
			"""select coalesce(sum(ds.depreciation_amount), 0)
			   from `tabDepreciation Schedule` ds
			   join `tabAsset Depreciation Schedule` ads on ds.parent = ads.name
			   where ads.asset = %s and ads.status = 'Active' and ads.docstatus = 1
			     and ifnull(ds.journal_entry, '') = ''""", e2.name)[0][0])
		t35_ok = je_after2 == je_before2 and abs(unposted2 - 1_200) < 1.0
		print(
			f"t35    extended life depreciates normally: depreciation JEs "
			f"+{je_after2 - je_before2} (want +0); schedule to post {unposted2:,.2f} "
			f"(want 1,200) {'OK' if t35_ok else 'FAIL'}"
		)
		ok = ok and t35_ok

	finally:
		frappe.db.rollback(save_point="phase11_verify")
		left = frappe.db.count("Asset", {"asset_name": ("like", "AE Smoke%")})
		switch = frappe.db.get_single_value("Asset Settings", "enable_enterprise_assets", cache=False)
		print(f"clean  rollback: leftovers={left} switch={switch} {'OK' if left == 0 and switch == switch_before else 'FAIL'}")
		ok = ok and left == 0 and switch == switch_before

	print("PHASE 11:", "PASS" if ok else "FAIL")

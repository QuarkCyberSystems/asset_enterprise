"""The book Enable Depreciation uses when the caller names none (GAP-011).
Run:

    bench --site <site> execute asset_enterprise.tests.verify_finance_book_fallback.run

Every case has another app's Finance Book on the site (standing in for
cost_allocation's Controlling book, which never sits on an asset: GA-0002-02
runbook step 2) and a company with no default book unless the case sets one.

  fb1  no book on the asset, none on its category, no company default: the
       row and the schedule stay blank, and the asset is in the Fixed Asset
       Register (core reads a blank book as the default one), where an asset
       enabled in another app's book is not
  fb2  the category lists one book: that book
  fb3  the category lists two books, the company's default is the second:
       the company's default
  fb4  the category lists two books, the company's default is neither: the
       first row, as the dialog prefills
  fb5  no category book, a company default: the company's default
  fb6  a book on the asset's own row: that book, and one row only
  fb7  a book named by the caller wins over all of these
  fb8  the dialog prefill and the server agree on the book: one category
       row, two rows, no category row under a company default, and a book on
       the asset's own row beside another category book (one row left)
  fb9  a category row with a blank book, no company default: blank
  fb10 a category row with a blank book under a company default: blank
  fb11 category rows [book, blank]: the book; [blank, book] under that book
       as the company default: the book
  fb12 Edit Depreciation keeps a blank book although the category and the
       company now name one

Savepoint-rolled-back.
"""

import traceback

import frappe
from frappe.utils import add_months, get_first_day, get_last_day, nowdate

OTHER_APP_BOOK = "_AE Other App Book"
BOOK_A = "_AE Book A"
BOOK_B = "_AE Book B"
RESULTS = []


def _check(code, label, ok, detail=""):
	RESULTS.append((code, bool(ok)))
	print(f"{code} {label}: {detail} {'OK' if ok else 'FAIL'}")


def _book(name):
	if not frappe.db.exists("Finance Book", name):
		frappe.get_doc({"doctype": "Finance Book", "finance_book_name": name}).insert(ignore_permissions=True)
	return name


def _category_books(category, books):
	frappe.db.delete("Asset Finance Book", {"parent": category, "parenttype": "Asset Category"})
	# core reads the category through the document cache (get_item_details)
	frappe.clear_document_cache("Asset Category", category)
	for idx, book in enumerate(books, 1):
		frappe.get_doc(
			{
				"doctype": "Asset Finance Book",
				"parent": category,
				"parenttype": "Asset Category",
				"parentfield": "finance_books",
				"idx": idx,
				"finance_book": book,
				"depreciation_method": "Straight Line",
				"total_number_of_depreciations": 24,
				"frequency_of_depreciation": 1,
			}
		).db_insert()


def _own_row(asset_name, book):
	frappe.get_doc(
		{
			"doctype": "Asset Finance Book",
			"parent": asset_name,
			"parenttype": "Asset",
			"parentfield": "finance_books",
			"idx": 1,
			"docstatus": 1,
			"finance_book": book,
			"depreciation_method": "Straight Line",
			"total_number_of_depreciations": 24,
			"frequency_of_depreciation": 1,
		}
	).db_insert()


def _asset(company):
	from asset_enterprise.setup.test_fixtures import make_test_asset

	return make_test_asset(company, gross=24_000, submit=True)


def _enable(asset_name, **kwargs):
	from asset_enterprise.depreciation import enable_depreciation

	enable_depreciation(
		asset_name,
		total_number_of_depreciations=24,
		frequency_of_depreciation=1,
		depreciation_start_date=get_first_day(add_months(nowdate(), -1)),
		**kwargs,
	)
	rows = frappe.get_all(
		"Asset Finance Book", filters={"parent": asset_name, "parenttype": "Asset"}, pluck="finance_book"
	)
	schedules = frappe.get_all(
		"Asset Depreciation Schedule",
		filters={"asset": asset_name, "status": "Active", "docstatus": 1},
		pluck="finance_book",
	)
	return rows, schedules


def run():
	RESULTS.clear()
	try:
		_run()
	except Exception:
		traceback.print_exc()
		raise
	passed = sum(1 for _code, ok in RESULTS if ok)
	print(f"verify_finance_book_fallback: {passed}/{len(RESULTS)} passed")
	if passed != len(RESULTS):
		raise AssertionError(f"verify_finance_book_fallback: {len(RESULTS) - passed} FAIL")


def _run():
	from asset_enterprise.api import enable_depreciation_defaults
	from asset_enterprise.setup.test_fixtures import pick_company
	from asset_enterprise.setup.verify_phase13 import register_row

	company = pick_company()
	switch_before = frappe.db.get_single_value("Asset Settings", "enable_enterprise_assets", cache=False)
	category = None
	frappe.db.savepoint("fb_fallback")
	try:
		frappe.db.set_single_value("Asset Settings", "enable_enterprise_assets", 1)
		frappe.db.set_value("Company", company, "default_finance_book", None, update_modified=False)
		for book in (OTHER_APP_BOOK, BOOK_A, BOOK_B):
			_book(book)

		a1 = _asset(company)
		category = frappe.db.get_value("Asset", a1.name, "asset_category")
		_category_books(category, [])

		rows, schedules = _enable(a1.name)
		_check(
			"fb1",
			"nothing names a book: blank, never another app's book",
			rows == [None] and schedules == [None],
			f"rows {rows} schedules {schedules} (want [None] / [None])",
		)
		_check(
			"fb1",
			"the asset is in the Fixed Asset Register",
			register_row(company, a1.name) is not None,
			f"{a1.name}",
		)
		control = _asset(company)
		_enable(control.name, finance_book=OTHER_APP_BOOK)
		_check(
			"fb1",
			"control: an asset in another app's book is not in the register",
			register_row(company, control.name) is None,
			f"{control.name}",
		)

		_category_books(category, [BOOK_A])
		a2 = _asset(company)
		prefill = enable_depreciation_defaults(a2.name).get("finance_book")
		rows, schedules = _enable(a2.name)
		_check("fb2", "the category's one book", rows == [BOOK_A] and schedules == [BOOK_A], f"{rows} {schedules}")
		_check("fb8", "the dialog prefills the same book (one row)", prefill == BOOK_A, f"{prefill}")

		_category_books(category, [BOOK_A, BOOK_B])
		frappe.db.set_value("Company", company, "default_finance_book", BOOK_B, update_modified=False)
		a3 = _asset(company)
		prefill = enable_depreciation_defaults(a3.name).get("finance_book")
		rows, schedules = _enable(a3.name)
		_check(
			"fb3",
			"two category books, the company's default among them",
			rows == [BOOK_B] and schedules == [BOOK_B],
			f"{rows} {schedules}",
		)
		_check("fb8", "the dialog prefills the same book (two rows)", prefill == BOOK_B, f"{prefill}")

		frappe.db.set_value("Company", company, "default_finance_book", OTHER_APP_BOOK, update_modified=False)
		a4 = _asset(company)
		rows, schedules = _enable(a4.name)
		_check(
			"fb4",
			"two category books, the company's default is neither: the first",
			rows == [BOOK_A] and schedules == [BOOK_A],
			f"{rows} {schedules}",
		)

		_category_books(category, [])
		frappe.db.set_value("Company", company, "default_finance_book", BOOK_B, update_modified=False)
		a5 = _asset(company)
		rows, schedules = _enable(a5.name)
		_check("fb5", "no category book: the company's default", rows == [BOOK_B] and schedules == [BOOK_B], f"{rows} {schedules}")

		frappe.db.set_value("Company", company, "default_finance_book", None, update_modified=False)
		a6 = _asset(company)
		_own_row(a6.name, BOOK_A)
		rows, schedules = _enable(a6.name)
		_check(
			"fb6",
			"the asset's own book, one row left",
			rows == [BOOK_A] and schedules == [BOOK_A],
			f"{rows} {schedules}",
		)

		_category_books(category, [BOOK_A])
		a7 = _asset(company)
		rows, schedules = _enable(a7.name, finance_book=BOOK_B)
		_check("fb7", "the caller's book wins", rows == [BOOK_B] and schedules == [BOOK_B], f"{rows} {schedules}")

		# the dialog with no category row under a company default
		_category_books(category, [])
		frappe.db.set_value("Company", company, "default_finance_book", BOOK_B, update_modified=False)
		a8 = _asset(company)
		prefill = enable_depreciation_defaults(a8.name).get("finance_book")
		rows, _schedules = _enable(a8.name, finance_book=prefill)
		_check("fb8", "the dialog prefills the company's default (no category row)", prefill == BOOK_B and rows == [BOOK_B], f"{prefill} {rows}")

		# the dialog for an asset with a row of its own beside another category book
		frappe.db.set_value("Company", company, "default_finance_book", None, update_modified=False)
		_category_books(category, [BOOK_B])
		a9 = _asset(company)
		_own_row(a9.name, BOOK_A)
		prefill = enable_depreciation_defaults(a9.name).get("finance_book")
		rows, schedules = _enable(a9.name, finance_book=prefill)
		_check(
			"fb8",
			"the dialog prefills the asset's own book, one row left",
			prefill == BOOK_A and rows == [BOOK_A] and schedules == [BOOK_A],
			f"{prefill} {rows} {schedules}",
		)

		_category_books(category, [None])
		a10 = _asset(company)
		rows, schedules = _enable(a10.name)
		_check("fb9", "a blank category row, no company default: blank", rows == [None] and schedules == [None], f"{rows} {schedules}")

		frappe.db.set_value("Company", company, "default_finance_book", BOOK_B, update_modified=False)
		a11 = _asset(company)
		rows, schedules = _enable(a11.name)
		_check("fb10", "a blank category row under a company default: blank", rows == [None] and schedules == [None], f"{rows} {schedules}")

		frappe.db.set_value("Company", company, "default_finance_book", None, update_modified=False)
		_category_books(category, [BOOK_A, None])
		a12 = _asset(company)
		rows, schedules = _enable(a12.name)
		_check("fb11", "category rows [book, blank]: the book", rows == [BOOK_A] and schedules == [BOOK_A], f"{rows} {schedules}")

		frappe.db.set_value("Company", company, "default_finance_book", BOOK_A, update_modified=False)
		_category_books(category, [None, BOOK_A])
		a13 = _asset(company)
		rows, schedules = _enable(a13.name)
		_check(
			"fb11",
			"category rows [blank, book] under that book as the company default: the book",
			rows == [BOOK_A] and schedules == [BOOK_A],
			f"{rows} {schedules}",
		)

		# Edit Depreciation keeps the book the asset had, blank included
		frappe.db.set_value("Company", company, "default_finance_book", None, update_modified=False)
		_category_books(category, [])
		a14 = _asset(company)
		rows, _schedules = _enable(a14.name)
		_category_books(category, [BOOK_A])
		frappe.db.set_value("Company", company, "default_finance_book", BOOK_B, update_modified=False)
		from asset_enterprise.depreciation import edit_depreciation

		afu = frappe.db.get_value("Asset", a14.name, "available_for_use_date")
		edit_depreciation(
			a14.name,
			total_number_of_depreciations=36,
			frequency_of_depreciation=1,
			depreciation_start_date=get_last_day(afu),
		)
		after = frappe.get_all(
			"Asset Finance Book", filters={"parent": a14.name, "parenttype": "Asset"}, pluck="finance_book"
		)
		schedules = frappe.get_all(
			"Asset Depreciation Schedule",
			filters={"asset": a14.name, "status": "Active", "docstatus": 1},
			fields=["finance_book", "total_number_of_depreciations"],
		)
		_check(
			"fb12",
			"Edit keeps a blank book",
			rows == [None]
			and after == [None]
			and [(s.finance_book, s.total_number_of_depreciations) for s in schedules] == [(None, 36)],
			f"before {rows} after {after} schedules {[(s.finance_book, s.total_number_of_depreciations) for s in schedules]}",
		)
	finally:
		frappe.db.rollback(save_point="fb_fallback")
		# the rollback leaves the document cache as the cases left it
		frappe.clear_document_cache("Company", company)
		if category:
			frappe.clear_document_cache("Asset Category", category)
	left = [b for b in (OTHER_APP_BOOK, BOOK_A, BOOK_B) if frappe.db.exists("Finance Book", b)]
	switch = frappe.db.get_single_value("Asset Settings", "enable_enterprise_assets", cache=False)
	_check("clean", "rollback", not left and switch == switch_before, f"books left {left} switch {switch}")

"""The book Enable Depreciation uses when the caller names none (GAP-011).
Run:

    bench --site <site> execute asset_enterprise.tests.verify_finance_book_fallback.run

Every case has another app's Finance Book on the site (standing in for
cost_allocation's Controlling book, which never sits on an asset: GA-0002-02
runbook step 2) and a company with no default book unless the case sets one.
Unless a case says otherwise the asset is created while its category has no
book, so it has no rows of its own and the category's rows are the ones set
after it.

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
  fb6  a book on the asset's own row: that book, and one row of it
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
  fb13 an asset created in a category of two books carries both rows (core
       copies them); under the second as the company default the schedule
       and the dialog take the second, with no default the first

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
	# core reads the category through the document cache (get_item_details)
	frappe.clear_document_cache("Asset Category", category)


def _company_book(company, book):
	frappe.db.set_value("Company", company, "default_finance_book", book, update_modified=False)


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


def _case(company, category, books, default=None):
	"""An asset created while its category has no book; then the category's
	rows and the company's default book of the case."""
	_category_books(category, [])
	asset = _asset(company)
	_category_books(category, books)
	_company_book(company, default)
	return asset


def _own(asset_name):
	return frappe.get_all(
		"Asset Finance Book",
		filters={"parent": asset_name, "parenttype": "Asset"},
		pluck="finance_book",
		order_by="idx asc",
	)


def _schedules(asset_name):
	return frappe.get_all(
		"Asset Depreciation Schedule",
		filters={"asset": asset_name, "status": "Active", "docstatus": 1},
		pluck="finance_book",
	)


def _enable(asset_name, **kwargs):
	from asset_enterprise.depreciation import enable_depreciation

	enable_depreciation(
		asset_name,
		total_number_of_depreciations=24,
		frequency_of_depreciation=1,
		depreciation_start_date=get_first_day(add_months(nowdate(), -1)),
		**kwargs,
	)
	return _own(asset_name), _schedules(asset_name)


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
	from asset_enterprise.depreciation import edit_depreciation
	from asset_enterprise.setup.test_fixtures import pick_company
	from asset_enterprise.setup.verify_phase13 import register_row

	company = pick_company()
	switch_before = frappe.db.get_single_value("Asset Settings", "enable_enterprise_assets", cache=False)
	category = None
	frappe.db.savepoint("fb_fallback")
	try:
		frappe.db.set_single_value("Asset Settings", "enable_enterprise_assets", 1)
		for book in (OTHER_APP_BOOK, BOOK_A, BOOK_B):
			_book(book)
		_company_book(company, None)
		probe = _asset(company)
		category = frappe.db.get_value("Asset", probe.name, "asset_category")

		a1 = _case(company, category, [])
		rows, schedules = _enable(a1.name)
		_check(
			"fb1",
			"nothing names a book: blank, never another app's book",
			rows == [None] and schedules == [None],
			f"rows {rows} schedules {schedules} (want [None] / [None])",
		)
		_check("fb1", "the asset is in the Fixed Asset Register", register_row(company, a1.name) is not None, a1.name)
		control = _case(company, category, [])
		_enable(control.name, finance_book=OTHER_APP_BOOK)
		_check(
			"fb1",
			"control: an asset in another app's book is not in the register",
			register_row(company, control.name) is None,
			control.name,
		)

		a2 = _case(company, category, [BOOK_A])
		prefill = enable_depreciation_defaults(a2.name).get("finance_book")
		rows, schedules = _enable(a2.name)
		_check("fb2", "the category's one book", rows == [BOOK_A] and schedules == [BOOK_A], f"{rows} {schedules}")
		_check("fb8", "the dialog prefills the same book (one row)", prefill == BOOK_A, f"{prefill}")

		a3 = _case(company, category, [BOOK_A, BOOK_B], BOOK_B)
		prefill = enable_depreciation_defaults(a3.name).get("finance_book")
		rows, schedules = _enable(a3.name)
		_check(
			"fb3",
			"two category books, the company's default among them",
			rows == [BOOK_B] and schedules == [BOOK_B],
			f"{rows} {schedules}",
		)
		_check("fb8", "the dialog prefills the same book (two rows)", prefill == BOOK_B, f"{prefill}")

		a4 = _case(company, category, [BOOK_A, BOOK_B], OTHER_APP_BOOK)
		rows, schedules = _enable(a4.name)
		_check(
			"fb4",
			"two category books, the company's default is neither: the first",
			rows == [BOOK_A] and schedules == [BOOK_A],
			f"{rows} {schedules}",
		)

		a5 = _case(company, category, [], BOOK_B)
		rows, schedules = _enable(a5.name)
		_check(
			"fb5", "no category book: the company's default", rows == [BOOK_B] and schedules == [BOOK_B], f"{rows} {schedules}"
		)

		a6 = _case(company, category, [])
		_own_row(a6.name, BOOK_A)
		rows, schedules = _enable(a6.name)
		_check("fb6", "the asset's own book, one row of it", rows == [BOOK_A] and schedules == [BOOK_A], f"{rows} {schedules}")

		a7 = _case(company, category, [BOOK_A])
		rows, schedules = _enable(a7.name, finance_book=BOOK_B)
		_check("fb7", "the caller's book wins", rows == [BOOK_B] and schedules == [BOOK_B], f"{rows} {schedules}")

		a8 = _case(company, category, [], BOOK_B)
		prefill = enable_depreciation_defaults(a8.name).get("finance_book")
		rows, _schedules_ = _enable(a8.name, finance_book=prefill)
		_check(
			"fb8",
			"the dialog prefills the company's default (no category row)",
			prefill == BOOK_B and rows == [BOOK_B],
			f"{prefill} {rows}",
		)

		a9 = _case(company, category, [BOOK_B])
		_own_row(a9.name, BOOK_A)
		prefill = enable_depreciation_defaults(a9.name).get("finance_book")
		rows, schedules = _enable(a9.name, finance_book=prefill)
		_check(
			"fb8",
			"the dialog prefills the asset's own book, one row left",
			prefill == BOOK_A and rows == [BOOK_A] and schedules == [BOOK_A],
			f"{prefill} {rows} {schedules}",
		)

		a10 = _case(company, category, [None])
		rows, schedules = _enable(a10.name)
		_check(
			"fb9", "a blank category row, no company default: blank", rows == [None] and schedules == [None], f"{rows} {schedules}"
		)

		a11 = _case(company, category, [None], BOOK_B)
		rows, schedules = _enable(a11.name)
		_check(
			"fb10",
			"a blank category row under a company default: blank",
			rows == [None] and schedules == [None],
			f"{rows} {schedules}",
		)

		a12 = _case(company, category, [BOOK_A, None])
		rows, schedules = _enable(a12.name)
		_check("fb11", "category rows [book, blank]: the book", rows == [BOOK_A] and schedules == [BOOK_A], f"{rows} {schedules}")

		a13 = _case(company, category, [None, BOOK_A], BOOK_A)
		rows, schedules = _enable(a13.name)
		_check(
			"fb11",
			"category rows [blank, book] under that book as the company default: the book",
			rows == [BOOK_A] and schedules == [BOOK_A],
			f"{rows} {schedules}",
		)

		# Edit Depreciation keeps the book the asset had, blank included
		a14 = _case(company, category, [])
		rows, _schedules_ = _enable(a14.name)
		_category_books(category, [BOOK_A])
		_company_book(company, BOOK_B)
		afu = frappe.db.get_value("Asset", a14.name, "available_for_use_date")
		edit_depreciation(
			a14.name,
			total_number_of_depreciations=36,
			frequency_of_depreciation=1,
			depreciation_start_date=get_last_day(afu),
		)
		after = _own(a14.name)
		edited = [
			(s.finance_book, s.total_number_of_depreciations)
			for s in frappe.get_all(
				"Asset Depreciation Schedule",
				filters={"asset": a14.name, "status": "Active", "docstatus": 1},
				fields=["finance_book", "total_number_of_depreciations"],
			)
		]
		_check(
			"fb12",
			"Edit keeps a blank book",
			rows == [None] and after == [None] and edited == [(None, 36)],
			f"before {rows} after {after} schedules {edited}",
		)

		# rows core copied from a category of two books when the asset was made
		_category_books(category, [BOOK_A, BOOK_B])
		_company_book(company, BOOK_B)
		a15 = _asset(company)
		copied = _own(a15.name)
		prefill = enable_depreciation_defaults(a15.name).get("finance_book")
		_rows, schedules = _enable(a15.name)
		_check(
			"fb13",
			"two copied rows, the company's default the second: the second",
			copied == [BOOK_A, BOOK_B] and prefill == BOOK_B and schedules == [BOOK_B],
			f"copied {copied} prefill {prefill} schedules {schedules}",
		)
		_company_book(company, None)
		a16 = _asset(company)
		copied = _own(a16.name)
		prefill = enable_depreciation_defaults(a16.name).get("finance_book")
		_rows, schedules = _enable(a16.name)
		_check(
			"fb13",
			"two copied rows, no company default: the first",
			copied == [BOOK_A, BOOK_B] and prefill == BOOK_A and schedules == [BOOK_A],
			f"copied {copied} prefill {prefill} schedules {schedules}",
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

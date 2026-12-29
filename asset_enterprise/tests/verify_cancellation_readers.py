"""Which documents asset_enterprise takes for a Cancellation, and which of its
own counter-documents it admits. Run:

    bench --site <site> execute asset_enterprise.tests.verify_cancellation_readers.run

Any request may carry the reversal pair (`is_cancellation`,
`cancellation_against`) and this module's back-links (`reversal_of_*`):
frappe keeps every key of a REST body or of `frappe.client.insert`'s
document. Forged documents below go through `frappe.client.insert` and
`frappe.client.submit`, as a REST client would.

  cr1  the fixed-asset unit rule (`asset_items.validate_purchase_rows`): a
       receipt that only carries the pair, or one half of it, is held to the
       unit; one built as a Cancellation is (a return) is not
  cr2  a receipt with asset rows taken back: its Cancellation relies on the
       receipt-reversal socket and reverses the receipt's assets; a receipt
       that only carries the pair does not rely on it and is refused at save,
       the assets standing; a return carrying the pair with the asset row at
       another rate (a Cancellation by the platform's test) is refused, the
       asset standing
  cr3  the merge path (`merge.refuse_standalone_reversal`): a journal whose
       request carries the pair against a capitalization's journal reverses
       nothing and is answered as the same journal without it; one that
       reverses that journal by `reversal_of` is still refused
  cr4  Asset Value Adjustment, Capitalized Maintenance and capitalized Asset
       Repair: a document carrying the pair against a real submitted
       original, with or without the back-link, through insert, insert
       submitted and submit of a saved draft, is refused as no reversal
       entry and posts nothing; a document of the doctype whose request
       sets its own "reversed by" link or Reversed On (inserted, inserted
       submitted, or set on a saved draft) is refused, so a link planted on
       a draft original can no longer make a forged draft its reversal
       entry (the whole chain is run); the reversal entry Reverse makes
       passes the platform's test and nets its original to nothing, and the
       reversed original keeps its stamp when validated again
  cr5  the receipt-reversal socket's row rule (`platform_sockets.
       reverse_original_assets`), asked directly with core's return of an
       asset receipt: the whole row takes the asset; a row whose amount
       differs from the original's at the field's precision (three places
       here) is refused; assets standing on a row the receipt does not have
       are refused by name, not by a crash

Each case runs in its own savepoint and is rolled back.
"""

import traceback

import frappe
from frappe.utils import flt, nowdate

RESULTS = []


def _check(code, label, ok, detail=""):
	RESULTS.append((code, bool(ok)))
	print(f"{'PASS' if ok else 'FAIL'} {code} {label}" + (f" - {detail}" if detail else ""))


def _refusal(fn, posted=None, seen=None):
	"""The refusal's text, or None when `fn` went through. A crash that is
	not a refusal is raised: it is no answer. Before the rollback, `posted`
	(a list) receives the GL rows written before a refusal and `seen` (a
	(callable, list) pair) what the callable reads, refused or not."""
	frappe.db.savepoint("cr_try")
	before = _gl_count()
	try:
		fn()
	except frappe.ValidationError as exc:
		if posted is not None:
			posted.append(_gl_count() - before)
		if seen:
			seen[1].append(seen[0]())
		frappe.db.rollback(save_point="cr_try")
		frappe.local.message_log = []
		return frappe.utils.strip_html(str(exc)) or type(exc).__name__
	if seen:
		seen[1].append(seen[0]())
	frappe.db.rollback(save_point="cr_try")
	return None


def _company():
	from asset_enterprise.setup.test_fixtures import pick_company

	return pick_company()


def _gl_count():
	return frappe.db.count("GL Entry")


# ------------------------------------------------------------------ cr1


def cr1():
	from asset_enterprise.asset_items import validate_purchase_rows
	from asset_enterprise.setup.test_fixtures import make_test_asset

	company = _company()
	make_test_asset(company)  # the category and its fixed-asset item
	frappe.db.set_value("UOM", "Nos", "allowed_for_fa", 1, update_modified=False)
	hour = "Hour" if frappe.db.exists("UOM", "Hour") else frappe.get_doc(
		{"doctype": "UOM", "uom_name": "Hour"}).insert(ignore_permissions=True).name

	def receipt(**head):
		return frappe.get_doc({"doctype": "Purchase Receipt", "company": company, **head,
			"items": [{"idx": 1, "item_code": "AE-SMOKE-ITEM", "is_fixed_asset": 1, "uom": hour, "stock_uom": hour}]})

	original = frappe.db.get_value("Purchase Receipt", {"docstatus": 1}, "name") or "MAT-PRE-NONE"
	for label, head in (
		("the pair", {"is_cancellation": 1, "cancellation_against": original}),
		("only cancellation_against", {"cancellation_against": original}),
		("only is_cancellation", {"is_cancellation": 1}),
	):
		said = _refusal(lambda head=head: validate_purchase_rows(receipt(**head)))
		_check("cr1", f"a receipt in another unit carrying {label}, no return, is held to the unit",
			bool(said) and "Allowed For FA" in said, said or "accepted")
	shaped = receipt(is_return=1, return_against=original, is_cancellation=1, cancellation_against=original)
	said = _refusal(lambda: validate_purchase_rows(shaped))
	_check("cr1", "a receipt built as a Cancellation is (core's return, the pair naming its original) is not",
		said is None, said or "")


# ------------------------------------------------------------------ cr2


def _asset_receipt(company, valued_row=True):
	"""A submitted receipt with a fixed-asset row; with `valued_row`, beside a
	periodic-valuation row (that app's Cancellation needs one)."""
	from asset_enterprise.setup import verify_tc as tc

	if valued_row:
		from periodic_valuation.tests.smoke_kernel import ITEM as MAP_ITEM, ensure_masters

		wh, supplier = ensure_masters(), "_SMK Supplier"
	else:
		wh, supplier = tc._warehouse(company), tc._supplier()
	cat = tc._category(company, "TC IT Equipment", suspense=tc._plain(company, "Liability"))
	item = tc._item(cat, "TC-IT-ITEM")
	rows = [{"item_code": item, "qty": 1, "rate": 5000, "warehouse": wh, "asset_location": tc._location()}]
	if valued_row:
		rows.insert(0, {"item_code": MAP_ITEM, "qty": 10, "rate": 5, "warehouse": wh})
	pr = frappe.get_doc({"doctype": "Purchase Receipt", "company": company, "supplier": supplier,
		"posting_date": nowdate(), "set_posting_time": 1, "items": rows})
	pr.set_missing_values()
	pr.insert(ignore_permissions=True)
	pr.submit()
	return pr


def cr2():
	if "periodic_valuation" not in frappe.get_installed_apps():
		return None  # the Cancellation document is periodic_valuation's
	from frappe.client import insert
	from periodic_valuation.periodic_moving_average.cancellation import make_cancellation

	from asset_enterprise.platform_sockets import receipt_cancellation_with_asset_rows

	company = _company()
	pr = _asset_receipt(company)
	standing = lambda: frappe.db.count("Asset", {"purchase_receipt": pr.name, "docstatus": 1})  # noqa: E731
	_check("cr2", "the receipt made its asset", standing() == 1, standing())

	forged = frappe.copy_doc(pr)
	forged.is_cancellation, forged.cancellation_against = 1, pr.name
	_check("cr2", "a receipt copy carrying the pair, no return, does not rely on the receipt-reversal socket",
		not receipt_cancellation_with_asset_rows(forged, "submit"))
	after = []
	said = _refusal(lambda: insert({**forged.as_dict(), "docstatus": 1}), seen=(standing, after))
	_check("cr2", "... and submitted through frappe.client.insert it is refused at save, the asset standing",
		bool(said) and after == [1], f"{said} / standing {after}")

	from erpnext.controllers.sales_and_purchase_return import make_return_doc
	from qcs_platform.core.reversal import is_mirror

	cheap = make_return_doc("Purchase Receipt", pr.name)
	for row in cheap.items:
		if frappe.db.get_value("Item", row.item_code, "is_fixed_asset"):
			row.rate = flt(row.rate) * 0.5
	body = {**cheap.as_dict(), "is_cancellation": 1, "cancellation_against": pr.name}
	_check("cr2", "a return of the receipt carrying the pair, its asset row at half the rate, passes the platform's "
		"test of a Cancellation", is_mirror(frappe.get_doc(body)))
	after = []
	said = _refusal(lambda: insert({**body, "docstatus": 1}), seen=(standing, after))
	_check("cr2", "... and submitted through frappe.client.insert it is refused: the asset goes only with the whole "
		"of its row's amount, and stands", bool(said) and after == [1], f"{said} / standing {after}")

	cancellation = frappe.get_doc("Purchase Receipt", make_cancellation("Purchase Receipt", pr.name))
	_check("cr2", "the receipt's Cancellation (its return) relies on the socket",
		receipt_cancellation_with_asset_rows(cancellation, "submit"))
	cancellation.submit()
	_check("cr2", "... and its submit reverses the receipt's asset", standing() == 0
		and frappe.db.count("Asset", {"purchase_receipt": pr.name, "docstatus": 2}) == 1, standing())


# ------------------------------------------------------------------ cr3


def _value_adjustment(company):
	"""An unsaved Asset Value Adjustment of +700.00 on a new asset."""
	from asset_enterprise.setup.test_fixtures import make_test_asset

	asset = make_test_asset(company, gross=30_000, submit=True)
	ava = frappe.get_doc({"doctype": "Asset Value Adjustment", "company": company, "asset": asset.name,
		"date": nowdate(), "transaction_type": "Upward Revaluation",
		"new_asset_value": flt(frappe.db.get_value("Asset", asset.name, "value_after_depreciation") or 0) + 700,
		"difference_account": frappe.db.get_value("Company", company, "default_expense_account")})
	ava.flags.ignore_mandatory = ava.flags.ignore_permissions = True
	return ava


def _maintenance(company):
	"""An unsaved Capitalized Maintenance merging a new asset into another."""
	from asset_enterprise.setup.test_fixtures import make_test_asset, pick_plain_account

	target = make_test_asset(company, gross=40_000, submit=True)
	source = make_test_asset(company, gross=10_000, submit=True)
	frappe.db.set_value("Asset Category Account", {"parent": target.asset_category, "company_name": company},
		"capitalization_clearing_account", pick_plain_account(company, "Liability"))
	cap = frappe.get_doc({"doctype": "Asset Capitalization", "company": company,
		"transaction_type": "Capitalized Maintenance", "transaction_sub_type": "Standard Maintenance",
		"target_asset": target.name, "posting_date": nowdate(), "set_posting_time": 1,
		"asset_items": [{"asset": source.name}]})
	cap.flags.ignore_permissions = True
	return cap


def _repair(company):
	"""An unsaved capitalized Asset Repair on a new asset, consuming one
	stock item."""
	from asset_enterprise.setup.test_fixtures import make_test_asset
	from asset_enterprise.setup.verify_tc import _stock_in, _stock_item, _warehouse

	r_asset = make_test_asset(company, gross=20_000, submit=True)
	item, warehouse = _stock_item("CR4-REPAIR-STOCK"), _warehouse(company)
	_stock_in(company, item, warehouse, 5, 100)
	rep = frappe.get_doc({"doctype": "Asset Repair", "asset": r_asset.name, "company": company,
		"failure_date": nowdate(), "completion_date": nowdate(), "repair_status": "Completed",
		"capitalize_repair_cost": 1, "cost_center": frappe.db.get_value("Company", company, "cost_center"),
		"stock_items": [{"item_code": item, "warehouse": warehouse, "consumed_quantity": 1,
			"valuation_rate": 100, "total_value": 100}]})
	rep.flags.ignore_permissions = True
	return rep


# an unsaved document of the doctype, as its user would make one
FRESH = {"Asset Value Adjustment": _value_adjustment, "Asset Capitalization": _maintenance,
	"Asset Repair": _repair}


def _submitted(doc):
	doc.insert()
	doc.submit()
	return doc


def _capitalization(company):
	cap = _submitted(_maintenance(company))
	journals = frappe.get_all("Journal Entry", filters={"user_remark": ("like", f"%{cap.name}%"), "docstatus": 1,
		"is_reversal": 0}, pluck="name")
	return cap, journals


def cr3():
	from frappe.client import insert

	from asset_enterprise.merge import refuse_standalone_reversal, standing_capitalization

	company = _company()
	cap, journals = _capitalization(company)
	journal = next((j for j in journals if standing_capitalization(j)), None)
	_check("cr3", "the capitalization posted a journal that stands for it", bool(journal), journals)
	if not journal:
		return
	expense = frappe.db.get_value("Company", company, "default_expense_account")
	liability = frappe.db.get_value("Account", {"company": company, "root_type": "Liability", "is_group": 0,
		"account_type": ("in", ("", None))}, "name")
	centre = frappe.db.get_value("Company", company, "cost_center")

	def body(**head):
		return {"doctype": "Journal Entry", "company": company, "posting_date": nowdate(), **head, "accounts": [
			{"account": expense, "debit_in_account_currency": 25, "cost_center": centre},
			{"account": liability, "credit_in_account_currency": 25, "cost_center": centre}]}

	pair = {"is_cancellation": 1, "cancellation_against": journal}
	plain = _refusal(lambda: refuse_standalone_reversal(frappe.get_doc(body())))
	carried = _refusal(lambda: refuse_standalone_reversal(frappe.get_doc(body(**pair))))
	_check("cr3", "a journal whose request carries the pair against the capitalization's journal reverses nothing: "
		"answered as the same journal without it", carried == plain, f"with {carried} / without {plain}")
	reversing = _refusal(lambda: refuse_standalone_reversal(frappe.get_doc(body(reversal_of=journal))))
	_check("cr3", "a journal reversing it by reversal_of is still refused", bool(reversing)
		and "Reverse" in reversing, reversing or "accepted")
	# through frappe.client.insert, submitted: this module's validate leaves the
	# journal with the pair alone; what the platform's own validate answers
	# for it is the platform's (printed, not judged here)
	import asset_enterprise.merge as merge

	seen = []
	own = merge.refuse_standalone_reversal

	def spy(doc, method=None):
		try:
			own(doc, method)
		except frappe.ValidationError:
			seen.append(doc.get("cancellation_against"))
			raise

	merge.refuse_standalone_reversal = spy
	try:
		outcome = {}
		for label, head in (("without", {}), ("with", pair)):
			said = _refusal(lambda head=head: insert({**body(**head), "docstatus": 1}))
			outcome[label] = "posted" if said is None else f"refused: {said[:120]}"
	finally:
		merge.refuse_standalone_reversal = own
	print(f"      journal through frappe.client.insert: {outcome}")
	_check("cr3", "through frappe.client.insert, submitted: this module refuses neither journal, with the pair or "
		"without", not seen and bool(standing_capitalization(journal)), seen)


# ------------------------------------------------------------------ cr4


def _originals(company):
	"""One submitted original per doctype: an AVA, a Capitalized Maintenance,
	a capitalized repair."""
	return tuple(_submitted(make(company)) for make in FRESH.values())


def _body(doc, **more):
	"""What a REST client sends for `doc`: every key, no name."""
	d = {**doc.as_dict(), **more}
	d.pop("name", None)
	return d


def _pair_rows(dt, original, counter):
	"""Every GL row the original and its reversal entry posted: under their
	own vouchers, the journals each raised (named in its remark, or its
	`journal_entry`) and those journals' mirrors."""
	from asset_enterprise.setup.test_fixtures import posting_voucher

	names = {original, counter, posting_voucher(dt, original), posting_voucher(dt, counter)}
	for name in (original, counter):
		names |= set(frappe.get_all("Journal Entry", filters={"user_remark": ("like", f"%{name}%")}, pluck="name"))
	names |= set(frappe.get_all("Journal Entry", filters={"reversal_of": ("in", sorted(names))}, pluck="name"))
	return frappe.get_all("GL Entry", filters={"voucher_no": ("in", sorted(names)), "is_cancelled": 0},
		fields=["account", "debit", "credit"])


def _net(rows):
	out = {}
	for r in rows:
		out[r.account] = flt(out.get(r.account, 0) + flt(r.debit) - flt(r.credit), 2)
	return {k: v for k, v in out.items() if v}


# what a reversal entry's body takes from another document, never its identity
_OWN = {"name", "owner", "creation", "modified", "modified_by", "docstatus", "idx", "doctype"}


def _planted(dt, original, forged, posted):
	"""A request sets the document's own "reversed by" link or Reversed On
	(`reverse` writes them by db_set on a submitted original): refused for
	every shape. The whole chain is run: a link planted on draft X, X
	submitted, then a draft F given the back-link, the pair and a figure of
	its own, saved and submitted through frappe.client, which F's submit
	took for X's reversal entry while the original's stamp could be
	planted; it now stops at the plant."""
	from frappe.client import insert, save, set_value, submit

	from asset_enterprise import reversal

	company, link = original.company, reversal.REVERSAL_LINKS[dt]
	back = original.reversal_of_field

	def fresh(**planted):
		return _body(FRESH[dt](company), **planted)

	def chain(x_body):
		f = insert(forged())["name"]  # a draft naming `original`: saved, refused only at its submit
		x = frappe.get_doc(dt, insert({**x_body, link: f})["name"])  # the plant
		x.submit()
		mirror = {k: v for k, v in x.build_reversal(nowdate()).as_dict().items()
			if v is not None and k not in _OWN and not k.startswith("__")}
		d = {**frappe.get_doc(dt, f).as_dict(), **mirror,
			"is_cancellation": 1, "cancellation_against": x.name, back: x.name}
		if dt == "Asset Value Adjustment":
			d["new_asset_value"] = flt(d.get("new_asset_value")) + 250  # a figure of its own
		save(d)
		submit(frappe.get_doc(dt, f).as_dict())

	def on_saved_draft(x_body):
		x = insert(x_body)["name"]
		set_value(dt, x, link, original.name)

	shapes = (
		(f"its own {link} in the request, inserted", lambda: fresh(**{link: original.name}), insert),
		("its own Reversed On in the request, inserted", lambda: fresh(reversed_on=nowdate()), insert),
		(f"its own {link} in the request, submitted in one call",
			lambda: {**fresh(**{link: original.name}), "docstatus": 1}, insert),
		(f"its own {link} on its saved draft (frappe.client.set_value)", fresh, on_saved_draft),
		(f"its own {link} naming a forged draft, then submitted, the draft given the back-link, the pair and a "
			"figure of its own, saved and submitted (frappe.client)", fresh, chain),
	)
	for label, make, fn in shapes:
		body = make()  # its assets and stock post here, outside the counted attempt
		said = _refusal(lambda fn=fn, body=body: fn(body), posted)
		_check("cr4", f"{dt} given {label} is refused: a document being saved or submitted is reversed by nobody",
			bool(said) and "only Reverse writes" in said, said or "accepted")


def cr4():
	from frappe.client import insert, submit
	from qcs_platform.core import reversal as pair

	from asset_enterprise import reversal
	from asset_enterprise.api import reverse_document

	company = _company()
	for original in _originals(company):
		dt, back = original.doctype, original.reversal_of_field
		_check("cr4", f"{dt}: carries the pair's fields and no return", frappe.get_meta(dt).has_field("cancellation_against")
			and not frappe.get_meta(dt).has_field("is_return"))
		made = original.build_reversal(nowdate())  # what Reverse would insert, before its stamp

		def forged(back_link=True, **head):
			d = {**made.as_dict(), "is_cancellation": 1, "cancellation_against": original.name, **head}
			d.pop("name", None)
			if not back_link:
				d[back] = None
			return d

		posted = []
		shapes = (
			("the pair alone, inserted", lambda: insert(forged(back_link=False))),
			("the pair and the back-link, submitted in one call", lambda: insert({**forged(), "docstatus": 1})),
			("the back-link alone, submitted in one call",
				lambda: insert({**forged(is_cancellation=0, cancellation_against=None), "docstatus": 1})),
			("one half of the pair and the back-link, inserted", lambda: insert(forged(cancellation_against=None))),
		)
		for label, fn in shapes:
			said = _refusal(fn, posted)
			# one half of the pair is the platform's guard's to refuse first, where it runs
			_check("cr4", f"{dt} carrying {label} is refused as no reversal entry, or no Cancellation",
				bool(said) and ("reversal entry" in said or "Cancellation" in said), said or "accepted")
		draft = None
		frappe.db.savepoint("cr4_draft")
		try:
			draft = insert(forged())
		except frappe.ValidationError as exc:
			frappe.local.message_log = []
			draft = str(exc)
		if isinstance(draft, dict):
			said = _refusal(lambda: submit(frappe.get_doc(dt, draft["name"]).as_dict()), posted)
			_check("cr4", f"{dt}: a saved draft carrying the pair and the back-link is refused at submit "
				"(frappe.client.submit)", bool(said) and "reversal entry" in said, said or "submitted")
		else:
			_check("cr4", f"{dt}: a draft carrying the pair and the back-link cannot be saved either", bool(draft), draft)
		frappe.db.rollback(save_point="cr4_draft")
		_planted(dt, original, forged, posted)
		_check("cr4", f"{dt}: no refused attempt posted a GL row, and the original still stands",
			not any(posted) and reversal.is_standing(dt, original.name), f"GL rows {posted}")

		counter = reverse_document(dt, original.name)
		c = frappe.get_doc(dt, counter)
		_check("cr4", f"{dt}: the reversal entry Reverse made is its original's mirror by the platform's test, "
			"the original still submitted", c.docstatus == 1 and pair.is_mirror(c) and pair.is_cancellation(c)
			and c.cancellation_against == original.name and frappe.db.get_value(dt, original.name, "docstatus") == 1,
			counter)
		rows = _pair_rows(dt, original.name, counter)
		_check("cr4", f"{dt}: ... and the pair nets to nothing", bool(rows) and not _net(rows), (len(rows), _net(rows)))
		stamped = frappe.get_doc(dt, original.name)
		said = _refusal(stamped.refuse_unmade_counter)
		_check("cr4", f"{dt}: the reversed original, validated again by server code, keeps its stamp",
			said is None and stamped.get(reversal.REVERSAL_LINKS[dt]) == counter, said or "")
		stamped.set(reversal.REVERSAL_LINKS[dt], original.name)
		said = _refusal(stamped.refuse_unmade_counter)
		_check("cr4", f"{dt}: ... and not another one", bool(said) and "only Reverse writes" in said, said or "accepted")


# ------------------------------------------------------------------ cr5


def cr5():
	"""The socket asked directly, as the platform asks it when a receipt's
	Cancellation is submitted."""
	from erpnext.controllers.sales_and_purchase_return import make_return_doc
	from frappe.custom.doctype.property_setter.property_setter import make_property_setter

	from asset_enterprise.platform_sockets import reverse_original_assets

	company = _company()
	pr = _asset_receipt(company, valued_row=False)
	standing = lambda: frappe.db.count("Asset", {"purchase_receipt": pr.name, "docstatus": 1})  # noqa: E731
	_check("cr5", "the receipt made its asset", standing() == 1, standing())
	asset_row = next(r for r in pr.items if frappe.db.get_value("Item", r.item_code, "is_fixed_asset"))

	def returned():
		ret = make_return_doc("Purchase Receipt", pr.name)
		return ret, next(r for r in ret.items if r.purchase_receipt_item == asset_row.name)

	after = []
	said = _refusal(lambda: reverse_original_assets(returned()[0], pr.name), seen=(standing, after))
	_check("cr5", "the whole row takes its asset", said is None and after == [0], f"{said} / standing {after}")

	def three_places_off():
		# a site whose receipt amounts carry three places
		make_property_setter("Purchase Receipt Item", "amount", "precision", "3", "Select",
			validate_fields_for_doctype=False)
		frappe.clear_cache(doctype="Purchase Receipt Item")
		ret, row = returned()
		row.amount = -(flt(asset_row.amount) + 0.004)
		reverse_original_assets(ret, pr.name)

	after = []
	frappe.db.savepoint("cr5_places")
	try:
		said = _refusal(three_places_off, seen=(standing, after))
	finally:
		# the property setter goes with the rollback; the meta it built must too
		frappe.db.rollback(save_point="cr5_places")
		frappe.clear_cache(doctype="Purchase Receipt Item")
	_check("cr5", "a row 0.004 off the original's amount, where the field carries three places, is refused, the "
		"asset standing", bool(said) and "whole row" in said and after == [1], f"{said} / standing {after}")

	def on_a_row_it_lacks():
		asset = frappe.db.get_value("Asset", {"purchase_receipt": pr.name, "docstatus": 1}, "name")
		frappe.db.set_value("Asset", asset, "purchase_receipt_item", "CR5-NO-SUCH-ROW", update_modified=False)
		ret, row = returned()
		row.purchase_receipt_item = "CR5-NO-SUCH-ROW"
		reverse_original_assets(ret, pr.name)

	after = []
	said = _refusal(on_a_row_it_lacks, seen=(standing, after))
	_check("cr5", "assets standing on a row the receipt does not have are refused by name, the asset standing",
		bool(said) and "does not have" in said and after == [1], f"{said} / standing {after}")


CASES = (("cr1", cr1), ("cr2", cr2), ("cr3", cr3), ("cr4", cr4), ("cr5", cr5))


def run(only=None):
	del RESULTS[:]
	wanted = {c.strip() for c in only.split(",")} if only else None
	switch = frappe.db.get_single_value("Asset Settings", "enable_enterprise_assets", cache=False)
	skipped = []
	for code, fn in CASES:
		if wanted and code not in wanted:
			continue
		frappe.db.savepoint("cr_case")
		try:
			frappe.db.set_single_value("Asset Settings", "enable_enterprise_assets", 1)
			if fn() is None and not any(r[0] == code for r in RESULTS):
				skipped.append(code)
		except Exception as exc:
			traceback.print_exc()
			_check(code, "ran", False, f"{type(exc).__name__}: {str(exc)[:200]}")
		finally:
			frappe.db.rollback(save_point="cr_case")
	frappe.db.set_single_value("Asset Settings", "enable_enterprise_assets", switch)
	failed = [r for r in RESULTS if not r[1]]
	print(f"\ncancellation readers: {len(RESULTS) - len(failed)}/{len(RESULTS)} passed"
		+ (f"; not run here: {', '.join(skipped)}" if skipped else ""))
	if failed:
		raise AssertionError(f"cancellation readers: {len(failed)} failing")
	return not failed

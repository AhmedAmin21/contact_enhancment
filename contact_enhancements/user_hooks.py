# Copyright (c) 2026, Omar Sabry and contributors
# For license information, please see license.txt

"""User doc_events for this app.

Fixes a regression this app's own Contact validation introduced,
independent of anything else in this plan: User.on_update()
(frappe/core/doctype/user/user.py) unconditionally enqueues
frappe.core.doctype.user.user.create_contact(user, ignore_mandatory=True)
as a background job on every User save. That function auto-creates or
updates a Contact matching the User's own email, appending
phone/mobile_no as Contact Numbers rows. ignore_mandatory only ever gates
Document._validate_mandatory() (confirmed by reading frappe/model/
document.py) - a completely different step from run_method("validate"),
where contact_hooks.normalize_and_validate_contact_phones lives and can
frappe.throw() on a phone number it can't parse. Any User whose phone/
mobile_no doesn't parse as a valid number has always silently failed this
background sync, since this app's phone validation shipped - unrelated
to any new work in this session, just never exercised end to end before.

Two things close the gap, together:

1. Here: validate_user_phone_before_contact_sync does *safe*, always-
   correct cleanup (whitespace/dash/paren stripping only, via
   contact_hooks.strip_phone_formatting_noise) on User.phone/mobile_no
   before the background job ever reads them - this alone rescues a
   number a human typed with stray formatting, but can't rescue a
   genuinely non-Egyptian number with no "+" prefix, since User has no
   country field to check against.
2. contact_hooks.normalize_and_validate_contact_phones itself (see its
   own docstring) drops an unparseable row instead of raising when it
   detects it's running inside a real background job
   (_running_in_background_job) - which is exactly this flow's own
   execution context, confirmed via frappe/utils/background_jobs.py: a
   User saved interactively enqueues without now=True, so create_contact
   genuinely runs through the async execute_job() wrapper that sets
   frappe.local.job, not the direct frappe.call(...) path tests and
   now=True use.

Together: a formatting-only issue gets fixed before it ever reaches
Contact; a genuinely unparseable number - the case neither this hook nor
a country guess could safely fix - gets dropped from the Contact instead
of blocking the whole background sync, logged for visibility instead of
silently vanishing into an Error Log entry no one ever links back to a
specific User.
"""

import frappe

from contact_enhancements.contact_hooks import strip_phone_formatting_noise
from contact_enhancements.utils import (
	backfill_name_from_primary_contact,
	ensure_contact_linked_to_parent,
)


def validate_user_phone_before_contact_sync(doc, method=None):
	"""User validate doc_event - cleans obvious formatting noise from
	phone/mobile_no before User.on_update() enqueues its own background
	Contact sync. Never raises - User is too foundational a doctype to
	hard-block over a phone-format quirk, and this is purely a best-effort
	improvement to the common case, not a validation step.

	Args:
		doc: the User document being validated.
		method: unused, present for the doc_events hook signature.
	"""
	if doc.phone:
		doc.phone = strip_phone_formatting_noise(doc.phone)
	if doc.mobile_no:
		doc.mobile_no = strip_phone_formatting_noise(doc.mobile_no)


def backfill_user_name_from_primary_contact(doc, method=None):
	"""User validate hook - fill first_name (relabeled "Full Name") from
	the primary Contact's full_name when it's still blank. See
	utils.backfill_name_from_primary_contact.

	Deliberately does NOT touch email: User.email is this document's own
	naming field, so writing it means renaming the User, which a
	background backfill has no business deciding (the same reasoning that
	keeps email out of _CONTACT_SYNC_TARGETS for User).

	Args:
		doc: the User being validated.
		method: unused, present for the doc_events hook signature.
	"""
	backfill_name_from_primary_contact(doc, "user_primary_contact", "first_name")


def preserve_user_full_name_from_employee_sync(doc, method=None):
	"""User before_save hook: undo ERPNext's Employee.update_user() space-split
	and carry over employee_primary_contact before sync_user_email_to_primary_contact
	and User.on_update() run.

	ERPNext's Employee.update_user() checks
	`if self.employee_name and not (user.first_name and user.last_name):`
	and splits self.employee_name on spaces into first_name, middle_name,
	and last_name. Because contact_enhancements stores the full name in
	first_name (relabeled "Full Name") and leaves last_name blank, that
	check always fires on every Employee save linked to a User.

	Only triggers when employee_hooks.prepare_employee_user_sync staged
	frappe.flags._ce_employee_user_sync for this exact User, so manual edits
	directly on the User form are never interfered with.

	Args:
		doc: the User document being saved.
		method: unused, present for the doc_events hook signature.
	"""
	ctx = frappe.flags.get("_ce_employee_user_sync")
	if not ctx or ctx.get("user_id") != doc.name:
		return

	frappe.flags.pop("_ce_employee_user_sync", None)

	prev = doc.get_doc_before_save()
	if prev and prev.get("first_name"):
		doc.first_name = prev.first_name
		doc.middle_name = prev.middle_name or ""
		doc.last_name = prev.last_name or ""
	elif ctx.get("employee_name"):
		doc.first_name = ctx["employee_name"]
		doc.middle_name = ""
		doc.last_name = ""

	doc.set_full_name()

	if ctx.get("employee_primary_contact") and not doc.get("user_primary_contact"):
		doc.user_primary_contact = ctx["employee_primary_contact"]


def sync_user_email_to_primary_contact(doc, method=None):
	"""User before_save hook: ensure doc.email is recorded on
	user_primary_contact before User.on_update() runs and enqueues
	frappe.core.doctype.user.user.create_contact().

	Why before_save (not on_update): User.on_update() calls
	frappe.enqueue("...create_contact", now=in_test or in_install,
	enqueue_after_commit=True). In tests/installs create_contact runs
	synchronously inside User.on_update() BEFORE doc_events["User"]["on_update"],
	so waiting until on_update would still let create_contact see a missing
	Contact Email row and insert a duplicate email-only Contact. Running in
	before_save covers both production (async) and tests (inline), as well as
	picking an existing Contact that had no email (or a different primary email).

	Appends as non-primary when the Contact already has a primary email so an
	existing Contact's primary email is never overwritten; get_contact_name()
	matches any Contact Email row regardless of is_primary.

	Args:
		doc: the User document being saved.
		method: unused, present for the doc_events hook signature.
	"""
	if doc.name in ("Administrator", "Guest"):
		return

	contact_name = doc.get("user_primary_contact")
	email = (doc.get("email") or "").strip()
	if not contact_name or not email:
		return

	# Indexed single-row check on child table parent column: steady-state
	# saves hit this fast path and never load or re-save the Contact.
	if frappe.db.exists(
		"Contact Email",
		{"parent": contact_name, "parenttype": "Contact", "email_id": email},
	):
		return

	contact = frappe.get_doc("Contact", contact_name)
	has_primary = any(row.is_primary for row in contact.email_ids)
	contact.append("email_ids", {"email_id": email, "is_primary": 0 if has_primary else 1})
	contact.save(ignore_permissions=bool(doc.flags.ignore_permissions))


def link_user_contact(doc, method=None):
	"""User on_update hook: Dynamic-Link user_primary_contact back to this
	User - the same fix every other doctype in this app applies (picking a
	Contact in a plain Link field never creates this link on its own), and
	the same "must show up in that Contact's own linking reference table"
	requirement every other doctype's own primary-contact field already
	satisfies. user_primary_contact itself is set by public/js/user.js's
	own onboarding dialog (setup/custom_fields.py).

	Also sets Contact.user to this User when it is still blank (e.g. when
	user.email was added as a secondary email on an existing Contact so
	Contact.set_user(), which only matches primary email_id, left it unset).
	Done here in on_update (not before_save) because on insert tabUser does
	not contain doc.name until after db_insert().

	Deliberately does NOT also seed an Address Dynamic-Link to this User
	the way an earlier version of this hook did (sync_user_address_from_
	contact_links, since removed): api.user_addresses.
	get_all_addresses_for_user already surfaces every address reachable
	via the shared Contact live, computed fresh on every render - seeding
	a permanent Dynamic-Link-to-User copy of one of them would have shown
	up mislabeled as "Linked directly" (this User's own genuine choice)
	and gone stale the moment the *source* (e.g. the Customer's own
	address) changed later, which is exactly the "not just one time"
	staleness this app's own live view exists to avoid.

	Args:
		doc: the User document that was just saved.
		method: unused, present for the doc_events hook signature.
	"""
	ensure_contact_linked_to_parent(doc, "user_primary_contact")

	contact_name = doc.get("user_primary_contact")
	if not contact_name or doc.name in ("Administrator", "Guest"):
		return

	if not frappe.db.get_value("Contact", contact_name, "user"):
		frappe.db.set_value("Contact", contact_name, "user", doc.name, update_modified=False)

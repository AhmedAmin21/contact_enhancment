# Copyright (c) 2026, Omar Sabry and contributors
# For license information, please see license.txt

"""Whitelisted Employee.create_user override for contact_enhancements.

Why this exists:
ERPNext's create_user() button on the Employee form splits emp.employee_name
on spaces into User.first_name, User.middle_name, and User.last_name, and
leaves User.user_primary_contact blank - causing both split names (against
contact_enhancements's relabeled "Full Name" convention) and duplicate
email-only Contact creation via Frappe's User.create_contact().

Note: Employee.update_user() itself is handled via install-order-independent
doc_events (employee_hooks.prepare_employee_user_sync +
user_hooks.preserve_user_full_name_from_employee_sync) rather than
override_doctype_class, because hrms also overrides Employee and may appear
after contact_enhancements in installed_apps.
"""

import frappe


@frappe.whitelist()
def create_user(employee, user=None, email=None):
	"""Override of erpnext.setup.doctype.employee.employee.create_user.

	Keeps emp.employee_name unsplit in User.first_name (relabeled "Full Name")
	and carries emp.employee_primary_contact onto User.user_primary_contact so
	User.before_save syncs the login email onto the existing Contact rather
	than letting Frappe's User.create_contact() create a duplicate.

	Args:
		employee: Employee document name.
		user: unused, kept for signature compatibility with ERPNext core.
		email: optional email overriding emp.prefered_email.

	Returns:
		The newly created User's name.
	"""
	emp = frappe.get_doc("Employee", employee)

	if email:
		emp.prefered_email = email

	user_doc = frappe.new_doc("User")
	user_doc.update(
		{
			"name": emp.employee_name,
			"email": emp.prefered_email,
			"enabled": 1,
			"first_name": emp.employee_name,
			"middle_name": "",
			"last_name": "",
			"gender": emp.gender,
			"birth_date": emp.date_of_birth,
			"phone": emp.cell_number,
			"bio": emp.bio,
			"user_primary_contact": emp.get("employee_primary_contact"),
		}
	)
	user_doc.insert()
	emp.user_id = user_doc.name
	emp.save()
	return user_doc.name

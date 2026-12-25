# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: MIT. See LICENSE

import frappe
from frappe.utils import cstr


def get_context(context):
	token = cstr(frappe.local.form_dict.token)

	if token:
		frappe.db.set_value("Integration Request", token, "status", "Cancelled")
		# A page render is a GET, which Frappe does not commit.
		frappe.db.commit()  # nosemgrep

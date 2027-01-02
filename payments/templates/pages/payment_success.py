# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: MIT. See LICENSE

import frappe
from frappe.model.document import get_controller
from frappe.utils import cstr

no_cache = True

no_cache = True


def get_context(context):
	doctype = cstr(frappe.local.form_dict.doctype)

	context.payment_message = ""
	if hasattr(get_controller(doctype), "get_payment_success_message"):
		doc = frappe.get_doc(doctype, cstr(frappe.local.form_dict.docname))
		context.payment_message = doc.get_payment_success_message()

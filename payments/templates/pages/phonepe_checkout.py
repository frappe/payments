# Copyright (c) 2024, Frappe Technologies Pvt. Ltd. and Contributors
# License: MIT. See LICENSE

import json

import frappe
from frappe import _
from frappe.utils import cint, flt

from payments.payment_gateways.doctype.phonepe_settings.phonepe_settings import initiate_payment
from payments.utils.utils import validate_integration_request

no_cache = 1


def get_context(context):
	context.no_cache = 1
	token = (
		frappe.form_dict.get("token")
		or frappe.form_dict.get("merchant_order_id")
		or frappe.form_dict.get("merchant_transaction_id")
	)

	try:
		if not token:
			frappe.throw(_("Missing payment token"))

		validate_integration_request(token)
		doc = frappe.get_doc("Integration Request", token)
		data = json.loads(doc.data or "{}")
		amount_paise = cint(round(flt(data.get("amount")) * 100))
		description = data.get("description") or data.get("title")
	except Exception:
		frappe.redirect_to_message(
			_("Invalid Token"),
			_("Seems token you are using is invalid!"),
			http_status_code=400,
			indicator_color="red",
		)
		frappe.local.flags.redirect_location = frappe.local.response.location
		raise frappe.Redirect

	try:
		merchant_order_id = data.get("order_id") or data.get("reference_docname") or doc.name
		payment_url = initiate_payment(
			merchant_order_id, amount_paise, description=description, integration_request=doc.name
		)
		context["payment_url"] = payment_url
		context["token"] = doc.name
		context["reference_doctype"] = data.get("reference_doctype") or ""
		context["reference_docname"] = data.get("reference_docname") or ""
	except Exception:
		frappe.log_error(frappe.get_traceback(), "PhonePe Checkout Initiation Error")
		frappe.redirect_to_message(
			_("Payment Error"),
			_("Unable to initiate PhonePe payment. Please try again or contact support."),
			http_status_code=500,
			indicator_color="red",
		)
		frappe.local.flags.redirect_location = frappe.local.response.location
		raise frappe.Redirect


@frappe.whitelist(allow_guest=True)
def make_payment(token, response=None):
	"""Verify PhonePe payment status after IFrame checkout completes."""
	data = {"token": token}

	result = frappe.get_doc("PhonePe Settings").create_request(data)
	frappe.db.commit()
	return result

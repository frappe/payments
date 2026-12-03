# Copyright (c) 2026, Frappe Technologies and contributors
# License: MIT. See LICENSE

import frappe
from frappe import _

from payments.payment_gateways.doctype.nano_settings.nano_settings import get_checkout_details
from payments.utils.utils import validate_integration_request

no_cache = 1


def get_context(context):
	context.no_cache = 1

	try:
		token = frappe.form_dict["token"]
		validate_integration_request(token)
		context.update(get_checkout_details(token))

	except Exception:
		frappe.redirect_to_message(
			_("Invalid Token"),
			_("Seems token you are using is invalid!"),
			http_status_code=400,
			indicator_color="red",
		)

		frappe.local.flags.redirect_location = frappe.local.response.location
		raise frappe.Redirect


# Guest checkout: buyers pay without a site account.
@frappe.whitelist(allow_guest=True)  # nosemgrep
def check_payment(token: str):
	result = frappe.get_doc("Nano Settings").check_payment(token)
	# Also reachable over GET, which Frappe does not commit, and the payment must be recorded.
	frappe.db.commit()  # nosemgrep
	return result

# Copyright (c) 2026, Frappe Technologies and contributors
# License: MIT. See LICENSE

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit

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


# Guest checkout: buyers pay without a site account. The page asks every 5 s,
# plus a "check now" button, so the limit leaves room above 12 calls a minute.
@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep
@rate_limit(limit=30, seconds=60)
def check_payment(token: str):
	return frappe.get_doc("Nano Settings").check_payment(token)

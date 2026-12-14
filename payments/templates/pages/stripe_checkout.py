# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and Contributors
# License: MIT. See LICENSE
import json

import frappe
from frappe import _
from frappe.utils import cint, fmt_money
from payments.utils import check_payment_status

from payments.payment_gateways.doctype.stripe_settings.stripe_settings import (
	get_gateway_controller,
)

no_cache = 1

expected_keys = (
	"amount",
	"title",
	"description",
	"reference_doctype",
	"reference_docname",
	"payer_name",
	"payer_email",
	"currency",
	"payment_gateway",
)


def get_context(context):
	context.no_cache = 1

	# all these keys exist in form_dict
	if not (set(expected_keys) - set(list(frappe.form_dict))):
		for key in expected_keys:
			context[key] = frappe.form_dict[key]

		# Check if payment already completed
		if check_payment_status(
			context.reference_doctype,
			context.reference_docname
		):
			frappe.redirect_to_message(
				_('Payment Completed'),
				_('This payment request has already been processed'),
				http_status_code=400
			)
			frappe.local.flags.redirect_location = frappe.local.response.location
			raise frappe.Redirect

		gateway_controller = get_gateway_controller(
			context.reference_doctype, context.reference_docname, context.payment_gateway
		)
		context.publishable_key = get_api_key(context.reference_docname, gateway_controller)
		context.image = get_header_image(context.reference_docname, gateway_controller)

		context["amount"] = fmt_money(amount=context["amount"], currency=context["currency"])

		if is_a_subscription(context.reference_doctype, context.reference_docname):
			if billing_cycle := get_billing_cycle(context.reference_doctype, context.reference_docname):
				context["amount"] += " " + billing_cycle

	else:
		frappe.redirect_to_message(
			_("Some information is missing"),
			_("Looks like someone sent you to an incomplete URL. Please ask them to look into it."),
		)
		frappe.local.flags.redirect_location = frappe.local.response.location
		raise frappe.Redirect


def get_api_key(doc, gateway_controller):
	publishable_key = frappe.db.get_value("Stripe Settings", gateway_controller, "publishable_key")
	if cint(frappe.form_dict.get("use_sandbox")):
		publishable_key = frappe.conf.sandbox_publishable_key

	return publishable_key


def get_header_image(doc, gateway_controller):
	return frappe.db.get_value("Stripe Settings", gateway_controller, "header_img")


# Guest checkout: buyers pay without a site account.
@frappe.whitelist(allow_guest=True)  # nosemgrep
def make_payment(
	stripe_token_id: str,
	data: str,
	reference_doctype: str | None = None,
	reference_docname: str | None = None,
	payment_gateway: str | None = None,
):
	data = json.loads(data)

	# Check if payment already completed Redundancy Safeguard
	if check_payment_status(reference_doctype, reference_docname):
		frappe.throw(_('This payment has already been completed'))

	data.update({"stripe_token_id": stripe_token_id})

	gateway_controller = get_gateway_controller(reference_doctype, reference_docname, payment_gateway)

	if is_a_subscription(reference_doctype, reference_docname):
		reference = frappe.get_doc(reference_doctype, reference_docname)
		data = reference.create_subscription("stripe", gateway_controller, data)
	else:
		data = frappe.get_doc("Stripe Settings", gateway_controller).create_request(data)

	# Also reachable over GET, which Frappe does not commit, and the payment must be recorded.
	frappe.db.commit()  # nosemgrep
	return data


def is_a_subscription(reference_doctype, reference_docname):
	if not frappe.get_meta(reference_doctype).has_field("is_a_subscription"):
		return False
	return frappe.db.get_value(reference_doctype, reference_docname, "is_a_subscription")


def get_billing_cycle(reference_doctype, reference_docname):
	# plans copied from a Subscription share one billing cycle
	plan = frappe.db.get_value(
		"Subscription Plan Detail",
		{"parenttype": reference_doctype, "parent": reference_docname, "parentfield": "subscription_plans"},
		"plan",
	)
	if not plan:
		return

	interval, count = frappe.db.get_value(
		"Subscription Plan", plan, ["billing_interval", "billing_interval_count"]
	)
	if count == 1:
		return _("per {0}").format(_(interval))
	return _("per {0}-{1} period").format(count, _(interval))

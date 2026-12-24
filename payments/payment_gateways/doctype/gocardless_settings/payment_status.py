# Copyright (c) 2026, Frappe Technologies and contributors
# For license information, please see license.txt

"""Keep Payment Requests in step with their GoCardless payments.

A direct debit is confirmed days after it is created, and it can still fail or be
charged back after that. Events can arrive twice or out of order, so an event is only
a hint to look: the status applied is always the one GoCardless reports right now.
"""

import frappe
from frappe import _
from frappe.utils import add_days, nowdate
from gocardless_pro.errors import InvalidApiUsageError

from payments.payment_gateways.doctype.gocardless_settings.gocardless_settings import (
	get_gateway_controller,
	to_minor_units,
)

REQUEST_STATUS = {
	"pending_customer_approval": "Authorized",
	"pending_submission": "Authorized",
	"submitted": "Authorized",
	"confirmed": "Completed",
	"paid_out": "Completed",
	"cancelled": "Cancelled",
	"customer_approval_denied": "Cancelled",
	"charged_back": "Cancelled",
	"failed": "Failed",
}

# Long enough for a debit to be confirmed after its charge date, bank holidays included
SYNC_WINDOW_DAYS = 14


def sync_recent_payments():
	"""Catch up on payments whose webhook events were missed, or never set up."""
	params = {"charge_date[gte]": add_days(nowdate(), -SYNC_WINDOW_DAYS), "limit": 500}

	for gateway_controller in frappe.get_all("GoCardless Settings", pluck="name"):
		try:
			for payment in get_client(gateway_controller).payments.all(params=params):
				if is_out_of_sync(payment, gateway_controller):
					frappe.enqueue(
						"payments.payment_gateways.doctype.gocardless_settings.payment_status.sync_payment",
						queue="long",
						payment_id=payment.id,
						gateway_controller=gateway_controller,
					)
		except Exception:
			frappe.log_error(f"GoCardless payments could not be read for {gateway_controller}")


def is_out_of_sync(payment, gateway_controller):
	if request := get_integration_request({"request_id": payment.id}, ["output"]):
		return request.output != payment.status

	return bool(find_payment_request(payment, gateway_controller))


def sync_payment(payment_id: str, gateway_controller: str | None = None):
	"""Apply the current status of a GoCardless payment to its Payment Request."""
	# The webhook comes in as Guest, who can neither book a payment nor comment on it
	frappe.set_user("Administrator")  # nosemgrep: frappe-setuser

	for controller in [gateway_controller] if gateway_controller else get_possible_controllers(payment_id):
		client = get_client(controller)
		try:
			payment = client.payments.get(payment_id)
		except InvalidApiUsageError as error:
			if error.code != 404:
				raise
			# not a payment of this GoCardless account
			continue

		if payment_request := find_payment_request(payment, controller):
			apply_status(client, payment, payment_request)
		return

	frappe.log_error(f"GoCardless payment {payment_id} could not be found")


def get_possible_controllers(payment_id):
	if request := get_integration_request({"request_id": payment_id}, ["reference_docname"]):
		return [get_gateway_controller(request.reference_docname)]

	return frappe.get_all("GoCardless Settings", pluck="name")


def get_client(gateway_controller):
	return frappe.get_doc("GoCardless Settings", gateway_controller).initialize_client()


def get_integration_request(filters, fields):
	return frappe.db.get_value(
		"Integration Request",
		{"integration_request_service": "GoCardless", "reference_doctype": "Payment Request", **filters},
		fields,
		order_by="creation desc",
		as_dict=True,
	)


def find_payment_request(payment, gateway_controller):
	if request := get_integration_request({"request_id": payment.id}, ["reference_docname"]):
		return request.reference_docname

	# Integration Requests are cleared as logs, and older ones do not have the payment id. The
	# metadata names the Payment Request, but another site on the same account can use that name too.
	metadata = payment.metadata or {}
	name = metadata.get("reference_document")
	if not name or metadata.get("reference_doctype") != "Payment Request":
		return

	details = frappe.db.get_value("Payment Request", name, ["grand_total", "currency"], as_dict=True)
	if (
		details
		and details.currency == payment.currency
		and to_minor_units(details.grand_total) == payment.amount
		and get_gateway_controller(name) == gateway_controller
		and not get_integration_request({"reference_docname": name, "request_id": ("is", "set")}, ["name"])
	):
		return name


def apply_status(client, payment, payment_request):
	# Events for one payment can be handled at the same time, the lock makes them take turns
	doc = frappe.get_doc("Payment Request", payment_request, for_update=True)
	request = lock_integration_request(payment, payment_request)
	new_status = REQUEST_STATUS.get(payment.status)

	if not new_status or request.output == payment.status:
		return

	if new_status == "Authorized" and request.status == "Completed":
		# read before another job confirmed the payment
		return

	is_paid = doc.status == "Paid"

	if new_status == "Completed":
		if doc.docstatus.is_cancelled():
			report_problem(
				doc, payment, _("This Payment Request is cancelled, so no Payment Entry was made for it.")
			)
		elif not is_paid and request.status != "Completed":
			# "Completed" was booked before. If that entry was cancelled since, leave it so.
			doc.run_method("on_payment_authorized", "Completed")

	elif new_status in ("Cancelled", "Failed"):
		if payment.status == "failed" and not is_paid and will_be_retried(client, payment):
			return

		if is_paid:
			# Reversing a submitted entry is for the accountant to decide
			report_problem(
				doc, payment, _("This Payment Request is already paid, please review its Payment Entry.")
			)
		else:
			doc.add_comment("Comment", get_status_message(payment))

	request.db_set(
		{
			"status": new_status,
			"output": payment.status,
			"error": payment.status if new_status in ("Cancelled", "Failed") else None,
		}
	)


def lock_integration_request(payment, payment_request):
	request = get_integration_request({"request_id": payment.id}, ["name"]) or get_integration_request(
		{"reference_docname": payment_request, "request_id": ("is", "not set")}, ["name"]
	)

	if request:
		request = frappe.get_doc("Integration Request", request.name, for_update=True)
		if not request.request_id:
			request.db_set("request_id", payment.id)
		return request

	return frappe.get_doc(
		{
			"doctype": "Integration Request",
			"integration_request_service": "GoCardless",
			"reference_doctype": "Payment Request",
			"reference_docname": payment_request,
			"request_id": payment.id,
			"status": "Queued",
		}
	).insert(ignore_permissions=True)


def will_be_retried(client, payment):
	"""GoCardless can present a failed debit again by itself, and says so on the event only."""
	events = client.events.list(params={"payment": payment.id, "action": "failed", "limit": 1}).records
	return bool(events and events[0].details.will_attempt_retry)


def get_status_message(payment):
	return _("The status of GoCardless payment {0} is now {1}.").format(payment.id, payment.status)


def report_problem(doc, payment, problem):
	message = f"{get_status_message(payment)} {problem}"
	frappe.log_error(
		"GoCardless payment needs a review",
		message,
		reference_doctype=doc.doctype,
		reference_name=doc.name,
	)
	doc.add_comment("Comment", message)

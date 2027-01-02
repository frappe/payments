# Copyright (c) 2018, Frappe Technologies and Contributors
# See license.txt

import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_customer
from erpnext.accounts.doctype.payment_request.payment_request import cancel_old_payment_requests
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from frappe.utils import set_request
from gocardless_pro.errors import InvalidApiUsageError

from payments.payment_gateways.doctype.gocardless_settings import clear_cache, webhooks
from payments.payment_gateways.doctype.gocardless_settings.payment_status import (
	sync_payment,
	sync_recent_payments,
)
from payments.templates.pages.gocardless_confirmation import confirm_payment
from payments.tests.utils import PaymentsTestSuite

WEBHOOK_SECRET = "gocardless-test-secret"
PAYMENT_ID = "PM_TEST"


class TestGoCardlessSettings(PaymentsTestSuite):
	def setUp(self):
		self.gocardless_payments = {}
		self.client = MagicMock()
		self.client.payments.create.side_effect = self.create_payment
		self.client.payments.get.side_effect = self.get_payment
		self.client.payments.all.side_effect = lambda params: list(self.gocardless_payments.values())
		self.client.mandates.get.return_value = SimpleNamespace(
			status="active", next_possible_charge_date=frappe.utils.nowdate()
		)
		self.set_will_attempt_retry(False)
		self.enterContext(
			patch(
				"payments.payment_gateways.doctype.gocardless_settings.gocardless_settings.gocardless_pro.Client",
				return_value=self.client,
			)
		)
		# creating an Integration Request log commits, and tearDown can only roll back what is not
		self.enterContext(patch.object(frappe.db, "commit"))
		self.enterContext(patch.object(frappe, "enqueue", side_effect=self.run_job))

		clear_cache()
		self.addCleanup(clear_cache)
		self.addCleanup(frappe.set_user, "Administrator")

		self.settings = frappe.get_doc(
			{
				"doctype": "GoCardless Settings",
				"gateway_name": "_Test",
				"access_token": "token",
				"webhooks_secret": WEBHOOK_SECRET,
				"use_sandbox": 1,
			}
		).insert()
		add_payment_account("GoCardless-_Test", "Wind Power LLC", "Cash - WP")
		self.customer = create_customer("_Test GoCardless Customer", "USD")
		frappe.get_doc(
			{
				"doctype": "GoCardless Mandate",
				"mandate": "MD_TEST",
				"customer": self.customer,
				"gocardless_customer": "CU_TEST",
			}
		).insert()

	def create_payment(self, params, headers):
		payment = SimpleNamespace(
			id=PAYMENT_ID,
			status="pending_submission",
			amount=params["amount"],
			currency=params["currency"],
			metadata=params["metadata"],
		)
		self.gocardless_payments[payment.id] = payment
		return payment

	def get_payment(self, payment_id):
		if payment_id not in self.gocardless_payments:
			raise InvalidApiUsageError({"message": "Resource not found", "code": 404, "errors": []})
		return self.gocardless_payments[payment_id]

	def run_job(self, method, queue=None, enqueue_after_commit=False, **kwargs):
		if method.endswith(".sync_payment"):
			user = frappe.session.user
			sync_payment(**kwargs)
			frappe.set_user(user)

	def set_will_attempt_retry(self, will_attempt_retry):
		event = SimpleNamespace(details=SimpleNamespace(will_attempt_retry=will_attempt_retry))
		self.client.events.list.return_value = SimpleNamespace(records=[event])

	def request_payment(self, rate=100):
		"""Submit a Payment Request, which debits the mandate the customer already has."""
		invoice = create_sales_invoice(
			company="Wind Power LLC",
			customer=self.customer,
			currency="USD",
			debit_to="Debtors - WP",
			income_account="Sales - WP",
			expense_account="Cost of Goods Sold - WP",
			cost_center="Main - WP",
			parent_cost_center="Main - WP",
			warehouse="Stores - WP",
			rate=rate,
		)
		request = frappe.get_doc(
			{
				"doctype": "Payment Request",
				"payment_request_type": "Inward",
				"company": invoice.company,
				"party_type": "Customer",
				"party": invoice.customer,
				"reference_doctype": invoice.doctype,
				"reference_name": invoice.name,
				"currency": invoice.currency,
				"party_account_currency": "USD",
				"grand_total": invoice.grand_total,
				"payment_gateway": "GoCardless-_Test",
				"payment_account": "Cash - WP",
				"payment_channel": "Email",
				"email_to": "customer@example.com",
				"subject": "Payment Request",
				"mute_email": 1,
			}
		)
		request.insert()
		request.submit()
		return request

	def send_webhook(self, *events, secret=WEBHOOK_SECRET):
		"""Deliver events the way GoCardless does: signed, and not logged in."""
		body = json.dumps(
			{
				"events": [
					{"resource_type": "payments", "action": action, "links": {"payment": payment_id}}
					for payment_id, action in events
				]
			}
		)
		signature = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
		set_request(method="POST", data=body, headers={"Webhook-Signature": signature})

		with self.set_user("Guest"):
			return webhooks()

	def change_status(self, status, action=None):
		self.gocardless_payments[PAYMENT_ID].status = status
		self.send_webhook((PAYMENT_ID, action or status))

	def get_status(self, request):
		return (
			frappe.db.get_value("Payment Request", request.name, "status"),
			self.get_integration_request(request).status,
		)

	def get_integration_request(self, request):
		return frappe.get_last_doc("Integration Request", {"reference_docname": request.name})

	def count_payment_entries(self, request):
		return frappe.db.count("Payment Entry", {"reference_no": request.name, "docstatus": 1})

	def count_comments(self, request):
		return frappe.db.count(
			"Comment",
			{"reference_name": request.name, "comment_type": "Comment", "content": ("like", "%PM_%")},
		)

	def test_scheduled_debit_is_not_booked(self):
		request = self.request_payment()

		self.assertEqual(self.get_status(request), ("Requested", "Authorized"))
		self.assertEqual(self.get_integration_request(request).request_id, PAYMENT_ID)
		self.assertEqual(self.count_payment_entries(request), 0)

		self.change_status("submitted")
		self.assertEqual(self.get_status(request), ("Requested", "Authorized"))

	def test_first_debit_of_a_new_mandate_is_not_booked(self):
		frappe.db.delete("GoCardless Mandate", {"mandate": "MD_TEST"})
		request = self.request_payment()
		self.assertIn("gocardless_checkout", request.payment_url)
		self.client.payments.create.assert_not_called()

		self.client.redirect_flows.complete.return_value = SimpleNamespace(
			confirmation_url="https://pay.gocardless.com/done",
			links=SimpleNamespace(mandate="MD_NEW", customer="CU_NEW"),
		)
		set_request(method="POST")
		frappe.local.request_ip = "127.0.0.1"  # the page is rate limited by address
		with self.set_user("Guest"):
			result = confirm_payment("RE_TEST", "Payment Request", request.name)

		self.assertEqual(result, {"redirect_to": "https://pay.gocardless.com/done"})
		self.assertEqual(self.get_status(request), ("Requested", "Authorized"))
		self.assertEqual(self.count_payment_entries(request), 0)

		self.change_status("confirmed")
		self.assertEqual(self.get_status(request), ("Paid", "Completed"))
		self.assertEqual(self.count_payment_entries(request), 1)

	def test_confirmed_payment_is_booked_once(self):
		request = self.request_payment()

		self.change_status("confirmed")
		self.assertEqual(self.get_status(request), ("Paid", "Completed"))

		self.change_status("confirmed")
		self.change_status("paid_out")
		self.assertEqual(self.get_status(request), ("Paid", "Completed"))
		self.assertEqual(self.count_payment_entries(request), 1)
		self.assertEqual(
			frappe.db.get_value("Sales Invoice", request.reference_name, "outstanding_amount"), 0
		)

	def test_late_event_does_not_undo_a_confirmed_payment(self):
		request = self.request_payment()
		self.change_status("confirmed", action="confirmed")
		self.change_status("confirmed", action="submitted")

		# a job that read the payment before it was confirmed, and got its turn after
		self.change_status("submitted")

		self.assertEqual(self.get_status(request), ("Paid", "Completed"))

	def test_failed_payment_is_not_booked(self):
		request = self.request_payment()

		self.change_status("failed")
		self.change_status("failed")

		self.assertEqual(self.get_status(request), ("Requested", "Failed"))
		self.assertEqual(self.count_payment_entries(request), 0)
		self.assertEqual(self.count_comments(request), 1)

	def test_failed_payment_that_is_retried_can_still_be_booked(self):
		request = self.request_payment()

		self.set_will_attempt_retry(True)
		self.change_status("failed")
		self.assertEqual(self.get_status(request), ("Requested", "Authorized"))

		self.change_status("pending_submission", action="resubmission_requested")
		self.change_status("confirmed")
		self.assertEqual(self.get_status(request), ("Paid", "Completed"))

	def test_charge_back_is_reported_and_leaves_the_payment_entry(self):
		request = self.request_payment()
		self.change_status("confirmed")

		self.change_status("charged_back")
		self.change_status("charged_back", action="chargeback_settled")

		self.assertEqual(self.get_status(request), ("Paid", "Cancelled"))
		self.assertEqual(self.count_payment_entries(request), 1)
		self.assertEqual(self.count_comments(request), 1)

		# a charge back can be cancelled as well
		self.change_status("confirmed", action="chargeback_cancelled")
		self.assertEqual(self.get_status(request), ("Paid", "Completed"))
		self.assertEqual(self.count_payment_entries(request), 1)

	def test_cancelled_payment_entry_is_not_made_again(self):
		request = self.request_payment()
		self.change_status("confirmed")
		entry = frappe.get_last_doc("Payment Entry", {"reference_no": request.name})
		entry.cancel()

		self.change_status("paid_out")

		self.assertEqual(self.count_payment_entries(request), 0)

	def test_payment_of_a_cancelled_request_is_reported(self):
		request = self.request_payment()
		request.reload()
		request.cancel()

		self.change_status("confirmed")
		self.change_status("confirmed")

		self.assertEqual(self.get_status(request), ("Cancelled", "Completed"))
		self.assertEqual(self.count_payment_entries(request), 0)
		self.assertEqual(self.count_comments(request), 1)

	def test_failed_payment_that_was_booked_too_early_is_reported(self):
		# requests from before the payment id was kept were paid as soon as the debit was created
		request = self.request_payment()
		self.get_integration_request(request).db_set("request_id", None)
		request.reload()
		request.run_method("on_payment_authorized", "Completed")

		self.change_status("failed")

		self.assertEqual(self.get_status(request), ("Paid", "Failed"))
		self.assertEqual(self.get_integration_request(request).request_id, PAYMENT_ID)
		self.assertEqual(self.count_payment_entries(request), 1)
		self.assertEqual(self.count_comments(request), 1)

	def test_scheduled_debit_blocks_a_second_one(self):
		request = self.request_payment()

		self.assertRaises(
			frappe.ValidationError, cancel_old_payment_requests, "Sales Invoice", request.reference_name
		)

		# the customer opens the payment link again
		result = self.settings.create_payment_request(
			{
				"mandate": "MD_OTHER",
				"redirect_to": "https://pay.gocardless.com/done",
				"reference_doctype": "Payment Request",
				"reference_docname": request.name,
			}
		)
		self.assertEqual(result, {"redirect_to": "https://pay.gocardless.com/done", "status": "Authorized"})
		self.client.payments.create.assert_called_once()

	def test_unknown_payment_does_not_stop_the_other_events(self):
		request = self.request_payment()
		self.gocardless_payments[PAYMENT_ID].status = "confirmed"

		self.send_webhook(("PM_UNKNOWN", "confirmed"), (PAYMENT_ID, "confirmed"))

		self.assertEqual(self.get_status(request), ("Paid", "Completed"))

	def test_webhook_with_a_bad_signature_is_refused(self):
		request = self.request_payment()
		self.gocardless_payments[PAYMENT_ID].status = "confirmed"

		self.assertRaises(
			frappe.AuthenticationError, self.send_webhook, (PAYMENT_ID, "confirmed"), secret="other"
		)
		self.assertEqual(self.get_status(request), ("Requested", "Authorized"))

	def test_payment_is_found_after_its_integration_request_is_cleared(self):
		request = self.request_payment()
		frappe.db.delete("Integration Request", {"reference_docname": request.name})

		self.change_status("confirmed")

		self.assertEqual(self.get_status(request), ("Paid", "Completed"))

	def test_payment_of_another_site_is_not_booked(self):
		request = self.request_payment()
		payment = self.gocardless_payments[PAYMENT_ID]

		# same account and same Payment Request name, but not the payment made for it
		self.gocardless_payments["PM_OTHER"] = SimpleNamespace(
			**{**vars(payment), "id": "PM_OTHER", "status": "confirmed"}
		)
		self.send_webhook(("PM_OTHER", "confirmed"))
		self.assertEqual(self.get_status(request), ("Requested", "Authorized"))

		frappe.db.delete("Integration Request", {"reference_docname": request.name})
		self.gocardless_payments["PM_OTHER"].amount += 1
		self.send_webhook(("PM_OTHER", "confirmed"))
		self.assertEqual(frappe.db.get_value("Payment Request", request.name, "status"), "Requested")

	def test_daily_job_books_payments_without_a_webhook(self):
		request = self.request_payment()

		sync_recent_payments()
		self.client.payments.get.assert_not_called()

		self.gocardless_payments[PAYMENT_ID].status = "confirmed"
		sync_recent_payments()
		self.assertEqual(self.get_status(request), ("Paid", "Completed"))

	def test_amount_is_sent_in_minor_units(self):
		# 1.15 * 100 is 114.99999999999999
		self.request_payment(rate=1.15)

		params = self.client.payments.create.call_args.kwargs["params"]
		self.assertEqual(params["amount"], 115)


def add_payment_account(payment_gateway, company, account):
	gateway = frappe.get_doc("Payment Gateway", payment_gateway)
	gateway.append(
		"payment_gateway_account", {"company": company, "payment_account": account, "is_default": 1}
	)
	gateway.save()

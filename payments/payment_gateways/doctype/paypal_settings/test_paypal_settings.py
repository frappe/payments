# Copyright (c) 2026, Frappe Technologies and Contributors
# See license.txt

from unittest.mock import MagicMock, patch

import frappe
import requests
from frappe.tests import UnitTestCase

from payments.payment_gateways.doctype.paypal_settings.paypal_settings import (
	PayPalSettings,
	confirm_payment,
	create_recurring_profile,
	get_express_checkout_details,
	make_nvp_request,
	manage_recurring_payment_profile_status,
	validate_ipn_request,
)

NVP_URL = "https://api-3t.sandbox.paypal.com/nvp"
MODULE = "payments.payment_gateways.doctype.paypal_settings.paypal_settings"
FORM_ENCODED = "application/x-www-form-urlencoded"


def mock_paypal_reply(body, content_type=FORM_ENCODED):
	"""Stub the HTTP call only, so that frappe's own response parsing still runs."""
	response = requests.Response()
	response.status_code = 200
	response.headers["content-type"] = content_type
	response._content = body.encode()

	return patch.object(requests.Session, "request", return_value=response)


class TestPayPalSettings(UnitTestCase):
	def setUp(self):
		super().setUp()
		self.enterContext(patch.object(frappe.local, "response", frappe._dict()))

		self.settings = PayPalSettings.__new__(PayPalSettings)
		self.settings.paypal_sandbox = 1
		self.enterContext(
			patch.object(PayPalSettings, "get_paypal_params_and_url", side_effect=lambda: ({}, NVP_URL))
		)
		self.log_error = self.enterContext(patch("frappe.log_error"))
		self.web_page = self.enterContext(patch("frappe.respond_as_web_page"))
		self.create_request_log = self.enterContext(patch(f"{MODULE}.create_request_log"))
		self.update_status = self.enterContext(patch(f"{MODULE}.update_integration_request_status"))
		self.already_completed = self.enterContext(
			patch(f"{MODULE}.is_already_completed", return_value=False)
		)
		self.integration_request = MagicMock(data="{}", status="Authorized", error=None)
		self.integration_request.get_paypal_params_and_url.return_value = ({}, NVP_URL)
		self.enterContext(patch.object(frappe.db, "exists", return_value=True))
		self.rollback = self.enterContext(patch.object(frappe.db, "rollback"))
		self.enterContext(
			patch(
				f"{MODULE}.get_paypal_and_transaction_details",
				side_effect=lambda token: (
					{
						"payerid": "PAYER1",
						"amount": 21.92,
						"currency": "USD",
						"subscription_details": {
							"billing_period": "Month",
							"billing_frequency": 1,
							"start_date": "2026-01-01",
						},
					},
					{},
					NVP_URL,
				),
			)
		)

	def test_nvp_reply_is_parsed_for_every_content_type(self):
		for content_type in (
			"text/plain; charset=utf-8",
			FORM_ENCODED,
			"application/x-www-form-urlencoded;charset=utf-8",
		):
			with (
				self.subTest(content_type=content_type),
				mock_paypal_reply("ACK=Success&TOKEN=EC%2d123", content_type),
			):
				self.assertEqual(
					make_nvp_request(NVP_URL, data={}), {"ACK": ["Success"], "TOKEN": ["EC-123"]}
				)

	def test_reply_without_ack_is_rejected(self):
		for body in ("", "<html>Service Unavailable</html>"):
			with self.subTest(body=body), mock_paypal_reply(body, "text/html"):
				self.assertRaises(frappe.ValidationError, make_nvp_request, NVP_URL, data={})

	def test_payment_url_is_generated_from_form_encoded_reply(self):
		with mock_paypal_reply("TOKEN=EC%2d123&CORRELATIONID=abc&ACK=Success"):
			payment_url = self.settings.get_payment_url(amount=21.92, currency="USD")

		self.assertEqual(
			payment_url, "https://www.sandbox.paypal.com/cgi-bin/webscr?cmd=_express-checkout&token=EC-123"
		)
		self.assertEqual(self.create_request_log.call_args.kwargs["name"], "EC-123")

	def test_payment_url_needs_success_and_token(self):
		for body in ("ACK=Failure&TOKEN=EC%2d123", "ACK=Success", "ACK=Success&TOKEN="):
			with self.subTest(body=body), mock_paypal_reply(body):
				self.assertRaises(
					frappe.ValidationError, self.settings.get_payment_url, amount=21.92, currency="USD"
				)

	def test_credentials_are_accepted_only_on_success(self):
		for ack in ("Success", "SuccessWithWarning"):
			with self.subTest(ack=ack), mock_paypal_reply(f"ACK={ack}"):
				self.settings.validate_paypal_credentails()

		for ack in ("Failure", "FailureWithWarning", ""):
			with self.subTest(ack=ack), mock_paypal_reply(f"ACK={ack}"):
				self.assertRaises(frappe.ValidationError, self.settings.validate_paypal_credentails)

	def test_checkout_details_authorize_the_request(self):
		self.get_checkout_details("ACK=Success&PAYERID=PAYER1&EMAIL=buyer%40example.com")

		self.assertEqual(
			self.update_status.call_args.args,
			("EC-123", {"payerid": "PAYER1", "payer_email": "buyer@example.com"}, "Authorized"),
		)
		self.assertIn("confirm_payment?token=EC-123", frappe.local.response["location"])

	def test_checkout_details_without_payer_are_not_authorized(self):
		for body in ("ACK=Failure&PAYERID=PAYER1", "ACK=Success", "ACK=Success&PAYERID="):
			with self.subTest(body=body):
				self.web_page.reset_mock()
				self.get_checkout_details(body)

				self.update_status.assert_not_called()
				self.web_page.assert_called_once()
				self.assertNotIn("location", frappe.local.response)

	def test_confirmed_payment_is_recorded(self):
		for ack in ("Success", "SuccessWithWarning"):
			body = f"ACK={ack}&PAYMENTINFO_0_TRANSACTIONID=TXN1&CORRELATIONID=abc"
			with self.subTest(ack=ack), mock_paypal_reply(body):
				self.update_status.reset_mock()
				confirm_payment("EC-123")

				self.update_status.assert_called_once_with(
					"EC-123", {"transaction_id": "TXN1", "correlation_id": "abc"}, "Completed"
				)
				self.assertIn("payment-success", frappe.local.response["location"])

	def test_subscription_profile_is_recorded(self):
		for ack in ("Success", "SuccessWithWarning"):
			with self.subTest(ack=ack), mock_paypal_reply(f"ACK={ack}&PROFILEID=I%2d1"):
				self.update_status.reset_mock()
				create_recurring_profile("EC-123", "PAYER1")

				self.update_status.assert_called_once_with("EC-123", {"profile_id": "I-1"}, "Completed")
				self.assertIn("payment-success", frappe.local.response["location"])

	def test_refresh_does_not_charge_or_book_again(self):
		self.already_completed.return_value = True

		for method, args in ((confirm_payment, ()), (create_recurring_profile, ("PAYER1",))):
			with self.subTest(method=method.__name__), mock_paypal_reply("ACK=Success") as request:
				frappe.local.response.clear()
				method("EC-123", *args)

				request.assert_not_called()
				self.update_status.assert_not_called()
				self.assertIn("payment-success", frappe.local.response["location"])

	def test_rejected_payment_redirects_to_failure(self):
		for method, args in ((confirm_payment, ()), (create_recurring_profile, ("PAYER1",))):
			with self.subTest(method=method.__name__), mock_paypal_reply("ACK=Failure"):
				frappe.local.response.clear()
				method("EC-123", *args)

				self.update_status.assert_not_called()
				self.assertIn("payment-failed", frappe.local.response["location"])

	def test_unconfirmed_payment_does_not_invite_a_second_payment(self):
		no_id = mock_paypal_reply("ACK=Success&CORRELATIONID=abc")
		unreadable = mock_paypal_reply("<html></html>", "text/html")
		timeout = patch.object(requests.Session, "request", side_effect=requests.Timeout)

		for method, args in ((confirm_payment, ()), (create_recurring_profile, ("PAYER1",))):
			for reply, reference, data in (
				(no_id, "abc", {"correlation_id": "abc"}),
				(unreadable, "EC-123", {}),
				(timeout, "EC-123", {}),
			):
				with self.subTest(method=method.__name__, reference=reference, reply=reply), reply:
					for mock in (self.log_error, self.web_page, self.update_status, self.rollback):
						mock.reset_mock()
					self.integration_request.error = None

					with self.mock_documents(self.integration_request):
						method("EC-123", *args)

					self.assertNotIn("location", frappe.local.response)
					self.assertIn("do not pay again", self.web_page.call_args.args[1])
					self.assertIn(reference, self.web_page.call_args.args[1])
					self.assertTrue(self.log_error.call_args.kwargs["defer_insert"])

					self.rollback.assert_called_once()
					self.assertIn(reference, self.integration_request.error)
					self.update_status.assert_called_once_with(
						"EC-123", data, "Authorized", doc=self.integration_request
					)

	def test_token_is_escaped_on_the_unconfirmed_page(self):
		with (
			patch.object(frappe.db, "exists", return_value=False),
			patch(f"{MODULE}.get_paypal_and_transaction_details", side_effect=frappe.DoesNotExistError),
		):
			confirm_payment("<script>")

		self.assertNotIn("<script>", self.web_page.call_args.args[1])
		self.update_status.assert_not_called()

	def test_only_inactive_profile_error_is_ignored_on_cancel(self):
		with mock_paypal_reply("ACK=Failure&L_ERRORCODE0=11556"):
			manage_recurring_payment_profile_status("I-1", "Cancel", {}, NVP_URL)

		for body in ("ACK=Failure&L_ERRORCODE0=10002", "ACK=Failure"):
			with self.subTest(body=body), mock_paypal_reply(body):
				self.assertRaises(
					frappe.ValidationError,
					manage_recurring_payment_profile_status,
					"I-1",
					"Cancel",
					{},
					NVP_URL,
				)

	def test_ipn_is_verified_with_paypal(self):
		data = {"recurring_payment_id": "I-1"}

		with self.mock_documents(self.settings):
			with mock_paypal_reply("ACK=Success"):
				validate_ipn_request(data)

			with mock_paypal_reply("ACK=Failure"):
				self.assertRaises(frappe.InvalidStatusError, validate_ipn_request, data)

	def get_checkout_details(self, body):
		with self.mock_documents(self.integration_request), mock_paypal_reply(body):
			get_express_checkout_details("EC-123")

	def mock_documents(self, doc):
		"""Stub only PayPal's documents. A blanket mock would end up in frappe's document cache."""
		get_doc = frappe.get_doc

		return patch(
			"frappe.get_doc",
			side_effect=lambda *args, **kwargs: doc
			if args and args[0] in ("PayPal Settings", "Integration Request")
			else get_doc(*args, **kwargs),
		)

# Copyright (c) 2026, Frappe Technologies and Contributors
# License: MIT. See LICENSE
import json
from unittest.mock import patch

import frappe
import requests
from frappe.tests import IntegrationTestCase

from payments.payment_gateways.doctype.razorpay_settings.razorpay_settings import (
	RazorpaySettings,
	capture_payment,
)


class TestRazorpayCapture(IntegrationTestCase):
	MODULE = "payments.payment_gateways.doctype.razorpay_settings.razorpay_settings"

	def setUp(self):
		# the job reads every authorized request, so leave only the one of this test
		frappe.db.delete("Integration Request", {"integration_request_service": "Razorpay"})
		self.request = frappe.get_doc(
			{
				"doctype": "Integration Request",
				"integration_request_service": "Razorpay",
				"status": "Authorized",
				"data": json.dumps({"razorpay_payment_id": "pay_123", "amount": 50000}),
			}
		).insert(ignore_permissions=True)

	def run_job(self, get, post=None):
		"""`get` and `post` are Razorpay's answers: a payment status or an exception."""

		def answer(value):
			return (
				{"side_effect": value}
				if isinstance(value, Exception)
				else {"return_value": {"status": value}}
			)

		with (
			patch.object(RazorpaySettings, "get_settings", return_value=frappe._dict()),
			patch(f"{self.MODULE}.make_get_request", **answer(get)),
			patch(f"{self.MODULE}.make_post_request", **answer(post)) as capture,
		):
			capture_payment()

		self.request.reload()
		return capture

	@staticmethod
	def http_error(status_code):
		response = requests.Response()
		response.status_code = status_code
		return requests.HTTPError(f"{status_code} Error", response=response)

	def test_temporary_failure_is_tried_again(self):
		for error in (
			requests.ConnectionError(),
			requests.Timeout(),
			self.http_error(502),
			self.http_error(429),
		):
			with self.subTest(error=repr(error)):
				self.run_job(get=error)
				self.assertEqual(self.request.status, "Authorized")

				self.run_job(get="authorized", post=error)
				self.assertEqual(self.request.status, "Authorized")

		capture = self.run_job(get="authorized", post="captured")
		capture.assert_called_once()
		self.assertEqual(self.request.status, "Completed")

	def test_capture_with_a_lost_answer_is_not_repeated(self):
		self.run_job(get="authorized", post=requests.Timeout())
		capture = self.run_job(get="captured")

		capture.assert_not_called()
		self.assertEqual(self.request.status, "Completed")

	def test_rejected_capture_fails(self):
		self.run_job(get="authorized", post=self.http_error(400))

		self.assertEqual(self.request.status, "Failed")
		self.assertIn("400 Error", self.request.error)

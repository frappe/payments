# Copyright (c) 2024, Frappe Technologies and Contributors
# See license.txt

import datetime
import json
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import now_datetime
from frappe.utils.password import get_decrypted_password

from payments.payment_gateways.doctype.phonepe_settings import phonepe_settings


class TestPhonePeSettings(IntegrationTestCase):
	def setUp(self):
		settings = frappe.get_doc("PhonePe Settings", "PhonePe Settings")
		self._orig_settings = {
			"client_id": settings.client_id,
			"client_version": settings.client_version,
			"client_secret": settings.get_password("client_secret", raise_exception=False),
			"sandbox": settings.sandbox,
		}
		settings.client_id = "test_client_id"
		settings.client_version = "1"
		settings.client_secret = "test_client_secret"
		settings.sandbox = 1
		settings.flags.ignore_mandatory = True
		settings.save(ignore_permissions=True)

	def tearDown(self):
		settings = frappe.get_doc("PhonePe Settings", "PhonePe Settings")
		settings.client_id = self._orig_settings["client_id"]
		settings.client_version = self._orig_settings["client_version"]
		if self._orig_settings["client_secret"]:
			settings.client_secret = self._orig_settings["client_secret"]
		settings.sandbox = self._orig_settings["sandbox"]
		settings.flags.ignore_mandatory = True
		settings.save(ignore_permissions=True)

	def test_get_payment_url_creates_integration_request_with_token(self):
		settings = frappe.get_doc("PhonePe Settings", "PhonePe Settings")
		url = settings.get_payment_url(
			amount=500,
			currency="INR",
			title="Test Course",
			description="Test Payment",
			reference_doctype="User",
			reference_docname="Administrator",
		)
		self.assertIn("/phonepe_checkout?token=", url)
		token = url.split("token=")[-1]
		ir = frappe.get_doc("Integration Request", token)
		self.assertEqual(ir.integration_request_service, "PhonePe")
		self.assertEqual(ir.status, "Queued")

	def test_create_order_returns_razorpay_compatible_structure(self):
		settings = frappe.get_doc("PhonePe Settings", "PhonePe Settings")
		with patch.object(
			phonepe_settings, "initiate_payment", return_value="https://mercury-uat.phonepe.com/pay/123"
		) as mock_init:
			order = settings.create_order(
				amount=250,
				currency="INR",
				title="Course Fee",
				description="Enrollment",
			)
		mock_init.assert_called_once()
		self.assertEqual(order["amount_due"], 25000)
		self.assertEqual(order["currency"], "INR")
		self.assertEqual(order["redirect_url"], "https://mercury-uat.phonepe.com/pay/123")
		self.assertTrue(order["integration_request"])
		self.assertEqual(order["id"], order["integration_request"])

	def test_get_order_calls_doc_get_phonepe_order(self):
		fake_doc = SimpleNamespace(get_phonepe_order=lambda: {"id": "ORD1", "redirect_url": "https://pp.test"})
		with patch.object(frappe, "get_doc", return_value=fake_doc):
			result = phonepe_settings.get_order("Some Doctype", "DOC-1")
		self.assertEqual(result["id"], "ORD1")
		self.assertEqual(result["redirect_url"], "https://pp.test")

	def test_order_payment_success_and_verify_pending_payments(self):
		settings = frappe.get_doc("PhonePe Settings", "PhonePe Settings")
		payment_url = settings.get_payment_url(amount=100, currency="INR", title="Test")
		ir_name = payment_url.split("token=")[-1]

		completed_payload = {
			"orderId": "OMO123456",
			"state": "COMPLETED",
			"paymentDetails": [{"state": "COMPLETED", "transactionId": "TXN987654"}],
		}
		with patch.object(phonepe_settings, "check_payment_status", return_value=completed_payload):
			res = phonepe_settings.order_payment_success(ir_name, params={"source": "js"})

		self.assertEqual(res["status"], 200)
		self.assertIn("/payment-success", res["redirect_to"])
		ir = frappe.get_doc("Integration Request", ir_name)
		self.assertEqual(ir.status, "Completed")
		data = json.loads(ir.data)
		self.assertEqual(data["phonepe_order_id"], "OMO123456")
		self.assertNotEqual(data.get("order_id"), "OMO123456")
		self.assertEqual(data["phonepe_payment_id"], "TXN987654")

	def test_order_payment_failure_keeps_queued_status(self):
		settings = frappe.get_doc("PhonePe Settings", "PhonePe Settings")
		payment_url = settings.get_payment_url(amount=100, currency="INR", title="Fail Test")
		ir_name = payment_url.split("token=")[-1]

		phonepe_settings.order_payment_failure(ir_name, params={"reason": "USER_CANCELLED"})
		ir = frappe.get_doc("Integration Request", ir_name)
		self.assertEqual(ir.status, "Queued")

	def test_verify_pending_payments_reconciles_queued_requests(self):
		settings = frappe.get_doc("PhonePe Settings", "PhonePe Settings")
		payment_url = settings.get_payment_url(amount=150, currency="INR", title="Pending Test")
		ir_name = payment_url.split("token=")[-1]

		completed_payload = {
			"orderId": "OMO999",
			"state": "COMPLETED",
			"paymentDetails": [{"state": "COMPLETED", "transactionId": "TXN999"}],
		}
		with (
			patch.object(frappe, "get_all", return_value=[frappe._dict({"name": ir_name})]),
			patch.object(phonepe_settings, "check_payment_status", return_value=completed_payload),
		):
			phonepe_settings.verify_pending_payments()

		ir = frappe.get_doc("Integration Request", ir_name)
		self.assertEqual(ir.status, "Completed")

	def test_pending_payment_stays_queued_and_reconciles_later(self):
		settings = frappe.get_doc("PhonePe Settings", "PhonePe Settings")
		payment_url = settings.get_payment_url(amount=200, currency="INR", title="Pending State Test")
		ir_name = payment_url.split("token=")[-1]

		pending_payload = {"orderId": "OMO555", "state": "PENDING"}
		with patch.object(phonepe_settings, "check_payment_status", return_value=pending_payload):
			res = phonepe_settings.order_payment_success(ir_name)

		self.assertEqual(res["status"], 202)
		self.assertTrue(res["redirect_to"].startswith("/message?id="))
		ir = frappe.get_doc("Integration Request", ir_name)
		self.assertEqual(ir.status, "Queued")

		completed_payload = {
			"orderId": "OMO555",
			"state": "COMPLETED",
			"paymentDetails": [{"state": "COMPLETED", "transactionId": "TXN555"}],
		}
		with (
			patch.object(frappe, "get_all", return_value=[frappe._dict({"name": ir_name})]),
			patch.object(phonepe_settings, "check_payment_status", return_value=completed_payload),
		):
			phonepe_settings.verify_pending_payments()

		ir.reload()
		self.assertEqual(ir.status, "Completed")

	def test_get_access_token_caches_and_refreshes_before_expiry(self):
		settings = frappe.get_doc("PhonePe Settings", "PhonePe Settings")
		settings.clear_cached_token()
		config = settings.get_config()

		future_epoch = int((datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)).timestamp())
		with patch.object(
			phonepe_settings,
			"make_post_request",
			return_value={"access_token": "tok_cached_1", "expires_at": future_epoch},
		) as mock_post:
			first = phonepe_settings.get_access_token(config)
			second = phonepe_settings.get_access_token(config)

		self.assertEqual(first, "tok_cached_1")
		self.assertEqual(second, "tok_cached_1")
		mock_post.assert_called_once()
		self.assertEqual(
			get_decrypted_password("PhonePe Settings", "PhonePe Settings", fieldname="token"),
			"tok_cached_1",
		)

		# Within the 60-second buffer before expire_at, token should refresh
		near_expiry = now_datetime() + datetime.timedelta(seconds=30)
		frappe.db.set_single_value("PhonePe Settings", "expire_at", near_expiry, update_modified=False)
		with patch.object(
			phonepe_settings,
			"make_post_request",
			return_value={"access_token": "tok_refreshed_2", "expires_at": future_epoch},
		) as mock_post:
			refreshed = phonepe_settings.get_access_token(config)

		self.assertEqual(refreshed, "tok_refreshed_2")
		mock_post.assert_called_once()

	def test_clear_cached_token_on_config_change(self):
		settings = frappe.get_doc("PhonePe Settings", "PhonePe Settings")
		config = settings.get_config()
		future_epoch = int((datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)).timestamp())
		with patch.object(
			phonepe_settings,
			"make_post_request",
			return_value={"access_token": "tok_old", "expires_at": future_epoch},
		):
			phonepe_settings.get_access_token(config)

		settings.reload()
		settings.client_id = "new_client_id"
		settings.flags.ignore_mandatory = True
		settings.save(ignore_permissions=True)

		settings.reload()
		self.assertIsNone(
			get_decrypted_password("PhonePe Settings", "PhonePe Settings", fieldname="token", raise_exception=False)
		)
		self.assertIsNone(settings.expire_at)

	def test_apply_payment_status_is_idempotent_when_already_completed(self):
		settings = frappe.get_doc("PhonePe Settings", "PhonePe Settings")
		payment_url = settings.get_payment_url(
			amount=100,
			currency="INR",
			title="Idempotency Test",
			reference_doctype="User",
			reference_docname="Administrator",
		)
		ir_name = payment_url.split("token=")[-1]
		ir = frappe.get_doc("Integration Request", ir_name)
		ir.db_set("status", "Completed")
		ir.reload()

		status_resp = {
			"state": "COMPLETED",
			"orderId": "OMO123",
			"paymentDetails": [{"state": "COMPLETED", "transactionId": "TXN123"}],
		}
		with patch.object(frappe, "get_doc") as mock_get_doc:
			res = phonepe_settings._apply_payment_status(ir, status_resp)

		mock_get_doc.assert_not_called()
		self.assertEqual(res["status"], 200)
		self.assertIn("/payment-success", res["redirect_to"])

	def test_initiate_payment_always_uses_process_redirect_url(self):
		settings = frappe.get_doc("PhonePe Settings", "PhonePe Settings")
		payment_url = settings.get_payment_url(
			amount=100,
			currency="INR",
			title="Redirect Test",
			redirect_to="https://example.com/course-page",
			reference_doctype="User",
			reference_docname="Administrator",
		)
		ir_name = payment_url.split("token=")[-1]

		with (
			patch.object(phonepe_settings, "get_access_token", return_value="tok_123"),
			patch.object(
				phonepe_settings,
				"make_post_request",
				return_value={"redirectUrl": "https://mercury-uat.phonepe.com/pay/abc"},
			) as mock_post,
		):
			checkout_url = phonepe_settings.initiate_payment(
				"Administrator", 10000, description="Redirect Test", integration_request=ir_name
			)

		self.assertEqual(checkout_url, "https://mercury-uat.phonepe.com/pay/abc")
		sent_payload = json.loads(mock_post.call_args.kwargs["data"])
		sent_redirect = sent_payload["paymentFlow"]["merchantUrls"]["redirectUrl"]
		self.assertIn("process_redirect", sent_redirect)
		self.assertIn(f"token={ir_name}", sent_redirect)
		self.assertIn("merchant_order_id=Administrator", sent_redirect)

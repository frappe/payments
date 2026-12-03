# Copyright (c) 2026, Frappe Technologies and Contributors
# License: MIT. See LICENSE
import json
import secrets
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from payments.payment_gateways.doctype.nano_settings.nano_settings import get_checkout_details
from payments.payment_gateways.nano.amount import TAG_MODULUS, get_tag, tag_for
from payments.payment_gateways.nano.rpc import NanoRPCError

ACCOUNT = "nano_3t6k35gi95xu6tergt6p69ck76ogmitsa8mnijtpxm9fkcm736xtoncuohr3"

RPC_CALL = "payments.payment_gateways.doctype.nano_settings.nano_settings.NanoRPC.call"


def node(receivable=None, history=None, error=None):
	"""Fake ``NanoRPC.call`` that answers from the given blocks."""

	def call(action, **params):
		if error:
			raise NanoRPCError(error)
		if action == "receivable":
			return {"blocks": receivable or ""}
		if action == "account_history":
			return {"history": history or ""}
		raise AssertionError(f"unexpected action {action}")

	return call


class TestNanoSettings(IntegrationTestCase):
	def setUp(self):
		# block hashes unique to each test, so blocks settled by other tests don't interfere
		self.hash_a = secrets.token_hex(32).upper()
		self.hash_b = secrets.token_hex(32).upper()
		self.settings = frappe.get_doc("Nano Settings")
		self.settings.update(
			{
				"account": ACCOUNT,
				"node_url": "http://127.0.0.1:7076",
				"price_currency": "USD",
				"xno_price": "2.5",
				"redirect_url": "",
			}
		)
		self.settings.save()

	def make_request(self, amount="10.00", **kwargs):
		todo = frappe.get_doc({"doctype": "ToDo", "description": "_Test Nano order"}).insert()
		url = self.settings.get_payment_url(
			amount=amount,
			title="Order",
			description="Test order",
			reference_doctype="ToDo",
			reference_docname=todo.name,
			payer_name="Test",
			payer_email="test@example.com",
			order_id=todo.name,
			currency="USD",
			**kwargs,
		)
		token = url.split("token=")[1]
		return token, todo

	def expected_raw(self, token):
		data = json.loads(frappe.db.get_value("Integration Request", token, "data"))
		return int(data["nano_amount_raw"])

	def test_validates_account(self):
		self.settings.account = ACCOUNT[:-1] + "1"
		self.assertRaises(frappe.ValidationError, self.settings.save)

	def test_validates_node_url(self):
		for url in ("127.0.0.1:7076", "ftp://node", "http://"):
			self.settings.node_url = url
			self.assertRaises(frappe.ValidationError, self.settings.save)

	def test_validates_price(self):
		for price in ("0", "abc", "-1", "1e3"):
			self.settings.xno_price = price
			self.assertRaises(frappe.ValidationError, self.settings.save)

	def test_registers_payment_gateway(self):
		self.assertTrue(frappe.db.exists("Payment Gateway", "Nano"))

	def test_rejects_other_currency(self):
		self.assertRaises(frappe.ValidationError, self.settings.validate_transaction_currency, "EUR")
		self.settings.validate_transaction_currency("USD")

	def test_payment_url_stores_unique_exact_amount(self):
		token, _todo = self.make_request("10.00")
		raw = self.expected_raw(token)

		# 10.00 USD at 2.5 USD per XNO is 4 XNO, plus the tag of this request
		self.assertEqual(raw - raw % TAG_MODULUS, 4 * 10**30)
		self.assertEqual(get_tag(raw), tag_for(token))

		other_token, _todo = self.make_request("10.00")
		self.assertNotEqual(self.expected_raw(other_token), raw)

	def test_payment_url_accepts_float_amount(self):
		token, _todo = self.make_request(10.1)
		raw = self.expected_raw(token)
		self.assertEqual(raw - raw % TAG_MODULUS, 4_040000 * 10**24)

	def test_checkout_details(self):
		token, _todo = self.make_request("10.00")
		raw = self.expected_raw(token)
		details = get_checkout_details(token)
		self.assertEqual(details.account, ACCOUNT)
		self.assertEqual(details.amount_raw, str(raw))
		self.assertTrue(details.amount_xno.startswith("4.000000"))
		self.assertEqual(details.uri, f"nano:{ACCOUNT}?amount={raw}")

	def test_checkout_details_rejects_other_service(self):
		other = frappe.get_doc(
			{"doctype": "Integration Request", "integration_request_service": "Stripe", "data": "{}"}
		).insert(ignore_permissions=True)
		self.assertRaises(frappe.ValidationError, get_checkout_details, other.name)
		self.assertRaises(frappe.ValidationError, self.settings.check_payment, other.name)

	def test_pending_when_nothing_received(self):
		token, _todo = self.make_request()
		with patch(RPC_CALL, side_effect=node()):
			self.assertEqual(self.settings.check_payment(token), {"status": "Pending"})
		self.assertEqual(frappe.db.get_value("Integration Request", token, "status"), "Queued")

	def test_underpayment_and_overpayment_do_not_match(self):
		token, _todo = self.make_request()
		raw = self.expected_raw(token)
		blocks = {self.hash_a: {"amount": str(raw - 1)}, self.hash_b: {"amount": str(raw + 1)}}
		with patch(RPC_CALL, side_effect=node(receivable=blocks)):
			self.assertEqual(self.settings.check_payment(token)["status"], "Pending")

	def test_payment_of_another_order_does_not_match(self):
		token, _todo = self.make_request()
		other_token, _todo = self.make_request()
		blocks = {self.hash_a: {"amount": str(self.expected_raw(other_token))}}
		with patch(RPC_CALL, side_effect=node(receivable=blocks)):
			self.assertEqual(self.settings.check_payment(token)["status"], "Pending")

	def test_settles_receivable_payment_once(self):
		token, todo = self.make_request()
		raw = self.expected_raw(token)
		blocks = {self.hash_a: {"amount": str(raw)}}

		authorized = MagicMock(return_value=None)
		with (
			patch(RPC_CALL, side_effect=node(receivable=blocks)) as rpc,
			patch("frappe.desk.doctype.todo.todo.ToDo.on_payment_authorized", authorized, create=True),
		):
			result = self.settings.check_payment(token)
			self.assertEqual(result["status"], "Completed")
			self.assertIn("payment-success?", result["redirect_to"])
			self.assertIn(f"docname={todo.name}", result["redirect_to"])

			# checking again does not settle twice or query the node
			calls = rpc.call_count
			self.assertEqual(self.settings.check_payment(token)["status"], "Completed")
			self.assertEqual(rpc.call_count, calls)

		authorized.assert_called_once_with("Completed")
		request = frappe.get_doc("Integration Request", token)
		self.assertEqual(request.status, "Completed")
		self.assertEqual(request.request_id, self.hash_a)
		self.assertEqual(json.loads(request.output)["block_hash"], self.hash_a)

	def test_settles_received_payment(self):
		token, _todo = self.make_request()
		raw = self.expected_raw(token)
		history = [{"subtype": "receive", "link": self.hash_b, "amount": str(raw), "confirmed": "true"}]
		with patch(RPC_CALL, side_effect=node(history=history)):
			self.assertEqual(self.settings.check_payment(token)["status"], "Completed")
		self.assertEqual(frappe.db.get_value("Integration Request", token, "request_id"), self.hash_b)

	def test_block_settles_only_one_request(self):
		token, _todo = self.make_request()
		raw = self.expected_raw(token)
		with patch(RPC_CALL, side_effect=node(receivable={self.hash_a: {"amount": str(raw)}})):
			self.assertEqual(self.settings.check_payment(token)["status"], "Completed")

		# a second request that happens to expect the same amount can't reuse the block
		second, _todo = self.make_request()
		data = json.loads(frappe.db.get_value("Integration Request", second, "data"))
		data["nano_amount_raw"] = str(raw)
		frappe.db.set_value("Integration Request", second, "data", json.dumps(data))
		with patch(RPC_CALL, side_effect=node(receivable={self.hash_a: {"amount": str(raw)}})):
			self.assertEqual(self.settings.check_payment(second)["status"], "Pending")

		# a new block with the same amount settles it
		blocks = {self.hash_a: {"amount": str(raw)}, self.hash_b: {"amount": str(raw)}}
		with patch(RPC_CALL, side_effect=node(receivable=blocks)):
			self.assertEqual(self.settings.check_payment(second)["status"], "Completed")
		self.assertEqual(frappe.db.get_value("Integration Request", second, "request_id"), self.hash_b)

	def test_node_error(self):
		token, _todo = self.make_request()
		with (
			patch(RPC_CALL, side_effect=node(error="Node request failed")),
			patch("frappe.log_error") as log_error,
		):
			result = self.settings.check_payment(token)
		self.assertEqual(result["status"], "Error")
		log_error.assert_called_once()
		self.assertEqual(frappe.db.get_value("Integration Request", token, "status"), "Queued")

	def test_cancelled_request(self):
		token, _todo = self.make_request()
		frappe.db.set_value("Integration Request", token, "status", "Cancelled")
		self.assertRaises(frappe.ValidationError, self.settings.check_payment, token)

	def test_custom_redirect_url(self):
		self.settings.redirect_url = "/thank-you"
		self.settings.save()
		token, _todo = self.make_request()
		raw = self.expected_raw(token)
		with patch(RPC_CALL, side_effect=node(receivable={self.hash_a: {"amount": str(raw)}})):
			self.assertEqual(self.settings.check_payment(token)["redirect_to"], "/thank-you")

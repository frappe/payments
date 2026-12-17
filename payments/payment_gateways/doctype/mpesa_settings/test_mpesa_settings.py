# Copyright (c) 2020, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

from json import dumps
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import frappe
from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_customer
from erpnext.accounts.doctype.pos_invoice.test_pos_invoice import create_pos_invoice
from erpnext.accounts.doctype.pos_opening_entry.test_pos_opening_entry import create_opening_entry
from erpnext.accounts.doctype.pos_profile.test_pos_profile import make_pos_profile
from frappe.utils import set_request

from payments.patches.v1_0 import set_phone_number_on_phone_payment_requests
from payments.payment_gateways.doctype.mpesa_settings.mpesa_settings import (
	create_mode_of_payment,
	generate_stk_push,
	get_account_balance,
	process_balance_info,
	record_payment,
	verify_transaction,
)
from payments.tests.utils import PaymentsTestSuite


@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.get_account_balance")
@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.generate_stk_push")
class TestMpesaSettings(PaymentsTestSuite):
	def setUp(self):
		self.enterContext(self.change_settings("Global Defaults", {"default_company": "Wind Power LLC"}))
		self.enterContext(self.change_settings("POS Settings", {"invoice_type": "POS Invoice"}))

		# create payment gateway in setup
		create_mpesa_settings(payment_gateway_name="_Test")
		create_mpesa_settings(payment_gateway_name="_Account Balance")
		create_mpesa_settings(payment_gateway_name="Payment")

		create_customer("_Test Customer KES", "KES")
		self.pos_profile = make_pos_profile(
			company="Wind Power LLC",
			cost_center="Main - WP",
			currency="USD",
			expense_account="Cost of Goods Sold - WP",
			income_account="Sales - WP",
			selling_price_list="Standard Selling",
			territory="United States",
			warehouse="Stores - WP",
			write_off_account="Write Off - WP",
			write_off_cost_center="Main - WP",
		)

	def tearDown(self):
		super().tearDown()
		for x in frappe.db.get_all("POS Opening Entry"):
			frappe.get_doc("POS Opening Entry", x.name).cancel().delete()
		frappe.db.sql("delete from `tabMpesa Settings`")
		# mpesa settings adds this pos invoice only field to pos settings, so remove it before
		# the invoice type is restored, else pos settings fails to validate for sales invoice
		frappe.db.delete("POS Field", {"parent": "POS Settings", "fieldname": "request_for_payment"})
		frappe.db.sql("delete from `tabIntegration Request` where integration_request_service = 'Mpesa'")

	def test_creation_of_payment_gateway(self, mock_stk_push, mock_get_account_balance):
		mode_of_payment = create_mode_of_payment("Mpesa-_Test", payment_type="Phone")
		self.assertTrue(frappe.db.exists("Payment Gateway Account", {"parent": "Mpesa-_Test"}))
		self.assertEqual(mode_of_payment.type, "Phone")

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_callback_url_carries_token(self, mock_connector, mock_stk_push, mock_get_account_balance):
		# run the real stk push so the callback url sent to mpesa is checked
		mock_stk_push.side_effect = generate_stk_push
		mock_connector.return_value.stk_push.side_effect = (
			lambda **kwargs: get_payment_request_response_payload(kwargs["amount"])
		)

		# the callback url is built from the request that starts the stk push
		set_request(method="POST", base_url="https://pos.example.com")
		frappe.get_doc("Mpesa Settings", "Payment").request_for_payment(
			payment_gateway="Mpesa-Payment", sender="0712345678", request_amount=100
		)

		stk_push_kwargs = mock_connector.return_value.stk_push.call_args.kwargs
		callback_url = urlparse(stk_push_kwargs["callback_url"])
		self.assertEqual(
			callback_url.path,
			"/api/method/payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.verify_transaction",
		)
		token = parse_qs(callback_url.query)["token"][0]

		# the callback handler must accept the token sent to mpesa
		checkout_id = frappe.get_last_doc(
			"Integration Request", {"integration_request_service": "Mpesa"}
		).name
		callback_response = get_payment_callback_payload(CheckoutRequestID=checkout_id)
		callback_response["Body"]["stkCallback"]["ResultCode"] = 1032
		verify_callback(callback_response, token)
		self.assertEqual(frappe.db.get_value("Integration Request", checkout_id, "status"), "Failed")

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_stk_push_goes_to_phone_number(self, mock_connector, mock_stk_push, mock_get_account_balance):
		mock_stk_push.side_effect = generate_stk_push
		mock_connector.return_value.stk_push.side_effect = (
			lambda **kwargs: get_payment_request_response_payload(kwargs["amount"])
		)
		set_request(method="POST", base_url="https://pos.example.com")
		settings = frappe.get_doc("Mpesa Settings", "Payment")
		stk_push = mock_connector.return_value.stk_push

		settings.request_for_payment(
			payment_gateway="Mpesa-Payment",
			phone_number="0712345678",
			sender="customer@example.com",
			request_amount=100,
		)
		self.assertEqual(stk_push.call_args.kwargs["phone_number"], "254712345678")

		# older requests only have the number in sender
		settings.request_for_payment(payment_gateway="Mpesa-Payment", sender="0798765432", request_amount=100)
		self.assertEqual(stk_push.call_args.kwargs["phone_number"], "254798765432")

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_balance_callback_url_carries_token(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		# run the real account balance request so the callback url sent to mpesa is checked
		mock_get_account_balance.side_effect = get_account_balance
		mock_connector.return_value.get_balance.return_value = get_test_account_balance_response()

		# the callback url is built from the request that starts the balance request
		set_request(method="POST", base_url="https://pos.example.com")
		frappe.get_doc("Mpesa Settings", "_Account Balance").get_account_balance_info()

		# the result url and the queue timeout url both go to the callback handler
		balance_args = mock_connector.return_value.get_balance.call_args.args
		self.assertEqual(balance_args[5], balance_args[6])
		callback_url = urlparse(balance_args[5])
		self.assertEqual(
			callback_url.path,
			"/api/method/payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.process_balance_info",
		)
		token = parse_qs(callback_url.query)["token"][0]

		# the callback handler must accept the token sent to mpesa
		verify_callback(get_account_balance_callback_payload(), token, process_balance_info)
		self.assertEqual(
			frappe.db.get_value("Integration Request", "AG_20200927_00007cdb1f9fb6494315", "status"),
			"Completed",
		)

	def test_processing_of_account_balance(self, mock_stk_push, mock_get_account_balance):
		mock_get_account_balance.return_value = get_test_account_balance_response()

		mpesa_doc = frappe.get_doc("Mpesa Settings", "_Account Balance")
		mpesa_doc.get_account_balance_info()
		callback_token = mock_get_account_balance.call_args.kwargs.get("callback_token")

		# forged callback without the token sent with the balance request must not change anything
		forged_response = get_account_balance_callback_payload()
		forged_response["Result"]["ResultParameters"]["ResultParameter"][0][
			"Value"
		] = "Working Account|KES|1.00|1.00|0.00|0.00"
		for token in (None, "wrong-token"):
			self.assertRaises(
				frappe.AuthenticationError, verify_callback, forged_response, token, process_balance_info
			)
		self.assertEqual(
			frappe.db.get_value("Integration Request", "AG_20200927_00007cdb1f9fb6494315", "status"), "Queued"
		)
		self.assertFalse(frappe.db.get_value("Mpesa Settings", "_Account Balance", "account_balance"))

		callback_response = get_account_balance_callback_payload()
		verify_callback(callback_response, callback_token, process_balance_info)
		integration_request = frappe.get_doc("Integration Request", "AG_20200927_00007cdb1f9fb6494315")

		# test integration request creation and successful update of the status on receiving callback response
		self.assertEqual(integration_request.status, "Completed")

		# test formatting of account balance received as string to json with appropriate currency symbol
		mpesa_doc.reload()
		self.assertEqual(
			mpesa_doc.account_balance,
			dumps(
				{
					"Working Account": {
						"current_balance": "Sh 481,000.00",
						"available_balance": "Sh 481,000.00",
						"reserved_balance": "Sh 0.00",
						"uncleared_balance": "Sh 0.00",
					}
				}
			),
		)

		integration_request.delete()

	@PaymentsTestSuite.change_settings(
		"Accounts Settings", {"allow_multi_currency_invoices_against_single_party_account": 1}
	)
	def test_processing_of_callback_payload(self, mock_stk_push, mock_get_account_balance):
		callback_tokens = {}
		mock_stk_push.side_effect = mock_stk_push_response(callback_tokens)

		create_opening_entry(self.pos_profile, frappe.session.user)
		mpesa_account = frappe.db.get_value(
			"Payment Gateway Account", {"parent": "Mpesa-Payment"}, "payment_account"
		)
		frappe.db.set_value("Account", mpesa_account, "account_currency", "KES")
		pos_invoice = create_pos_invoice(
			item="_Test Item",
			customer="_Test Customer KES",
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			cost_center="Main - WP",
			company="Wind Power LLC",
			income_account="Sales - WP",
			pos_profile=self.pos_profile.name,
			account_for_change_amount="Cash - WP",
			expense_account="Cost of Goods Sold - WP",
			do_not_submit=1,
		)
		pos_invoice.append(
			"payments", {"mode_of_payment": "Mpesa-Payment", "account": mpesa_account, "amount": 500}
		)
		pos_invoice.contact_mobile = "093456543894"
		pos_invoice.currency = "KES"
		pos_invoice.save()

		pr = pos_invoice.create_payment_request()
		# test payment request creation
		self.assertEqual(pr.payment_gateway, "Mpesa-Payment")

		# older requests kept the number in To, and the patch moves it to Phone Number
		frappe.db.set_value("Payment Request", pr.name, {"phone_number": None, "email_to": "093456543894"})
		set_phone_number_on_phone_payment_requests.execute()
		self.assertEqual(frappe.db.get_value("Payment Request", pr.name, "phone_number"), "093456543894")

		integration_req_id = frappe.db.get_value(
			"Integration Request",
			{
				"reference_doctype": pr.doctype,
				"reference_docname": pr.name,
			},
			"name",
		)

		# forged callback without the token sent with the stk push must not change anything
		forged_response = get_payment_callback_payload(
			Amount=500, CheckoutRequestID=integration_req_id, MpesaReceiptNumber="FAKE12345"
		)
		self.assertRaises(frappe.AuthenticationError, verify_callback, forged_response, None)
		self.assertRaises(frappe.AuthenticationError, verify_callback, forged_response, "wrong-token")
		self.assertNotEqual(
			frappe.db.get_value("Integration Request", integration_req_id, "status"), "Completed"
		)
		self.assertFalse(frappe.db.get_value("POS Invoice", pos_invoice.name, "mpesa_receipt_number"))

		callback_response = get_payment_callback_payload(Amount=500, CheckoutRequestID=integration_req_id)
		verify_callback(callback_response, callback_tokens[integration_req_id])
		# test creation of integration request
		integration_request = frappe.get_doc("Integration Request", integration_req_id)

		# test integration request creation and successful update of the status on receiving callback response
		self.assertEqual(integration_request.status, "Completed")

		pos_invoice.reload()
		self.assertEqual(pos_invoice.mpesa_receipt_number, "LGR7OWQX0R")

		# a prompt answered with the last one waits, then must not tell the till a second time
		self.assertFalse(record_payment(pr.doctype, pr.name)[1])

		# replaying the callback after the transaction is settled must not change anything
		replayed_response = get_payment_callback_payload(
			Amount=500, CheckoutRequestID=integration_req_id, MpesaReceiptNumber="FAKE12345"
		)
		verify_callback(replayed_response, callback_tokens[integration_req_id])
		replayed_response["Body"]["stkCallback"]["ResultCode"] = 1032
		verify_callback(replayed_response, callback_tokens[integration_req_id])
		self.assertEqual(
			frappe.db.get_value("Integration Request", integration_req_id, "status"), "Completed"
		)
		self.assertEqual(
			frappe.db.get_value("POS Invoice", pos_invoice.name, "mpesa_receipt_number"), "LGR7OWQX0R"
		)

		integration_request.delete()
		pr.reload()
		pr.cancel()
		pr.delete()
		pos_invoice.delete()

	def test_payment_that_is_not_recorded_keeps_its_prompt_completed(
		self, mock_stk_push, mock_get_account_balance
	):
		callback_tokens = {}
		mock_stk_push.side_effect = mock_stk_push_response(callback_tokens)
		reference = frappe.new_doc("ToDo", description="Stands in for a request that stays unpaid").insert()
		payment_request = MagicMock(grand_total=500, reference_name="SINV-TEST", doctype="ToDo")
		payment_request.name = reference.name
		get_doc = frappe.get_doc

		# booking fails, or an app that overrides the request skips it silently
		for outcome in (frappe.ValidationError("Books are closed"), None):
			payment_request.run_method.side_effect = outcome
			payment_request.log_error.reset_mock()
			callback_tokens.clear()
			frappe.get_doc("Mpesa Settings", "Payment").request_for_payment(
				payment_gateway="Mpesa-Payment",
				phone_number="0712345678",
				request_amount=500,
				reference_doctype="ToDo",
				reference_docname=reference.name,
			)
			checkout_id = next(iter(callback_tokens))
			with (
				patch(
					"payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.frappe.get_doc",
					side_effect=lambda *args, **kwargs: payment_request
					if args == ("ToDo", reference.name)
					else get_doc(*args, **kwargs),
				),
				patch.object(frappe.db, "rollback") as rollback,
			):
				verify_callback(
					get_payment_callback_payload(Amount=500, CheckoutRequestID=checkout_id),
					callback_tokens[checkout_id],
				)

			payment_request.run_method.assert_called_with("on_payment_authorized", "Completed")
			payment_request.log_error.assert_called_once()
			self.assertEqual(rollback.called, bool(outcome))
			self.assertEqual(frappe.db.get_value("Integration Request", checkout_id, "status"), "Completed")

	@PaymentsTestSuite.change_settings(
		"Accounts Settings", {"allow_multi_currency_invoices_against_single_party_account": 1}
	)
	def test_processing_of_multiple_callback_payload(self, mock_stk_push, mock_get_account_balance):
		callback_tokens = {}
		mock_stk_push.side_effect = mock_stk_push_response(callback_tokens)

		create_opening_entry(self.pos_profile, frappe.session.user)
		mpesa_account = frappe.db.get_value(
			"Payment Gateway Account", {"parent": "Mpesa-Payment"}, "payment_account"
		)
		frappe.db.set_value("Account", mpesa_account, "account_currency", "KES")
		frappe.db.set_value("Mpesa Settings", "Payment", "transaction_limit", "500")

		pos_invoice = create_pos_invoice(
			item="_Test Item",
			customer="_Test Customer KES",
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			cost_center="Main - WP",
			company="Wind Power LLC",
			income_account="Sales - WP",
			pos_profile=self.pos_profile.name,
			account_for_change_amount="Cash - WP",
			expense_account="Cost of Goods Sold - WP",
			do_not_submit=1,
		)
		pos_invoice.append(
			"payments", {"mode_of_payment": "Mpesa-Payment", "account": mpesa_account, "amount": 1000}
		)
		pos_invoice.contact_mobile = "093456543894"
		pos_invoice.currency = "KES"
		pos_invoice.save()

		pr = pos_invoice.create_payment_request()
		# test payment request creation
		self.assertEqual(pr.payment_gateway, "Mpesa-Payment")

		# submitting payment request creates integration requests with random id
		integration_req_ids = frappe.get_all(
			"Integration Request",
			filters={
				"reference_doctype": pr.doctype,
				"reference_docname": pr.name,
			},
			pluck="name",
		)

		# create random receipt nos and send it as response to callback handler
		mpesa_receipt_numbers = [frappe.utils.random_string(5) for d in integration_req_ids]

		integration_requests = []
		for i in range(len(integration_req_ids)):
			callback_response = get_payment_callback_payload(
				Amount=500,
				CheckoutRequestID=integration_req_ids[i],
				MpesaReceiptNumber=mpesa_receipt_numbers[i],
			)
			# handle response manually
			verify_callback(callback_response, callback_tokens[integration_req_ids[i]])
			# test completion of integration request
			integration_request = frappe.get_doc("Integration Request", integration_req_ids[i])
			self.assertEqual(integration_request.status, "Completed")
			integration_requests.append(integration_request)

		# check receipt number once all the integration requests are completed
		pos_invoice.reload()
		self.assertEqual(pos_invoice.mpesa_receipt_number, ", ".join(mpesa_receipt_numbers))

		for row in integration_requests:
			row.delete()
		pr.reload()
		pr.cancel()
		pr.delete()
		pos_invoice.delete()

	@PaymentsTestSuite.change_settings(
		"Accounts Settings", {"allow_multi_currency_invoices_against_single_party_account": 1}
	)
	def test_processing_of_only_one_success_callback_payload(self, mock_stk_push, mock_get_account_balance):
		callback_tokens = {}
		mock_stk_push.side_effect = mock_stk_push_response(callback_tokens)

		create_opening_entry(self.pos_profile, frappe.session.user)
		mpesa_account = frappe.db.get_value(
			"Payment Gateway Account", {"parent": "Mpesa-Payment"}, "payment_account"
		)
		frappe.db.set_value("Account", mpesa_account, "account_currency", "KES")
		frappe.db.set_value("Mpesa Settings", "Payment", "transaction_limit", "500")

		pos_invoice = create_pos_invoice(
			item="_Test Item",
			customer="_Test Customer KES",
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			cost_center="Main - WP",
			company="Wind Power LLC",
			income_account="Sales - WP",
			pos_profile=self.pos_profile.name,
			account_for_change_amount="Cash - WP",
			expense_account="Cost of Goods Sold - WP",
			do_not_submit=1,
		)
		pos_invoice.append(
			"payments", {"mode_of_payment": "Mpesa-Payment", "account": mpesa_account, "amount": 1000}
		)
		pos_invoice.contact_mobile = "093456543894"
		pos_invoice.currency = "KES"
		pos_invoice.save()

		pr = pos_invoice.create_payment_request()
		# test payment request creation
		self.assertEqual(pr.payment_gateway, "Mpesa-Payment")

		# submitting payment request creates integration requests with random id
		integration_req_ids = frappe.get_all(
			"Integration Request",
			filters={
				"reference_doctype": pr.doctype,
				"reference_docname": pr.name,
			},
			pluck="name",
		)

		# create random receipt nos and send it as response to callback handler
		mpesa_receipt_numbers = [frappe.utils.random_string(5) for d in integration_req_ids]

		callback_response = get_payment_callback_payload(
			Amount=500,
			CheckoutRequestID=integration_req_ids[0],
			MpesaReceiptNumber=mpesa_receipt_numbers[0],
		)
		# handle response manually
		verify_callback(callback_response, callback_tokens[integration_req_ids[0]])
		# test completion of integration request
		integration_request = frappe.get_doc("Integration Request", integration_req_ids[0])
		self.assertEqual(integration_request.status, "Completed")

		# now one request is completed
		# second integration request fails
		declined_response = get_payment_callback_payload(CheckoutRequestID=integration_req_ids[1])
		declined_response["Body"]["stkCallback"].update(
			ResultCode=1032, ResultDesc="Request cancelled by user"
		)
		verify_callback(declined_response, callback_tokens[integration_req_ids[1]])
		answers = frappe.get_all(
			"Comment",
			{"reference_name": pr.name, "comment_type": "Info", "content": ["like", "%pa%"]},
			pluck="content",
		)
		self.assertIn("did not pay: Request cancelled by user", answers)
		self.assertTrue([answer for answer in answers if f"receipt {mpesa_receipt_numbers[0]}" in answer])

		# now retrying payment request should make only one integration request again
		pr = pos_invoice.create_payment_request()
		new_integration_req_ids = frappe.get_all(
			"Integration Request",
			filters={
				"reference_doctype": pr.doctype,
				"reference_docname": pr.name,
				"name": ["not in", integration_req_ids],
			},
			pluck="name",
		)

		self.assertEqual(len(new_integration_req_ids), 1)

		for integration_req_id in [*integration_req_ids, *new_integration_req_ids]:
			frappe.delete_doc("Integration Request", integration_req_id)

		pr.reload()
		pr.cancel()
		pr.delete()
		pos_invoice.delete()


def mock_stk_push_response(callback_tokens):
	"""Mock the stk push API and record the callback token sent for each checkout request."""

	def stk_push(**kwargs):
		response = get_payment_request_response_payload(kwargs["request_amount"])
		callback_tokens[response["CheckoutRequestID"]] = kwargs.get("callback_token")
		return response

	return stk_push


def verify_callback(callback_response, token, handler=verify_transaction):
	"""Call the callback handler as if the request came to the callback url with the token."""
	set_request(method="POST", query_string={"token": token} if token else None)
	try:
		handler(**callback_response)
	finally:
		del frappe.local.request


def create_mpesa_settings(payment_gateway_name="Express"):
	if frappe.db.exists("Mpesa Settings", payment_gateway_name):
		return frappe.get_doc("Mpesa Settings", payment_gateway_name)

	doc = frappe.get_doc(
		{
			"doctype": "Mpesa Settings",
			"sandbox": 1,
			"payment_gateway_name": payment_gateway_name,
			"consumer_key": "5sMu9LVI1oS3oBGPJfh3JyvLHwZOdTKn",
			"consumer_secret": "VI1oS3oBGPJfh3JyvLHw",
			"online_passkey": "LVI1oS3oBGPJfh3JyvLHwZOd",
			"till_number": "174379",
		}
	)
	doc.insert(ignore_permissions=True)
	return doc


def get_test_account_balance_response():
	"""Response received after calling the account balance API."""
	return {
		"ResultType": 0,
		"ResultCode": 0,
		"ResultDesc": "The service request has been accepted successfully.",
		"OriginatorConversationID": "10816-694520-2",
		"ConversationID": "AG_20200927_00007cdb1f9fb6494315",
		"TransactionID": "LGR0000000",
		"ResultParameters": {
			"ResultParameter": [
				{"Key": "ReceiptNo", "Value": "LGR919G2AV"},
				{"Key": "Conversation ID", "Value": "AG_20170727_00004492b1b6d0078fbe"},
				{"Key": "FinalisedTime", "Value": 20170727101415},
				{"Key": "Amount", "Value": 10},
				{"Key": "TransactionStatus", "Value": "Completed"},
				{"Key": "ReasonType", "Value": "Salary Payment via API"},
				{"Key": "TransactionReason"},
				{"Key": "DebitPartyCharges", "Value": "Fee For B2C Payment|KES|33.00"},
				{"Key": "DebitAccountType", "Value": "Utility Account"},
				{"Key": "InitiatedTime", "Value": 20170727101415},
				{"Key": "Originator Conversation ID", "Value": "19455-773836-1"},
				{"Key": "CreditPartyName", "Value": "254708374149 - John Doe"},
				{"Key": "DebitPartyName", "Value": "600134 - Safaricom157"},
			]
		},
		"ReferenceData": {"ReferenceItem": {"Key": "Occasion", "Value": "aaaa"}},
	}


def get_payment_request_response_payload(Amount=500):
	"""Response received after successfully calling the stk push process request API."""

	CheckoutRequestID = frappe.utils.random_string(10)

	return {
		"MerchantRequestID": "8071-27184008-1",
		"CheckoutRequestID": CheckoutRequestID,
		"ResultCode": 0,
		"ResultDesc": "The service request is processed successfully.",
		"CallbackMetadata": {
			"Item": [
				{"Name": "Amount", "Value": Amount},
				{"Name": "MpesaReceiptNumber", "Value": "LGR7OWQX0R"},
				{"Name": "TransactionDate", "Value": 20201006113336},
				{"Name": "PhoneNumber", "Value": 254723575670},
			]
		},
	}


def get_payment_callback_payload(
	Amount=500, CheckoutRequestID="ws_CO_061020201133231972", MpesaReceiptNumber="LGR7OWQX0R"
):
	"""Response received from the server as callback after calling the stkpush process request API."""
	return {
		"Body": {
			"stkCallback": {
				"MerchantRequestID": "19465-780693-1",
				"CheckoutRequestID": CheckoutRequestID,
				"ResultCode": 0,
				"ResultDesc": "The service request is processed successfully.",
				"CallbackMetadata": {
					"Item": [
						{"Name": "Amount", "Value": Amount},
						{"Name": "MpesaReceiptNumber", "Value": MpesaReceiptNumber},
						{"Name": "Balance"},
						{"Name": "TransactionDate", "Value": 20170727154800},
						{"Name": "PhoneNumber", "Value": 254721566839},
					]
				},
			}
		}
	}


def get_account_balance_callback_payload():
	"""Response received from the server as callback after calling the account balance API."""
	return {
		"Result": {
			"ResultType": 0,
			"ResultCode": 0,
			"ResultDesc": "The service request is processed successfully.",
			"OriginatorConversationID": "16470-170099139-1",
			"ConversationID": "AG_20200927_00007cdb1f9fb6494315",
			"TransactionID": "OIR0000000",
			"ResultParameters": {
				"ResultParameter": [
					{"Key": "AccountBalance", "Value": "Working Account|KES|481000.00|481000.00|0.00|0.00"},
					{"Key": "BOCompletedTime", "Value": 20200927234123},
				]
			},
			"ReferenceData": {
				"ReferenceItem": {
					"Key": "QueueTimeoutURL",
					"Value": "https://internalsandbox.safaricom.co.ke/mpesa/abresults/v1/submit",
				}
			},
		}
	}

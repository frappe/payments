from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.templates.pages import stripe_checkout


class TestStripeCheckout(FrappeTestCase):
	def test_subscription_amount_shows_billing_cycle(self):
		self.assertTrue(self.get_amount_for_plan("Month", 1).endswith("1,000.00 per Month"))
		self.assertTrue(self.get_amount_for_plan("Week", 2).endswith("1,000.00 per 2-Week period"))

	def test_subscription_without_plans_shows_plain_amount(self):
		self.assertTrue(self.get_checkout_amount(frappe.generate_hash()).endswith("1,000.00"))

	def get_amount_for_plan(self, interval, count):
		plan = frappe.new_doc("Subscription Plan")
		plan.update(
			{
				"plan_name": f"_Test Checkout {count} {interval}",
				"item": "_Test Checkout Item",
				"currency": "INR",
				"price_determination": "Fixed Rate",
				"cost": 1000,
				"billing_interval": interval,
				"billing_interval_count": count,
			}
		)
		plan.flags.ignore_links = True
		plan.insert()

		request = frappe.generate_hash()
		row = frappe.new_doc("Subscription Plan Detail")
		row.update(
			{
				"parent": request,
				"parenttype": "Payment Request",
				"parentfield": "subscription_plans",
				"plan": plan.name,
				"qty": 1,
			}
		)
		row.db_insert()
		return self.get_checkout_amount(request)

	def get_checkout_amount(self, request):
		form_dict = frappe._dict(
			{
				"amount": 1000,
				"title": "Shop",
				"description": "Hosting",
				"reference_doctype": "Payment Request",
				"reference_docname": request,
				"payer_name": "Acme",
				"payer_email": "acme@example.com",
				"currency": "INR",
				"payment_gateway": "Stripe-Shop",
			}
		)
		context = frappe._dict()
		with (
			patch.object(frappe.local, "form_dict", form_dict),
			patch.object(stripe_checkout, "is_a_subscription", return_value=True),
		):
			stripe_checkout.get_context(context)

		return context.amount

import frappe


def execute():
	# the old default asked to click on a link it never had, an empty message uses the one with the link
	frappe.db.set_value(
		"Payment Gateway Account",
		{"message": "Please click on the link below to make your payment"},
		"message",
		None,
		update_modified=False,
	)

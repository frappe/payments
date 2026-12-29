import frappe


def execute():
	if "erpnext" not in frappe.get_installed_apps():
		return

	if not all(
		frappe.db.has_column("Payment Request", column) for column in ("payment_channel", "phone_number")
	):
		return

	# phone requests made before the Phone Number field was used carry the number in To
	PR = frappe.qb.DocType("Payment Request")
	(
		frappe.qb.update(PR)
		.set(PR.phone_number, PR.email_to)
		.where(
			(PR.payment_channel == "Phone")
			& (PR.phone_number.isnull() | (PR.phone_number == ""))
			& (PR.email_to.notnull())
			& (PR.email_to != "")
			& PR.email_to.not_like("%@%")
		)
	).run()

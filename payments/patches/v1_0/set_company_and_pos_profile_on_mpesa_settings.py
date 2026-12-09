import frappe


def execute():
	"""Backfill Mpesa Settings.company and ensure each company has its M-Pesa POS Profile.

	Idempotent: safe to re-run. Existing company values and profiles are left untouched;
	a profile that cannot be built yet (missing Company defaults) is reported to the
	Error Log instead of failing the migration.
	"""
	from payments.payment_gateways.doctype.mpesa_settings.mpesa_settings import (
		ensure_pos_profile_for_company,
	)

	default_company = frappe.db.get_single_value("Global Defaults", "default_company")

	for name in frappe.get_all("Mpesa Settings", pluck="name"):
		current = frappe.db.get_value("Mpesa Settings", name, "company")
		company = current or default_company
		if not company:
			continue

		if current != company:
			frappe.db.set_value("Mpesa Settings", name, "company", company, update_modified=False)

		try:
			ensure_pos_profile_for_company(company, f"Mpesa-{name}")
		except Exception:
			frappe.log_error(title="M-Pesa POS Profile", message=frappe.get_traceback())
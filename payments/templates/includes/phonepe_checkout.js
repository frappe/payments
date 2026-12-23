frappe.provide("phonepe");

$(document).ready(function () {
	var payment_url = "{{ payment_url or '' }}";
	var token = "{{ token or '' }}";

	if (!payment_url) {
		return;
	}

	if (window.PhonePeCheckout && window.PhonePeCheckout.transact) {
		window.PhonePeCheckout.transact({
			tokenUrl: payment_url,
			type: "IFRAME",
			callback: function (response) {
				if (response === "USER_CANCEL") {
					phonepe.handle_cancel(token);
				} else {
					phonepe.make_payment_log(response, token);
				}
			},
		});
	} else {
		window.location.href = payment_url;
	}
});

phonepe.make_payment_log = function (response, token) {
	$(".phonepe-loading").addClass("hidden");
	$(".phonepe-confirming").removeClass("hidden");

	frappe.call({
		method: "payments.templates.pages.phonepe_checkout.make_payment",
		freeze: true,
		headers: { "X-Requested-With": "XMLHttpRequest" },
		args: {
			token: token,
			response: response || "",
		},
		callback: function (r) {
			if (r.message && r.message.redirect_to) {
				window.location.href = r.message.redirect_to;
			} else {
				window.location.href = "/payment-failed";
			}
		},
	});
};

phonepe.handle_cancel = function (token) {
	frappe.call({
		method: "payments.payment_gateways.doctype.phonepe_settings.phonepe_settings.order_payment_failure",
		args: {
			integration_request: token,
			params: { reason: "USER_CANCEL" },
		},
		callback: function () {
			window.location.href = "/payment-failed";
		},
	});
};

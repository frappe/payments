var nano_checking = false;

function check_nano_payment() {
	if (nano_checking) {
		return;
	}
	nano_checking = true;
	frappe.call({
		method: "payments.templates.pages.nano_checkout.check_payment",
		headers: { "X-Requested-With": "XMLHttpRequest" },
		args: {
			token: "{{ token }}",
		},
		callback: function (r) {
			nano_checking = false;
			$(".outcome > div").hide();
			if (r.message && r.message.status == "Completed") {
				clearInterval(nano_timer);
				$("#nano-check").hide();
				$(".success").show();
				setTimeout(function () {
					window.location.href = r.message.redirect_to;
				}, 2000);
			} else if (r.message && r.message.status == "Error") {
				$(".error").show();
			} else {
				$(".pending").show();
			}
		},
		error: function () {
			nano_checking = false;
		},
	});
}

var nano_timer = setInterval(check_nano_payment, 5000);

frappe.ready(function () {
	$("#nano-check")
		.off("click")
		.on("click", function (e) {
			e.preventDefault();
			check_nano_payment();
		});
});

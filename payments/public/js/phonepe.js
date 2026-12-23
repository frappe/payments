/* HOW-TO

PhonePe Payment

1. 	Include checkout script in your code
	{{ include_script('/assets/payments/js/phonepe.js') }}

2.	Create the Order controller in your backend
	def get_phonepe_order(self):
		controller = get_payment_gateway_controller("PhonePe")

		payment_details = {
			"amount": 300,
			...
			"reference_doctype": "Conference Participant",
			"reference_docname": self.name,
			...
			"receipt": self.name
		}

		return controller.create_order(**payment_details)

3. 	Initiate the payment in client using checkout API
	function make_payment(ticket) {
		var options = {
			"name": "<CHECKOUT MODAL TITLE>",
			"description": "<CHECKOUT MODAL DESCRIPTION>",
			"doctype": "<REFERENCE DOCTYPE>",
			"docname": "<REFERENCE DOCNAME>"
		};

		var phonepe = new frappe.checkout.phonepe(options);
		phonepe.on_open = () => {
			// Script to run when PhonePe checkout modal opens
		};
		phonepe.on_success = () => {
			// Script to run on payment success
		};
		phonepe.on_fail = () => {
			// Script to run on payment failure
		};
		phonepe.init(); // Creates the order and opens the PhonePe IFrame modal
	}
*/

frappe.provide("frappe.checkout");

frappe.require("https://mercury.phonepe.com/web/bundle/checkout.js").then(() => {
  frappe.checkout.phonepe = class PhonePeCheckout {
    constructor(opts) {
      Object.assign(this, opts);
    }

    init() {
      frappe.run_serially([
        () => this.make_order(),
        () => this.prepare_options(),
        () => this.show(),
      ]);
    }

    show() {
      if (!this.order || !this.order.redirect_url) {
        const error = { error: "Missing PhonePe redirect URL" };
        if (this.order && this.order.integration_request) {
          this.order_fail(error);
        } else {
          this.on_fail && this.on_fail(error);
        }
        return;
      }

      this.on_open && this.on_open(this.order);

      if (window.PhonePeCheckout && window.PhonePeCheckout.transact) {
        window.PhonePeCheckout.transact({
          tokenUrl: this.order.redirect_url,
          type: "IFRAME",
          callback: (response) => {
            if (response === "USER_CANCEL") {
              this.order_fail({ reason: "USER_CANCEL" });
            } else {
              this.order_success({ phonepe_response: response });
            }
          },
        });
      } else {
        window.location.href = this.order.redirect_url;
      }
    }

    make_order() {
      return new Promise((resolve, reject) => {
        frappe
          .call(
            "payments.payment_gateways.doctype.phonepe_settings.phonepe_settings.get_order",
            {
              doctype: this.doctype,
              docname: this.docname,
            }
          )
          .then((res) => {
            this.order = res.message;
            resolve(true);
          })
          .catch((err) => {
            this.on_fail && this.on_fail(err);
            reject(err);
          });
      });
    }

    prepare_options() {
      this.options = {
        amount: this.order && this.order.amount_due,
        currency: (this.order && this.order.currency) || "INR",
        name: this.name,
        description: this.description,
        order_id: this.order && this.order.id,
        redirect_url: this.order && this.order.redirect_url,
      };
    }

    order_success(response) {
      return frappe
        .call(
          "payments.payment_gateways.doctype.phonepe_settings.phonepe_settings.order_payment_success",
          {
            integration_request: this.order.integration_request,
            params: response || {},
          }
        )
        .then((res) => {
          this.on_success && this.on_success(res.message);
          return res;
        });
    }

    order_fail(response) {
      return frappe
        .call(
          "payments.payment_gateways.doctype.phonepe_settings.phonepe_settings.order_payment_failure",
          {
            integration_request: this.order.integration_request,
            params: response || {},
          }
        )
        .then((res) => {
          this.on_fail && this.on_fail(response);
          return res;
        });
    }
  };
});

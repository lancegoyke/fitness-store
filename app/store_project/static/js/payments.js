// Store checkout (Programs/Books): the Purchase button asks the server for a
// Stripe Checkout Session and sends the browser to its hosted page.
//
// It redirects to the session's `url` rather than calling
// `stripe.redirectToCheckout`, which Stripe.js removed in the clover release;
// a plain redirect is Stripe's documented replacement (#776). When the server
// can't start checkout it answers non-200 with `{"error": ...}`, shown here.
(function (root) {
  "use strict";

  const ERROR_MESSAGE = "Could not start checkout. Please try again.";

  async function startCheckout(button, { fetchFn, redirect, showError }) {
    const url =
      "/payments/create-checkout-session/?" +
      new URLSearchParams({
        productSlug: button.dataset.productSlug,
        productType: button.dataset.productType,
      });
    let data = {};
    try {
      const response = await fetchFn(url);
      data = await response.json();
      if (response.ok && data.url) {
        redirect(data.url);
        return;
      }
    } catch (error) {
      // Network failure, or a non-JSON body such as the login page after the
      // session expired: fall through to the generic message.
    }
    showError(data.error || ERROR_MESSAGE);
  }

  function init(root) {
    const doc = root.document;
    // No Purchase button when the customer already owns the product.
    const button = doc && doc.querySelector("#submitButton");
    if (!button) return;
    button.addEventListener("click", () =>
      startCheckout(button, {
        fetchFn: (url) => root.fetch(url),
        redirect: (url) => root.location.assign(url),
        showError: (message) => root.alert(message),
      }),
    );
  }

  if (typeof document !== "undefined" && document.addEventListener) {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", () => init(root));
    } else {
      init(root);
    }
  }

  // Test hook for Node-based runners (vitest); skipped in the browser.
  if (typeof module !== "undefined" && module.exports) {
    module.exports = { startCheckout, init, ERROR_MESSAGE };
  }
})(typeof window !== "undefined" ? window : this);

// Tests for the store's Purchase button
// (app/store_project/static/js/payments.js, #776).

import { startCheckout, init, ERROR_MESSAGE } from "../app/store_project/static/js/payments.js";

function purchaseButton() {
  document.body.innerHTML = `
    <button id="submitButton" data-product-type="program" data-product-slug="red-week">
      Purchase!
    </button>`;
  return document.getElementById("submitButton");
}

function respond(status, body) {
  return vi.fn().mockResolvedValue({
    ok: status >= 200 && status < 300,
    status,
    json: () => Promise.resolve(body),
  });
}

function deps(fetchFn) {
  return { fetchFn, redirect: vi.fn(), showError: vi.fn() };
}

describe("startCheckout", () => {
  it("asks for a session for this product and redirects to its hosted url", async () => {
    const d = deps(respond(200, { sessionId: "cs_1", url: "https://checkout.stripe.com/c/pay/cs_1" }));

    await startCheckout(purchaseButton(), d);

    const requested = new URL(d.fetchFn.mock.calls[0][0], "http://localhost");
    expect(requested.pathname).toBe("/payments/create-checkout-session/");
    expect(requested.searchParams.get("productSlug")).toBe("red-week");
    expect(requested.searchParams.get("productType")).toBe("program");
    expect(d.redirect).toHaveBeenCalledWith("https://checkout.stripe.com/c/pay/cs_1");
    expect(d.showError).not.toHaveBeenCalled();
  });

  it("shows the server's error and stays put when Stripe fails (502)", async () => {
    const d = deps(respond(502, { error: "Could not start checkout. Please try again." }));

    await startCheckout(purchaseButton(), d);

    expect(d.redirect).not.toHaveBeenCalled();
    expect(d.showError).toHaveBeenCalledWith("Could not start checkout. Please try again.");
  });

  it("shows an error when a 200 carries no url", async () => {
    const d = deps(respond(200, { error: "boom" }));

    await startCheckout(purchaseButton(), d);

    expect(d.redirect).not.toHaveBeenCalled();
    expect(d.showError).toHaveBeenCalledWith("boom");
  });

  it("falls back to a generic message on a network failure", async () => {
    const d = deps(vi.fn().mockRejectedValue(new TypeError("Failed to fetch")));

    await startCheckout(purchaseButton(), d);

    expect(d.redirect).not.toHaveBeenCalled();
    expect(d.showError).toHaveBeenCalledWith(ERROR_MESSAGE);
  });

  it("falls back to a generic message when the body isn't JSON (e.g. a login page)", async () => {
    const fetchFn = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: () => Promise.reject(new SyntaxError("Unexpected token <")),
    });
    const d = deps(fetchFn);

    await startCheckout(purchaseButton(), d);

    expect(d.redirect).not.toHaveBeenCalled();
    expect(d.showError).toHaveBeenCalledWith(ERROR_MESSAGE);
  });
});

describe("init", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("does nothing when there is no Purchase button (already owned)", () => {
    document.body.innerHTML = "<p>You own this.</p>";
    expect(() => init(window)).not.toThrow();
  });

  it("wires the Purchase button to start checkout on click", async () => {
    const fetchFn = respond(502, { error: "nope" });
    vi.stubGlobal("fetch", fetchFn);
    const alertFn = vi.fn();
    vi.stubGlobal("alert", alertFn);
    const button = purchaseButton();

    init(window);
    button.click();
    await vi.waitFor(() => expect(alertFn).toHaveBeenCalledWith("nope"));

    expect(fetchFn).toHaveBeenCalledTimes(1);
  });
});

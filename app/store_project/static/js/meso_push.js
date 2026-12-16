/* Meso — athlete web-push subscription (athlete slice Phase 4b, decision S3/S7).
 *
 * Pairs with the service worker's `push` handler: requests notification
 * permission (on a user gesture via mesoEnablePush()), subscribes through the
 * PushManager with the server's VAPID applicationServerKey, and POSTs the
 * resulting subscription to /meso/api/me/push/subscribe/. Config (URLs, CSRF,
 * whether push is enabled) is read from the #meso-pwa-config span; the VAPID key
 * from the meso-vapid-key meta. When push is disabled or unsupported, every
 * entry point is an inert no-op so the page still installs + logs offline.
 *
 * Also reports the permission prompt's answer through the client beacon
 * (window.mesoTrack, #509 slice 3, meso_track.js — loaded before this file)
 * so the product-analytics dashboard can see grant/deny rates, without this
 * file knowing anything about the beacon beyond calling the global.
 */
(function () {
  const cfg = document.getElementById("meso-pwa-config");
  if (!cfg) return;

  const pushEnabled = cfg.dataset.pushEnabled === "1";
  const subscribeUrl = cfg.dataset.subscribeUrl;
  const csrf = cfg.dataset.csrf || "";
  const keyMeta = document.querySelector('meta[name="meso-vapid-key"]');
  const vapidKey = keyMeta ? keyMeta.content : "";

  function supported() {
    return (
      pushEnabled &&
      !!vapidKey &&
      "serviceWorker" in navigator &&
      "PushManager" in window &&
      "Notification" in window
    );
  }

  // base64url VAPID key → the Uint8Array applicationServerKey expects.
  function urlBase64ToUint8Array(base64String) {
    const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
    const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
    const raw = atob(base64);
    const output = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; ++i) output[i] = raw.charCodeAt(i);
    return output;
  }

  // True when the browser's subscription was made with a different VAPID key
  // than the page carries, i.e. the server's key was rotated. The push service
  // rejects every push to such a subscription (a 403 the server doesn't prune),
  // so it must be replaced rather than re-posted. A browser that doesn't expose
  // the key is assumed to match (the previous behaviour).
  function madeWithOtherKey(sub, keyBytes) {
    const used = sub.options && sub.options.applicationServerKey;
    if (!used) return false;
    const have = new Uint8Array(used);
    if (have.length !== keyBytes.length) return true;
    for (let i = 0; i < have.length; ++i) {
      if (have[i] !== keyBytes[i]) return true;
    }
    return false;
  }

  async function subscribe() {
    const reg = await navigator.serviceWorker.ready;
    const keyBytes = urlBase64ToUint8Array(vapidKey);
    let sub = await reg.pushManager.getSubscription();
    if (sub && madeWithOtherKey(sub, keyBytes)) {
      await sub.unsubscribe();
      sub = null;
    }
    if (!sub) {
      sub = await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: keyBytes,
      });
    }
    await fetch(subscribeUrl, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
      body: JSON.stringify(sub.toJSON()),
    });
    return sub;
  }

  // Defensive read: storage can be absent or throw (Safari private mode).
  function dismissed(key) {
    if (!key) return false;
    try {
      return window.localStorage.getItem(key) === "1";
    } catch (e) {
      return false;
    }
  }

  function refreshCta() {
    const cta = document.getElementById("meso-push-cta");
    if (!cta) return;
    // Only offer the prompt when push is usable and the user hasn't decided yet.
    // The card wrapper (data-prompt-priority) is what hides; the prompt
    // coordinator in meso_onboarding.js decides whether it is the one shown.
    const box = cta.closest("[data-prompt-priority]") || cta;
    // Honour the card's own dismissal here, not only in the coordinator: if
    // meso_onboarding.js is slow or blocked, a card the athlete already waved
    // away must not come back (#669).
    box.hidden = !(
      supported() &&
      Notification.permission === "default" &&
      !dismissed(box.dataset.promptDismissKey)
    );
    window.dispatchEvent(new Event("meso:prompts-changed"));
  }

  // One answer, one run. Chrome's permission prompt is a non-modal omnibox
  // bubble: the page stays live under it, so a second tap on the CTA (or a
  // mobile double-tap, or a second `mesoEnablePush()` call) starts a second
  // `enable()` while the first is still awaiting the SAME prompt. Both would
  // sample `before === "default"`, both would resolve off the one "Allow", and
  // one answer would be reported twice — and subscribed twice. The guard is
  // not cleared on failure within a page load; a retry is a reload away.
  let answering = false;

  // The gesture-driven entry point (wired to the "Enable notifications" button).
  async function enable() {
    if (!supported()) return;
    if (answering) return;
    answering = true;
    // Captured before the prompt: requestPermission() resolves immediately
    // with no prompt shown when the athlete already decided (granted/denied)
    // on an earlier visit, so "before" is how we tell an actual answer just
    // now from a no-op re-check.
    const before = Notification.permission;
    let permission;
    try {
      permission = await Notification.requestPermission();
    } catch (e) {
      console.error("Meso push permission failed", e);
      return;
    }
    // Report only when the athlete actually answered a prompt that just
    // appeared (before === "default"); a page load, or a second call after
    // they already decided, reports nothing (#509 slice 3). "default" is
    // itself a legitimate result value — Chrome leaves the permission at
    // "default" when the prompt is dismissed without a choice — which is why
    // it's in the beacon's accepted value set (analytics/beacon.py).
    if (before === "default" && window.mesoTrack) {
      window.mesoTrack("push_permission", { result: permission });
    }
    if (permission === "granted") {
      try {
        await subscribe();
      } catch (e) {
        console.error("Meso push subscribe failed", e);
      }
    }
    refreshCta();
  }
  window.mesoEnablePush = enable;

  if (supported()) {
    // An existing grant: keep the device's subscription current on each load.
    if (Notification.permission === "granted") {
      subscribe().catch((e) => console.error("Meso push refresh failed", e));
    }
    const cta = document.getElementById("meso-push-cta");
    if (cta) cta.addEventListener("click", enable);
    refreshCta();
  }
})();

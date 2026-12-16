// Tests for the athlete push permission + subscribe flow
// (app/store_project/static/js/meso_push.js).
//
// Focus: the permission-report gate added in #509 slice 3 — enable() must
// report the permission answer through window.mesoTrack exactly once, and
// only when the athlete just answered a prompt that appeared (i.e.
// Notification.permission was "default" *before* requestPermission() was
// called). A page load with an already-decided permission, or a repeat call
// after the athlete decided, must report nothing.
//
// Also covers the `answering` in-flight guard (#509 hardening): Chrome's
// permission prompt is a non-modal omnibox bubble, so the page stays live
// under it and a second tap on the CTA can start a second enable() call
// while the first is still awaiting the SAME prompt. Without the guard both
// calls would sample `before === "default"` and both would resolve off the
// one "Allow", reporting (and subscribing) twice.
//
// meso_push.js's IIFE reads its config (and bails out entirely with no
// #meso-pwa-config span) once, when the script executes — unlike
// meso_track.js, which reads lazily per call and so can be statically
// imported the way meso_onboarding.test.js imports its subject. Here the DOM
// and window stubs have to exist *before* the module runs, so each test sets
// them up first, then `vi.resetModules()` + a fresh dynamic `import()` runs
// the IIFE against that state (the technique this file's own author notes
// call for).

const MODULE_PATH = "../app/store_project/static/js/meso_push.js";

// A push config that makes supported() true: push enabled, a valid-shaped
// (decodable) base64url VAPID key — enable()'s "granted" path runs it
// through urlBase64ToUint8Array/atob for real — and
// serviceWorker/PushManager/Notification all present.
const FAKE_VAPID_KEY =
  "BAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQ";

function setConfig() {
  document.body.innerHTML =
    '<span id="meso-pwa-config" hidden ' +
    'data-subscribe-url="/meso/api/me/push/subscribe/" ' +
    'data-csrf="tok" ' +
    'data-push-enabled="1"></span>' +
    `<meta name="meso-vapid-key" content="${FAKE_VAPID_KEY}">`;
}

// supported() only checks `'serviceWorker' in navigator` / `'PushManager' in
// window` — existence, not behaviour — but enable() does drive a real
// subscribe() through them on a "granted" answer, so the stubs are wired
// enough for that to resolve quietly rather than dangle/throw.
function stubPushPlumbing() {
  Object.defineProperty(window.navigator, "serviceWorker", {
    configurable: true,
    value: {
      ready: Promise.resolve({
        pushManager: {
          getSubscription: async () => null,
          subscribe: async () => ({ toJSON: () => ({}) }),
        },
      }),
    },
  });
  window.PushManager = function () {};
  global.fetch = vi.fn().mockResolvedValue({ ok: true, status: 204 });
}

function stubNotification(initialPermission, resolvedPermission) {
  window.Notification = {
    permission: initialPermission,
    requestPermission: vi.fn().mockImplementation(async () => {
      window.Notification.permission = resolvedPermission;
      return resolvedPermission;
    }),
  };
}

async function loadEnable() {
  await import(MODULE_PATH);
  return window.mesoEnablePush;
}

beforeEach(() => {
  vi.resetModules();
  vi.restoreAllMocks();
  document.body.innerHTML = "";
  delete window.Notification;
  delete window.PushManager;
  delete window.mesoTrack;
  delete window.mesoEnablePush;
});

describe("enable(): permission reporting (#509 slice 3)", () => {
  it("reports the result exactly once when the prompt started at 'default'", async () => {
    setConfig();
    stubPushPlumbing();
    stubNotification("default", "denied");
    window.mesoTrack = vi.fn().mockResolvedValue();
    const enable = await loadEnable();

    await enable();

    expect(window.mesoTrack).toHaveBeenCalledTimes(1);
    expect(window.mesoTrack).toHaveBeenCalledWith("push_permission", {
      result: "denied",
    });
  });

  it("reports the granted result too, when the prompt started at 'default'", async () => {
    setConfig();
    stubPushPlumbing();
    stubNotification("default", "granted");
    window.mesoTrack = vi.fn().mockResolvedValue();
    const enable = await loadEnable();

    await enable();

    expect(window.mesoTrack).toHaveBeenCalledTimes(1);
    expect(window.mesoTrack).toHaveBeenCalledWith("push_permission", {
      result: "granted",
    });
  });

  it("reports nothing when permission was already granted before the call", async () => {
    setConfig();
    stubPushPlumbing();
    stubNotification("granted", "granted");
    window.mesoTrack = vi.fn().mockResolvedValue();
    const enable = await loadEnable();

    await enable();

    expect(window.mesoTrack).not.toHaveBeenCalled();
  });

  it("reports nothing when permission was already denied before the call", async () => {
    setConfig();
    stubPushPlumbing();
    stubNotification("denied", "denied");
    window.mesoTrack = vi.fn().mockResolvedValue();
    const enable = await loadEnable();

    await enable();

    expect(window.mesoTrack).not.toHaveBeenCalled();
  });

  it("does not report a second time on a repeat enable() after the athlete decided", async () => {
    setConfig();
    stubPushPlumbing();
    stubNotification("default", "granted");
    window.mesoTrack = vi.fn().mockResolvedValue();
    const enable = await loadEnable();

    await enable(); // default -> granted: reports once
    // Already decided AND the `answering` guard is still set — it isn't
    // cleared on success within a page load, so either fact alone would
    // block this repeat call.
    await enable();

    expect(window.mesoTrack).toHaveBeenCalledTimes(1);
  });

  it("is a no-op, not a throw, when window.mesoTrack isn't defined", async () => {
    setConfig();
    stubPushPlumbing();
    stubNotification("default", "denied");
    const enable = await loadEnable();

    await enable(); // must not throw even though window.mesoTrack is undefined
  });
});

describe("enable(): the in-flight guard for a second call before the first resolves", () => {
  // Pins the `answering` guard: a second enable() fired WITHOUT awaiting the
  // first (the double-tap / non-modal-bubble scenario) must not double the
  // work. The first call's synchronous prefix (through `answering = true`)
  // runs before the second call is even made, so the second call returns
  // immediately without touching Notification.requestPermission again.
  it("reports the permission exactly once and subscribes at most once when called twice without awaiting the first", async () => {
    setConfig();
    stubPushPlumbing();
    stubNotification("default", "granted");
    window.mesoTrack = vi.fn().mockResolvedValue();
    const enable = await loadEnable();

    const first = enable();
    const second = enable(); // fired before `first` has resolved
    await Promise.all([first, second]);

    expect(window.Notification.requestPermission).toHaveBeenCalledTimes(1);
    expect(window.mesoTrack).toHaveBeenCalledTimes(1);
    expect(window.mesoTrack).toHaveBeenCalledWith("push_permission", {
      result: "granted",
    });
    expect(global.fetch).toHaveBeenCalledTimes(1); // the subscribe POST, not doubled
  });
});

describe("subscribe(): a rotated VAPID key", () => {
  // A browser subscription is bound to the applicationServerKey it was made
  // with. After the server's VAPID key changes, the push service rejects every
  // push to an old-key subscription (403, which the server does not prune), so
  // re-POSTing the browser's existing subscription would silently end that
  // device's notifications. subscribe() must drop a subscription whose key
  // differs from the page's and make a fresh one with the current key.

  function keyBytes(b64url) {
    const padding = "=".repeat((4 - (b64url.length % 4)) % 4);
    const raw = atob((b64url + padding).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(raw, (c) => c.charCodeAt(0));
  }
  const OTHER_KEY = "BAUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQU";

  // An existing browser subscription; `key` is what options.applicationServerKey
  // reports (an ArrayBuffer, as in browsers), or undefined when not exposed.
  function existingSub(key) {
    return {
      endpoint: "https://push.example/old",
      options: key === undefined ? {} : { applicationServerKey: keyBytes(key).buffer },
      unsubscribe: vi.fn().mockResolvedValue(true),
      toJSON: () => ({ endpoint: "https://push.example/old" }),
    };
  }

  function stubWithExisting(sub) {
    const fresh = { toJSON: () => ({ endpoint: "https://push.example/new" }) };
    const pushManager = {
      getSubscription: vi.fn().mockResolvedValue(sub),
      subscribe: vi.fn().mockResolvedValue(fresh),
    };
    Object.defineProperty(window.navigator, "serviceWorker", {
      configurable: true,
      value: { ready: Promise.resolve({ pushManager }) },
    });
    window.PushManager = function () {};
    global.fetch = vi.fn().mockResolvedValue({ ok: true, status: 204 });
    return pushManager;
  }

  // The page-load refresh (permission already granted) runs subscribe() from
  // the IIFE without awaiting it; let its promise chain settle.
  async function loadAndSettle() {
    await import(MODULE_PATH);
    for (let i = 0; i < 10; i++) await Promise.resolve();
  }

  function postedEndpoint() {
    expect(global.fetch).toHaveBeenCalledTimes(1);
    return JSON.parse(global.fetch.mock.calls[0][1].body).endpoint;
  }

  it("re-subscribes with the page's key when the existing subscription used another key", async () => {
    setConfig();
    const old = existingSub(OTHER_KEY);
    const pm = stubWithExisting(old);
    stubNotification("granted", "granted");

    await loadAndSettle();

    expect(old.unsubscribe).toHaveBeenCalledTimes(1);
    expect(pm.subscribe).toHaveBeenCalledTimes(1);
    const opts = pm.subscribe.mock.calls[0][0];
    expect(Array.from(opts.applicationServerKey)).toEqual(Array.from(keyBytes(FAKE_VAPID_KEY)));
    expect(postedEndpoint()).toBe("https://push.example/new");
  });

  it("keeps and re-posts the existing subscription when its key matches", async () => {
    setConfig();
    const old = existingSub(FAKE_VAPID_KEY);
    const pm = stubWithExisting(old);
    stubNotification("granted", "granted");

    await loadAndSettle();

    expect(old.unsubscribe).not.toHaveBeenCalled();
    expect(pm.subscribe).not.toHaveBeenCalled();
    expect(postedEndpoint()).toBe("https://push.example/old");
  });

  it("keeps the existing subscription when the browser doesn't expose its key", async () => {
    setConfig();
    const old = existingSub(undefined);
    const pm = stubWithExisting(old);
    stubNotification("granted", "granted");

    await loadAndSettle();

    expect(old.unsubscribe).not.toHaveBeenCalled();
    expect(pm.subscribe).not.toHaveBeenCalled();
    expect(postedEndpoint()).toBe("https://push.example/old");
  });
});

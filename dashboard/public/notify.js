// "Notify me on this phone": Web Push through the dashboard's own service worker (/sw.js). The dashboard's watchdog
// sends a push with no content; the service worker then asks /api/notifications what is new and shows it, and a tap
// opens the page it is about. Notify.card() sits in Settings; Today shows a one-line nudge until this phone is subscribed.
(function (root) {
  "use strict";
  if (typeof document === "undefined") return;
  const ios = () => /iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const standalone = () => window.matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
  const supported = () => window.isSecureContext && "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
  const say = (text) => (typeof toast === "function" ? toast(text, 7000) : undefined);

  const el = (tag, attrs = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") n.className = v; else if (k === "text") n.textContent = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v); else n.setAttribute(k, v === true ? "" : v);
    }
    for (const c of kids.flat()) if (c !== null && c !== undefined && c !== false) n.append(c);
    return n;
  };

  /** A JSON call that reports {ok, status, body} instead of throwing (the push endpoints may not exist yet). */
  async function call(path, body) {
    const opts = body === undefined ? { credentials: "same-origin" }
      : { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
    try {
      const r = await fetch(path, opts);
      const json = (r.headers.get("Content-Type") || "").includes("json") ? await r.json().catch(() => null) : null;
      return { ok: r.ok && json !== null, status: r.status, body: json };
    } catch { return { ok: false, status: 0, body: null }; }
  }

  let keyCache = null;
  /** {publicKey, ntfy} from the dashboard, or null when it has no push endpoints yet. */
  async function key() {
    if (keyCache && Date.now() - keyCache.at < 60000) return keyCache.value;
    const r = await call("/api/push/key");
    const value = r.ok && r.body && typeof r.body === "object" ? { publicKey: r.body.publicKey || null, ntfy: Boolean(r.body.ntfy) } : null;
    keyCache = { at: Date.now(), value };
    return value;
  }
  const b64u = (s) => {
    const pad = "=".repeat((4 - (s.length % 4)) % 4);
    const raw = atob((s + pad).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(raw, (c) => c.charCodeAt(0));
  };
  const label = () => {
    const ua = navigator.userAgent;
    const device = /iPhone/.test(ua) ? "iPhone" : /iPad/.test(ua) ? "iPad" : /Android/.test(ua) ? "Android" : /Windows/.test(ua) ? "Windows" : /Mac/.test(ua) ? "Mac" : "Device";
    const browser = /Edg\//.test(ua) ? "Edge" : /Firefox\//.test(ua) ? "Firefox" : /Chrome\//.test(ua) ? "Chrome" : /Safari\//.test(ua) ? "Safari" : "Browser";
    return `${device} · ${browser}`;
  };
  async function current() {
    if (!supported()) return null;
    const reg = await navigator.serviceWorker.getRegistration("/");
    return reg ? reg.pushManager.getSubscription() : null;
  }

  /** Was this subscription made with the dashboard's current VAPID key? (A rotated key leaves the browser holding
      one the dashboard can no longer push to.) Unknown when the browser does not say: taken as current. */
  function sameKey(sub, publicKey) {
    const have = sub && sub.options && sub.options.applicationServerKey;
    if (!have || !publicKey) return true;
    const a = new Uint8Array(have), b = b64u(publicKey);
    return a.length === b.length && a.every((x, i) => x === b[i]);
  }

  const save = (sub) => {
    const j = sub.toJSON();
    return call("/api/push/subscribe", { endpoint: j.endpoint, keys: { p256dh: j.keys.p256dh, auth: j.keys.auth }, label: label() });
  };

  let synced = null;
  /** {supported, ios, standalone, permission, configured (true|false), ntfy, subscribed}. subscribed means this phone
      holds a subscription with the current key AND the dashboard has it: the dashboard drops one after 10 failed pushes
      or a 404/410, while the browser keeps its own copy. Once per page the local one is handed to the dashboard again
      (an idempotent upsert that also resets its failure count); if the dashboard does not take it, it is not 'On'. */
  async function status() {
    const k = await key();
    const out = { supported: supported(), ios: ios(), standalone: standalone(), permission: "Notification" in window ? Notification.permission : "default",
      configured: Boolean(k && k.publicKey), ntfy: Boolean(k && k.ntfy), subscribed: false };
    if (out.supported && out.configured) {
      try {
        const sub = await current();
        if (sub && sameKey(sub, k.publicKey)) {
          if (!synced || synced.endpoint !== sub.endpoint) synced = { endpoint: sub.endpoint, ok: (await save(sub)).ok };
          out.subscribed = synced.ok;
        }
      } catch { /* no registration yet */ }
    }
    return out;
  }

  /** Registers /sw.js, subscribes with the dashboard's VAPID key and hands the subscription to the dashboard. */
  async function subscribe() {
    if (!supported()) {
      throw new Error(ios() && !standalone() ? "On iPhone: Share > Add to Home Screen first, then open Index Engine from the Home Screen and turn this on there."
        : "This browser cannot show notifications.");
    }
    const k = await key();
    if (!k || !k.publicKey) throw new Error("Notifications are not set up on the dashboard yet.");
    const permission = await Notification.requestPermission();
    if (permission !== "granted") {
      throw new Error(permission === "denied" ? "Notifications are blocked for this site. Allow them in the browser's site settings, then try again."
        : "Notifications were not allowed.");
    }
    const reg = await navigator.serviceWorker.register("/sw.js", { scope: "/" });
    await navigator.serviceWorker.ready;
    let sub = await reg.pushManager.getSubscription();
    if (sub && !sameKey(sub, k.publicKey)) {               // made with a key the dashboard no longer has: start over
      try { await sub.unsubscribe(); } catch { /* it goes with the new one anyway */ }
      sub = null;
    }
    if (!sub) sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64u(k.publicKey) });
    const r = await save(sub);
    synced = { endpoint: sub.endpoint, ok: r.ok };
    if (!r.ok) throw new Error(`The dashboard did not save this phone: ${(r.body || {}).error || `HTTP ${r.status}`}`);
    return sub;
  }

  async function unsubscribe() {
    const sub = await current();
    synced = null;
    if (!sub) return false;
    await call("/api/push/unsubscribe", { endpoint: sub.endpoint });
    await sub.unsubscribe();
    return true;
  }

  async function test() {
    const r = await call("/api/push/test", {});
    if (!r.ok) throw new Error(`No test sent: ${(r.body || {}).error || `HTTP ${r.status}`}`);
    return r.body;
  }

  /** The Settings card: state, Turn on / Turn off, Send a test, and the iPhone hint. */
  function card() {
    const box = el("section", { class: "card stack", id: "notifications", "aria-labelledby": "notify-h" });
    const state = el("div", { class: "row small" }, el("span", { class: "dot" }), el("span", { text: "Checking this phone…" }));
    const actions = el("div", { class: "row" });
    const hint = el("p", { class: "tiny muted", text: "iPhone: Share > Add to Home Screen first, then open Index Engine from the Home Screen and turn this on there." });
    const setState = (tone, text) => state.replaceChildren(el("span", { class: `dot ${tone}` }), el("span", { text }));
    const button = (text, primary, fn) => el("button", { class: `btn ${primary ? "primary" : ""}`, type: "button", onclick: async (e) => {
      const b = e.currentTarget;
      b.disabled = true;
      try { await fn(); } catch (err) { say(err.message); } finally { b.disabled = false; paint(); }
    } }, text);
    const paint = async () => {
      const st = await status();
      const testBtn = button("Send a test", false, async () => { await test(); say("Test sent. It should arrive within a minute."); });
      if (!st.configured) {
        setState(st.ntfy ? "ok" : "", st.ntfy ? "Notifications go to your ntfy topic. Phone push is not set up on the dashboard yet."
          : "Not set up yet: the dashboard has no notification key. Once it does, turn it on here.");
        actions.replaceChildren(...(st.ntfy ? [testBtn] : []));
      } else if (!st.supported) {
        setState("warn", st.ios && !st.standalone ? "Add Index Engine to the Home Screen first: iPhone only allows notifications from there."
          : "This browser cannot show notifications.");
        actions.replaceChildren();
      } else if (st.permission === "denied") {
        setState("bad", "Blocked: allow notifications for this site in the browser's settings, then turn them on here.");
        actions.replaceChildren();
      } else if (st.subscribed) {
        setState("ok", "On for this phone.");
        actions.replaceChildren(testBtn, button("Turn off", false, async () => { await unsubscribe(); say("Notifications are off for this phone."); }));
      } else {
        setState("", "Off on this phone.");
        actions.replaceChildren(button("Turn on", true, async () => { await subscribe(); say("Notifications are on for this phone."); }), ...(st.ntfy ? [testBtn] : []));
      }
      hint.hidden = !(st.ios && !st.standalone);
    };
    box.append(el("h2", { id: "notify-h", text: "Notify me on this phone" }),
      el("p", { class: "small muted", text: "A notification when your PC goes silent, a daily run fails or something urgent comes up, and an evening digest. " +
        "A tap opens the page it is about. Quiet hours and the digest time are in Settings." }),
      state, actions, hint);
    paint().catch(() => setState("", "Could not check this phone."));
    return box;
  }

  // A tapped notification for a page the service worker cannot navigate itself arrives here as a message.
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.addEventListener("message", (e) => {
      const d = e.data || {};
      if (d.type !== "ie-open" || typeof d.url !== "string") return;
      try { const u = new URL(d.url, location.origin); if (u.origin === location.origin) location.assign(u.href); } catch { /* ignore a bad URL */ }
    });
  }

  root.Notify = Object.freeze({ card, subscribe, unsubscribe, test, status });
})(typeof window !== "undefined" ? window : globalThis);

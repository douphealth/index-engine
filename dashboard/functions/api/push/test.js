// "Send a test": POST /api/push/test {} -> {ok, id, channels, push: {sent, failed, removed}, ntfy: true|false|null}
// It goes through the same path as the watchdog's messages (a notifications row, then Web Push and ntfy). 409 when
// there is nowhere to send it yet.
import { handle, HttpError, json, readJson } from "../../../lib/http.js";
import { sendNotification, vapidConfigured } from "../../../lib/webpush.js";

export const onRequestPost = handle(async ({ request, env }) => {
  await readJson(request, 1024);
  const { n } = await env.DB.prepare("SELECT COUNT(*) AS n FROM push_subscriptions").first();
  if (!(vapidConfigured(env) && n) && !env.NTFY_URL) {
    throw new HttpError(409, vapidConfigured(env)
      ? "No phone is set up yet: tap 'Notify me on this phone' first."
      : "Notifications are not set up: store the VAPID keys as Worker secrets (npm run vapid) or set NTFY_URL.");
  }
  const t = Date.now();
  const sent = await sendNotification(env, {
    kind: "test", severity: "info", urgency: "normal", url: "/#/settings", dedupe_key: `test:${t}:${crypto.randomUUID().slice(0, 8)}`,
    title: "Test notification", body: "Index Engine notifications reach this device.",
  }, { now: t, origin: env.DASHBOARD_URL || new URL(request.url).origin });
  return json({ ok: true, id: sent.id, channels: sent.channels, push: sent.push, ntfy: sent.ntfy });
});

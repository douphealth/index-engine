// What a phone needs to turn on notifications: GET /api/push/key -> {publicKey: string | null, ntfy: bool}
// publicKey is the VAPID key PushManager.subscribe() takes (null until VAPID_PRIVATE_KEY and VAPID_PUBLIC_KEY are set
// as Worker secrets: `npm run vapid`); ntfy says whether an ntfy topic (NTFY_URL) gets the notifications too.
import { handle, json } from "../../../lib/http.js";
import { vapidConfigured } from "../../../lib/webpush.js";

export const onRequestGet = handle(async ({ env }) =>
  json({ publicKey: vapidConfigured(env) ? env.VAPID_PUBLIC_KEY : null, ntfy: Boolean(env.NTFY_URL) }));

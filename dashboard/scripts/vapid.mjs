// A fresh VAPID key pair for the dashboard's phone notifications (Web Push), and the commands that store it as Worker
// secrets. Run from dashboard/:  npm run vapid -- mailto:you@example.com
// The private key is shown once, here; it is never written to a file. Storing a new pair means every phone has to tap
// "Notify me on this phone" again.
import { webcrypto } from "node:crypto";

const { subtle } = webcrypto;
const b64url = (buf) => Buffer.from(buf).toString("base64url");

const subject = process.argv[2] || "mailto:you@example.com";
if (!/^(mailto:[^@\s]+@[^@\s]+|https:\/\/\S+)$/.test(subject)) {
  console.error(`The subject must be mailto:<your address> or an https URL, not ${JSON.stringify(subject)}.`);
  process.exit(2);
}

const pair = await subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"]);
const publicKey = b64url(await subtle.exportKey("raw", pair.publicKey));
const privateKey = b64url(await subtle.exportKey("pkcs8", pair.privateKey));

const put = (name, value) => [
  `npx wrangler secret put ${name} --config wrangler.worker.jsonc`,
  `    when asked, paste: ${value}`,
].join("\n");

console.log(`VAPID key pair for Index Engine notifications (subject ${subject})

VAPID_PUBLIC_KEY   ${publicKey}
VAPID_PRIVATE_KEY  ${privateKey}

Store them as secrets of the production Worker (from this folder):

${put("VAPID_PUBLIC_KEY", publicKey)}
${put("VAPID_PRIVATE_KEY", privateKey)}
${put("VAPID_SUBJECT", subject)}

Then open the dashboard on the phone and tap "Notify me on this phone" in Settings (iPhone: Share > Add to Home
Screen first, and open it from the home screen). Optional, as well or instead: an ntfy topic,
  npx wrangler secret put NTFY_URL --config wrangler.worker.jsonc
      when asked, paste: https://ntfy.sh/<a long random topic name>`);

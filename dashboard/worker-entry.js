// The production Worker (wrangler.worker.jsonc main): the dashboard, compiled from functions/ into dist/worker by
// `npm run build` (its default export has only fetch), plus the watchdog cron (triggers.crons, every 15 minutes),
// which the Pages Functions build cannot carry.
import pages from "./dist/worker/index.js";
import { runWatchdog } from "./lib/notify.js";

export default {
  fetch(request, env, ctx) {
    return pages.fetch(request, env, ctx);
  },
  scheduled(event, env, ctx) {
    ctx.waitUntil(runWatchdog(env, Date.now()));
  },
};

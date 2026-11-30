// Owner decisions on prune proposals (noindex / 301). The engine on the PC applies approved ones and undoes on request.
import { handle, HttpError, json, readJson, transition } from "../../lib/http.js";

// action: [allowed from-statuses, to-status]. Never approve, reject or reopen from undo_failed: the change is live.
const TRANSITIONS = {
  approve: [["proposed", "failed"], "approved"],      // never "rejected": Reopen brings a kept row back (UI-2)
  reject: [["proposed", "approved"], "rejected"],
  cancel: [["approved"], "proposed"],
  undo: [["applied", "undo_failed"], "undo"],    // undo_failed: the change is still live, so only a retried undo
  reopen: [["rejected", "failed", "undone"], "proposed"],
};

export const onRequestPost = handle(async ({ request, env }) => {
  const { id, ids, action } = (await readJson(request)) || {};
  if (!Object.hasOwn(TRANSITIONS, action)) throw new HttpError(400, "unknown action");
  const tr = TRANSITIONS[action];
  const list = (Array.isArray(ids) ? ids : [id]).map(String).slice(0, 200);
  const [from, to] = tr;
  return json({ ok: true, changed: await transition(env, "prune_proposals", list, from, to), status: to });
});

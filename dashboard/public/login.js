// Sign-in. Afterwards the owner lands where they were headed: the same-origin path in ?next= plus the #fragment the
// browser keeps across the redirect (a link to /#/prune?site=... arrives here as /login?next=%2F#/prune?site=..., or as
// plain /login#/prune?site=... from a server that does not add next yet).
// Anything that could leave this site (//host, a full URL, a backslash trick) goes to the home page instead.

/** The address to open after signing in. */
function nextTarget(search, hash, origin) {
  let path = "/";
  try {
    const next = new URLSearchParams(search || "").get("next") || "";
    if (next.startsWith("/") && !next.startsWith("//") && !next.includes("\\")) {
      const u = new URL(next, origin);
      // Check what the parser made of it: '/.//evil.com' or '/a/..//evil.com' resolve to the path '//evil.com', which
      // location.replace would read as a protocol-relative address on another host.
      const ok = u.origin === origin && u.pathname.startsWith("/") && !u.pathname.startsWith("//")
        && !u.pathname.includes("\\") && !/^\/login(\.html)?$/.test(u.pathname);
      if (ok) path = u.pathname + u.search;
    }
  } catch { path = "/"; }
  return path + (typeof hash === "string" && hash.startsWith("#") ? hash : "");
}

if (typeof document !== "undefined") {
  document.getElementById("f").addEventListener("submit", async (e) => {
    e.preventDefault();
    const err = document.getElementById("err");
    const btn = e.target.querySelector("button[type=submit]");
    err.textContent = "";
    btn.disabled = true;
    try {
      const r = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: document.getElementById("pw").value }),
      });
      if (r.ok) {
        const to = new URL(nextTarget(location.search, location.hash, location.origin), location.origin);
        return location.replace(to.origin === location.origin ? to.href : "/");
      }
      err.textContent = (await r.json().catch(() => ({}))).error || "Sign-in failed.";
    } catch {
      err.textContent = "Network error.";
    }
    btn.disabled = false;
  });
}

if (typeof module !== "undefined") module.exports = { nextTarget };

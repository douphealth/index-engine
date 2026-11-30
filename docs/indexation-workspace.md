# Pages view (`#/pages`)

Since 30 Nov 2026 the former Issues workspace is a page inside the dashboard: **Sites → Pages**, or `#/pages`. The old address `/workspace` still works: it redirects to `/#/pages` with a meta refresh (the dashboard's Content-Security-Policy allows no inline script). Its separate scripts and styles (`workspace.js`, `workspace.css`) are gone. The decisions are still made by `dashboard/public/workspace-model.js` (`IndexWorkspace`), which the page loads the first time it opens; `viewPages` in `dashboard/public/app.js` draws them.

It reads the same protected data as the rest of the dashboard: the summary, each site's URL table and the owner decisions in D1 (`url_state`). It adds no copy of any credential, no analytics store and no KV key.

## What it shows

Every URL that needs a look, worst first: availability problems (server errors, fetch failures), then broken pages, then exclusions and discovery or evidence gaps, then content, and by recorded clicks within each. Each card shows the page's title and address, its state, the site (when several are loaded), *Paused* or *Ignored* where that applies, whether the evidence is recent, and its clicks. The counts come from the engine's last upload, not from Google live.

Three counts at the top say what can be acted on, instead of one "need review" total. A tap on one shows only its pages; *Show all* goes back.
- **Broken:** pages that answer 4xx or 5xx, or fail to load.
- **Conflicts:** pages a sitemap lists although they are blocked (noindex, redirect, canonical elsewhere, robots, not HTML, or broken).
- **Your decision:** content only you can judge: unverified claims (`TRUST_RISK`), near-duplicates, Google choosing another URL.

Filters: the website (one site, or *All sites*), the issue type (*Availability*, *Broken pages*, *Review exclusions*, *Discovery / canonical*, *Content review*, *Missing evidence*, *Monitor indexed pages*), the workflow (*Needs review*, *Tracked follow-up*, *All loaded URLs*), a search over address, title, state and flags, *Include paused sites* (all-sites view only) and *Include ignored*. The list shows 20 cards at a time (10 on a phone) and *Show 20 more*. A link such as `#/pages?site=<domain>&focus=broken` opens it filtered (`site`, `group`, `mode`, `q`, `focus`).

## Loading

One site's table loads by default: the enabled site with the most broken and conflicting pages among those with at most 2,500 URLs, so a phone does not start with the biggest table. *All sites* loads the tables one after another and says how many are loaded and which are not; each table is kept until the engine uploads a new one (`table_at`). A site whose table could not be loaded is named, never counted as healthy, and an empty list then says it is not proof of no issues. Nothing reloads on a timer (the old workspace reloaded every 2 minutes).

## One page

A tap on a card opens, in place:
- the next action and the engine's reason, and a warning when the evidence is old (the page's audit older than 7 days, or the upload older than 36 hours);
- *Open page*, *Inspect in Search Console* (or *Search Console access* when the site has no property yet), *Links to this page*, *Traffic recovery* and *Full analysis* (the site's page, searched for this address);
- *Re-audit website*: after a confirmation, a measure-only run of that site, which re-fetches its pages and submits nothing and edits nothing in WordPress (the button is disabled for a paused site). Google inspection still follows the engine's own eligibility, schedule and quota;
- the recorded evidence, each with its date: crawl audit, HTTP response, canonical, robots for Google, Google inspection, verdict, coverage, Google's canonical, last crawl, whether the latest inspection failed (the earlier evidence is kept), your request, the latest applied link, and Google and Bing clicks with when they were read;
- the follow-up state, and buttons to ignore the URL or stop ignoring it, to record or remove a manual Search Console request, and to save a note.

*Export CSV* downloads the filtered rows (site, address, title, state, label, audit and inspection dates, Google verdict, reason, next action). A cell that starts with a formula character is neutralized.

## Evidence and follow-up

The engine's site tables carry the original audit, HTTP, canonical, Google inspection and click-source timestamps and the date of the latest applied link. An upload time never replaces those observation dates. Older tables still render: a missing timestamp or source is shown as *Not supplied*, never as a current check or as zero clicks.

Actions are kept apart from outcomes. A page's follow-up is one of: *No tracked intervention*; *Awaiting a later Google inspection*; *Follow-up evidence needs refreshing* (the later inspection is over 14 days old, or failed); *Inspected after action; not confirmed indexed*; *Indexed in a later inspection; causation unproven*. Nothing is marked resolved by a click or by a Bing or IndexNow submission. Recording a manual request sends nothing to Google, and a later indexed observation does not prove the action caused it.

Noindex, redirects, robots exclusions and canonicals elsewhere are shown for review: they can be intentional, and nothing here removes or rewrites them.

## Fresh evidence

The engine on the PC updates itself from `main` (README, *Self-update with automatic rollback*). `python indexengine.py publish` re-uploads the current local observations without crawling, submitting or changing a site; it does not make them fresh. For a measure-only re-crawl use *Re-audit website*, then check **Runs & logs** for the run and **Connections** for the connection check.

Never put Search Console JSON, Bing API keys, WordPress passwords or the engine token into the repository or the page scripts.

## Validation

- `npm test` in `dashboard/`: `tests/workspace.test.cjs` checks the model (priority order, missing evidence, exclusions as review items, paused and ignored URLs, foreign hosts and credentials in URLs, mismatched tables), and `tests/app-views.test.cjs` checks that `#/pages` and every other route draw.
- `python tests/qa_workspace_browser.py [--browser <path>]`: Chromium drives `#/pages` with synthetic fixtures under the production Content-Security-Policy, and checks that `/workspace` redirects to `#/pages`, that one site's table loads by default and *All sites* loads them one after another with coverage stated, the three counts and their filter, no page overflow at 375, 768 and 1440 px, 20 cards then 20 more, the exact safe options of *Re-audit website*, recovery from a failed note save, a manual request that never reads as verified indexing, reversible ignore, an untrusted title kept as text, 44 px buttons inside the screen at 375 px, and an expired session returning to the login page. Its screenshots (`qa-output/workspace-desktop-fixture.png`, `qa-output/workspace-mobile-fixture.png`) are test fixtures, not production data. CI runs it in the `browser` job.

Authenticated production access, the Windows scheduler and third-party property access can only be checked in their real environment.

## Rollback

The Pages view needs no migration, KV key or engine change of its own. To go back, revert the change that folded the workspace into the dashboard and let the validated deployment finish; `/workspace` then serves the earlier page again. Ignore decisions, notes and request records live in D1 `url_state` and are kept either way. Do not reset the database or remove owner decisions to roll back the interface.

## Boundaries

The Pages view is not a cloud replacement for the engine. It does not bulk-edit WordPress, bypass Google's indexing rules, guarantee crawling or indexing, or run site-specific recovery scripts. It shows the recorded evidence, one safe next action and what is still unverified.

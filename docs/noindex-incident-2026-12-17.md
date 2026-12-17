# Noindex incident: guard, cap, submission filter, restore list (17 Dec 2026)

## Evidence (read-only audit of `out/index_engine.db` on 17 Dec 2026, plus 40 live GETs)
- `prune_ops`: 197 noindex rules on 5 sites, all still `applied`: mysticaldigits.com 127, gearuptogrow.com 30,
  affiliatemarketingforsuccess.com 25, frenchyfab.com 11, micegoneguide.com 4. 90 of them went live between
  2026-12-07 10:20:48 and 10:28:29 UTC; then 30 (8 Dec), 25 (9 Dec), 25 (10 Dec), 15 (12 Dec), 6 (13 Dec), 6 (14 Dec).
  The cap was `DEFAULT_PER_DAY = 25` a site a day, counting only rules still `applied`.
- Among them 15 trust or utility pages (about, author, corrections/AI/cookie policy, terms, privacy, review methodology,
  editorial policy, safety disclaimer) and 8 pages whose last Google inspection before the rule said "Submitted and indexed".
- Live, 17 Dec (one plain GET per page, the engine's user agent): of the 15 trust pages, 11 still serve noindex (9 meta and header, 2 header only);
  mysticaldigits `about-alexios-papaioannou/` and `terms-and-conditions/` serve `X-Robots-Tag: noindex, follow` with a
  robots meta that says `index, follow`. The header comes from the helper's `template_redirect` hook
  (`engine/prune.py` HELPER_CODE: `header('X-Robots-Tag: noindex, follow', false)`), which fires on the rule alone; the
  meta goes through the SEO plugin's `wpseo_robots` / `wpseo_robots_array` / `wp_robots` filters at priority 99, so a later
  filter or a robots meta not built through them leaves it at `index` (which one does that on these two pages is not
  visible from outside: hypothesis). The old check (`served_noindex`) counted a header-only noindex as verified.
  micegoneguide's 4 pages serve `index,follow` and no header although the rules are recorded as applied.
- `submissions`: 31 mysticaldigits pages the engine had noindexed (9-14 Dec) were accepted by IndexNow on
  2026-12-16 08:47 UTC: `submit` trusted an audit read that predated the rule.
- `cleanup_ops`: 262 applied cleanup saves, each moving the post's modified date.
- Coordination: `coord-publish.yml` fails every hour: the repository has no `DASHBOARD_URL` / `ENGINE_TOKEN` secrets
  (only the Cloudflare ones), so `data/coord/` was never written and the siblings read this engine as "none".

## Changes
| # | Change | Where |
|---|--------|-------|
| 1 | Trust and navigation guard: never about, author, contact, privacy, terms, policy, legal, editorial, methodology, corrections, disclosure/disclaimer, safety, affiliate disclosure, cookie, accessibility pages (also posts named by their ending, e.g. `earnings-disclaimer`, or `our-…`, the common French/German/Spanish/Italian slugs, and any URL whose kind is unknown), the home page, or a page the navigation links to (a link outside the content on the home page, even when the text links there too, or on half the site's read pages; `links.in_nav`, addresses compared without scheme or www.). In the plan (`keep`), at proposal and right before writing. | `engine/noindex_guard.py`, `recovery.prune_plan`, `recovery.revalidate`, `prune.propose` |
| 2 | Evidence gates (AEO engine v6): sites under 50% indexed only (20+ verdicts); no Google click over the stored history; under 20 impressions in 90 days (Google + Bing); no Bing click; no GA4 session in 90 days (any channel); no known inbound link; never indexed with clicks; published 180+ days ago and unedited for 90 (sitemap lastmod); any missing source (search data, link report, GA4, verdicts, navigation) blocks the site, an unknown publication or edit date holds the page. Cap 5 a site in any 24 hours (was 25, settable to 100), undone rules counted; the weekly touch budget still spreads them over days. | `engine/noindex_guard.py`, `engine/prune.py`, dashboard Settings |
| 3 | Submission filter at the send: never a URL with a live engine noindex or redirect rule, a latest read that is not 200, redirected or noindex, no read, or a newer Google inspection that saw a noindex. Fails closed. | `submit.unsendable`, `submit.run` |
| 4 | Cleanup saves keep the modified date (`keep_modified`, as links since #42); a site without the helper gets no cleanup; restore/undo keep it where the helper can. | `engine/cleanup.py` |
| 5 | Restore list (dry run) and an owner-approved restore command that removes exactly the engine's own rule (meta and header together), with a backup of the site's rules and a live re-check; a page still noindex from another source is reported, never re-noindexed. Live checks report the meta and the header separately (`prune.robots_layers`). | `engine/noindex_restore.py`, `indexengine.py noindex-restore`, `docs/noindex-restore-2026-12-17.*` |
| 6 | The coordination document lists every live engine noindex (whatever its age) and those undone in 30 days, with today's guard verdict, in an optional `noindex` field; the publisher validates it. | `portfolio_coord.noindex_decisions`, `tools/coord_publish.py`, `contracts/portfolio-coord.v1.schema.json` |

## Restore list (dry run, 17 Dec 2026)
197 live engine noindex rules: **197 restore** (each fails a gate on known data), 0 unconfirmed, 0 keep. Per site:
affiliatemarketingforsuccess 25, frenchyfab 11, gearuptogrow 30, micegoneguide 4, mysticaldigits 127. The deciding gate:
192 of the 197 pages had GA4 visits in the 90 days to 15 Dec (2,065 sessions, up to 113 on one page); 15 are trust
pages (frenchyfab 3, gearuptogrow 2, micegoneguide 4, mysticaldigits 6); 13 are in the navigation (12 of them trust
pages, plus mysticaldigits `karmic-debt-number-calculator-13-14-16-19/`); all 4 micegoneguide rules sit on a site 61%
indexed. One page fails only the edit gate (frenchyfab `french-bulldog-therapy-dogs/`, edited under 90 days before its
rule; that edit may be one of this engine's own re-dating cleanup saves). 8 pages were "Submitted and indexed".
Age and last edit are judged as of the rule (the newest WordPress save seen before it); search evidence is today's.
The navigation flag in the database predates `links.in_nav`: a menu link that is also in the text shows from the next
audit on. Live readings (40 GETs, trust pages first) are those of 17 Dec 16:23 UTC; the gates changed, not the pages.
Full list: [noindex-restore-2026-12-17.md](noindex-restore-2026-12-17.md) (`.csv`, `.json`).

Nothing was restored. Restoring needs the owner's explicit approval, then:
`python indexengine.py noindex-restore --apply --list docs/noindex-restore-2026-12-17.json` (or a list regenerated with
`python indexengine.py noindex-restore`).

## Rollback
Revert the PR. No schema change. The guard only ever holds a write back; the cap is a setting ceiling.

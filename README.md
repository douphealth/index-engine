# Index Engine

Finds every URL your sites publish and works out why each one is or isn't indexed. It pushes the indexable ones through every channel search engines accept, and gives you a ranked fix list for the rest. Results and controls are in a password-protected dashboard on Cloudflare that you can open from any device.

**Dashboard: https://index-engine-dashboard.papalexios.workers.dev** (the password is in `D:\Claude\SEO-Setup\Index-Engine-Dashboard-Login.txt`)

The dashboard is built as a Cloudflare Pages app (`dashboard/functions`, `dashboard/public`). In production it runs as a **Worker with static assets**, because the Cloudflare account is at its 100 Pages-project limit. It is the same code: `wrangler pages functions build` compiles `functions/` into one Worker, with `run_worker_first` so the password check runs before any file is served. Since 30 Nov 2026 the Worker's entry point is `dashboard/worker-entry.js` (`dashboard/wrangler.worker.jsonc`): the compiled dashboard plus the watchdog, a cron every 15 minutes (see [Phone notifications](#phone-notifications-and-the-watchdog)). If a Pages slot frees up, `npm run deploy:pages` deploys the dashboard to Pages, but without the watchdog: Pages Functions cannot carry a cron.

**Adding a website:** Settings → Websites → type the domain(s) → Add. No code change: the PC adds it to its site list on the next tick and the first full run discovers every URL. That run also gives the site Google and Bing access by itself when its DNS is on a Cloudflare account the engine has a DNS token for (see [Automatic onboarding](#automatic-onboarding-of-a-new-site)); otherwise add the service account to the Search Console property and the site to Bing Webmaster Tools by hand, and the setup checklist on Connections (one *Setup* card on Today) says what the engine found missing. Link, cleanup and prune work needs a WordPress login on the PC (`engine/wp.py`): a `credentials.txt` with an application password in the site's folder under `D:\Claude\SEO-Setup\`. Name the folder after the domain (`newsite.com` or `09-newsite.com`) and the engine finds it by itself; a folder named after the first label only (`09-newsite`) is used when its `credentials.txt` names the domain (for example `site: https://newsite.com`), and a folder that fits two sites is used for neither, so a login never goes to the wrong site; a folder with another name goes in `wp_sites.json` next to `indexengine.py` (`{"newsite.com": "my-folder"}`; on this PC only, not in git). A login WordPress refuses raises an urgent `access_wordpress` alert with the exact steps.

## How it fits together

```
your PC (Windows task, every 10 min)                    Cloudflare: index-engine-dashboard (Worker + assets)
  indexengine.py tick  ── pulls decisions + queued runs ──►  /api/engine/*   (engine token)
     │ runs the engine with YOUR credentials                 D1: settings, ignored URLs, requests done,
     │ (Google service account, Bing key, WordPress)             fixes, run queue, run history, alerts,
     ├── heartbeat at the end of every tick ───────────►         heartbeats, phone subscriptions
     └── uploads results after each run ───────────────►  KV: summary, per-site URL tables, run logs
                                                         cron every 15 min: the watchdog ──► your phone
                                                         you, in a browser or the installed app (password)
```

- **Credentials never leave the PC.** The dashboard only receives results.
- **Commands from the dashboard wait for the PC.** "Run now" is picked up within 10 minutes whenever the PC is on. When the PC has not checked in for 30 minutes the dashboard says so as you queue the run; a run nobody picked up expires after a day (*expired: PC offline*).
- **The dashboard notices a silent PC.** The PC cannot report its own absence, so the watchdog in the dashboard Worker does, every 15 minutes, from the heartbeats.
- **The repo holds code only.** Data, logs, backups and secrets are git-ignored. The credential files live in `D:\Claude\SEO-Setup\`:
  - `Index-Engine-Dashboard.json`: dashboard URL and engine token
  - `Index-Engine-Dashboard-Login.txt`: your dashboard password
  - `Index-Engine-Cloudflare-Token.txt`: the deploy token, limited to Pages, D1 and KV

## What makes it smart and autonomous

- **Speed without changing a decision (since 26 Nov 2026; `engine/memo.py`).**
  - **The analysis** that follows every run, and every quick tick that found a new post, took about 167 seconds; it now takes about 31 seconds. Three scans re-read every stored post each time (the template scan, the cleanup scan and the link search). Each post's result is now stored with a digest of the content it came from and of the code version that computed it, and is recomputed only when either changes. Checked on the live data of 26 Nov 2026 (8,383 pages, 22 sites): the same 321 cleanup proposals, the same 77 link proposals and the same bucket for every page, before and after the speed change alone; a first run and a repeat run agree exactly. The first run after an update, or after a post changes, pays for the posts that changed.
  - **Google inspection** keeps up to 12 calls in flight per property instead of 4 (measured on one property: 1.31 URLs a second against 0.53) and shares one access token between threads instead of fetching one per thread. Pacing still keeps every property under Google's 600 a minute. Since 30 Nov 2026 each property starts at 3 calls in flight and earns one more per 10 answers in a row, up to 12; a network error halves it, and 8 network errors within 10 seconds across all properties pause new calls for 20 seconds (doubling up to 2 minutes). At most 32 calls are in flight in all, not 64: on 26-30 Nov 2026, 64 threads opening connections at once failed in bursts (703 of 9,200 inspections in 7 days). A call that failed on the network is tried again up to 3 times in the same run, after a growing pause, and is counted against the quota only when Google received it.
  - **The audit** starts every site at 3 requests in flight. A site that keeps answering within 0.8 s earns one more at a time, up to 8; a failed fetch, a 429 or 5xx or a bot challenge halves it at once and caps it for the rest of the run. A site that is simply slow is read exactly as before, and a site listed in `SLOW_HOSTS` keeps its fixed number.
  - **One run reads at most 500 pages of a site** (`AUDIT_MAX_PER_SITE`; a site in `AUDIT_SITE_MAX` fewer). Since 30 Nov 2026 pages whose last answer was a failure come first, oldest first: no answer, a 429, a 5xx or a fetch error once an hour has passed (`AUDIT_RECHECK_FAILED_MINUTES`, and never before the time a site's `Retry-After` asked for, kept as `audit_back_at` by the audit and the fresh check), and a page the sitemap lists that answered 4xx once a day has passed. Then never-fetched pages, then the longest unchecked; the rest follow in later runs. A failed answer is often a passing fault of the site, and until it is read again it shows as a current block: tenderatlas.shop's 1,296 404/503 answers of 25-26 Nov 2026 stayed "broken" on Today for five days while 2,500 newer pages of the site were read without one failure. A page whose server-side failure is still within that wait is not read again yet, whatever else makes it due. Of what the failed pages leave, a third is kept for the re-reads when new pages would fill it, so a site that publishes more new pages a day than one run takes still gets its stale pages read again. Since 26 Nov 2026: the first audit of tenderatlas.shop had fetched 3,313 pages in ten minutes, that site's database ran out of its daily allowance part-way, and 2,102 pages answered 404.
  - **A site that starts failing part-way is left alone.** After 12 failed answers in a row (404, 410, 429, 5xx or none) that follow at least 5 normal ones in the same run, the audit of that site stops for the run and one `site_failing` alert says so. Twelve server-side failures in a row (429, 5xx or no answer) stop it even when nothing answered normally first: dead URLs answer 404, so a run that opens with only server errors is a site that is down. A page the sitemap lists but that answered 4xx is fetched again after a day, not a week.
  - **A site that says "come back later" is taken at its word.** A 429 or 5xx answer whose `Retry-After` is five minutes or more is the site announcing an outage. The engine does not wait and ask again: the site's audit ends for the run at that answer, nothing is recorded against its pages (their last known state stands), none of its URLs are submitted and its sitemaps are not re-announced in that run, and one `site_unavailable` alert says so. Before, the audit waited 10 seconds on every such page, one at a time (26 Nov 2026: tenderatlas.shop, over an hour for 400 pages), and recorded each as broken.
  - **The dashboard** answers a request for results that have not changed with an empty 304, so a reload draws the page from the copy the browser already has instead of downloading a site's whole URL table again. Since 30 Nov 2026 an open page asks every minute for a status of about 1 KB (`/api/status`) and reloads the dashboard's state only when its version changed (again with a 304 when nothing did); a site's table is fetched again only when the engine uploaded a new one (`table_at`), and Growth, Revival, Crawlers and a site's page decisions load only their part of it.
  - **Pages on the same subject are found by what they say (since 26 Nov 2026; `engine/related.py`).** Which page should link to which was judged by the words of titles and main headings alone. On the eight WordPress sites, whose posts the engine keeps, each post's text is now compared too (TF-IDF cosine, the weighting of scikit-learn's `TfidfVectorizer`, written out in thirty lines so the engine keeps its three runtime dependencies). Measured against the 38,145 in-article links editors had placed on those sites: asked which pages link to a page, the titles alone put a real linking page in the first three guesses 20.2% of the time, titles and text together 25.9%. Link proposals rank their source pages by it, and the link-gap list uses it to suggest linking pages: on the same data it names a linking page for 149 of the 181 listed pages on those sites, against 49 before. A post's words are counted once and kept until the post changes (about 19 s the first time, about 1 s per run after). Sites the engine cannot read posts from are judged by titles, as before.
  - **Checked against the libraries it borrows from (CI only; `requirements-dev.txt`).** scikit-learn is the reference: a test compares every similarity number with scikit-learn's own (they agree to 15 decimal places). Hypothesis generates thousands of posts and phrases and checks the rules of the link writer on each: a link changes no word of the post, cuts no tag, never sits inside another link, a heading, a quote, a table or a shortcode, and the same post never links to the same page twice. Ruff fails the build on an undefined name or an unused import. None of the three is needed to run the engine.
  - **Sites are read side by side (since 26 Nov 2026; `util.fetched`).** Seven steps asked Google, Bing, WordPress or the sites one question at a time, one site after another: discovery, the daily traffic history, Google's and Bing's page reports, Google's query report, the AI-crawler check and the reading of changed posts. Each now reads up to 6 sites at once (4 for Bing's API and for WordPress) and stores them one at a time, in the same order, on one thread. Measured on the 22 sites: those steps took 367 seconds and now take 108 (discovery 74 to 14, traffic 88 to 30, Google pages 56 to 12, Bing pages 41 to 15, AI crawlers 67 to 15, Google queries 10 to 4, link proposals 31 to 18, where reading posts had been 13). Each site is still asked one thing at a time, a site that fails costs the others nothing, and the log reads as before.
  - **The weekly check of the stored posts lists, then downloads only what changed (since 28 Nov 2026).** Once a week the engine re-checked every WordPress post by downloading all of their content. On 28 Nov 2026 gearuptofit.com and affiliatemarketingforsuccess.com cut that read off part-way, so it failed, and would have been tried again, on every run. It now lists the posts without content and downloads only those whose date or address changed, 20 at a time, and drops the ones that are gone; a dropped connection is tried once more. Measured that day on the 7 sites that answered: 0.8 to 31 seconds per site, gearuptofit.com included (1,401 posts listed, 338 changed).
  - **A WordPress site that does not answer costs one attempt.** The engine tried each saved login in turn, each with a 40-second wait: 326 seconds per run on 28 Nov 2026, when mysticaldigits.com's server stopped answering. The first unanswered attempt now ends that site's WordPress steps for the run.
  - Every run's log ends with a `[time]` line: where the time went, slowest stage first.
- **Recovery: is each engine still showing the site at all? (since 19 Nov 2026; `engine/recovery.py`, Recovery page).** The traffic verdicts compare 28 days with the 28 before, so a site that collapsed months ago reads as "stable at almost zero" and kept getting submissions and request lists that cannot help it.
  - **Visibility.** The latest 14 days of impressions per engine against the site's own usual level: the 80th percentile of its 28-day averages over the past ~13 months, with the last six weeks left out. Below 20% of usual is *collapsed*, below 50% a *severe drop*. The date of the biggest step down (14 days before vs after) is reported so it can be matched to a Google update or a site change. A site that never had 10 impressions a day is not judged.
  - **What a collapse changes.** It becomes an urgent card on Today, ranked after only the engine's own problems (the PC silent, changes paused, results out of date, the daily run failed or late), and leads the Recovery page, whose steps link straight to Search Console's Manual actions, Security issues and Page indexing reports (no API exposes these). The site's pages leave the Request-indexing list and the Plan's request actions: requests cannot reverse a site-wide judgment.
  - **Prune plan.** Every indexable post and page gets one decision with its evidence: *keep* (earns clicks or ≥100 impressions on either engine, or is the home page/a hub), *fix* (has demand but is flagged), *merge* (near-copy of a stronger page; target given), *redirect* (no search value but other sites link to it; closest indexed page given), *noindex* (no clicks and under 20 impressions on both engines, at least 120 days old, and thin, flagged or left out of Google's index), *review* (the rules do not decide). Downloadable as CSV and written to `out/prune_plan.csv`. Nothing is applied.
  - **Inbound links.** Bing's `GetLinkCounts` is read weekly per site, so a page other sites link to is redirected, never just noindexed. Until it has been read, the page says so.
  - **Scaled-content signals (flag `TEMPLATE_ARTIFACT`).** From the stored WordPress content: runs of 3+ headings that differ only by a number and say more than "Week N" ("Use-case notes for … #1 … #7"), pipeline leftovers ("WordPress Media Library", "Image generation failed", "as an AI language model", "[insert …]"), and headings repeated on 25%+ of a site's posts that are not ordinary section names (FAQ, Conclusion, Key takeaways and similar are ignored). On 19 Nov 2026 live gearuptofit and affiliatemarketingforsuccess articles carried all three while Google showed only their home pages.
- **Autonomous mode (since 25 Nov 2026; one switch in Settings and in the *How autonomy works* card on Today, off by default).** With it on, the PC applies proposed internal links and content cleanups without waiting for your click.
  - **Limits:** the daily caps still apply (links and cleanups per site per day). Pause in Settings stops every change, Autonomous mode included; so does pausing a site, or only its changes ('Pause changes on this site' on the site's page, `writes_paused_sites`, which keeps measuring and submitting it). Undo requests still run while paused: taking a change back only lowers the risk. A cleanup proposal whose section headings mark it as the owner's (`owner_only`: sources, references, disclosures, safety, medical or legal notes and the like) is never applied automatically. Since 30 Nov 2026 each site gets its own share of the automatic work (its 30 biggest cleanups and 10 best links at a time), so one site with a long queue no longer holds up the others.
  - **Brakes per site:** a canary (until one cleanup is confirmed gone from the live page, at most one autonomous cleanup a day) and a circuit breaker (two failed autonomous cleanups within 24 hours stop autonomous cleanups on that site for 24 hours and raise an urgent alert).
  - **gearuptofit** stays manual unless you tick "Include gearuptofit", because its AGENTS.md asks for your click on every change.
  - **Never automatic:** noindexing or redirecting pages (the prune queue waits for your approval on every row), merging or deleting pages, writing or rewriting text, Search Console's "Request indexing", and Google's Indexing API.
  - **Where to see it:** Today shows whether it is on (the *Autonomous* chip), and *What the engine did* counts the links and cleanups applied in the last 24 hours or 7 days, each number opening its list. A stop raises an alert that appears as a card on Today. Every autonomous change is logged as "Autonomous mode", carries an *autonomous* (cleanups) or *autopilot* (links) chip in its queue, and can be undone like an approved one.
- **Cleanup queue: remove what Google's scaled-content systems judge (since 25 Nov 2026; `engine/cleanup.py`, Cleanups page).** Recovery finds the scaffolding; this removes it, one post at a time.
  - **What is cut:** whole sections (a heading and everything up to the next heading of the same or a higher level). These are numbered template sections ("Use-case notes for … #1–#7"), pipeline leftovers ("Visual Examples From the WordPress Media Library") and boilerplate blocks whose text is near-identical (80%+ shingle overlap) on 5 or more posts of the site. A section with a repeated heading but its own content is kept. Nothing else on the post changes.
  - **What is never cut:** a section that cannot be removed cleanly (it would leave an HTML element or a Gutenberg block open), a last section over 300 words, any section over 1,500 words, or ordinary section names (FAQ, Conclusion, …).
  - **How it is applied:** after your approval on the Cleanups page (Approvals → Cleanups), or by Autonomous mode when it is on, at most `cleanups_per_site_per_day` posts per site a day (default 10, max 30; Settings). The post is re-read and the sections found again by heading, the raw content is backed up (`out/backups/cleanup/`), and WordPress must store the cut or the original is restored at once. The live page (cache bypassed) must then show each cut heading fewer times than before. When it does not yet (page cache, or a page built with Elementor that ignores the post body), it is re-checked every tick and the result says so after two days. gearuptofit gets its CHANGELOG-AGENTS.md entry and a site_guard check after the batch. Undo restores the backup unless the post was edited since. An undo that could not take the change back (no WordPress login, the post edited since, an error) shows as *Undo failed: still live* with *Retry undo*; a result the dashboard never received is reported again from this PC's record, never applied a second time.
- **Prune queue: carry out the prune plan, one approved page at a time (since 28 Nov 2026; `engine/prune.py`, Prune queue page).** The prune plan decided which pages earn nothing; until now nothing acted on it.
  - **What is proposed:** only the clear-cut rows. *Noindex*: 0 clicks on both engines in 90 days, under 20 impressions, at least 120 days old, and Bing's inbound-link report has been read and shows no other site linking to it. *301*: the same, but other sites link to it, so it is redirected to the closest page Google shows and the links keep counting. A page the engine linked to, or already pruned, is never proposed. *Merge* and *review* rows stay in the plan for you.
  - **No autopilot.** Autonomous mode does not touch this queue: every row waits for your Approve on the Prune queue page, one at a time or with *Approve all*, which asks for confirmation with the count. More than 50 pages across several sites at once are approved one site at a time, in a sheet that shows each site's count, evidence and pace (also from Today's prune card). At most `prunes_per_site_per_day` are applied per site a day (default 25, max 100; Settings).
  - **How it is applied.** WordPress has no API for robots meta or redirects, so the first approved row on a site installs one small snippet, the *Index Engine helper*, through the Code Snippets plugin's REST API. It keeps every rule in one option and does nothing else: noindex is served as `noindex, follow` (meta tag through Yoast or WordPress core, plus an `X-Robots-Tag` header) and the page leaves the sitemap; a 301 is answered before the theme loads. The home page must still answer after the install, or the snippet is switched off again at once. Deactivating the snippet in wp-admin turns every rule off.
  - **Verified live and undoable.** Each rule is checked on the live page (cache bypassed, then the plain URL), recorded with its result, and can be undone from the dashboard. A page the queue noindexed raises no "became blocked" alert.
  - **Left out:** gearuptofit.com (its own owner-run prune in the child theme; a second mechanism would hide pages its release script frees) and plantastichaven.com (no Code Snippets plugin). On the data of 28 Nov 2026 the queue proposes 647 pages on the other 6 WordPress sites.
- **Crawler telemetry: did Googlebot come back? (since 28 Nov 2026; `engine/crawl.py`, Crawlers page).** Search Console shows a change weeks later; Cloudflare's own analytics show which pages Googlebot and Bingbot fetched, by day and status code, for the last 30 days. The engine reads them once a day with a read-only *Analytics Read* token (`Index-Engine-Cloudflare-Analytics-Token.txt`, one per Cloudflare account) and adds nothing in front of the sites.
  - **Per page:** the URL table gets *Googlebot last fetch*, *fetches in 7 and 30 days* and *Bingbot last fetch*.
  - **After the engine's changes:** for every link, cleanup and prune of the last 30 days, whether Googlebot fetched the changed page again afterwards (Results page). That is an answer within days instead of the 31 the measured results need.
  - **Alerts:** when a site answered 10% or more of a day's Googlebot fetches (at least 20) with a server error or 429; urgent (since 30 Nov 2026) only when that happened two days in a row or on 100 fetches or more, otherwise a warning; a warning when 15% or more of a week's (at least 100) were 404/410, with the three most-fetched missing paths.
  - **Only real crawlers count.** Anyone can send a Googlebot user agent. In the week to 27 Nov 2026, of 5,570 "Googlebot" requests to gearuptofit.com, 2,366 came from the owner's own PC (gearuptofit's `site_guard.py` checks pages as Googlebot) and 509 from other networks; 2,695 were Google. Each request's address is now checked against the ranges Google and Bing publish for their crawlers (downloaded once a week; the last good copy is kept if a download fails, and nothing is read before the first one). Impostors are counted per day and shown apart. Data read before this check was dropped and read again.
  - **Missing addresses, sorted.** The Crawlers page groups what Googlebot asked for and did not find into pages, images and files, plugin or theme files, and archive pages past the end, and names the live page when a missing page only moved (same address ending, new category in front): that is the one worth a 301. Google re-checking addresses it once knew is normal and does not hurt rankings.
  - **Limits, shown with the numbers:** Cloudflare samples busy zones, days are UTC, and a site whose DNS is not on one of the two Cloudflare accounts (imagealchemy.app) has no telemetry. The first read of 30 days takes about 40 seconds; later runs read one new day.
- **A true control group (since 28 Nov 2026; `engine/holdout.py`, Results page).** The measured results compare a linked page with similar unlinked pages, but the engine chose which pages to link, so its picks may differ in ways the data does not show. Now, when a page first becomes eligible for a link or a cleanup, a fixed hash of (kind, site, URL) holds back 10% of them (`holdout_pct` in Settings, 0 to 30; 0 turns it off) for 31 days. The hash ignores everything the engine knows about the page, and a page never changes arm. The outcome, per arm, for pages not in Google's index when enrolled, is the share Google indexed within 30 days, with a two-sided test. It is "offered the change" against "held back", so pages still waiting for approval count as offered: if anything it understates the effect. Once the smaller arm has 15 measured pages, this result replaces the observational one in ranking links to unindexed pages.
  - **Ranking from results, smoother.** The multiplier that measured results put on each kind of link (0.5 to 1.5) moved in two steps (x0.5 at no lift, x1.5 above 10 points). It is now continuous between those anchors and pulled towards neutral while the sample is small, so a few lucky pages cannot swing the ranking.
- **Revival: traffic is the goal, indexation is a means.** The engine keeps the daily history both engines publish and says, with the evidence, where each site's clicks are moving and why that is hard to read.
  - **Sources.** Bing: `GetRankAndTrafficStats` (daily clicks and impressions, about 16 months), `GetCrawlStats` (daily: pages in Bing's index, pages crawled, errors, robots blocks, 4xx/5xx) and the per-page daily rows of `GetPageStats`. Google: Search Analytics by date and by page.
  - **Windows.** The latest 28 days of data against the 28 before, ending on the last day each engine reported, not on today.
  - **A change is called real only when** it is at least 25% and more than 3 standard errors for count data (the square root of the two totals added), with at least 50 clicks in one window. Anything smaller is "too little data", however large the percentage. Daily traffic is noisier than a pure count, so "medium" confidence is indicative, not proof.
  - **Where the lost clicks went.** Per page, lost clicks are split into pages that are blocked (noindex, redirect, canonical, robots, errors), removed (404/410), redirected, live but unlisted, and live and indexable. The page rows say how much of the site's clicks they explain, because the engines report some low-volume traffic only at site level.
  - **Spelling variants.** Engines often report a page under the other spelling (with or without the trailing slash). Those clicks are credited to the listed URL, which also fixes page values the rest of the engine uses. A variant that answers 200 instead of redirecting is reported as a duplicate-URL finding.
  - **Bing's index.** "Pages in index" is Bing's own figure. A site with far more pages in Bing's index than URLs the engine can find (5 times or more, over 1,000 pages) is flagged: that often means duplicate, parameter or archive URLs. Robots blocks, server errors and missing pages are flagged by rate, not by raw count.
  - **Every statement is an association measured on the engines' data.** The engine does not claim why a page lost clicks.

- **An indexation-odds model trained on your own sites.** Every page Google has judged teaches the model what gets pages indexed on these sites.
  - It is an L2 logistic regression with 5-fold cross-validation.
  - Cross-validation computes each site's rate from the training fold rather than its held-out labels. Other features, including links from indexed pages, still use current portfolio-wide verdicts, so the reported AUC can be optimistic and is not proof of future accuracy.
  - Model drivers vary between runs; associations do not prove that changing a feature will change indexing.
  - Each page gets odds plus a plain-English "what holds it back". If the data can't support a model, it says so and falls back to fixed estimates.
- **Best next actions.** The model simulates each action and ranks them portfolio-wide by expected gain (page value × rise in odds). The actions are: add links from indexed pages, request indexing, de-duplicate, add substance, source claims. The request-indexing list is ranked the same way.
- **Sitemap changes are judged before they alarm (since 26 Nov 2026; `engine/discover.py`).** Only a complete reading counts; a sitemap that fails to load changes nothing.
  - *Pruned* (information): the sitemaps lost over 10% and the dropped pages checked (a sample of 12) now carry noindex, redirect or are gone. That is a deliberate removal.
  - *Shrank* (high): they lost over 10% and dropped pages still answer and are indexable. The sitemap lost them; the site did not.
  - *Unstable* (high): the count swings back and forth between readings (3,313, 86, 3,313 ...). The site's database or build fails part of the time.
  - *Grew* (warning): the count more than tripled, by at least 300 URLs.
- **Link gaps for every site (since 26 Nov 2026; `engine/linkgaps.py`, Links page).** Pages Google has not indexed that none of the site's indexed or Bing-earning pages links to from its text, most valuable first, each with up to three indexed pages on the same subject that do not link to it yet. It reads the links the audit already recorded, fetches nothing and changes nothing, and it covers the sites the engine cannot edit.
- **Internal-link autopilot.**
  - The engine keeps a local copy of every published post's content (read in bulk over the WordPress REST API, then only what changed). For every page where the odds model expects links to help, best expected gain first, it looks for the page's name in the article text of every page Google indexes or that earns Bing clicks.
  - An anchor qualifies only when it is a whole phrase of the target's title (never a fragment across punctuation, a compound cut short, or what the title says the page is *not* about). It must carry the title's main subject, and no other title or slug on the site may contain it. It must sit inside a sentence, not a heading, label, list entry, link, caption, table or shortcode, and it must not be a stock phrase found all over the site. Plurals, possessives and HTML entities are matched.
  - Since 26 Nov 2026 a page is also named by its main heading (H1) where that is worded differently from the title, under the same rules: a whole phrase, found in no other page's title, heading or slug, and sharing a topic word with the title. The heading may only reword the page's name: every topic word of the phrase must also be in the title or the address ("burnout symptoms" for a page titled "Burnout at Work" at `/burnout-symptoms/`; never "turn goals" from "How to Turn Goals Into Finished Results"). No phrase, from a title or a heading, stops right before "a", "an" or "the" ("run a mile", never "take to run"). On that day's data, with the next rule, the proposals went from 77 for 44 pages to 83 for 50 pages.
  - Among the trusted pages whose text contains the phrase, one on the target's own subject is preferred: its name shares topic words with the target's, rare words counting for more. A very strong unrelated page can still win, and each proposal says when the linking page is on the same subject. Where the text has the title's own leading word in front of the phrase ("New Balance Fresh Foam X", not "Balance Fresh Foam X"), the anchor takes the full name.
  - Each run proposes at most 3 links per page, 2 per source page and 60 per site. On 24 Oct 2026 this found 242 links for 132 stuck pages; the old title-only matcher found 27.
  - You approve on the Links page; your PC applies them within 10 minutes, at most N per site per day (default 5, max 10).
  - Every link is backed up, verified in WordPress and on the page visitors get, logged, and can be undone.
  - Sites behind Cloudflare keep serving the old copy of a page for up to about 4 hours. After each link change the engine clears the cache of just that page with its own token (`Index-Engine-Cloudflare-Token.txt`, needs **Zone · Cache Purge**; it never tries any other credential). Without that permission the card says when visitors and Google will see the link, and every tick re-checks until they do.
  - Autopilot is on unless you switch it off in Settings (since 6 Nov 2026): the best-ranked proposals are applied without waiting for approval, within the daily cap per site. It never applies to gearuptofit, whose rules require your click.
- **Measured results, and the engine learns from them (since 12 Nov 2026; `engine/results.py`, Results page).** Every page that received links from the engine is measured once, 31 days after its first link:
  - **A page that already ranked:** Google clicks, impressions and average position over the 28 days before against the 28 days after. Its change is compared with the median change of the 5 most similar pages of the same site (by impressions before) that got no link in those weeks, so seasonal and site-wide swings cancel out. Where the anchor is a search the page shows for, that search's position before and after is shown too.
  - **A page that was not indexed:** whether Google indexed it within 30 days, against the share of the site's other unindexed, unlinked pages indexed in the same 30 days.
  - **What it learns:** after 15 measured pages of a kind, the measured effect scales how that kind of link is ranked (×1.5 when it clearly beat the comparison pages, ×0.5 when it did not), so the autopilot spends its daily link budget on what works on these sites.
  - **Cost and limits:** the measurement is read-only. It costs two Search Analytics calls per window (shared by every page of a property) plus two per page that already ranked. These are observational comparisons, not randomized experiments, and the page says so. AI-answer citations (Bing's AI Performance report) have no API as of this writing, so they cannot be measured here.
- **Growth links (since 6 Nov 2026).** A page that is indexed and ranks around positions 4–15 for a search (the Growth page's "close to the top") also gets internal-link proposals. Since 26 Nov 2026 so does a page Bing ranks there while Google has not indexed it yet. The anchor is that search's own wording, taken from trusted pages whose text already says it. Guards:
  - the search must name the page (share a word with its title);
  - no other page's title or slug may contain it;
  - no other page of the site may rank better for it, so a link never feeds a competing page;
  - one link per source and target.

  Each proposal says why on the Links page, and the Growth page shows each page's links applied and waiting. With Autopilot on they are applied like the others.
- **Fresh-content autopilot.** Every 10-minute tick checks each WordPress site for posts published or updated since the last look. A site without WordPress is checked through its sitemaps instead, at most once an hour, with a conditional request (`If-None-Match` / `If-Modified-Since`), so an unchanged sitemap costs one short answer. New ones are audited, inspected, gated and submitted within minutes. Google and Bing are then told the sitemap and feed changed, but only after the engine has re-read them and seen the new post (or its new version) listed. A cached sitemap is never resubmitted with old content; the daily run picks it up instead.
  - **A page that does not answer waits alone.** It is fetched once more after a few seconds; if it still fails, only that page waits (at least 30 minutes, or the site's `Retry-After`; after 6 failed tries the daily run's audit takes it over), while the site's other new posts and every other site go through. A site none of whose pages answered is left out of this tick (nothing of it is marked done) and the run is recorded as ok with the note *fresh check skipped: <site>*; after an hour of that in a row a `fresh_site_unreachable` warning says so.
- **Failed Google inspections are tried again between runs.** An inspection that failed on the network or on Google's side (SSL, connection, timeout, HTTP 5xx or 429) is due again 30 minutes later, not the next day; if the same URL keeps failing it waits 2 hours, then 8, then a day (a successful inspection resets this). Every tick with nothing new retries up to 40 of them, 4 at a time, inside the day's quota. It only reads, so it also runs while changes are paused; the setting `google_retry` = false turns it off. The heartbeat says how many wait. When 10% or more of a run's inspections (at least 50) are still failing at its end, an `inspection_errors` warning says so; it clears by itself once a run leaves under 5%.
- **A dropped connection is tried again; a change is never sent twice (since 30 Nov 2026; `util.retrying`).** Reads from Google (the site list, Search Analytics, the sitemap list), Bing (all but `GetUrlInfo`, whose throttle must end the check at once) and WordPress are tried up to 3 times on a dropped connection, a timeout or an HTTP 500, 502, 503 or 504, after a short random pause; a 4xx is never tried again. Requests that change something (submissions to Bing, sitemaps and feeds to Search Console, WordPress edits) are tried again only when the connection could not be opened, so nothing reaches a server twice. When Search Console's or Bing's own site list cannot be read at all, the run uses the properties stored by earlier runs instead of losing them, and a site that loses access keeps its record (see [Automatic onboarding](#automatic-onboarding-of-a-new-site)).
- **Sitemaps and feeds for both engines** (`engine/sitemaps.py`).
  - Every sitemap root and the WordPress RSS feed (`/feed/`) are registered with Search Console and, since 5 Nov 2026, with Bing (`GetFeeds` / `SubmitFeed`). Google accepts an RSS or Atom feed as a sitemap. The XML sitemap is the full inventory; the feed carries recent changes.
  - A registered sitemap is resubmitted when URLs were **added or updated** since its last submission, at most once an hour. Before this, only a rise in the URL count triggered it, so publishing 3 posts and removing 3, or updating posts, told Google nothing.
  - After a 401/403 (no permission) a sitemap is retried after 7 days; after other errors, after a day (4xx) or an hour (5xx or network).
  - When the feed declares a WebSub hub (`<atom:link rel="hub">`), the hub is told the feed changed. Without a hub nothing is pinged, and the site diagnosis says a WebSub plugin would add one.
  - **lastmod trust.** Google uses lastmod only when it is consistently accurate. The engine flags four problems: the same lastmod on 80% or more of URLs (the time the file was generated), lastmod in the future, most URLs missing lastmod, and posts updated in WordPress more than a day after their sitemap entry says (a cached sitemap). Where lastmod cannot be trusted, only new URLs count as changes.
  - None of this forces indexing. It makes sure each engine knows about every URL and every change quickly, and does not waste a crawl on a stale list.
- **Self-update with automatic rollback** (`engine/update.py`). At most once an hour the tick fetches `origin/main`. It adopts the new code only when:
  - this folder is a clean git checkout on `main`;
  - the new commit is a fast-forward;
  - every requirement is installed;
  - the candidate passes the unit tests and the selftest on this PC, in a separate git worktree, with no credentials visible to it.

  A commit that fails is never tried again. If the new code fails twice before any run succeeds, the previous commit is restored. Only the engine's own failures count: a run that ended with an error in its code (`error_class` 'engine', a run stopped at its deadline included) and a tick that stopped on a programming error (`TypeError`, `KeyError` and the like). A site that does not answer, a network or HTTP error, a killed process or a closed console window never count: their cause is outside the code, and rolling back would reject a good commit for good. Each step raises a dashboard alert (a blocked update is a warning), and the dashboard shows the running version. Turn it off in Settings > Engine updates. `python indexengine.py update` checks now; `tick --no-update` skips it.
- **Regression alarms.** You get an alert when:
  - an indexable page turns noindex, 404s, redirects or loses its canonical;
  - content shrinks sharply;
  - a sitemap drops 10% or more of its URLs;
  - a site stops answering;
  - a page enters or leaves Google's index.

  **What is at stake sets the severity (since 30 Nov 2026; `engine/alerts.py`).** A single page is urgent only when it earns real search traffic: 10 or more clicks on Google (90 days) and Bing together. In November 27 of the 37 urgent alerts were single pages with no Google clicks at all. Routine changes are grouped into one alert per site and kind: pages that stopped being indexable or left Google's index with little at stake, pages merged into another page by a 301 to an indexable page of the same site, pages Google newly indexed, and pages whose main content shrank. A page that left Google because it is now blocked gets only the block alert, and a page the prune queue noindexed or redirected raises none.

  **Alerts close by themselves** when their cause has cleared, at the end of every analysis (daily runs and fresh ticks): a page that is indexable or indexed again, a site that answers normally again (10 pages or more fetched since, at most 2% failing, a 404 or 410 counting as failing; `site_failing` also waits for an audit of the site that read to its end), a crawl day without errors, clicks growing again or back near their earlier level (a drop is then not raised again within the week unless it is worse, so it does not flap), a shrunk page back to 70% of its words, a sitemap that recovered or has kept its new size for 14 days without dropping a live page, a WordPress login, Google or Bing access that works again, a scheduled run that finished normally after a killed one, an upload that went through. The dashboard keeps them under *Cleared on its own* with the reason. `engine_task_reverted` and good news never close by themselves. Once, after the update of 30 Nov 2026, the open urgent single-page alerts raised under the old policy are rated again: a page with under 10 clicks in 90 days is closed as *Regrouped* and listed in its site's warning group instead.
- **Trust-risk scanner.** It flags phrasings that read as invented first-hand experience, ratings or statistics (guardrail 4), with the exact sentences. Since 28 Oct 2026 it also catches quotes credited to a named expert with a job title or institution (not only a year), unverifiable bylines, placeholder names ("John Doe"), invented experiments ("I split 68 volunteers") and invented testing panels. On one real site this roughly tripled the number of flagged posts. A match is a prompt to verify: a real citation with a named source is fine, an invented quote is not. The scanner never edits anything.
- **Page-weight check.** The audit records the HTML bytes the server sends and how much of it is base64 image data pasted into the page or its schema. A page over 1 MB, or carrying more than 20,000 characters of pasted image data, gets the `HEAVY_PAGE` flag, a site-level warning and a plain-English fix. (A `data:` URI is also not a valid image URL in structured data.)
- **Search opportunities (Growth page).** Indexation is a means; clicks are the goal. The engine reads which searches each page already shows for: Google's query report for every page in one call per site (daily run), and Bing's per-page query report, a few pages per idle tick (about 2 s each, highest-impression pages first, each page at most once a week, stopping at the first throttle). From that it lists, per page:
  - *Close to the top*: positions about 4 to 15 for a search with real impressions. Estimated gain = the clicks the site's own click-through at position 3 would bring, minus what the page gets now. For a search of up to six words the advice also names the search's topic words that neither the page's title nor its main heading says ("poop" for *mouse poop* on a page titled "What Do Mouse Droppings Look Like?"), when there are at most three: a specific gap the owner can check and close.
  - *Many small searches, one topic* (since 26 Nov 2026): the page shows at about positions 4 to 20 for at least three related searches, each with fewer than 30 impressions in 4 weeks (too small for *close to the top*) and at least 30 together. On that day 58% of the portfolio's search impressions (23,895 of 41,273) were in such small page/search pairs, which no other kind looked at. A page's searches are grouped when they share at least half of their topic words, so one page can have two topics. The estimate is *close to the top*'s, summed over the group; the advice names words the searchers keep using that the title and main heading never say. The first reading found 33 such topics (an estimated +64 clicks per 4 weeks), for example 74 wordings of *best over the counter weight loss pills* shown 292 times around position 8. Their searches also become link anchors, as *close to the top*'s do.
  - *Ranks well, rarely clicked*: already in the top ~5 but clicked at under half the site's usual rate for that position, and the shortfall has under a 2% chance of being luck (exact binomial test). The advice names the current title length and whether a meta description exists.
  - *Your pages compete with each other*: two or more of the site's pages share one search's impressions and none is in the top 3.
  - *Ranks on Bing, missing on Google* (since 26 Nov 2026): Bing shows the page in its top 8 for a search (at least 20 impressions in 4 weeks) while Google has not indexed the page, or has it indexed and reports it below position 12 or not at all for that search. One engine already ranks the page, so it can rank: this is evidence, where the other kinds are estimates, and it carries no click estimate (Google's demand for a search it does not show the page for is not in the data). A page counts only when Google's verdict on it is known, the search is at most six words, and the page's own title, heading or address says at least one of its topic words. The advice differs by Google's verdict: a page Google crawled and declined is not told that a request is enough. On WordPress sites these pages also become link targets, anchored on the search's wording. On the first day the rule found 24 such pages on 4 sites, 18 of them not indexed by Google.

  Click-through by position is learned per site and engine, pulled toward the portfolio's where data is thin, and never allowed to rise as the position worsens. Searches for the site's own name (from the domain and the title suffix) and searches with no letters ("17-8") are left out. One row per page, with its searches listed. Nothing is changed automatically: these are the owner's edits.
- **AI and search crawler access.** Daily, read-only: robots.txt plus a request to the home page in the name of each AI search crawler (OAI-SearchBot, ChatGPT-User, PerplexityBot) and training crawler (GPTBot, ClaudeBot), compared with a normal browser. Search crawlers (which decide whether a site can be found and cited) and training crawlers (blocking them is a legitimate choice) are kept apart. A change raises an alert; a blocked search crawler is an urgent priority. A 200 is conclusive; a block at the edge is evidence, because the request comes from this PC and not from the crawler's network. Cloudflare's own bot setting is not read: the app token has no Bot Management permission.
- **Structured-data check.** The audit counts each page's JSON-LD blocks and those that do not parse; an indexable page with a broken block gets the `SCHEMA_ERROR` flag and a technical priority. It also stores the meta description, which the click-through advice uses.
- **Observed outcomes, not causal impact.** It tracks Google index transitions over 30 days and summarizes the last known status of older requests, links and submissions. The action summaries cover historical records, include missing or stale verdicts, and do not prove an action caused indexing. The request summary is also used as a heuristic in the model.
- **Follow-up inspections.** Pages you requested or that received links are re-inspected 2–3 days later. These observations can help monitor changes but cannot establish whether an action caused them.

## Commands

```
python D:\Claude\SEO-Setup\index-engine\indexengine.py tick
```

`tick` is what the scheduler runs every 10 minutes. It closes any run whose process is gone, runs any queued run, and otherwise runs the daily run once a day after the time set in the dashboard (default 10:30), or a quick tick. Every tick, also a failing one or one that finds a run in progress, ends with a row in the `ticks` table, a line in `out/logs/ticks-YYYYMMDD.txt` and a heartbeat to the dashboard (see [Keeping the engine alive](#keeping-the-engine-alive)).

| Command | What it does |
|---|---|
| `run` | Everything, all enabled sites, now |
| `run --dry-run` | Decides everything and logs what it *would* submit; submits nothing |
| `run --no-submit` | Measures and reports only |
| `run --site frenchyfab.com` | One site (repeat `--site` for more) |
| `run --inspect-max 200` | Caps URL Inspection calls per property this run |
| `publish` | Re-uploads the latest results to the dashboard without crawling |
| `status` | One line per site from the last run |
| `update` | Check `origin/main` now and adopt it if it passes the tests on this PC |
| `doctor` | The read-only connection check behind the Connections page (Google, Bing, IndexNow, each WordPress login, the Cloudflare tokens, onboarding, this PC), uploaded to the dashboard. A daily run does it by itself; `--no-dashboard` keeps the report on the PC, `--no-creds` makes no online call and uploads nothing. With either, a configured dashboard token is reported as *configured, not checked* with the time of the engine's last complete upload, not as missing (since 30 Nov 2026) |
| `onboard` | Give every site without Google or Bing access that access now (`--site`, `--dry-run` only checks, `--force` ignores the 6-hour retry wait). A normal `run` does this at its start; `--no-submit` and `--no-onboard` runs do not |
| `selftest` | Offline end-to-end test: a fake site plus fake Google, Bing, IndexNow and a WebSub hub (132 checks); runs in GitHub Actions on every push |

## The dashboard (`dashboard/`)

**Finding your way (since 26 Nov 2026; rebuilt for the phone on 30 Nov 2026).** Five sections, the same on a phone and a desk: *Today*, *Approvals*, *Sites*, *Activity* and *Settings*. On a phone (under 768 px) they are a tab bar at the bottom and each section's own page lists its parts; on a desk the side menu shows the five groups with every page in them (a group folds with a click on its name and stays folded), and on a tablet the menu is a drawer behind the menu button. The Today tab carries the number of things that need you, the Approvals tab the number of rows waiting for your click. The status chip at the top right sums up the verdict in a few words and opens Today. **Search or jump** (`Ctrl K` or `/`, or the magnifier on a phone) opens any page, any website's pages, or an action (Run now for all websites or one, switch theme, sign out) from a few typed letters: `mice gr` opens micegoneguide.com's Growth page. The **Theme** button switches between light, dark and your system's setting; the choice is remembered in the browser. Every older address (`#/prune`, `#/recovery`, `#/overview`, `#/site/<domain>`, ...) still opens its page, and anything unknown opens Today. `public/shell.js` holds this frame and `tests/shell.test.cjs` checks that the menu reaches every page the app can draw.

**Today** (`#/`, `public/today.js`), the page the dashboard opens on:
- **The verdict:** one line that says whether anything needs you. Red when the PC has been silent for 30 minutes, today's daily run failed or stopped, or an urgent alert is open; amber when something waits for you; *Working* while a run is in progress. Under it, chips for the engine, today's daily run and Autonomous mode, and one **Pause all changes** / **Resume** button.
- **Needs you:** grouped cards, worst first: PC and engine problems; site-wide problems (a search engine stopped showing a site, a site does not answer or blocks Googlebot or Bingbot, clicks fell 40% or more from at least 300); urgent alerts by site and kind; changes whose undo failed (still live, with *Retry undo*); prunes per site (*Approve all* opens the per-site sheet with each site's count, evidence and pace); cleanups that wait for you; gearuptofit's links and cleanups; links waiting; warnings by site and kind; open fixes; one *Setup* card for the one-time setup, counted in actions since 30 Nov 2026 (one Cloudflare token change that fixes 8 sites is one action, with a line each). The first 5 show, *Show all* the rest. Today's Request-indexing list, fixes whose automatic check passed (*Confirm*) and setup that is only optional or that onboarding is doing sit apart under *When you have a minute* and never count as needing you. Since 30 Nov 2026 the warnings about routine page changes (pages with little search traffic that left Google, stopped being indexable or now redirect: `pages_dropped`, `pages_blocked`, `pages_redirected`) are folded under *Worth a look* after them and count nowhere either, so the verdict, the status chip and the Today badge give the same number; the same changes rated urgent (a page that earns clicks) stay under *Needs you*, and Alerts still lists every open alert, these marked *Worth a look* and shown after the warnings.
- **What the engine did** in the last 24 hours or 7 days: URLs submitted, links added, cleanups applied and pages pruned, the change in Google-indexed pages, and runs (with failures). Each number opens its list, where Undo is.
- **Sites,** worst first (collapsed, sharp drop, not answering or broken, dropping clicks, approvals waiting, healthy, new, paused), each with its next step and a line of its Google and Bing clicks.
- **How autonomy works,** folded: what the engine always does, what Autonomous mode adds, what it never does on its own, and the switch.
- Until this phone gets notifications, one line offers to turn them on.

**Approvals** (`#/approvals`) has a tab for each queue with its count: *Prune*, *Cleanups*, *Links*, *Requests* and *Fixes*. The three change queues (prunes, cleanups, links) share one toolbar: status tabs (*Waiting*, *In progress*, *Applied*, *Needs a look*, *Closed*), a website filter, and the bulk actions of the open tab: *Approve all* and *Reject all* (*Keep all* for prunes) while waiting, *Undo all 24 h* or *7 d* once applied, *Retry every undo* for an undo that failed. Each asks for confirmation with the count and goes to the dashboard in slices (100 links, 200 cleanups or prunes per request). gearuptofit's rows say *needs your click* and are never part of *Approve all*. Rows on a paused site are left out of *Approve all* and the waiting counts too (a note says how many), and *Approve* never moves a row you kept or rejected: *Reopen* it first. Only the rows that can still make the move are sent, so a list left open on another device cannot undo a decision made since. Each row is a card with the reason as text and, on a phone, full-width buttons; lists show 20 rows (10 on a phone) and *Show 20 more*. An undo the PC could not carry out shows *Undo failed: still live*, and the only button is *Retry undo*.

**Activity** (`#/activity`) has the tabs *Runs*, *Alerts*, *Results* and *Analytics*; **Sites** (`#/sites`) lists every site, worst first, and the tools (Pages, Growth, Recovery, Revival, Crawlers, Plan).

| Page | What you can do |
|---|---|
| Prune queue | The noindex and 301 proposals, each with its evidence (impressions, age, Google's verdict, the 301 target) and how long the waiting ones take at the daily cap. Approve, keep, cancel or undo, one at a time or in bulk; filter by site and status. More than 50 at once across sites are approved one site at a time |
| Cleanups | Every site's cleanup queue (`#/cleanups`, moved here from Recovery): one line per post ("7 sections, 1,127 words to cut") with Preview, Approve and Reject; the preview opens in place with each section's heading and an excerpt. A post with sections only you may remove (sources, safety, disclosures) is marked *only you* and names those headings |
| Links | The internal-link approval queue: each proposal shows the anchor highlighted in its sentence, and the link gaps of every site. Approve, reject, cancel or undo |
| Request indexing | Today's list, grouped by Search Console property with *N of about 10 today*: one list for all sites, 10 pages by default (Settings). Sites Google has demoted as a whole, pages waiting for a scaffolding cleanup and pages the prune queue takes out are left out, and a page Google crawled after it was listed (and that has not changed since) leaves the list. *Request in Search Console* opens Search Console with the URL copied and marks the page requested (Undo in the message that follows); it stays off the list for 14 days |
| Fixes | Open fixes with the exact command or wp-admin step. Mark them done or skipped. A fix with an automatic check (four seeded fixes, migration 0008) closes itself after two passing checks in a row and shows the evidence; one whose check passed once shows *Looks resolved* and *Confirm done* |
| All sites | Every site worst first with its state and next step, and the tools |
| Site | Diagnosis, filterable URL table (by state, flag or search), why each page isn't indexed and what to do, how many pages have a Google verdict and how old they are, and *Data from <time>* (amber after 36 hours). Per URL you can open the page, inspect it in Search Console, **ignore** it (never submitted, off the work lists) or add a note. Also: the internal links to add, **Run now** for the site, and **Pause changes on this site** |
| Pages | Every URL that needs a look, worst first, with its evidence and one next action (`#/pages`, the former Issues workspace; `/workspace` now opens it). See [docs/indexation-workspace.md](docs/indexation-workspace.md) |
| Growth | Searches each page already shows for, and where one change pays (see *Search opportunities* above) |
| Recovery | Whether Google and Bing still show each site (against its own usual level), the date of the step down, the checks that rule out a manual action or technical block, and the headings repeated across a site's posts. Each site's page decisions (the prune plan, with CSV) are at `#/recovery/<site>`; its prune queue and cleanups are one tap away |
| Revival | Per-site traffic verdicts with confidence (Bing and Google), a daily-clicks chart, where the lost clicks went by kind of page, Bing's crawl report and its findings, and the pages to recover first with a specific next step for each |
| Crawlers | Googlebot and Bingbot fetches per site and day from Cloudflare, the status codes they got, the most-fetched missing pages, and the pages fetched least |
| Plan | Every action ranked by expected gain, with one-click handling. A page that needs links shows whether the autopilot proposed or applied one, or found no anchor, and up to three pages to link from (with *Find in WordPress*). Pages the link autopilot still works on and pages the prune queue takes out are left out. The model behind the estimates is under *How estimates work* |
| Runs & logs | *System health* from the PC's heartbeat (last check, checks failed in a row, runs stopped unfinished and failed in 7 days, Google inspections waiting for a retry, the engine version and update state, the scheduled task's program and logon, boot time, unexpected shutdowns, free disk, database size); a 14-day strip of the hours the PC checked in, ran or was silent; runs and checks you queued (cancel, retry); and the history, filtered by *Daily + manual*, *Fresh* or *Failed*. A tap on a run shows its full error and options, *View log* its own log (`log:<run id>`, kept 14 days; the plain `log` is the last full run's, never a fresh tick's), and a failed run has *Retry*. **Run now** is here too |
| Alerts | Open alerts grouped by kind, with the sites they are on, the newest message, one button for the next step and *Acknowledge group*; filter by site. Urgent groups come first, then warnings, then (since 30 Nov 2026) the routine page changes Today folds under *Worth a look*, marked so. Good news of the last 7 days is a separate list that never counts as unread (it is acknowledged by itself after a week). *Cleared on its own* lists alerts the engine closed, with the reason; acknowledged ones stay visible for 14 days |
| Results | What the links the engine applied measurably did (see *Measured results* above), the controlled experiment, and whether Googlebot fetched each changed page again |
| Analytics | (formerly Overview) **Your priorities**: one ranked to-do list (urgent problems first, then approvals and quick wins, then technical fixes, then content work), each with its expected gain, effort and a one-click link. Also: where pages get stuck (found → indexable → known to Google → crawled → indexed), the indexed-share trend, top pages, last-30-days impact, alerts, and every site with its next step |
| Connections | A **setup checklist** of the one-time steps still open on enabled sites (cache purge, IndexNow key file, WordPress login, Search Console or Bing access), one block per action that fixes them since 30 Nov 2026 (adding Zone > Cache Purge to the one Index Engine Cloudflare token fixes every site's cache purge), each with the sites it covers and one way to do it. An IndexNow key file is marked optional and listed last: Bing already gets every URL through its own API, within its daily allowance, and the key adds Yandex, Seznam and Naver. Then the connection check (`python indexengine.py doctor`, and automatically after every daily run): Google, Bing, IndexNow, the WordPress login (a real read-only `users/me` call), the Cloudflare cache-purge, analytics and DNS tokens per site, each site's onboarding state, and a *PC* row (last boot, unexpected shutdowns in 7 days, the scheduled task's program and logon type; it replaces the old `windows_scheduler` row). While the task still starts `python.exe`, since 30 Nov 2026 its fix says why: *Run without a console window* turned off, switched back after no hidden tick ran, no `pythonw.exe`, a failed start test, or simply that the next tick switches it. Every row that is not fine carries the exact fix or a how-to line. The online checks run side by side and stop after 45 seconds |
| Settings | **Pause everything that changes something** (submissions, links, cleanups, prunes; undo requests still run), daily run time, request-list size, an inspection cap, the fresh-content check, retrying failed Google inspections (`google_retry`), *Run without a console window* (`run_hidden`, on unless you turn it off), Autonomous mode (and whether it includes gearuptofit), the daily caps for cleanups, prunes and links, the control group's size, the link autopilot, **Notify me on this phone** with what is sent, quiet hours and the digest time, enable, disable or add websites, and engine updates. A save sends only what you changed; when another device changed the same setting since the page was drawn, nothing is saved and the page reloads (*Changed on another device; reloaded*) |

**Run now** is on Runs & logs, on each site's page and in Search or jump. It queues a run for one site or all sites, and can be set to measure only, re-fetch every page, or dry-run. When the PC has not checked in for 30 minutes, the confirmation says so.

**Loading on a phone.** A request that takes over 20 seconds counts as failed. When the dashboard cannot be reached, the page keeps what it has and a banner says *Can't reach the dashboard; showing data from <time>* with *Retry*; it refreshes by itself when you come back to the tab after a minute or the phone is back online.

**Installable.** The dashboard has a web app manifest and icons: on a phone, *Add to Home Screen* (iPhone: Share → *Add to Home Screen*) opens it full screen like an app. Its service worker only shows notifications; it caches nothing, so the dashboard always loads fresh.

**Stack:** a static app (no framework, no build step) with Pages-style Functions; D1 for state, KV for results. Signing in uses a password and a signed HttpOnly cookie, with login rate limiting; the engine uses its own bearer token. Since 30 Nov 2026 the cookie is `SameSite=Lax`, so a link tapped in a notification, mail or chat arrives signed in (writes must still be same-origin JSON), and the sign-in page returns you to the page you asked for. Besides the login page, only the manifest, the service worker, the icons and the theme script are served without signing in.

**What the engine uploads (`engine/dashboard.py`, `engine/publish.py`).**
- **The heartbeat**, `POST /api/engine/heartbeat`, at the end of every tick and every 5 minutes while a run works: whether a run is in progress (which, since when, at which stage), the last tick's outcome, how many ticks failed in a row, the last good full run, runs in 7 days (ok, failed, killed, interrupted), Google inspections waiting for a retry, the self-update state, and the PC (time zone, last boot, unexpected shutdowns, database size, free disk, the task's program and logon type; the PowerShell part is read at most hourly). It waits at most 20 seconds and is tried once more after 2, so a slow dashboard never holds a tick up.
- **Site tables are sent only when they changed.** Each `site:<site>` table is hashed without its upload time; an identical one is skipped (the hashes are kept in `site_meta` `__dashboard_hashes__`, forgotten when the dashboard URL changes) and still re-sent once a day. Each table also goes up in parts (`site:<site>:prune`, `:opportunities`, `:crawl`, `:revival`), so a page loads only what it shows. The summary says when each site's stored table was made (`sites[].table_at`), when the last full run uploaded (`full_run_at`, which a fresh tick does not move), and each site's setup gaps (`sites[].setup`: cache purge, IndexNow key, WordPress login, Google or Bing access, each with its fix).
- **A failed upload is said, not hidden.** A run whose upload missed a site table, the summary or the log is closed ok with the note *upload incomplete: <keys>* and an `upload_incomplete` warning; the next run sends everything again.
- Settings pulled from a dashboard on this PC (a local preview) are kept under `__dashboard_local__`, so a preview never replaces the live settings the engine honours when offline.

Pushing to `main` deploys through `.github/workflows/deploy-dashboard.yml`, which applies D1 migrations, builds and deploys, then smoke-tests the auth wall. What it deploys is `worker-entry.js`: the dashboard and the watchdog cron. Before that, CI (`.github/workflows/ci.yml`) runs the dashboard's tests (`npm test`), builds it, and bundles the production Worker in a dry run to check that it has both handlers and the 15-minute cron. The workflow uses repo secrets `CLOUDFLARE_API_TOKEN` (a token limited to Pages, D1, KV and Workers Scripts on one account) and `CLOUDFLARE_ACCOUNT_ID`.

To deploy by hand:

```
cd dashboard
npm run deploy
```

This needs `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` in the environment.

**Local development:**

```
cd dashboard
npm ci
npx wrangler d1 migrations apply index-engine --local
npx wrangler pages dev --port 8788
```

Local secrets go in `dashboard/.dev.vars`: `DASHBOARD_PASSWORD`, `SESSION_SECRET` and `ENGINE_TOKEN` (and, to try notifications, the `VAPID_*` keys or `NTFY_URL`). `pages dev` serves the dashboard without the watchdog cron; the watchdog's rules are covered by `npm test` (`tests/notify.test.cjs`).

**Rotating secrets:**

```
npx wrangler secret put <NAME> --config wrangler.worker.jsonc
```

- Changing `SESSION_SECRET`, or since 30 Nov 2026 `DASHBOARD_PASSWORD`, signs every device out.
- Changing `ENGINE_TOKEN` also requires the new token in `Index-Engine-Dashboard.json`.
- New `VAPID_*` keys do not carry over to the phones already subscribed: on each phone, Settings → *Turn off*, then *Turn on* again.

### Phone notifications and the watchdog

**What it watches (since 30 Nov 2026; `dashboard/lib/notify.js`).** The PC cannot report its own absence, so the dashboard Worker checks every 15 minutes and tells your phone:
- **Your PC goes silent:** no heartbeat for 40 minutes (150 minutes while a run is in progress), once per outage and once more after 3 hours; and when it is back.
- **The daily run did not happen:** no run (daily, queued from the dashboard or started by hand) finished ok by 2 hours after the daily run time, on the PC's clock.
- **A run failed**, a fresh check excepted, including one that stopped before finishing.
- **Urgent alerts:** new ones, in one message.
- **The evening digest,** once a day at the digest time (19:00 by default): the last 24 hours and what waits for you (prunes per site, cleanups only you may approve, gearuptofit's items, the request list, open fixes).

Settings chooses which of these you get, quiet hours (on the PC's clock; everything waits except a PC silent for 3 hours, and what still applies goes out when they end) and the digest time. A tap on a notification opens the page it is about. The same cron also raises an urgent `engine_offline` alert while the PC is silent and closes it when it is back, acknowledges good news older than a week, closes runs left "running" for 3 hours, expires queued runs the PC never picked up within a day, and checks the fixes that carry an automatic check (read-only, against the engine's last upload). Its secrets belong to the dashboard Worker: no credential leaves the PC, and nothing on any site changes.

**Setting it up, once.** Choose one channel:

- **Web Push** (no third-party service). Create the key pair and store it as Worker secrets:

  ```
  cd dashboard
  npm run vapid
  ```

  It prints a new key pair and the exact `npx wrangler secret put VAPID_PRIVATE_KEY --config wrangler.worker.jsonc` commands (also for `VAPID_PUBLIC_KEY` and `VAPID_SUBJECT`); run them.
- **Or ntfy:** `npx wrangler secret put NTFY_URL --config wrangler.worker.jsonc` with the URL of your topic (for example `https://ntfy.sh/<a long random name>`), and subscribe to that topic in the ntfy app. Messages then pass through ntfy's server.

With Web Push, open the dashboard on the phone, go to Settings → **Notify me on this phone** (also *Notifications* in the menu), tap *Turn on* and then *Send a test*; Today offers *Turn on* too until the phone is subscribed. On an iPhone, first add the dashboard to the home screen (Share → *Add to Home Screen*) and open it from there: iOS sends web notifications only to home-screen apps. With ntfy, *Send a test* in the same card checks the topic.

## What happens on each run

The first run fetches every page (about 4,000 URLs across the 10 sites on 23 Oct 2026, roughly 10 minutes; the 12 sites added on 25 Nov 2026 add about 4,600 sitemap URLs, about 3,300 of them on tenderatlas.shop). Later runs only re-fetch pages that changed or are older than 7 days.

1. **Discover.** It reads robots.txt, every sitemap (recursing through indexes, ignoring `image:loc`) and, on WordPress, the public REST API. A published post that no sitemap lists gets flagged.
2. **Audit.** It fetches each URL the way a crawler does and records:
   - status, redirects, `noindex` (meta tag or header), and robots.txt rules for Googlebot and bingbot
   - the canonical target and the main-content word count
   - a content fingerprint, used to find near-duplicates
   - every internal link, used to find orphans and pages linked only from menus
3. **Traffic history** (Bing and Google): the daily series, Bing's crawl report and the per-page before/after windows, then a handful of live requests to URLs that earned clicks but are unlisted or are spelling variants of listed pages.
4. **Google** (needs the service account):
   - Any page with a Search impression in the last 14 days counts as indexed, so it costs no quota, unless Google's latest inspection, made after those impressions, says it is not indexed.
   - Everything else goes through the **URL Inspection API**: 2,000 per property per day, never-checked and highest-value URLs first.
   - Each URL is re-checked only when its state is stale (7–45 days, depending on the state) or the page changed.
   - An inspection that failed on the network or on Google's side is tried again within the run, then by the idle ticks 30 minutes later (2 hours, 8 hours, then a day if it keeps failing); one Google refused (HTTP 400/404) waits a day.
5. **Bing** (needs the Bing key). It pulls page traffic, so pages that earn Bing clicks are protected, and checks crawl status for submitted URLs.
6. **Submit.**
   - **IndexNow** where the site hosts a key file. One call reaches Bing, Yandex, Seznam, Naver and Yep.
   - Otherwise, or when IndexNow refuses a batch, the **Bing URL Submission API**, within the daily allowance Bing reports. What does not fit waits, and the log says how much and for how long.
   - **Sitemaps and the RSS feed, to Search Console and Bing:** each is registered once, then resubmitted only when URLs were added or updated since its last submission (at most hourly). A WebSub hub, if the feed declares one, is notified too.
   - Only URLs that are indexable right now are sent: 200 status, no redirect, no `noindex`, self-canonical, allowed by robots.txt.
   - Each URL goes out once per channel, and again only when its `lastmod` changes.
7. **Triage, revival and report.** Every URL gets one bucket and one concrete action, every site gets its traffic verdict and revival picture, and clear changes raise alerts (traffic: weekly at most; Bing findings: monthly at most). See `out/`.

## What it deliberately does not do

- **Google Indexing API.** Google limits it to job-posting and livestream pages and says misuse can revoke access ([quickstart](https://developers.google.com/search/apis/indexing-api/v3/quickstart), updated 16 Oct 2026). Tools and services that use it for blog posts are breaking that rule. On sites Google already rates low, that is a risk with no upside.
- **Clicking "Request indexing" for you.** There is no API for it, and automating the Search Console UI is bot activity. The app gives you a short daily list (`request_indexing_today.csv`) with direct links instead. It includes only URLs where a request can help: Google has never seen the page, the page has been fixed since Google's last look, or it changed after Google crawled it.
- **Changing your sites without a rule you set.** Links and scaffolding cleanups are applied after your approval or under Autonomous mode, within daily caps, with backups and undo; noindex and 301s only after your approval. Everything else is the owner's (see `PORTFOLIO-GUARDRAILS.md`).
- **Writing or rewriting text with a language model.** The engine has no language model and does not merge posts, rewrite sentences to fit an anchor, or rewrite titles. Text it did not see on the page is the kind of content Google's scaled-content systems judge, and the guardrails reserve it for the owner. Links are placed only where the anchor's words already stand in the post.
- **Automatic title tests.** Rewriting a ranking page's title and reverting it after three weeks changes what searchers see on a page that already earns clicks; the Growth page names the gap and leaves the edit to you.

## Output (`out/`)

| File | Use it for |
|---|---|
| `report.html` | Open this first. Per-site diagnosis, highest-value fixes, today's request list, link suggestions |
| `fix_technical.csv` | Blocked URLs (4xx/5xx, redirects in sitemaps, `noindex`, robots, canonical elsewhere, missing from sitemap). The only bucket a fix is guaranteed to clear |
| `google_not_indexed.csv` | Indexable pages Google declines, with the reason and what would change it |
| `internal_link_plan.csv` | For each stuck page: up to 3 related pages Google already indexes, or that earn Bing clicks, that should link to it |
| `request_indexing_today.csv` | Today's list for the Search Console button (10 URLs across all sites by default), with direct links |
| `near_duplicates.csv` | Pairs whose main text overlaps by 50% or more |
| `prune_plan.csv` | One decision per indexable page (keep, fix, merge, redirect, noindex, review), with the evidence and the target for merges and redirects |
| `urls.csv` | Every URL with bucket, flags, reason, action and value score |
| `summary.csv` | Per-site counts, plus the change in indexed pages since the first run |
| `index_engine.db` | All state (SQLite). Delete it to start over |
| `logs/` | `run-*.txt` and `fresh-*.txt`: one log per run or fresh tick (an idle tick keeps none). `ticks-YYYYMMDD.txt`: one line per tick (outcome, duration, fresh-check failures per site, Bing checks, throttle or pause and when it ends, Google retries, and any error with the lines that report it). `console-YYYYMMDD.txt`: what Python printed when there is no console window, and every crash or hang trace. Kept 60 days. Secrets are scrubbed |
| `backups/db/auto-YYYYMMDD.db` | The weekly automatic copy of the database; the newest 2 are kept |

## Reading the buckets

| Bucket | Meaning | What changes it |
|---|---|---|
| Indexed | Google serves it | — |
| Crawled, not indexed | Google read the page and judged it not worth indexing | Changing the page: unique substance, merging with a stronger page, or removal. Re-submitting does nothing |
| Discovered, not crawled | Google knows the URL but rates it (or the site) low priority | Links from pages Google already indexes; site-wide quality |
| Unknown to Google | Never seen | A sitemap Google reads, internal links, then a request |
| Fixed since Google's last look | Google saw a 404, `noindex` or redirect that is now gone | Request indexing |
| Google picked another URL | Treated as a duplicate | Make the page distinct or merge (check Bing clicks first) |
| Technical buckets | The page tells engines not to index it, or is broken | Fix it, or drop it from the sitemap |

When most checked pages on a site are "crawled/discovered, not indexed", the report says so plainly. That is Google judging the whole site, and no submission tool changes it.

Two readings changed on 30 Nov 2026 (`engine/triage.py`). When 80% or more of a site's sitemap conflicts are error answers from a single day and the pages fetched since answered normally, the diagnosis calls it a probable passing outage on that day and says the pages are being checked again, instead of telling you to drop them from the sitemap (tenderatlas.shop, 25 Nov 2026: 1,230 pages answered 404 when its database read cap ran out). And a page with recent Search impressions no longer counts as indexed when Google's not-indexed verdict is newer than those impressions (72 pages on 30 Nov 2026).

## Credentials

It reads `D:\Claude\SEO-Setup\GSC-Bing.txt`, the same file `export_gsc_bing.py` uses. Credentials are never printed or written anywhere.

- **Google service account:** needs access to each Search Console property.
  - *Restricted* is enough for inspection and performance data.
  - Submitting sitemaps needs *Full* or *Owner*. Without it the log says so, and nothing else breaks.
- **Cloudflare Analytics Read tokens** (`Index-Engine-Cloudflare-Analytics-Token.txt`, one per account, created 28 Nov 2026): read-only, used only for crawler telemetry. Without the file the Crawlers page says so and nothing else changes.
- **Bing key:** the Bing Webmaster Tools API key. The file holds two key-shaped values, and on 23 Oct 2026 the first one was stale (`InvalidApiKey`). The app tests each candidate and uses the one Bing accepts.

Without credentials the app still discovers, audits, submits through IndexNow where a key file exists, and reports.

## Automatic onboarding of a new site

Until 27 Nov 2026 each new site needed browser work in two accounts (11 sites took about an hour on 25 Nov). `engine/onboard.py` now does it at the start of every submitting run, for each site the engine has no Google property or no verified Bing site for:

- **Google:** the service account gets a DNS token from Google's Site Verification API, writes it as a TXT record at the domain, becomes a verified owner of the Domain property and adds `sc-domain:<domain>` to its Search Console list. Accounts listed in `onboarding.json` as `"google_owners"` are made owners too, so the property shows in their Search Console.
- **Bing:** the site is added to the Bing account the engine's key belongs to and verified with that account's DNS record (a CNAME named after the account's `msvalidate.01` code, pointing at `verify.bing.com`). The code is read from sites the account already holds, or from `onboarding.json` as `"bing_code"`.

Each step checks before it writes, so a run that stops half-way is finished by a later one. A record Google or Bing cannot see yet is "waiting" and is retried after 6 hours; something missing is said in one log line and in the setup checklist on Connections.

**Only genuinely new sites (since 30 Nov 2026).** A site that ever had a Search Console property or a Bing site (remembered as `gsc_known` / `bing_known`, also when access is lost later) is never set up again: a site that loses access says so in the run log and in the setup checklist, and gets no new DNS records. When the account's own site list cannot be read in a run (a network error, or an empty list while sites are known to have access), that half of onboarding is skipped for every site, with the log line `[onboard] skipped: Search Console site list unavailable` (or Bing): a network blip must never start DNS or property writes. gearuptofit.com is never onboarded, even with `--force`: its AGENTS.md requires the owner's click.

It needs, once:
- **Google's Site Verification API** switched on in the service account's Google Cloud project (free).
- **A Cloudflare token with Zone Read and DNS Write** on the account that holds the domain. Tokens are read from `D:\Claude\SEO-Setup\Index-Engine-Cloudflare-DNS-Token.txt`, `Cloudflare_API-Token.txt` and the cache-purge token file (or `INDEX_ENGINE_DNS_TOKEN_FILES`); every token is tried, and none is printed.

A site whose DNS is not on Cloudflare (imagealchemy.app) still needs the manual steps.

## IndexNow setup for a site without a key file

**Needed where Bing's allowance is small.** Bing's URL Submission API gives each site a daily and a monthly allowance: 10,000 a day on the older sites, about 100 a day and 500 a month on a new one. On 26 Nov 2026 that left 375 pages of borderwise.online and 1,072 of tenderatlas.shop waiting. IndexNow has no such allowance (10,000 URLs per call), and it also reaches Yandex, Seznam, Naver and Yep.

When the allowance runs out, the run log says so in one line per site: how many URLs wait, how many went out today, and roughly how many days that is, or that the month's allowance is too small.

**A key hosted on several sites** is listed once, under `"*"`, in `indexnow_keys.json` (the file is not in git):

```json
{"*": {"key": "<key>"}}
```

Every site that serves `/<key>.txt` then uses IndexNow, and a new site built from the same template needs no entry. A site that does not serve the file is asked for it once per run and keeps using the Bing API. `"keys": ["<key>", "<key>"]` lists more than one. On 26 Nov 2026 the eleven sites added that week all served the same key file.

If IndexNow refuses a batch, the same run falls back to the Bing API within its allowance.

To add IndexNow to a site that has no key file, pick one option:

- **Rank Math, the official "IndexNow" WordPress plugin by Microsoft Bing, or Cloudflare Crawler Hints:** turn it on. The plugin then pings on every publish or update. For the app to submit too, add the key here as well.
- **Manual setup:**
  1. Generate a key, for example: `python -c "import uuid;print(uuid.uuid4().hex)"`
  2. Upload a file named `<key>.txt`, containing only the key, to the site root.
  3. Add it to `indexnow_keys.json` next to `indexengine.py`:

```json
{"example.com": {"key": "<key>"}}
```

The app verifies the file is live before using it.

## Run it every day (Windows Task Scheduler)

The task **"Index Engine"** is already registered. It runs `indexengine.py tick` every 10 minutes with:
- `C:\Python312\python.exe` (or `pythonw.exe` with *Run without a console window* on, see below) and the working directory set to this folder
- a catch-up start if the PC was off
- permission to run on battery
- a 2-hour limit
- a lock file so runs never overlap

`tick` decides whether anything needs doing. A queued dashboard run goes first; otherwise the daily run happens once, after the time set in the dashboard.

A second task, **"Index Engine (wake)"** (added 27 Nov 2026), runs the same `tick` once a day with *Wake the computer to run this task* on, one minute after the dashboard's daily run time. When that time changes in the dashboard, the next tick moves the task with it (`engine/power.py`). While a run holds the lock the engine tells Windows the system is needed, so a PC woken for the run does not fall back asleep part-way. It needs you logged in (the screen may be locked) and wake timers allowed on mains power; running while logged out needs an administrator to change both tasks' logon type once (see [Keeping the engine alive](#keeping-the-engine-alive)).

**What it guarantees when things go wrong**
- **Pause and paused sites are honoured even offline.** The engine keeps the last settings the dashboard gave it. If the dashboard cannot be reached, a paused engine stays paused and a disabled site stays untouched, instead of the settings silently lapsing.
- **A paused site is never touched.** Not by a scheduled run, a queued run (the dashboard marks it "skipped: paused in Settings", not "done"), a link edit or the fresh-content check. With everything paused, or a site or its changes paused, approved links, cleanups and prunes wait; undo requests still run, because taking a change back only lowers the risk. A dry run, a run without credentials and a run without WordPress stop undo too.
- **One run at a time, and a crash cannot block the next.** The lock is taken atomically and records the process and when it started. A lock left by a crashed or killed run (its process is gone), a lock written before the PC last started, or one whose process number now belongs to another program, is taken over at once; a busy lock is not a failure.
- **A run the PC never finished blocks nothing.** The next tick closes it, on the dashboard too (as failed, with its last log line and its partial log), and a daily run is tried again 30 minutes later (see [Keeping the engine alive](#keeping-the-engine-alive)). The dashboard also closes a run that has been "running" for 3 hours, whether or not the PC is on.
- **A crashed quick tick loses nothing.** It is recorded as failed, the lock is released, and the new-post watermark has not moved, so the next tick picks the same posts up again.
- **Evidence is never overwritten by an error.** A failed Google inspection keeps the last real verdict and leaves no history row; a Bing lookup is only recorded after Bing answered for that URL.
- **Bing's lookup limit is shared fairly.** `GetUrlInfo` is throttled per account, so the sites take turns, calls are paced, and the first throttle ends the check until the next run. When the idle ticks checked any URL in the last hour, the daily run leaves the crawl checks to them instead of running into the same throttle. Since 30 Nov 2026 a `ThrottleUser` answer to the first lookup of a check (the account's lookups for the day are used up: they stopped at about 450-470 a day on 28-30 Nov) pauses the crawl checks of idle ticks and runs until the next 00:00 UTC, where the engine also starts Bing's daily URL Submission allowance (meta `__engine__` `bing_url_info_paused`); the tick line says *Bing: crawl checks paused until 02:00 (00:00 UTC)*. Before, every idle tick asked once more and was refused. A throttle after some lookups answered ends only that check.

To check it:

```
schtasks /Query /TN "Index Engine" /V /FO LIST
```

Google's inspection quota resets at midnight Pacific time, which is 10:00 in Greece for most of the year (09:00 for a week or two around the DST changes). A 10:30 run starts with a full day of quota. A daily run covers a 2,000-page site in 1–2 days, then keeps every page's state current.

## Keeping the engine alive

The engine runs only on this PC (the credentials never leave it), so it works while the PC is on and the task starts it. Until 30 Nov 2026 a daily run whose process died stayed "running", blocked the retry for 4 hours and left no reason (9 such deaths in November; on 17 Nov three in a row cost the whole day). This is what the engine now does by itself, and the one-time steps that make the PC itself more dependable.

**What the engine does by itself**
- **Dead runs are closed within one tick (the run reaper).** Each run records its process, its dashboard run, the stage it is in and its log file (`local_runs`). Holding the run lock proves that no other engine process exists, so at the start of every tick and every run, a row still "running" for another process is dead. It is closed as *killed* (*interrupted* when its console window was closed, *failed: timed out during <stage>* when the deadline stopped it), its dashboard run is closed with the last log line, its partial log is uploaded as that run's log, and an `engine_run_killed` alert says so: urgent when it is the second dead or failed daily run of the day. Rows older than a day are closed quietly. Since 30 Nov 2026 a row after which a daily, dashboard or manual run already finished ok gets no alert, only its dashboard run closed (the 08:30 UTC daily run of 30 Nov died after two log lines, its 12:30 retry finished ok, and the alert raised at 20:20 asked about a problem eight hours over). An open `engine_run_killed` alert closes by itself once such a run that started after the dead run's start has finished ok, also when it finished before the alert was raised.
- **The daily run is tried again 30 minutes later**, not 4 hours: a daily run that failed on an error is retried 30 minutes apart, at most 3 times a day, and one stopped from outside (killed, its window closed, a power cut) up to 4 times more, counted apart.
- **No run stays "running" while Python can still act.** Ctrl+C or an exit marks it *interrupted*; any other error marks it *failed*, with the traceback in its log and whether the cause was outside the code (`error_class` 'external': a network or HTTP error, a site that does not answer) or the engine's own ('engine'). Only the second kind can roll a self-update back.
- **A hung run stops itself.** Every 20 minutes of a run, every thread's stack goes into its log. At 105 minutes, under the task's 2-hour limit, the engine logs every stack once more, closes the run as failed (*timed out during <stage>*), releases the lock and exits with code 3, so the next tick can retry instead of Windows killing it without a word.
- **Crash logs.** `out/logs/console-YYYYMMDD.txt` receives a hard crash (faulthandler), every uncaught exception and, under `pythonw.exe`, everything the engine prints. Closing the console window is noted there and in the run log (`console window closed (CTRL_CLOSE_EVENT)`) and marks the run interrupted. The console's QuickEdit mode is switched off while the engine runs, so a click into its window can no longer freeze it.
- **Every tick leaves a trace.** A row in the `ticks` table (outcome `idle`, `fresh`, `run`, `dashboard`, `doctor`, `locked`, `updated` or `error`, its duration and error; kept 30 days) and a line in `out/logs/ticks-YYYYMMDD.txt`. An error in one step of a quick tick (applying links, cleanups or prunes, the fresh check, the Bing or Google retries) is logged there and counted, and the rest of the tick goes on.
- **The heartbeat.** Every tick, the failing ones and those that find a run in progress included, ends with `POST /api/engine/heartbeat`, and a run sends one every 5 minutes while it works (its content is listed under *What the engine uploads* in [The dashboard](#the-dashboard-dashboard)). The dashboard can then show "Working: daily run · Google inspection · 12 min" instead of an engine that went quiet, Runs & logs shows its *System health* card and the 14-day check-in strip, and the watchdog can tell you when the heartbeats stop.
- **The connection check after every daily run.** `doctor` runs read-only and uploads its report, so the Connections page is never older than a day.
- **Weekly maintenance, at the end of the daily run.** `PRAGMA quick_check` first: a damaged database raises the urgent `database_damaged` alert and is not backed up (the last good copy stays). Otherwise the database is copied to `out/backups/db/auto-YYYYMMDD.db` (the newest 2 are kept), logs older than 60 days and `ticks` rows older than 30 days are deleted, snapshots older than 90 days are thinned to one per site and day, and SQLite tunes itself (`PRAGMA optimize`). The undo backups (`out/backups/links`, `out/backups/cleanup`) and the hand-made `before-pr*` copies are never touched.

**Run without a console window (`run_hidden`, Settings > *Run without a console window*; on unless you turn it off, since 30 Nov 2026).** The task was registered with `python.exe`, which opens a console window on every tick; closing that window or clicking into it can stop or freeze a run (nine daily runs in November 2026 died within about two minutes, without a traceback, while the PC was on). A setting you never touched counts as on: Settings shows it ticked and the dashboard hands the engine `true`, and a save sends it only when you change it; only turning it off keeps the console window. With the setting on, the next tick first checks that `pythonw.exe` (next to `python.exe`) starts and writes a test file within 20 seconds, then points the task "Index Engine" at `pythonw.exe` with the same arguments and folder. Nothing here needs administrator rights. The wake task stays on `python.exe` as the fallback: when it finds that no tick has run under `pythonw.exe` for 3 hours, and none comes within 15 minutes of the PC waking (so a night asleep or switched off does not count), it switches the main task back to `python.exe` and raises the urgent `engine_task_reverted` alert. To try again, turn the setting off and on. Turning it off switches the task back. To see what the task runs:

```
powershell -NoProfile -Command "(Get-ScheduledTask 'Index Engine').Actions | Format-List Execute, Arguments, WorkingDirectory"
```

**Optional, once, as administrator: run while nobody is signed in.** Both tasks run only while you are signed in. After a power cut or a Windows restart nothing runs until someone signs in (on 29-30 Nov 2026 that cost 10.8 hours). Registering them with an S4U logon makes them run whether or not anyone is signed in, without storing a password. In PowerShell opened with *Run as administrator*, signed in as the PC's owner:

```powershell
$p = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType S4U -RunLevel Limited
'Index Engine', 'Index Engine (wake)' | ForEach-Object { Set-ScheduledTask -TaskName $_ -Principal $p }
(Get-ScheduledTask 'Index Engine').Principal.LogonType      # S4U
```

Caveat: an S4U task cannot use your saved network credentials. The engine itself needs only local files and outbound HTTPS, but the self-update's `git fetch` may need them. Test it: within the next hour `out\update_state.json` must show `"last_result": "current"` (or `"updated"`) with a `checked_at` after the change, and the dashboard's update state must not say *error*. If it says *error*, switch back with the same two lines and `-LogonType Interactive`, or update by hand with `git pull` from then on. An S4U task never shows a window, so `run_hidden` then makes no difference.

**Once, on the PC: come back after a power cut.** Software cannot switch a PC on. In the BIOS/UEFI set *Restore on AC power loss* (also called *AC Back* or *After Power Failure*) to *Power On*, and consider a small UPS. With the S4U tasks above, the engine then resumes within 10 minutes of the PC starting, without anyone signing in.

**Once, as administrator: keep Task Scheduler's history.** It is off by default, so Windows keeps no record of when a task started, ended or was stopped at its 2-hour limit. Turn it on (in an elevated Command Prompt or PowerShell):

```
wevtutil sl Microsoft-Windows-TaskScheduler/Operational /e:true
```

The task's *History* tab in Task Scheduler then lists every start and exit code.

**Once: phone notifications.** The PC cannot report its own absence, so the dashboard's watchdog does: it tells your phone when the PC has been silent for 40 minutes, the daily run is missing or failed, or an urgent alert came in, plus an evening digest. Its setup (a Web Push key pair or an ntfy topic, as Worker secrets, then *Notify me on this phone*) is under [Phone notifications and the watchdog](#phone-notifications-and-the-watchdog).

"use strict";
const test = require("node:test"), assert = require("node:assert/strict");
require("../public/guide.js");
// Evaluate the browser script in an isolated VM, like the app-view suite. No module loader
// or other test's globals can change which model the test is exercising.
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const M = vm.runInThisContext(fs.readFileSync(path.join(__dirname, "../public/today.js"), "utf8") + "\n;TodayModel;", {filename:"today.js"});
const now = Date.parse("2026-12-13T10:00:00Z");
const traffic = (end, clicks, previous, days = 28) => ({google: {
  end, clicks_now: clicks, clicks_prev: previous, days_reported_now: days, days_reported_prev: 28
}});
const site = (name, counts, t, extra = {}) => ({site:name, urls:100, counts, traffic:t, ...extra});
const state = {settings:{sites_disabled:{value:["paused.example"]}}};

test("command center uses measured outcomes, excludes paused sites, and compares one reporting window", () => {
  const summary = {generated_at:"2026-12-13T09:00:00Z", sites:[
    site("a.example", {INDEXED:60, CRAWLED_NOT_INDEXED:20, BROKEN:1}, traffic("2026-12-11", 20, 10),
      {ai_access:{checked_at:"2026-12-13T09:00:00Z",search_blocked:["PerplexityBot"]}}),
    site("b.example", {INDEXED:20}, traffic("2026-12-11", 0, 3),
      {ai_access:{checked_at:"2026-12-10T09:00:00Z",search_blocked:[]}}),
    site("c.example", {INDEXED:5}, traffic("2026-12-10", 500, 300)),
    site("d.example", {NOT_INSPECTED:100}, traffic("2026-12-11", 90, 20, 9)),
    site("paused.example", {INDEXED:999}, traffic("2026-12-11", 999, 99))
  ]};
  const m = M.commandCenter(summary, state, [], [], now);
  assert.equal(m.sites, 4);
  assert.equal(m.indexed, 85);
  assert.equal(m.checked, 3);
  assert.equal(m.clicks, 20);
  assert.equal(m.previousClicks, 13);
  assert.equal(m.trafficSites, 2);
  assert.equal(m.trafficEnd, "2026-12-11");
  assert.equal(m.aiChecked, 1);
  assert.equal(m.aiBlocked, 1);
  assert.equal(m.broken, 1);
  assert.equal(m.freshness.fresh, true);
});

test("empty, incomplete and stale evidence are not fabricated as zero or live", () => {
  const m = M.commandCenter(null, {}, [], [], now);
  for (const k of ["indexed", "known", "clicks", "previousClicks", "broken", "aiBlocked"]) assert.equal(m[k], null, k);
  assert.equal(m.freshness.fresh, false);
  const old = M.commandCenter({generated_at:"2026-12-09", sites:[site("a.example",{INDEXED:7},traffic("2026-12-09",8,5))]}, {}, [], [], now);
  assert.equal(old.indexed, 7);
  assert.equal(old.freshness.fresh, false);
});

test("decision inbox and missions are distinct, bounded and based on real internal routes", () => {
  const cards = [{key:"urgent",title:"A"},{key:"optional",optional:true}];
  const priorities = [
    {key:"urgent",kind:"broken",href:"#/fixes"},
    {key:"outside",kind:"content",href:"https://example.com"},
    {key:"1",kind:"opportunities",href:"#/growth"},
    {key:"2",kind:"engine_gap",href:"#/growth"},
    {key:"3",kind:"content",href:"#/plan"},
    {key:"4",kind:"ai",href:"#/growth"}
  ];
  const m = M.commandCenter(null, {}, cards, priorities, now);
  assert.deepEqual(m.required.map(c=>c.key),["urgent"]);
  assert.deepEqual(m.routine.map(c=>c.key),["optional"]);
  assert.deepEqual(m.missions.map(p=>p.key),["1","2","3"]);
});


test("analytics charts preserve missing data, zero clicks and honest index coverage", () => {
  assert.deepEqual(M.visualMetrics({clicks:null,previousClicks:10,indexed:null,known:null}),
    {clicks:null,previous:null,currentWidth:null,previousWidth:null,delta:null,indexed:null});
  const v=M.visualMetrics({clicks:0,previousClicks:20,indexed:30,known:60});
  assert.equal(v.currentWidth,0); assert.equal(v.previousWidth,100); assert.equal(v.delta,-20); assert.equal(v.indexed.share,.5);
  assert.equal(M.visualMetrics({clicks:4,previousClicks:null,indexed:12,known:10}).indexed,null);
  assert.equal(M.visualMetrics({clicks:4,previousClicks:null}).previousWidth,null);
});

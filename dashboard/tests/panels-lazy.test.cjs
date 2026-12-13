"use strict";
// panels.js lazy loading of the area modules (2026-12-13): index.html no longer lists them; IEPanels.ensure() adds
// them once, in order, after the first paint or when a view asks for a slot, and asks app.js for one redraw then.
const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const pub = (f) => fs.readFileSync(path.join(__dirname, "../public", f), "utf8");
const h = (tag, attrs = {}, ...kids) => ({ tag, ...attrs, kids: kids.flat() });

test("the area modules load lazily, once, in order; a view drawn before them is drawn again when they arrive", async () => {
  const added = [], events = [];
  class CustomEvent { constructor(type, init) { this.type = type; this.detail = init && init.detail; } }
  const document = {
    createElement: () => ({}),
    head: { appendChild: (el) => { added.push(el); setTimeout(() => el.onload(), 0); } },
  };
  const ctx = vm.createContext({ console, document, CustomEvent, setTimeout, dispatchEvent: (e) => events.push(e.type) });
  vm.runInContext(pub("panels.js"), ctx, { filename: "panels.js" });
  const P = ctx.IEPanels;
  assert.equal(P.isReady(), false);
  assert.deepEqual([...P.render("growth", { h })], []);                // asked before the modules: nothing yet, loading starts
  assert.equal(added.length, 5);
  P.render("site", { h });                                              // a second ask loads nothing more
  assert.equal(added.length, 5);
  assert.deepEqual(added.map((el) => el.src), [...P.MODULES]);
  assert.ok(added.every((el) => el.async === false), "executed in order");
  assert.equal(await P.ensure(), true);
  assert.equal(P.isReady(), true);
  assert.deepEqual(events, ["ie-panels-ready"]);
});

test("loading the modules without a view having asked fires no redraw", async () => {
  const events = [];
  const document = { createElement: () => ({}), head: { appendChild: (el) => setTimeout(() => el.onload(), 0) } };
  const ctx = vm.createContext({ console, document, CustomEvent: class {}, setTimeout, dispatchEvent: (e) => events.push(e) });
  vm.runInContext(pub("panels.js"), ctx, { filename: "panels.js" });
  await ctx.IEPanels.ensure();
  assert.deepEqual(events, []);
});

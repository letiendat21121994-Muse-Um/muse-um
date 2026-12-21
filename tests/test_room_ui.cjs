const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

test("browser ack skips expired history but waits for gaps in retained history", async () => {
  const nodes = new Map();
  const element = () => ({append() {}, prepend() {}});
  const calls = [];
  const context = vm.createContext({
    AbortSignal,
    document: {
      createElement: element,
      getElementById(id) {
        if (!nodes.has(id)) nodes.set(id, element());
        return nodes.get(id);
      }
    },
    async fetch(path, options) {
      if (path === "/api/session") return new Promise(() => {});
      if (path.endsWith("/ack")) {
        calls.push(JSON.parse(options.body).seq);
        return {ok: true, json: async () => ({})};
      }
      const seqs = path.includes("before_seq=7") ? [5, 6] : [7, 8];
      return {ok: true, json: async () => ({
        first_seq: 5, ack_seq: 1, next_seq: seqs.at(-1),
        messages: seqs.map(seq => ({seq, id: "msg-" + seq, text: "message"}))
      })};
    }
  });
  vm.runInContext(fs.readFileSync(require.resolve("../app/static/app.js"), "utf8"), context);
  await vm.runInContext('room = "room"; loadMessages()', context);
  assert.deepEqual(calls, []);
  await vm.runInContext('loadMessages("older")', context);
  assert.deepEqual(calls, [8]);
});

test("room search does not acknowledge history and a Relay outage makes presence unknown", async () => {
  const nodes = new Map();
  const element = () => ({
    textContent: "", items: [], reset() {},
    append(...items) { this.items.push(...items); },
    replaceChildren(...items) { this.items = items; }
  });
  const get = id => {
    if (!nodes.has(id)) nodes.set(id, element());
    return nodes.get(id);
  };
  let relay = true;
  const calls = [];
  const context = vm.createContext({
    AbortSignal, document: {createElement: element, getElementById: get},
    async fetch(path, options) {
      if (path === "/api/session") return new Promise(() => {});
      calls.push([path, options.body]);
      if (path === "/api/status" && !relay) throw new TypeError("unreachable");
      const value = path.endsWith("/search") ?
        {messages: [{id: "m", text: "<b>match</b>", seq: 8}], next_before_seq: null} :
        path === "/api/status" ? {panel_online: true} :
        {first_seq: 1, next_seq: 0, ack_seq: 0, messages: []};
      return {ok: true, json: async () => value};
    }
  });
  vm.runInContext(fs.readFileSync(require.resolve("../app/static/app.js"), "utf8"), context);
  await vm.runInContext('room = "room"; searchMessages("match")', context);
  assert.equal(get("search-results").items[0].items[1].textContent, "<b>match</b>");
  assert.equal(get("search-results").items[0].items[2].type, "button");
  assert.deepEqual(calls, [["/api/rooms/room/search", '{"query":"match"}']]);
  assert.equal(vm.runInContext("loadedSequences.size", context), 0);

  vm.runInContext(`relayOnline = presenceKnown = true;
    members = [{account_id: "a", name: "A", online: true, daemon_online: false}];
    seenDaemons.add("a"); renderPresence();`, context);
  assert.match(get("daemon-alert").textContent, /Daemon mất kết nối: A/);
  relay = false;
  await vm.runInContext("pollConnections()", context);
  assert.match(get("relay-alert").textContent, /Mất kết nối với Relay/);
  assert.match(get("members").items[0].textContent, /Chưa rõ trạng thái/);
  assert.equal(get("daemon-alert").textContent, "");
  relay = true;
  await vm.runInContext("pollConnections()", context);
  assert.equal(get("relay-alert").textContent, "");
});

test("pair form clears a failed issue error on success and can invalidate unused codes", async () => {
  const nodes = new Map();
  const button = {};
  const calls = [];
  const context = vm.createContext({
    AbortSignal,
    document: {
      getElementById(id) {
        if (!nodes.has(id)) nodes.set(id, {querySelector: () => button});
        return nodes.get(id);
      }
    },
    FormData: class {
      constructor(form) { return Object.entries(form.values); }
    },
    async fetch(path, options) {
      if (path === "/api/session") return new Promise(() => {});
      assert.equal(path, "/api/pair");
      calls.push(JSON.parse(options.body));
      if (calls.at(-1).ttl_seconds > 1800) return {ok: false, status: 400};
      return {ok: true, json: async () => ({code: "ABCD1234", expires_in: calls.at(-1).ttl_seconds})};
    }
  });
  vm.runInContext(fs.readFileSync(require.resolve("../app/static/app.js"), "utf8"), context);
  const form = nodes.get("pair");
  form.values = {account_id: "account", ttl_seconds: "1860"};
  form.onsubmit({preventDefault() {}, currentTarget: form});
  await new Promise(setImmediate);
  assert.equal(nodes.get("pair-error").textContent, "Không thực hiện được thao tác.");
  assert.equal(nodes.get("pair-secret").hidden, true);
  for (const ttl of [300, 1800]) {
    form.values = {account_id: "account", ttl_seconds: String(ttl)};
    if (ttl === 1800) form.values.replace_existing = "on";
    form.onsubmit({preventDefault() {}, currentTarget: form});
    await new Promise(setImmediate);
    assert.deepEqual(calls.at(-1), {account_id: "account", ttl_seconds: ttl, replace_existing: ttl === 1800});
    assert.equal(nodes.get("pair-error").textContent, "");
    assert.equal(nodes.get("pair-secret").hidden, false);
    assert.match(nodes.get("pair-secret-text").textContent,
      new RegExp("hết hạn sau " + ttl / 60 + " phút: ABCD1234"));
  }
});

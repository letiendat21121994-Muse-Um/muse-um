const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

test("browser ack skips expired history but waits for gaps in retained history", async () => {
  const nodes = new Map();
  const element = () => ({append() {}, prepend() {}});
  const calls = [];
  const context = vm.createContext({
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

test("pair form clears a failed issue error on success and can invalidate unused codes", async () => {
  const nodes = new Map();
  const button = {};
  const calls = [];
  const context = vm.createContext({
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
      return {ok: true, json: async () => ({expires_in: calls.at(-1).ttl_seconds})};
    }
  });
  vm.runInContext(fs.readFileSync(require.resolve("../app/static/app.js"), "utf8"), context);
  const form = nodes.get("pair");
  form.values = {account_id: "account", ttl_seconds: "1860"};
  form.onsubmit({preventDefault() {}, currentTarget: form});
  await new Promise(setImmediate);
  assert.equal(nodes.get("status").textContent, "Không thực hiện được thao tác.");
  for (const ttl of [300, 1800]) {
    form.values = {account_id: "account", ttl_seconds: String(ttl)};
    if (ttl === 1800) form.values.replace_existing = "on";
    form.onsubmit({preventDefault() {}, currentTarget: form});
    await new Promise(setImmediate);
    assert.deepEqual(calls.at(-1), {account_id: "account", ttl_seconds: ttl, replace_existing: ttl === 1800});
    assert.equal(nodes.get("status").textContent, "");
    assert.match(nodes.get("one-time").textContent, new RegExp("hết hạn sau " + ttl / 60 + " phút"));
  }
});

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

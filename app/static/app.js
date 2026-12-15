"use strict";
const $ = (id) => document.getElementById(id);
let me, room, newest, oldest, replyTo, pending, generation = 0, loading;
let timer;
const historyById = new Map();
const loadedSequences = new Set();

async function api(path, body) {
  const response = await fetch("/api/" + path, body === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)
  });
  if (!response.ok) {
    if (response.status === 401 && path !== "session") showLogin();
    throw Error(({401: "Thông tin đăng nhập không hợp lệ hoặc phiên đã hết hạn.",
      403: "Không có quyền thực hiện thao tác.", 404: "Không tìm thấy phòng hoặc tài khoản.",
      429: "Thử quá nhiều lần. Vui lòng thử lại sau."})[response.status] || "Không thực hiện được thao tác.");
  }
  return response.json();
}

function secret(text = "") {
  $("one-time").textContent = text;
  $("clear-secret").hidden = !text;
}
function showLogin() {
  clearInterval(timer);
  me = null;
  room = null;
  generation++;
  $("messages").replaceChildren();
  historyById.clear();
  loadedSequences.clear();
  $("members").replaceChildren();
  $("rooms").replaceChildren();
  $("post").reset();
  pending = null;
  secret();
  for (const id of ["workspace", "admin", "logout"]) $(id).hidden = true;
  $("login").hidden = false;
}
function options(select, items, key, label = item => item.name) {
  const previous = select.value;
  select.replaceChildren(...items.map(item => new Option(label(item), item[key])));
  if (items.some(item => item[key] === previous)) select.value = previous;
}
function reply(message) {
  replyTo = message?.id;
  $("reply").textContent = message ? "Trả lời " + message.author_name + " · #" + message.seq : "";
  $("cancel").hidden = !message;
}
function renderMessage(message, replyContext) {
  const li = document.createElement("li");
  const name = document.createElement("strong");
  name.textContent = message.author_name + " · #" + message.seq;
  const text = document.createElement("p");
  text.textContent = message.text;
  const button = document.createElement("button");
  button.textContent = "Trả lời";
  button.onclick = () => reply(message);
  li.append(name);
  if (message.reply_to) {
    const quote = document.createElement("blockquote");
    const parent = historyById.get(message.reply_to) || replyContext?.[message.reply_to];
    const excerpt = parent?.text.trim().replace(/\s+/g, " ");
    quote.textContent = parent
      ? parent.author_name + " · #" + parent.seq + ": " + excerpt.slice(0, 120) + (excerpt.length > 120 ? "…" : "")
      : "Tin nhắn được trả lời không còn trong lịch sử.";
    li.append(quote);
  }
  li.append(text, button);
  historyById.set(message.id, message);
  loadedSequences.add(message.seq);
  return li;
}
async function loadMessages(direction = "newer") {
  if (!room || loading === generation || (direction === "older" && oldest === undefined)) return;
  const version = generation;
  loading = version;
  const initial = newest === undefined;
  const path = "rooms/" + room;
  const query = initial ? "" : direction === "older" ? "?before_seq=" + oldest : "?since_seq=" + newest;
  try {
    const page = await api(path + "/messages" + query);
    if (version !== generation) return;
    if (page.first_seq > 1) $("gap").textContent = "Một số tin cũ đã vượt giới hạn lưu.";
    const nodes = page.messages.map(message => renderMessage(message, page.reply_context));
    if (direction === "older") {
      $("messages").prepend(...nodes);
      oldest = page.messages[0]?.seq ?? oldest;
    } else {
      $("messages").append(...nodes);
      oldest ??= page.messages[0]?.seq;
      newest = page.next_seq;
    }
    $("more").hidden = oldest === undefined || oldest <= page.first_seq;
    const floor = Math.max(page.ack_seq, page.first_seq - 1);
    let contiguous = floor;
    while (loadedSequences.has(contiguous + 1)) contiguous++;
    if (contiguous > floor) await api(path + "/ack", {seq: contiguous});
  } finally {
    if (loading === version) loading = undefined;
  }
}
async function selectRoom() {
  const selected = $("rooms").value;
  if (room !== selected) {
    $("post").reset();
    reply();
    pending = null;
  }
  room = selected;
  const version = ++generation;
  newest = oldest = undefined;
  $("gap").textContent = "";
  $("messages").replaceChildren();
  historyById.clear();
  loadedSequences.clear();
  $("members").replaceChildren();
  $("more").hidden = true;
  $("post").hidden = !room;
  if (!room) return;
  const members = await api("rooms/" + room + "/members");
  if (version !== generation) return;
  for (const member of members) {
    const li = document.createElement("li");
    li.textContent = member.name;
    $("members").append(li);
  }
  await loadMessages();
}
async function refreshRooms() {
  options($("rooms"), await api("rooms"), "room_id");
  await selectRoom();
}
async function refreshInviteRooms() {
  options($("invite").elements.room_id, await api("rooms?scope=all"), "room_id",
    room => room.name + " · " + room.room_id);
}
async function refreshAccounts() {
  const accounts = await api("accounts");
  const roles = {owner: "Chủ sở hữu", admin: "Quản trị viên", member: "Thành viên"};
  const label = account => account.name + " · " + account.account_id + " · " + roles[account.role];
  for (const form of ["pair", "invite", "revoke"]) {
    options($(form).elements.account_id, accounts, "account_id", label);
  }
}
async function enter() {
  me = await api("session");
  $("status").textContent = "Đang đăng nhập: " + me.name;
  $("login").hidden = true;
  $("workspace").hidden = $("logout").hidden = false;
  $("admin").hidden = me.role === "member";
  $("account").elements.role.options[1].hidden = me.role !== "owner";
  await refreshRooms();
  if (!$("admin").hidden) await Promise.all([refreshAccounts(), refreshInviteRooms()]);
  clearInterval(timer);
  timer = setInterval(() => report(loadMessages()), 3000);
}
function report(promise) {
  promise.catch(error => { $("status").textContent = error.message; });
}
function submit(id, action) {
  $(id).onsubmit = event => {
    event.preventDefault();
    const button = event.currentTarget.querySelector("button[type=submit], button:not([type])");
    const values = Object.fromEntries(new FormData(event.currentTarget));
    button.disabled = true;
    report(Promise.resolve().then(() => action(values)).finally(() => { button.disabled = false; }));
  };
}
submit("login", async ({method, credential}) => {
  $("login").reset();
  await api("session", {[method]: credential.trim()});
  await enter();
});
submit("post", async ({text}) => {
  const signature = JSON.stringify([room, text, replyTo]);
  if (pending?.signature !== signature) {
    const key = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
    pending = {signature, key};
  }
  const version = generation;
  await api("rooms/" + room + "/messages", {text, reply_to: replyTo, idempotency_key: pending.key});
  if (version !== generation) return;
  pending = null;
  $("post").reset();
  reply();
  await loadMessages();
});
submit("account", async fields => {
  const account = await api("accounts", fields);
  secret("Token (chỉ hiển thị một lần): " + account.token);
  $("account").reset();
  await refreshAccounts();
});
submit("pair", async ({account_id, ttl_seconds, replace_existing}) => {
  secret();
  const pair = await api("pair", {
    account_id, ttl_seconds: Number(ttl_seconds), replace_existing: replace_existing === "on"
  });
  $("status").textContent = "";
  secret("Mã pair dùng một lần, hết hạn sau " + pair.expires_in / 60 + " phút: " + pair.code);
});
submit("create", async fields => {
  await api("rooms", fields);
  $("create").reset();
  await Promise.all([refreshRooms(), refreshInviteRooms()]);
});
submit("invite", async ({room_id, account_id}) => {
  await api("rooms/" + room_id + "/invite", {account_id});
  if (account_id === me.account_id || room_id === room) await refreshRooms();
});
submit("revoke", async fields => {
  await api("revoke", fields);
  $("status").textContent = "Đã thu hồi quyền đăng nhập.";
});
$("clear-secret").onclick = () => secret();
$("rooms").onchange = () => report(selectRoom());
$("more").onclick = () => report(loadMessages("older"));
$("cancel").onclick = () => reply();
$("logout").onclick = () => report(api("logout", {}).then(() => {
  showLogin();
  $("status").textContent = "Đã đăng xuất.";
}));
enter().catch(showLogin);

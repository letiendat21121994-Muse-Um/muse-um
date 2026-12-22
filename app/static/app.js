"use strict";
const $ = (id) => document.getElementById(id);
let me, room, newest, oldest, replyTo, pending, generation = 0, loading;
let socket, nextPing, checking, members = [], relayOnline, panelOnline, presenceKnown;
let searchGeneration = 0, searchQuery, searchBefore;
const historyById = new Map();
const loadedSequences = new Set();
const seenDaemons = new Set();

async function api(path, body, signal) {
  const response = await fetch("/api/" + path, body === undefined ? {signal} : {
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

const secretValues = {};
function showSecret(prefix, text = "", value = "") {
  secretValues[prefix] = value;
  $(prefix + "-secret-text").textContent = text;
  $(prefix + "-secret").hidden = !text;
  $(prefix + "-copy").textContent = "Copy";
}
function clearSecrets() {
  showSecret("account");
  showSecret("pair");
  $("account-error").textContent = "";
  $("pair-error").textContent = "";
}
for (const prefix of ["account", "pair"]) {
  $(prefix + "-copy").onclick = async () => {
    const value = secretValues[prefix];
    if (!value) return;
    try {
      await navigator.clipboard.writeText(value);
      $(prefix + "-copy").textContent = "Đã copy";
    } catch {
      $(prefix + "-copy").textContent = "Copy không được, hãy chọn mã và copy tay";
    }
  };
  $(prefix + "-hide").onclick = () => showSecret(prefix);
}
function showLogin() {
  me = null;
  socket?.close();
  socket = undefined;
  room = null;
  generation++;
  $("messages").replaceChildren();
  historyById.clear();
  loadedSequences.clear();
  resetMembers();
  resetSearch();
  $("rooms").replaceChildren();
  $("post").reset();
  pending = null;
  clearSecrets();
  $("room-panel").hidden = true;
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
function renderMessage(message, replyContext, search = false) {
  const li = document.createElement("li");
  const name = document.createElement("strong");
  name.textContent = message.author_name + " · #" + message.seq;
  if (typeof message.ts === "number") {
    const time = document.createElement("time");
    const sent = new Date(message.ts * 1000);
    time.dateTime = sent.toISOString();
    time.textContent = sent.toLocaleString("vi-VN");
    name.append(" · ", time);
  }
  const text = document.createElement("p");
  text.textContent = message.text;
  li.append(name);
  if (message.reply_to && !search) {
    const quote = document.createElement("blockquote");
    const parent = historyById.get(message.reply_to) || replyContext?.[message.reply_to];
    const excerpt = parent?.text.trim().replace(/\s+/g, " ");
    quote.textContent = parent
      ? parent.author_name + " · #" + parent.seq + ": " + excerpt.slice(0, 120) + (excerpt.length > 120 ? "…" : "")
      : "Tin nhắn được trả lời không còn trong lịch sử.";
    li.append(quote);
  }
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = "Trả lời";
  button.onclick = () => reply(message);
  li.append(text, button);
  if (!search) {
    historyById.set(message.id, message);
    loadedSequences.add(message.seq);
  }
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
    const page = await api(path + "/messages" + query, undefined, AbortSignal.timeout(4000));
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
function alertText(id, text) {
  const node = $(id);
  if (node.textContent !== text) node.textContent = text;
}
function renderPresence() {
  alertText("relay-alert", relayOnline === false ? "Mất kết nối với Relay. Đang thử kết nối lại…" :
    panelOnline === false ? "Relay đang hoạt động nhưng mất kết nối với Panel máy chủ." : "");
  const known = relayOnline === true && presenceKnown;
  $("members").replaceChildren(...members.map(member => {
    const li = document.createElement("li");
    li.textContent = member.name + " · " + (known ?
      (member.online ? "Trực tuyến" : "Ngoại tuyến") + " · Daemon " +
      (member.daemon_online ? "đã kết nối" : "chưa kết nối") : "Chưa rõ trạng thái kết nối");
    return li;
  }));
  const disconnected = known ? members.filter(member =>
    seenDaemons.has(member.account_id) && !member.daemon_online).map(member => member.name) : [];
  alertText("daemon-alert", disconnected.length ? "Daemon mất kết nối: " + disconnected.join(", ") : "");
}
function resetMembers() {
  members = [];
  presenceKnown = false;
  seenDaemons.clear();
  renderPresence();
}
function maintainSocket() {
  if (!socket || socket.readyState === WebSocket.CLOSED) {
    const url = new URL("/ws", location.href);
    url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    socket = new WebSocket(url);
    nextPing = 0;
  } else if (socket.readyState === WebSocket.OPEN && Date.now() >= nextPing) {
    socket.send(JSON.stringify({type: "ping"}));
    nextPing = Date.now() + 30000;
  }
}
async function refreshMembers() {
  if (!room) return;
  const version = generation;
  const current = await api("rooms/" + room + "/members", undefined, AbortSignal.timeout(4000));
  if (version !== generation) return;
  members = current;
  presenceKnown = true;
  for (const member of members) if (member.daemon_online) seenDaemons.add(member.account_id);
  renderPresence();
}
async function pollConnections() {
  if (checking) return;
  checking = true;
  const version = generation;
  try {
    let status;
    try {
      status = await api("status", undefined, AbortSignal.timeout(4000));
    } catch {
      relayOnline = false;
      presenceKnown = false;
      renderPresence();
      return;
    }
    relayOnline = true;
    panelOnline = status.panel_online;
    renderPresence();
    try {
      if (me && version === generation) {
        maintainSocket();
        await refreshMembers();
      }
    } catch (error) {
      if (version === generation) {
        presenceKnown = false;
        renderPresence();
      }
      throw error;
    }
    if (version === generation) report(loadMessages());
  } finally {
    checking = false;
  }
}
function resetSearch() {
  searchGeneration++;
  searchQuery = searchBefore = undefined;
  $("search").reset();
  $("search-results").replaceChildren();
  $("search-status").textContent = "";
  $("search-more").hidden = $("search-clear").hidden = true;
}
async function searchMessages(query, more = false) {
  if (!room || !query || (more && searchBefore == null)) return;
  const version = ++searchGeneration;
  const request = {query, ...(more ? {before_seq: searchBefore} : {})};
  const results = await api("rooms/" + room + "/search", request);
  if (version !== searchGeneration) return;
  searchQuery = query;
  searchBefore = results.next_before_seq;
  if (!more) $("search-results").replaceChildren();
  $("search-results").append(...results.messages.map(message => renderMessage(message, undefined, true)));
  $("search-status").textContent = results.messages.length ?
    "Kết quả tìm kiếm cho: " + query : "Không tìm thấy tin nhắn.";
  $("search-more").hidden = searchBefore == null;
  $("search-clear").hidden = false;
}
async function selectRoom() {
  const selected = $("rooms").value;
  if (room !== selected) {
    $("post").reset();
    reply();
    pending = null;
  }
  room = selected;
  generation++;
  newest = oldest = undefined;
  $("gap").textContent = "";
  $("messages").replaceChildren();
  historyById.clear();
  loadedSequences.clear();
  resetMembers();
  resetSearch();
  $("more").hidden = true;
  $("search").hidden = $("post").hidden = !room;
  $("room-panel").hidden = !room;
  if (room) $("export").href = "/api/rooms/" + room + "/export";
  if (!room) return;
  await loadMessages();
}
async function refreshRooms() {
  const rooms = await api("rooms");
  const select = $("rooms");
  const previous = select.value;
  select.replaceChildren(new Option("— Chọn phòng —", ""),
    ...rooms.map(item => new Option(item.name, item.room_id)));
  select.value = rooms.some(item => item.room_id === previous) ? previous : "";
  await selectRoom();
}
async function refreshInviteRooms() {
  options($("invite").elements.room_id, await api("rooms?scope=all"), "room_id",
    room => room.name);
}
async function refreshAccounts() {
  const accounts = await api("accounts");
  const roles = {owner: "Chủ sở hữu", admin: "Quản trị viên", member: "Thành viên"};
  const label = account => account.name + " · " + roles[account.role];
  for (const form of ["pair", "invite", "revoke"]) {
    options($(form).elements.account_id, accounts, "account_id", label);
  }
}
async function enter() {
  me = await api("session", undefined, AbortSignal.timeout(4000));
  $("status").textContent = "Đang đăng nhập: " + me.name;
  $("post-identity").textContent =
    "Tin gửi từ đây hiện trong phòng với danh tính: " + me.name;
  $("login").hidden = true;
  $("workspace").hidden = $("logout").hidden = false;
  $("admin").hidden = me.role === "member";
  $("account").elements.role.options[1].hidden = me.role !== "owner";
  await refreshRooms();
  if (!$("admin").hidden) await Promise.all([refreshAccounts(), refreshInviteRooms()]);
  report(pollConnections());
}
function report(promise) {
  promise.catch(error => { $("status").textContent = error.message; });
}
function submit(id, action, errorId) {
  $(id).onsubmit = event => {
    event.preventDefault();
    const button = event.currentTarget.querySelector("button[type=submit], button:not([type])");
    const values = Object.fromEntries(new FormData(event.currentTarget));
    button.disabled = true;
    if (errorId) $(errorId).textContent = "";
    const done = Promise.resolve().then(() => action(values))
      .finally(() => { button.disabled = false; });
    if (errorId) done.catch(error => { $(errorId).textContent = error.message; });
    else report(done);
  };
}
submit("login", async ({method, credential}) => {
  $("login").reset();
  await api("session", {[method]: credential.trim()});
  await enter();
});
submit("search", ({query}) => searchMessages(query.trim()));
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
  showSecret("account");
  const account = await api("accounts", fields);
  showSecret("account", "Token (chỉ hiển thị một lần): " + account.token, account.token);
  $("account").reset();
  await refreshAccounts();
}, "account-error");
submit("pair", async ({account_id, ttl_seconds, replace_existing}) => {
  showSecret("pair");
  const pair = await api("pair", {
    account_id, ttl_seconds: Number(ttl_seconds), replace_existing: replace_existing === "on"
  });
  showSecret("pair",
    "Mã pair dùng một lần, hết hạn sau " + pair.expires_in / 60 + " phút: " + pair.code,
    pair.code);
}, "pair-error");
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
$("rooms").onchange = () => report(selectRoom());
$("more").onclick = () => report(loadMessages("older"));
$("search-more").onclick = () => report(searchMessages(searchQuery, true));
$("search-clear").onclick = resetSearch;
$("cancel").onclick = () => reply();
$("logout").onclick = () => report(api("logout", {}).then(() => {
  showLogin();
  $("status").textContent = "Đã đăng xuất.";
}));
enter().catch(showLogin).finally(() => {
  report(pollConnections());
  setInterval(() => report(pollConnections()), 3000);
});

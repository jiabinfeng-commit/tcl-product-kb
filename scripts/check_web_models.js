"use strict";

// Runs the actual staged page listeners against a local in-memory API and DOM.
// It never opens a socket, browser, database, or cloud service.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const directory = path.join(__dirname, "../src/tclkb/serve/static");
const html = fs.readFileSync(path.join(directory, "index.html"), "utf8");
const source = fs.readFileSync(path.join(directory, "app.js"), "utf8");
const startAt = source.lastIndexOf("\n  loadHistory();");
assert(startAt > 0, "Locate the real app's startup boundary");

class Element {
  constructor(id) {
    this.id = id; this.value = ""; this.innerHTML = ""; this.textContent = "";
    this.hidden = false; this.disabled = false; this.open = false; this.isConnected = true;
    this.listeners = new Map(); this.attributes = new Map(); this.classes = new Set();
    this.classList = {
      add: (...values) => values.forEach(value => this.classes.add(value)),
      remove: (...values) => values.forEach(value => this.classes.delete(value)),
      contains: value => this.classes.has(value),
      toggle: (value, enabled) => {
        const yes = enabled ?? !this.classes.has(value);
        if (yes) this.classes.add(value); else this.classes.delete(value);
        return yes;
      }
    };
  }
  addEventListener(name, listener) {
    const list = this.listeners.get(name) || [];
    list.push(listener); this.listeners.set(name, list);
  }
  async emit(name, extra = {}) {
    await Promise.all((this.listeners.get(name) || []).map(fn => fn({
      target: this, preventDefault() {}, clientX: 0, clientY: 0, ...extra
    })));
    await new Promise(resolve => setImmediate(resolve));
  }
  focus() { document.activeElement = this; }
  showModal() { this.open = true; }
  close() { this.open = false; this.emit("close"); }
  getBoundingClientRect() { return {left: 0, top: 0, right: 700, bottom: 800}; }
  getAttribute(name) { return this.attributes.get(name); }
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  querySelector() { return null; }
}

const nodes = new Map([...html.matchAll(/\bid="([^"]+)"/g)].map(match => [match[1], new Element(match[1])]));
const get = id => { assert(nodes.has(id), `Missing real HTML element: ${id}`); return nodes.get(id); };
const document = { getElementById: get, addEventListener() {}, querySelectorAll: () => [],
  body: new Element("body"), activeElement: get("embedding-button") };
const timers = new Map();
let timerId = 0, failedGet = null;
const requests = [];
const profile = (id, name, limit, used = 0, reserved = 0) => ({
  id, name, dimensions: 1024, token_budget: limit,
  usage: { used_tokens: used, reserved_tokens: reserved,
    remaining_tokens: Math.max(0, limit - used - reserved), limit }
});
const server = {
  profiles: [profile("p-a", "model-a", 1000, 80, 20), profile("p-b", "model-b", 2000, 30, 10)],
  selected_profile_id: "p-a", active_profile_id: null, status: "idle",
  coverage: {embedded: 2, total: 10}, progress: {done: 2, total: 10},
  estimate: {uncached_texts: 8, cached_texts: 2, estimated_tokens: 10000, within_budget: false},
  warning: "", error: ""
};
const clone = value => JSON.parse(JSON.stringify(value));
const response = (data, status = 200) => ({ok: status < 400, status, json: async () => clone(data)});
const fetch = async (url, options = {}) => {
  assert.equal(typeof url, "string");
  assert(url.startsWith("/api/embedding"), `Unexpected network request: ${url}`);
  const method = options.method || "GET", body = options.body ? JSON.parse(options.body) : null;
  requests.push({url, method, body, headers: options.headers});
  if (method === "GET") {
    if (failedGet) { const detail = failedGet; failedGet = null; return response({detail}, 503); }
    return response(server);
  }
  if (url.endsWith("/select")) {
    assert(server.profiles.some(item => item.id === body.profile_id));
    server.selected_profile_id = body.profile_id; server.active_profile_id = null; server.status = "idle";
  } else if (url.endsWith("/budget")) {
    assert.equal(method, "PUT");
    const item = server.profiles.find(item => url.includes(`/${item.id}/`));
    assert(item); item.token_budget = body.token_budget; item.usage.limit = body.token_budget;
    item.usage.remaining_tokens = Math.max(0, body.token_budget - item.usage.used_tokens - item.usage.reserved_tokens);
  } else if (url.endsWith("/profiles")) {
    assert.equal(method, "POST");
    server.profiles.push({...profile("p-added", body.name, body.token_budget), dimensions: body.dimensions});
  } else if (url.endsWith("/prepare")) {
    assert.equal(method, "POST"); assert.deepEqual(body, {});
    server.status = "building"; server.building_profile_id = server.selected_profile_id;
  } else if (url.endsWith("/pause")) {
    server.status = "paused"; server.building_profile_id = null; server.active_profile_id = null;
  } else throw new Error(`Unmocked API: ${url}`);
  return response(server);
};
const context = vm.createContext({document, fetch, URL, console,
  window: {location: {origin: "http://localhost:8765"}}, location: {origin: "http://localhost:8765"},
  setTimeout: (fn, delay) => { const id = ++timerId; timers.set(id, {fn, delay}); return id; },
  clearTimeout: id => timers.delete(id)
});
vm.runInContext(source.slice(0, startAt) +
  "\n globalThis.testHooks = {embedding, refreshEmbedding, renderEmbedding, scheduleEmbeddingPoll};\n})();", context);
const hooks = context.testHooks;
let passed = 0;
const check = (title, fn) => { fn(); ++passed; console.log(`PASS ${title}`); };
const mutationCount = suffix => requests.filter(item => item.method !== "GET" && item.url.endsWith(suffix)).length;

async function run() {
  await get("embedding-button").emit("click");
  check("open reads actual API without starting cloud preparation", () => {
    assert(get("embedding-dialog").open); assert.equal(requests.length, 1);
    assert.equal(requests[0].method, "GET"); assert.equal(get("embedding-selected-name").textContent, "model-a");
    assert.equal(document.activeElement.id, "embedding-close");
  });
  check("partial estimate permits budget-limited preparation", () => {
    assert.equal(get("embedding-prepare").disabled, false);
    assert.match(get("embedding-estimate-note").textContent, /可能无法覆盖全部资料/);
    assert.equal(get("embedding-coverage").textContent, "已准备 2 / 10 段");
    assert.equal(get("embedding-remaining").textContent, "900");
  });
  check("local unsaved model selection does not switch server or spend", () => {
    get("embedding-profile").value = "p-b";
  });
  await get("embedding-profile").emit("change");
  assert.equal(server.selected_profile_id, "p-a");
  assert.equal(mutationCount("/select"), 0);
  await get("embedding-select").emit("click");
  check("explicit switch sends chosen ID and does not automatically prepare", () => {
    assert.equal(server.selected_profile_id, "p-b");
    assert.equal(get("embedding-selected-name").textContent, "model-b");
    assert.equal(mutationCount("/select"), 1); assert.equal(mutationCount("/prepare"), 0);
  });
  get("embedding-budget").value = "1500";
  await get("embedding-budget").emit("input");
  await hooks.refreshEmbedding();
  check("status polling preserves an unsaved budget draft", () => assert.equal(get("embedding-budget").value, "1500"));
  await get("embedding-budget-form").emit("submit");
  check("budget update uses PUT and retains previously recorded use", () => {
    const call = requests.find(item => item.url.endsWith("/p-b/budget"));
    assert.equal(call.method, "PUT"); assert.deepEqual(call.body, {token_budget: 1500});
    assert.equal(server.profiles[1].usage.limit, 1500); assert.equal(server.profiles[1].usage.used_tokens, 30);
    assert.equal(server.profiles[1].usage.reserved_tokens, 10);
    assert.equal(get("embedding-used").textContent, "30"); assert.equal(get("embedding-remaining").textContent, "1,460");
    assert.equal(mutationCount("/prepare"), 0);
  });
  get("embedding-new-name").value = "another-cloud-model";
  get("embedding-new-dimensions").value = "1024"; get("embedding-new-budget").value = "1000000";
  await get("embedding-add-form").emit("submit");
  check("model registration preserves explicit prepare boundary", () => {
    const call = requests.find(item => item.url.endsWith("/profiles") && item.method === "POST");
    assert.deepEqual(call.body, {name: "another-cloud-model", dimensions: 1024, token_budget: 1000000});
    assert.equal(mutationCount("/prepare"), 0);
  });
  get("embedding-new-name").value = "invalid-dimension"; get("embedding-new-dimensions").value = "8193";
  const beforeInvalid = requests.length;
  await get("embedding-add-form").emit("submit");
  check("invalid dimensions are rejected before any API request", () => {
    assert.equal(requests.length, beforeInvalid); assert.match(get("embedding-message").textContent, /8192/);
  });
  await get("embedding-prepare").emit("click");
  check("manual prepare starts build and exposes pause", () => {
    assert.equal(mutationCount("/prepare"), 1); assert(get("embedding-prepare").disabled);
    assert.equal(get("embedding-pause").disabled, false);
  });
  get("embedding-dialog").close();
  check("closed dialog continues polling an active build", () => assert([...timers.values()].some(item => item.delay === 2000)));
  await get("embedding-pause").emit("click");
  check("pause preserves coverage and presents an explicit resume action", () => {
    assert.equal(server.status, "paused"); assert.equal(get("embedding-coverage").textContent, "已准备 2 / 10 段");
    assert.equal(get("embedding-prepare").textContent, "继续按预算准备");
    assert.match(get("embedding-runtime-note").textContent, /当前可使用关键词/);
  });
  check("closed paused dialog stops background polling", () => assert.equal(timers.size, 0));
  server.profiles[1].usage.remaining_tokens = 0;
  await hooks.refreshEmbedding();
  check("exhausted local budget disables preparation", () => assert(get("embedding-prepare").disabled));
  server.profiles[1].usage.remaining_tokens = 400;
  server.status = "partial"; server.active_profile_id = "p-b";
  await hooks.refreshEmbedding();
  check("partial active coverage is presented as usable semantic retrieval", () => {
    assert.equal(get("embedding-status").textContent, "部分就绪");
    assert.equal(get("embedding-active-name").textContent, "model-b");
    assert.equal(get("embedding-prepare").disabled, false);
  });
  server.estimate = {pending_unique_texts: 8, estimated_tokens: 10000, within_budget: false};
  await hooks.refreshEmbedding();
  check("raw store pending count works without inventing unavailable cache counts", () => {
    assert.equal(get("embedding-uncached").textContent, "8"); assert.equal(get("embedding-cached").textContent, "—");
  });
  server.profiles[1].name = '<img src=x onerror="alert(1)">';
  server.error = '<script>alert("error")</script>';
  await hooks.refreshEmbedding();
  check("server names and errors remain text and escaped option markup", () => {
    assert(!get("embedding-profile").innerHTML.includes("<img"));
    assert(get("embedding-profile").innerHTML.includes("&lt;img"));
    assert.equal(get("embedding-server-error").textContent, server.error);
  });
  failedGet = "状态暂时无法读取";
  await hooks.refreshEmbedding();
  check("state failures show the actual server message and prevent stale mutations", () => {
    assert.equal(get("embedding-message").textContent, "状态暂时无法读取");
    assert(get("embedding-prepare").disabled); assert(get("embedding-select").disabled);
  });
  await hooks.refreshEmbedding();
  check("successful refresh recovers from a transient state failure", () => {
    assert.equal(get("embedding-message").hidden, true); assert.equal(get("embedding-prepare").disabled, false);
  });
  check("billing explanations distinguish new local records from provider balance", () => {
    assert(html.includes("仅记录启用用量保护后的调用")); assert(html.includes("语义提问也计入用量"));
    assert(html.includes("历史用量及免费额度余量请在云端控制台核对"));
    assert(!/<input[^>]+type="password"/.test(html));
  });
  console.log(`\n${passed} frontend API mock checks passed; zero network access.`);
}
run().catch(error => { console.error(error); process.exitCode = 1; });

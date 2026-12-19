import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";
import { createContext, runInContext } from "node:vm";

const source = await readFile(new URL("../public/app.js", import.meta.url), "utf8");
const tick = () => new Promise((resolve) => setImmediate(resolve));
const reply = (id) => ({ id, body: "收到", messageBody: "通知", createdAt: 1000, messageCreatedAt: 900 });

async function createApp(storage = new Map()) {
  const elements = new Map();
  const intervals = new Map();
  const listeners = new Map();
  function element() {
    return {
      hidden: true, value: "", dataset: {}, children: [], attributes: {}, listeners: new Map(),
      classList: { toggle() {}, remove() {} },
      setAttribute(key, value) { this.attributes[key] = value; },
      removeAttribute(key) { delete this.attributes[key]; },
      addEventListener(type, callback) { this.listeners.set(type, callback); },
      replaceChildren(...rows) { this.children = rows; },
      append(...rows) { this.children.push(...rows); },
      get childElementCount() { return this.children.length; },
      focus() {}, reset() {},
    };
  }
  const document = {
    hidden: false,
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, element());
      return elements.get(id);
    },
    createElement: element,
    addEventListener(type, callback) { listeners.set(type, callback); },
  };
  const app = {
    document, intervals, storage, items: [], failure: null, pending: null, calls: 0,
    get: document.getElementById,
    async click(id) { await this.get(id).listeners.get("click")(); await tick(); },
    async visible(visible) {
      document.hidden = !visible;
      listeners.get("visibilitychange")();
      await tick();
    },
  };
  const context = createContext({
    document, Intl, AbortController,
    matchMedia: () => ({ matches: true }), CSS: { supports: () => false },
    localStorage: {
      getItem: (key) => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
    },
    setTimeout: () => 1, clearTimeout() {},
    setInterval(callback, delay) { const id = {}; intervals.set(id, { callback, delay }); return id; },
    clearInterval(id) { intervals.delete(id); },
    async fetch(path) {
      if (path === "/api/session") {
        return { ok: true, status: 200, json: async () => ({ username: "alice", role: "teacher", displayName: "老师" }) };
      }
      assert.ok(path.startsWith("/api/replies"));
      app.calls++;
      if (app.pending) return app.pending;
      if (app.failure) throw app.failure;
      const items = path.includes("before=") ? [reply(1)] : app.items;
      return { ok: true, status: 200, json: async () => ({ items, nextBefore: null }) };
    },
  });
  app.run = (code) => runInContext(code, context);
  app.unread = () => !app.get("reply-indicator").hidden;
  runInContext(source, context);
  await tick();
  return app;
}

test("new replies blink until the latest list loads; older pages do not mark them read", async () => {
  const app = await createApp();
  assert.equal(app.unread(), false);
  assert.equal([...app.intervals.values()][0].delay, 10000);
  app.items = [reply(2)];
  await app.run("checkReplyUpdates()");
  assert.equal(app.unread(), true);
  assert.equal(app.get("to-replies").attributes["aria-label"], "教室回复（有新回复）");
  await app.click("to-replies");
  assert.equal(app.unread(), false);
  assert.equal(app.get("reply-list").childElementCount, 1);
  assert.equal(app.storage.get("replies-read:alice"), "2");

  app.items = [reply(3), reply(2)];
  await app.run("checkReplyUpdates()");
  assert.equal(app.unread(), true);
  await app.run("loadReplies(2)");
  assert.equal(app.unread(), true);
  assert.equal(app.storage.get("replies-read:alice"), "2");
  app.failure = new Error("offline");
  await app.click("refresh-replies");
  assert.equal(app.unread(), true);
  app.failure = null;
  await app.click("refresh-replies");
  assert.equal(app.unread(), false);
  assert.equal(app.storage.get("replies-read:alice"), "3");
});

test("read progress survives reloads, stays per account, and tolerates blocked storage", async () => {
  const storage = new Map([["replies-read:alice", "4"]]);
  const app = await createApp(storage);
  app.items = [reply(4)];
  await app.run("checkReplyUpdates()");
  assert.equal(app.unread(), false);
  app.items = [reply(5)];
  await app.run("checkReplyUpdates()");
  assert.equal(app.unread(), true);
  await app.click("to-replies");

  const reloaded = await createApp(storage);
  reloaded.items = [reply(5)];
  await reloaded.run("checkReplyUpdates()");
  assert.equal(reloaded.unread(), false);
  reloaded.run('showAccount({ username: "bob", role: "teacher", displayName: "另一位老师" })');
  await tick();
  assert.equal(reloaded.unread(), true);
  assert.equal(storage.has("replies-read:bob"), false);

  reloaded.run('localStorage.getItem = localStorage.setItem = () => { throw new Error("blocked"); }');
  reloaded.run('showAccount({ username: "alice", role: "teacher", displayName: "老师" })');
  await tick();
  await reloaded.click("to-replies");
  await reloaded.run("checkReplyUpdates()");
  assert.equal(reloaded.unread(), false);
});

test("polling pauses when hidden, resumes on return, and ignores results after logout", async () => {
  const app = await createApp();
  await app.visible(false);
  const calls = app.calls;
  await app.run("checkReplyUpdates()");
  assert.equal(app.calls, calls);
  app.items = [reply(1)];
  await app.visible(true);
  assert.equal(app.unread(), true);

  let resolve;
  app.pending = new Promise((done) => { resolve = done; });
  const pending = app.run("checkReplyUpdates()");
  await app.run("checkReplyUpdates()");
  assert.equal(app.calls, calls + 2);
  app.run("showLogin()");
  assert.equal(app.unread(), false);
  assert.equal(app.intervals.size, 0);
  resolve({ ok: true, status: 200, json: async () => ({ items: [reply(9)] }) });
  await pending;
  assert.equal(app.unread(), false);
});

test("expired sessions stop polling and clear the indicator", async () => {
  const app = await createApp();
  app.items = [reply(1)];
  await app.run("checkReplyUpdates()");
  assert.equal(app.unread(), true);
  app.failure = Object.assign(new Error("session_required"), { status: 401 });
  await app.run("checkReplyUpdates()");
  assert.equal(app.unread(), false);
  assert.equal(app.intervals.size, 0);
  assert.equal(app.get("login-panel").hidden, false);
  const calls = app.calls;
  await app.visible(false);
  await app.visible(true);
  assert.equal(app.calls, calls);
});

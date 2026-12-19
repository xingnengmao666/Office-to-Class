import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";
import { createContext, runInContext } from "node:vm";

const source = await readFile(new URL("../public/app.js", import.meta.url), "utf8");
const tick = () => new Promise((resolve) => setImmediate(resolve));

function createElement() {
  return {
    hidden: true,
    disabled: false,
    value: "",
    textContent: "",
    dataset: {},
    attributes: {},
    children: [],
    listeners: new Map(),
    classList: {
      add() {},
      remove() {},
      toggle() {},
    },
    addEventListener(type, handler) { this.listeners.set(type, handler); },
    setAttribute(key, value) { this.attributes[key] = value; },
    removeAttribute(key) { delete this.attributes[key]; },
    replaceChildren(...children) { this.children = children; },
    append(...children) { this.children.push(...children); },
    contains() { return false; },
    click() { this.clicked = true; },
    reset() {},
    focus() {},
  };
}

async function createApp() {
  const elements = new Map();
  const document = {
    hidden: false,
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, createElement());
      return elements.get(id);
    },
    createElement,
    addEventListener() {},
  };
  const context = createContext({
    document,
    Intl,
    AbortController,
    CSS: { supports: () => false },
    matchMedia: () => ({ matches: true }),
    localStorage: { getItem: () => null, setItem() {} },
    setTimeout,
    clearTimeout,
    setInterval: () => 1,
    clearInterval() {},
    async fetch() { return { ok: false, status: 401, json: async () => ({ error: "session_required" }) }; },
  });
  runInContext(source, context);
  await tick();
  return {
    context,
    get: document.getElementById.bind(document),
    selectedFile: () => runInContext("selectedFile", context),
  };
}

test("dropping one file selects it and dropping multiple files requests a single file", async () => {
  const app = await createApp();
  const file = { name: "作业.pdf", size: 2048 };
  const drop = app.get("file-transfer").listeners.get("drop");
  let prevented = false;
  drop({
    preventDefault() { prevented = true; },
    dataTransfer: { files: [file] },
  });

  assert.equal(prevented, true);
  assert.equal(app.get("file-name").textContent, "作业.pdf");
  assert.equal(app.get("send-file-button").disabled, false);
  assert.equal(app.get("send-file-button").clicked, true);
  assert.equal(app.selectedFile(), file);

  drop({ preventDefault() {}, dataTransfer: { files: [file, { name: "notes.txt", size: 4 }] } });
  assert.equal(app.selectedFile(), null);
  assert.equal(app.get("file-name").textContent, "未选择文件");
  assert.equal(app.get("file-status").textContent, "一次只能发送一个文件，请重新拖入单个文件。");
});

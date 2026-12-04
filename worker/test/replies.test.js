import assert from "node:assert/strict";
import { createHash, randomUUID } from "node:crypto";
import { readdir, readFile } from "node:fs/promises";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { convertV4MiniflareOptions, Miniflare } from "miniflare";
import worker from "../src/index.js";

const origin = "https://office.example";
const receiverToken = "a".repeat(43);
const device = { Authorization: "Bearer " + receiverToken };
const teacher = (token) => ({ Cookie: "__Host-office_session=" + token });

test("D1 keeps old notifications and returns classroom replies only to the original sender", async (t) => {
  const runtime = new Miniflare(convertV4MiniflareOptions({
    modulesRoot: fileURLToPath(new URL("../src/", import.meta.url)),
    modules: ["index.js", "passwords.js"].map((file) => ({
      type: "ESModule",
      path: fileURLToPath(new URL("../src/" + file, import.meta.url)),
    })),
    compatibilityDate: "2025-10-01",
    d1Databases: ["DB"],
    bindings: { RECEIVER_TOKEN: receiverToken },
  }));
  t.after(() => runtime.dispose());
  const db = await runtime.getD1Database("DB");
  const migrations = new URL("../migrations/", import.meta.url);
  const files = (await readdir(migrations)).filter((file) => file.endsWith(".sql")).sort();
  // Migrate a database that already holds legacy messages.
  for (const file of files) {
    const sql = (await readFile(new URL(file, migrations), "utf8")).split(";")
      .map((statement) => statement.trim()).filter(Boolean);
    await db.batch(sql.map((statement) => db.prepare(statement)));
    if (file === "0002_account_management.sql") {
      for (const [id, token, role] of [
        ["original", "1".repeat(64), "teacher"],
        ["another", "2".repeat(64), "teacher"],
        ["admin", "3".repeat(64), "super_admin"],
      ]) {
        await db.prepare("INSERT INTO teachers (username, login_name, display_name, password_digest, role) "
          + "VALUES (?, ?, ?, 'unused', ?)").bind(id, id + "-login", "老师", role).run();
        await db.prepare("INSERT INTO sessions VALUES (?, ?, 1, ?)")
          .bind(createHash("sha256").update(token).digest("hex"), id, Date.now() + 60000).run();
      }
      const twoDaysAgo = Date.now() - 48 * 60 * 60 * 1000;
      await db.batch(Array.from({ length: 21 }, (_, index) => db.prepare(
        "INSERT INTO messages (teacher_username, sender_name, body, request_id, created_at, displayed_at) "
        + "VALUES ('original', '王老师', ?, ?, ?, ?)",
      ).bind("通知 " + (index + 1), randomUUID(), twoDaysAgo, index === 0 ? null : twoDaysAgo)));
    }
  }
  await worker.scheduled({ scheduledTime: Date.now() }, { DB: db });

  const get = (path, headers) => runtime.dispatchFetch(origin + "/api/" + path, { headers });
  const post = (path, payload, headers) => runtime.dispatchFetch(origin + "/api/" + path, {
    method: "POST",
    headers: { ...headers, "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const postReply = (payload, headers = device) => post("receiver/replies", payload, headers);

  assert.equal((await get("receiver/history")).status, 401);
  assert.equal((await get("receiver/next", device)).status, 204);
  const history = await (await get("receiver/history", device)).json();
  assert.equal(history.items.length, 20);
  assert.equal(history.items[0].senderName, "王老师");
  assert.equal(history.nextBefore, 2);
  const oldest = await (await get("receiver/history?before=" + history.nextBefore, device)).json();
  assert.deepEqual(oldest.items.map((item) => item.id), [1]);
  assert.equal(oldest.nextBefore, null);
  assert.equal((await get("receiver/history?before=0", device)).status, 400);

  const draft = { id: 1, requestId: randomUUID(), body: "收到\n已转告全班。" };
  assert.equal((await postReply(draft, {})).status, 401);
  assert.equal((await postReply({ ...draft, id: 10000 })).status, 404);
  assert.equal((await postReply({ ...draft, body: "字".repeat(501) })).status, 400);
  assert.deepEqual((await Promise.all([postReply(draft), postReply(draft)])).map((r) => r.status), [204, 204]);
  assert.equal((await postReply({ ...draft, body: "更改的正文" })).status, 409);
  const replies = await (await get("receiver/replies?id=1", device)).json();
  assert.deepEqual(replies.items.map((item) => item.body), [draft.body]);

  assert.equal((await get("replies", device)).status, 401);
  for (const token of ["2", "3"]) {
    assert.deepEqual(await (await get("replies", teacher(token.repeat(64)))).json(), { items: [], nextBefore: null });
  }
  const author = teacher("1".repeat(64));
  const inbox = await (await get("replies", author)).json();
  assert.equal(inbox.items[0].body, draft.body);
  assert.equal(inbox.items[0].messageBody, "通知 1");

  await db.batch(Array.from({ length: 20 }, () => db.prepare(
    "INSERT INTO replies (message_id, body, request_id, created_at) VALUES (1, '回复', ?, ?)",
  ).bind(randomUUID(), Date.now())));
  for (const [path, headers] of [["replies", author], ["receiver/replies?id=1", device]]) {
    const page = await (await get(path, headers)).json();
    const separator = path.includes("?") ? "&" : "?";
    const older = await (await get(path + separator + "before=" + page.nextBefore, headers)).json();
    assert.equal(page.items.length, 20);
    assert.deepEqual(older.items.map((item) => item.body), [draft.body]);
    assert.equal(older.nextBefore, null);
  }

  const notice = await post("messages", { body: "新通知", requestId: randomUUID() }, { ...author, Origin: origin });
  assert.equal(notice.status, 201);
  const { id } = await notice.json();
  const pending = await (await get("receiver/next", device)).json();
  assert.equal(pending.id, id);
  assert.equal((await post("receiver/ack", { id }, device)).status, 204);
  assert.equal((await get("receiver/next", device)).status, 204);
  const refreshed = await (await get("receiver/history", device)).json();
  assert.deepEqual(refreshed.items[0], pending);
});

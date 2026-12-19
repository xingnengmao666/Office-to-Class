import assert from "node:assert/strict";
import { createHash, createHmac, randomUUID } from "node:crypto";
import { readFile, readdir } from "node:fs/promises";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { convertV4MiniflareOptions, Miniflare } from "miniflare";
import worker from "../src/index.js";

const origin = "https://office.example";
const receiverToken = "a".repeat(43);
const device = { Authorization: "Bearer " + receiverToken };
const teacherToken = "4".repeat(64);
const teacher = { Cookie: "__Host-office_session=" + teacherToken };
const digest = (value) => createHash("sha256").update(value).digest("hex");

test("teacher file channel and chunked KV transfer deliver verified bytes to the receiver", async (t) => {
  const runtime = new Miniflare(convertV4MiniflareOptions({
    modulesRoot: fileURLToPath(new URL("../src/", import.meta.url)),
    modules: ["index.js", "passwords.js"].map((file) => ({
      type: "ESModule",
      path: fileURLToPath(new URL("../src/" + file, import.meta.url)),
    })),
    compatibilityDate: "2025-10-01",
    d1Databases: ["DB"],
    kvNamespaces: ["OFFICE_TO_CLASS_DATA"],
    bindings: { RECEIVER_TOKEN: receiverToken },
  }));
  t.after(() => runtime.dispose());

  const db = await runtime.getD1Database("DB");
  const migrations = new URL("../migrations/", import.meta.url);
  const files = (await readdir(migrations)).filter((file) => file.endsWith(".sql")).sort();
  for (const file of files) {
    const sql = (await readFile(new URL(file, migrations), "utf8")).split(";")
      .map((statement) => statement.trim()).filter(Boolean);
    await db.batch(sql.map((statement) => db.prepare(statement)));
  }
  await db.prepare(
    "INSERT INTO teachers (username, login_name, display_name, password_digest, role) "
      + "VALUES ('teacher-id', 'teacher', '王老师', 'unused', 'teacher')",
  ).run();
  await db.prepare("INSERT INTO sessions VALUES (?, ?, 1, ?)")
    .bind(digest(teacherToken), "teacher-id", Date.now() + 60000).run();

  const kv = await runtime.getKVNamespace("OFFICE_TO_CLASS_DATA");
  await kv.put("student-roster:grade1-7", JSON.stringify([
    { name: "张三", initials: "zs" },
  ]));
  const teacherHeaders = { ...teacher, Origin: origin };
  const get = (path, headers) => runtime.dispatchFetch(origin + "/api/" + path, { headers });
  const jsonRequest = (path, payload, headers, method = "POST") => runtime.dispatchFetch(origin + "/api/" + path, {
    method,
    headers: { ...headers, Origin: origin, "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });

  assert.equal((await get("students", {})).status, 401);
  assert.deepEqual(await (await get("students", teacher)).json(), {
    students: [{ name: "张三", initials: "zs" }],
  });

  const opened = await jsonRequest("file-channel", {}, teacherHeaders);
  assert.equal(opened.status, 204);
  const channel = await (await get("receiver/file-channel", device)).json();
  assert.equal(channel.origin, origin);
  const channelRequest = { id: channel.id, token: channel.token, addresses: ["10.68.0.12"], port: 49152 };
  assert.equal((await jsonRequest("receiver/file-channel", {
    ...channelRequest, addresses: ["127.0.0.1"],
  }, device)).status, 400);
  assert.equal((await jsonRequest("receiver/file-channel", channelRequest, device)).status, 204);
  const transferId = randomUUID();
  const ticketResponse = await jsonRequest("file-channel/ticket", {
    id: transferId,
    name: "内网课件.pdf",
    size: 7,
    sha256: digest("receipt"),
  }, teacherHeaders);
  assert.equal(ticketResponse.status, 200);
  const ticket = await ticketResponse.json();
  assert.deepEqual(ticket.addresses, ["10.68.0.12"]);
  assert.equal(ticket.port, 49152);
  assert.equal(ticket.proof, createHmac("sha256", channel.token).update("probe:" + ticket.nonce).digest("hex"));
  const [ticketPayload, ticketSignature] = ticket.ticket.split(".");
  assert.equal(ticketSignature,
    createHmac("sha256", channel.token).update("upload:" + ticketPayload).digest("hex"));
  const upload = JSON.parse(Buffer.from(ticketPayload, "base64url").toString("utf8"));
  assert.equal(upload.senderName, "王老师");
  assert.equal(upload.id, transferId);

  const content = new Uint8Array(512 * 1024 + 3).map((_, index) => index % 251);
  const id = randomUUID();
  const sha256 = digest(content);
  const metadata = { id, name: "课堂资料.zip", size: content.byteLength, sha256 };
  const created = await jsonRequest("files", metadata, teacherHeaders);
  assert.equal(created.status, 201);
  const setup = await created.json();
  for (let index = 0; index < setup.chunkCount; index++) {
    const chunk = content.slice(index * setup.chunkSize, (index + 1) * setup.chunkSize);
    const uploaded = await runtime.dispatchFetch(
      `${origin}/api/files/chunk?id=${id}&index=${index}`,
      {
        method: "PUT",
        headers: { ...teacherHeaders, "Content-Type": "application/octet-stream" },
        body: chunk,
      },
    );
    assert.equal(uploaded.status, 204);
  }
  assert.equal((await jsonRequest("files/complete", { id }, teacherHeaders)).status, 200);
  const ready = await (await get("receiver/files/next", device)).json();
  assert.equal(ready.name, "课堂资料.zip");
  assert.equal(ready.senderName, "王老师");
  const downloaded = [];
  for (let index = 0; index < ready.chunkCount; index++) {
    const response = await get(`receiver/files/chunk?id=${id}&index=${index}`, device);
    assert.equal(response.headers.get("Content-Type"), "application/octet-stream");
    downloaded.push(new Uint8Array(await response.arrayBuffer()));
  }
  assert.deepEqual(Buffer.concat(downloaded), Buffer.from(content));
  assert.equal((await jsonRequest("receiver/files/ack", { id }, device)).status, 204);
  assert.equal((await jsonRequest("receiver/files/ack", { id }, device)).status, 204);
  assert.equal((await jsonRequest("files/complete", { id }, teacherHeaders)).status, 200);
  assert.equal((await get("receiver/files/next", device)).status, 204);
});

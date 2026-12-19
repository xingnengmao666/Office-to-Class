import { createPasswordDigest, matchPassword, validPassword } from "./passwords.js";

const SESSION_COOKIE = "__Host-office_session";
const SESSION_SECONDS = 8 * 60 * 60;
const REMEMBER_SECONDS = 30 * 24 * 60 * 60;
const DELIVERY_WINDOW_MS = 2 * 60 * 60 * 1000;
const MAX_BODY_BYTES = 8192;
const MAX_MESSAGE_LENGTH = 500;
const PAGE_SIZE = 20;
const FILE_MAX_BYTES = 20 * 1024 * 1024;
const FILE_CHUNK_BYTES = 512 * 1024;
const FILE_TTL_SECONDS = 24 * 60 * 60;
const FILE_UPLOAD_TTL_SECONDS = 60 * 60;
const FILE_CHANNEL_SECONDS = 10 * 60;
const FILE_ENDPOINT_FRESH_MS = 90 * 1000;
const ROSTER_KEY = "student-roster:grade1-7";

const USERNAME = /^[a-z0-9][a-z0-9._-]{2,31}$/;
const RECEIVER_TOKEN = /^[A-Za-z0-9_-]{43}$/;
const SESSION_TOKEN = /^[a-f0-9]{64}$/;
const REQUEST_ID = /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/;
const FILE_NAME = /^[^\\/\u0000-\u001f\u007f]{1,180}$/u;
const SHA256 = /^[a-f0-9]{64}$/;
const COOKIE_ATTRIBUTES = "Path=/; HttpOnly; Secure; SameSite=Strict";
const API_HEADERS = {
  "Cache-Control": "no-store",
  "X-Content-Type-Options": "nosniff",
};

const encoder = new TextEncoder();
const decoder = new TextDecoder("utf-8", { fatal: true });

class HttpError extends Error {
  constructor(status, code) {
    super(code);
    this.status = status;
  }
}

function json(data, status = 200, headers) {
  return Response.json(data, { status, headers: { ...API_HEADERS, ...headers } });
}

function empty(headers) {
  return new Response(null, { status: 204, headers: { ...API_HEADERS, ...headers } });
}

function hex(bytes) {
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
}

async function digest(value) {
  const bytes = await crypto.subtle.digest("SHA-256", encoder.encode(value));
  return hex(new Uint8Array(bytes));
}

function newPassword() {
  const bytes = crypto.getRandomValues(new Uint8Array(18));
  return btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_");
}

function normalizeUsername(value) {
  return typeof value === "string" ? value.trim().toLowerCase() : "";
}

function publicSession({ username, displayName, role }) {
  return { username, displayName, role };
}

function equalSecrets(left, right) {
  return left.length === right.length
    && crypto.subtle.timingSafeEqual(encoder.encode(left), encoder.encode(right));
}

function sessionToken(request) {
  const prefix = SESSION_COOKIE + "=";
  const cookies = (request.headers.get("Cookie") ?? "").split(";");
  const cookie = cookies.map((value) => value.trim()).find((value) => value.startsWith(prefix));
  const token = cookie?.slice(prefix.length);
  return token && SESSION_TOKEN.test(token) ? token : null;
}

function requireSameOrigin(request, url) {
  if (request.headers.get("Origin") !== url.origin) {
    throw new HttpError(403, "invalid_origin");
  }
}

async function readJson(request) {
  const type = request.headers.get("Content-Type")?.split(";")[0].trim().toLowerCase();
  if (type !== "application/json") {
    throw new HttpError(415, "json_required");
  }

  if (Number(request.headers.get("Content-Length")) > MAX_BODY_BYTES) {
    throw new HttpError(413, "request_too_large");
  }

  const reader = request.body?.getReader();
  if (!reader) {
    throw new HttpError(400, "invalid_json");
  }

  const bytes = new Uint8Array(MAX_BODY_BYTES);
  let length = 0;
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    if (length + value.byteLength > bytes.length) {
      await reader.cancel().catch(() => {});
      throw new HttpError(413, "request_too_large");
    }
    bytes.set(value, length);
    length += value.byteLength;
  }

  let data;
  try {
    data = JSON.parse(decoder.decode(bytes.subarray(0, length)));
  } catch {
    throw new HttpError(400, "invalid_json");
  }
  if (!data || typeof data !== "object" || Array.isArray(data)) {
    throw new HttpError(400, "invalid_json");
  }
  return data;
}

async function login(request, env) {
  const key = request.headers.get("CF-Connecting-IP") || "unknown";
  const limit = await env.LOGIN_LIMITER.limit({ key });
  if (!limit.success) {
    return json({ error: "rate_limited" }, 429, { "Retry-After": "60" });
  }

  const input = await readJson(request);
  const username = normalizeUsername(input.username);
  if (!USERNAME.test(username) || !validPassword(input.password, 1)) {
    throw new HttpError(401, "invalid_credentials");
  }

  const teacher = await env.DB.prepare(
    "SELECT username AS id, COALESCE(login_name, username) AS username, display_name AS displayName, " +
    "password_digest AS passwordDigest, credential_version AS credentialVersion, active, role " +
    "FROM teachers WHERE COALESCE(login_name, username) = ?",
  ).bind(username).first();

  const match = await matchPassword(input.password, teacher?.passwordDigest, env.PASSWORD_PEPPER);
  if (!match || teacher?.active !== 1) {
    throw new HttpError(401, "invalid_credentials");
  }

  const previous = sessionToken(request);
  const token = hex(crypto.getRandomValues(new Uint8Array(32)));
  const remember = teacher.role === "teacher" && input.remember === true;
  const duration = remember ? REMEMBER_SECONDS : SESSION_SECONDS;
  const insert = env.DB.prepare(
    "INSERT INTO sessions (token_digest, teacher_username, credential_version, expires_at) VALUES (?, ?, ?, ?)",
  ).bind(await digest(token), teacher.id, teacher.credentialVersion, Date.now() + duration * 1000);

  if (previous) {
    await env.DB.batch([
      env.DB.prepare("DELETE FROM sessions WHERE token_digest = ?").bind(await digest(previous)),
      insert,
    ]);
  } else {
    await insert.run();
  }

  return json(publicSession(teacher), 200, {
    "Set-Cookie": SESSION_COOKIE + "=" + token + "; " + COOKIE_ATTRIBUTES
      + (remember ? "; Max-Age=" + duration : ""),
  });
}

async function requireTeacher(request, env) {
  const token = sessionToken(request);
  if (!token) throw new HttpError(401, "session_required");

  const teacher = await env.DB.prepare(
    "SELECT t.username AS id, COALESCE(t.login_name, t.username) AS username, " +
    "t.display_name AS displayName, t.role, t.credential_version AS credentialVersion " +
    "FROM sessions AS s JOIN teachers AS t ON t.username = s.teacher_username " +
    "WHERE s.token_digest = ? AND s.expires_at > ? AND t.active = 1 " +
    "AND s.credential_version = t.credential_version",
  ).bind(await digest(token), Date.now()).first();

  if (!teacher) throw new HttpError(401, "session_required");
  return teacher;
}

async function requireAdministrator(request, env) {
  const account = await requireTeacher(request, env);
  if (account.role !== "super_admin") throw new HttpError(403, "admin_required");
}

async function listTeachers(request, env) {
  await requireAdministrator(request, env);
  const { results } = await env.DB.prepare(
    "SELECT username AS id, COALESCE(login_name, username) AS username, " +
    "display_name AS displayName, active FROM teachers WHERE role = 'teacher' ORDER BY 2",
  ).all();
  return json({ teachers: results.map((row) => ({ ...row, active: row.active === 1 })) });
}

async function saveTeacher(request, env, creating) {
  await requireAdministrator(request, env);
  const input = await readJson(request);
  const username = normalizeUsername(input.username);
  const displayName = typeof input.displayName === "string" ? input.displayName.trim() : "";
  if (!USERNAME.test(username)
      || !displayName || Array.from(displayName).length > 40
      || /[\p{C}\p{Zl}\p{Zp}]/u.test(displayName)
      || typeof input.active !== "boolean"
      || (!creating && (typeof input.id !== "string" || input.id.length > 36
        || (input.resetPassword !== undefined && typeof input.resetPassword !== "boolean")))) {
    throw new HttpError(400, "invalid_teacher");
  }

  const active = Number(input.active);
  const customPassword = input.password ?? "";
  if (customPassword !== "" && !validPassword(customPassword)) {
    throw new HttpError(400, "invalid_password");
  }
  const generated = customPassword === "" && (creating || input.resetPassword) ? newPassword() : null;
  const replacement = customPassword || generated;
  const passwordDigest = replacement ? await createPasswordDigest(replacement, env.PASSWORD_PEPPER) : null;
  const id = creating ? crypto.randomUUID() : input.id;
  const row = creating
    ? await env.DB.prepare(
      "INSERT INTO teachers (username, login_name, display_name, password_digest, active) " +
      "SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS " +
      "(SELECT 1 FROM teachers WHERE COALESCE(login_name, username) = ?) RETURNING username",
    ).bind(id, username, displayName, passwordDigest, active, username).first()
    : await env.DB.prepare(
      "UPDATE teachers SET login_name = ?, display_name = ?, active = ?, " +
      "password_digest = COALESCE(?, password_digest), credential_version = credential_version + CASE " +
      "WHEN COALESCE(login_name, username) <> ? OR active <> ? OR ? IS NOT NULL THEN 1 ELSE 0 END " +
      "WHERE username = ? AND role = 'teacher' AND NOT EXISTS " +
      "(SELECT 1 FROM teachers WHERE COALESCE(login_name, username) = ? AND username <> ?) RETURNING username",
    ).bind(username, displayName, active, passwordDigest, username, active, passwordDigest, id, username, id).first();

  if (!row) {
    if (!creating && !await env.DB.prepare(
      "SELECT 1 FROM teachers WHERE username = ? AND role = 'teacher'",
    ).bind(id).first()) {
      throw new HttpError(404, "teacher_not_found");
    }
    throw new HttpError(409, "username_taken");
  }
  return json({ teacher: { id, username, displayName, active: input.active }, password: generated },
    creating ? 201 : 200);
}

function signedOut() {
  return empty({ "Set-Cookie": SESSION_COOKIE + "=; " + COOKIE_ATTRIBUTES + "; Max-Age=0" });
}

async function changePassword(request, env) {
  const account = await requireTeacher(request, env);
  const limit = await env.LOGIN_LIMITER.limit({ key: "change:" + account.id });
  if (!limit.success) {
    return json({ error: "rate_limited" }, 429, { "Retry-After": "60" });
  }

  const { currentPassword, newPassword } = await readJson(request);
  if (!validPassword(newPassword)) throw new HttpError(400, "invalid_password");
  if (!validPassword(currentPassword, 1)) throw new HttpError(400, "incorrect_current_password");
  const stored = await env.DB.prepare(
    "SELECT password_digest AS passwordDigest FROM teachers WHERE username = ? AND credential_version = ?",
  ).bind(account.id, account.credentialVersion).first();
  if (!stored) throw new HttpError(401, "session_required");
  if (!await matchPassword(currentPassword, stored.passwordDigest, env.PASSWORD_PEPPER)) {
    throw new HttpError(400, "incorrect_current_password");
  }

  const passwordDigest = await createPasswordDigest(newPassword, env.PASSWORD_PEPPER);
  const changed = await env.DB.prepare(
    "UPDATE teachers SET password_digest = ?, credential_version = credential_version + 1 " +
    "WHERE username = ? AND active = 1 AND credential_version = ? RETURNING username",
  ).bind(passwordDigest, account.id, account.credentialVersion).first();
  if (!changed) throw new HttpError(401, "session_required");
  return signedOut();
}

async function logout(request, env) {
  const token = sessionToken(request);
  if (token) {
    await env.DB.prepare("DELETE FROM sessions WHERE token_digest = ?").bind(await digest(token)).run();
  }
  return signedOut();
}

function validateMessage(input) {
  if (typeof input.requestId !== "string" || !REQUEST_ID.test(input.requestId)) {
    throw new HttpError(400, "invalid_request_id");
  }
  const body = typeof input.body === "string" ? input.body.replace(/\r\n?/g, "\n").trim() : "";
  if (!body || Array.from(body).length > MAX_MESSAGE_LENGTH
      || /[\u0000-\u0008\u000b-\u001f\u007f]/.test(body)
      || /[\ud800-\udfff]/u.test(body)) {
    throw new HttpError(400, "invalid_message");
  }
  return body;
}

async function sendMessage(request, env) {
  const teacher = await requireTeacher(request, env);
  const input = await readJson(request);
  const body = validateMessage(input);

  const inserted = await env.DB.prepare(
    "INSERT INTO messages (teacher_username, sender_name, body, request_id, created_at) " +
    "VALUES (?, ?, ?, ?, ?) ON CONFLICT(teacher_username, request_id) DO NOTHING RETURNING id",
  ).bind(teacher.id, teacher.displayName, body, input.requestId, Date.now()).first();

  if (inserted) {
    return json({ id: inserted.id }, 201);
  }

  const previous = await env.DB.prepare(
    "SELECT id, body FROM messages WHERE teacher_username = ? AND request_id = ?",
  ).bind(teacher.id, input.requestId).first();
  if (!previous || previous.body !== body) {
    throw new HttpError(409, "request_conflict");
  }
  return json({ id: previous.id });
}

function fileStore(env) {
  if (!env.OFFICE_TO_CLASS_DATA) throw new HttpError(503, "file_storage_unconfigured");
  return env.OFFICE_TO_CLASS_DATA;
}

function validFileName(value) {
  return typeof value === "string" && value.trim() === value && value !== "." && value !== ".."
    && FILE_NAME.test(value);
}

function fileMetaKey(id) {
  return `file:meta:${id}`;
}

function fileChunkKey(id, index) {
  return `file:chunk:${id}:${index}`;
}

function fileQueueKey(meta) {
  return `file:queue:${String(meta.createdAt).padStart(13, "0")}:${meta.id}`;
}

async function readFileMeta(store, id) {
  const value = await store.get(fileMetaKey(id));
  if (!value) return null;
  try {
    return JSON.parse(value);
  } catch {
    return null;
  }
}

async function readFileBytes(request, expectedSize) {
  const type = request.headers.get("Content-Type")?.split(";")[0].trim().toLowerCase();
  if (type !== "application/octet-stream") throw new HttpError(415, "binary_required");
  const contentLength = request.headers.get("Content-Length");
  if (contentLength !== null && Number(contentLength) !== expectedSize) {
    throw new HttpError(400, "invalid_file_chunk");
  }
  const reader = request.body?.getReader();
  if (!reader) throw new HttpError(400, "invalid_file_chunk");
  const bytes = new Uint8Array(expectedSize);
  let length = 0;
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    if (length + value.byteLength > expectedSize) {
      await reader.cancel().catch(() => {});
      throw new HttpError(400, "invalid_file_chunk");
    }
    bytes.set(value, length);
    length += value.byteLength;
  }
  if (length !== expectedSize || length > FILE_CHUNK_BYTES) throw new HttpError(400, "invalid_file_chunk");
  return bytes;
}

function validFileId(value) {
  return typeof value === "string" && REQUEST_ID.test(value);
}

async function students(request, env) {
  await requireTeacher(request, env);
  const value = await fileStore(env).get(ROSTER_KEY);
  if (!value) throw new HttpError(503, "student_roster_unavailable");
  let roster;
  try {
    roster = JSON.parse(value);
  } catch {
    throw new HttpError(503, "student_roster_unavailable");
  }
  if (!Array.isArray(roster) || roster.length < 1 || roster.length > 100
      || roster.some((student) => !student || typeof student.name !== "string"
        || !student.name || student.name.length > 60
        || typeof student.initials !== "string" || !/^[a-z]{1,8}$/.test(student.initials))) {
    throw new HttpError(503, "student_roster_unavailable");
  }
  return json({ students: roster });
}

function activeFileChannel(env, now) {
  return env.DB.prepare(
    "SELECT id, token, origin, expires_at AS expiresAt, addresses, port, registered_at AS registeredAt " +
    "FROM file_channel WHERE slot = 1 AND expires_at > ?",
  ).bind(now).first();
}

async function openFileChannel(request, env, origin) {
  await requireTeacher(request, env);
  const now = Date.now();
  const expired = "(file_channel.expires_at <= ?1 OR file_channel.origin <> excluded.origin)";
  await env.DB.prepare(
    "INSERT INTO file_channel (slot, id, token, origin, expires_at) VALUES (1, ?2, ?3, ?4, ?5) " +
    "ON CONFLICT(slot) DO UPDATE SET " +
    `id = CASE WHEN ${expired} THEN excluded.id ELSE file_channel.id END, ` +
    `token = CASE WHEN ${expired} THEN excluded.token ELSE file_channel.token END, ` +
    `addresses = CASE WHEN ${expired} THEN NULL ELSE file_channel.addresses END, ` +
    `port = CASE WHEN ${expired} THEN NULL ELSE file_channel.port END, ` +
    `registered_at = CASE WHEN ${expired} THEN NULL ELSE file_channel.registered_at END, ` +
    "origin = excluded.origin, expires_at = MAX(excluded.expires_at, file_channel.expires_at)",
  ).bind(now, crypto.randomUUID(), hex(crypto.getRandomValues(new Uint8Array(32))),
    origin, now + FILE_CHANNEL_SECONDS * 1000).run();
  return empty();
}

function privateIPv4(value) {
  if (typeof value !== "string") return false;
  const parts = value.split(".");
  if (parts.length !== 4 || parts.some((part) => !/^(0|[1-9][0-9]{0,2})$/.test(part) || Number(part) > 255)) {
    return false;
  }
  const [first, second] = parts.map(Number);
  return first === 10 || (first === 172 && second >= 16 && second <= 31)
    || (first === 192 && second === 168);
}

async function receiverFileChannel(request, env) {
  requireReceiver(request, env);
  const now = Date.now();
  if (request.method === "GET") {
    const channel = await activeFileChannel(env, now);
    if (!channel) return empty();
    const { id, token, origin, expiresAt } = channel;
    return json({ id, token, origin, expiresAt });
  }

  const input = await readJson(request);
  if (!validFileId(input.id) || typeof input.token !== "string" || !SHA256.test(input.token)
      || !Array.isArray(input.addresses) || input.addresses.length > 16
      || !input.addresses.every(privateIPv4)
      || !Number.isInteger(input.port) || input.port < 1024 || input.port > 65535) {
    throw new HttpError(400, "invalid_file_channel");
  }
  const updated = await env.DB.prepare(
    "UPDATE file_channel SET addresses = ?, port = ?, registered_at = ? " +
    "WHERE slot = 1 AND id = ? AND token = ? AND expires_at > ? RETURNING id",
  ).bind(JSON.stringify([...new Set(input.addresses)]), input.port, now, input.id, input.token, now).first();
  if (!updated) throw new HttpError(409, "file_channel_expired");
  return empty();
}

function validateFile(input) {
  if (!validFileId(input.id) || !validFileName(input.name)
      || !Number.isSafeInteger(input.size) || input.size < 0 || input.size > FILE_MAX_BYTES
      || (input.mimeType !== undefined && (typeof input.mimeType !== "string" || input.mimeType.length > 128))
      || typeof input.sha256 !== "string" || !SHA256.test(input.sha256)) {
    throw new HttpError(400, "invalid_file");
  }
}

async function fileChannelTicket(request, env, origin) {
  const teacher = await requireTeacher(request, env);
  const input = await readJson(request);
  validateFile(input);
  const now = Date.now();
  const channel = await activeFileChannel(env, now);
  if (channel?.origin !== origin || !channel.port || channel.registeredAt < now - FILE_ENDPOINT_FRESH_MS) {
    return empty();
  }
  const addresses = JSON.parse(channel.addresses);
  if (!addresses.length) return empty();
  const { id, name, size, sha256 } = input;
  const payload = btoa(String.fromCharCode(...encoder.encode(JSON.stringify({
    id, name, size, sha256, origin, senderName: teacher.displayName,
    expiresAt: Math.min(channel.expiresAt, now + 3 * 60 * 1000),
  })))).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
  const key = await crypto.subtle.importKey("raw", encoder.encode(channel.token),
    { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const sign = async (value) => hex(new Uint8Array(await crypto.subtle.sign("HMAC", key, encoder.encode(value))));
  const nonce = crypto.randomUUID();
  return json({
    addresses, port: channel.port, nonce,
    proof: await sign("probe:" + nonce),
    ticket: payload + "." + await sign("upload:" + payload),
  });
}

async function createFile(request, env) {
  const teacher = await requireTeacher(request, env);
  const input = await readJson(request);
  validateFile(input);
  const store = fileStore(env);
  const key = fileMetaKey(input.id);
  const previous = await readFileMeta(store, input.id);
  if (previous) {
    if (previous.teacher !== teacher.id || previous.name !== input.name
        || previous.size !== input.size || previous.sha256 !== input.sha256) {
      throw new HttpError(409, "file_id_conflict");
    }
    return json({
      id: input.id,
      chunkSize: FILE_CHUNK_BYTES,
      chunkCount: previous.chunkCount,
      ready: previous.state === "ready" || previous.state === "delivered",
    });
  }

  const { keys } = await store.list({ prefix: "file:queue:", limit: 100 });
  let active = 0;
  for (const item of keys) {
    const id = item.name.slice(item.name.lastIndexOf(":") + 1);
    const meta = await readFileMeta(store, id);
    if (meta && meta.state !== "delivered") active++;
  }
  if (active >= 10) throw new HttpError(429, "file_queue_full");

  const meta = {
    id: input.id,
    teacher: teacher.id,
    senderName: teacher.displayName,
    name: input.name,
    size: input.size,
    mimeType: input.mimeType || "application/octet-stream",
    sha256: input.sha256,
    chunkSize: FILE_CHUNK_BYTES,
    chunkCount: Math.ceil(input.size / FILE_CHUNK_BYTES),
    createdAt: Date.now(),
    state: "uploading",
  };
  await store.put(key, JSON.stringify(meta), { expirationTtl: FILE_UPLOAD_TTL_SECONDS });
  await store.put(fileQueueKey(meta), meta.id, { expirationTtl: FILE_UPLOAD_TTL_SECONDS });
  return json({ id: meta.id, chunkSize: meta.chunkSize, chunkCount: meta.chunkCount, ready: false }, 201);
}

async function uploadFileChunk(request, env, url) {
  const teacher = await requireTeacher(request, env);
  const id = url.searchParams.get("id");
  const indexValue = url.searchParams.get("index");
  if (!validFileId(id) || !/^(0|[1-9][0-9]*)$/.test(indexValue ?? "")) {
    throw new HttpError(400, "invalid_file_chunk");
  }
  const store = fileStore(env);
  const meta = await readFileMeta(store, id);
  const index = Number(indexValue);
  if (!meta || meta.teacher !== teacher.id || meta.state !== "uploading"
      || index < 0 || index >= meta.chunkCount) {
    throw new HttpError(404, "file_not_found");
  }
  const expectedSize = index === meta.chunkCount - 1
    ? meta.size - index * meta.chunkSize : meta.chunkSize;
  const bytes = await readFileBytes(request, expectedSize);
  await store.put(fileChunkKey(id, index), bytes.buffer, {
    expirationTtl: FILE_TTL_SECONDS + FILE_UPLOAD_TTL_SECONDS,
  });
  return empty();
}

async function completeFile(request, env) {
  const teacher = await requireTeacher(request, env);
  const input = await readJson(request);
  if (!validFileId(input.id)) throw new HttpError(400, "invalid_file");
  const store = fileStore(env);
  const meta = await readFileMeta(store, input.id);
  if (!meta || meta.teacher !== teacher.id) throw new HttpError(404, "file_not_found");
  if (meta.state === "ready" || meta.state === "delivered") return json({ id: meta.id });
  for (let index = 0; index < meta.chunkCount; index++) {
    const bytes = await store.get(fileChunkKey(meta.id, index), { type: "arrayBuffer" });
    const expectedSize = index === meta.chunkCount - 1
      ? meta.size - index * meta.chunkSize : meta.chunkSize;
    if (!bytes || bytes.byteLength !== expectedSize) throw new HttpError(409, "file_upload_incomplete");
  }
  meta.state = "ready";
  await store.put(fileMetaKey(meta.id), JSON.stringify(meta), { expirationTtl: FILE_TTL_SECONDS });
  await store.put(fileQueueKey(meta), meta.id, { expirationTtl: FILE_TTL_SECONDS });
  return json({ id: meta.id });
}

async function nextFile(request, env) {
  requireReceiver(request, env);
  const store = fileStore(env);
  const { keys } = await store.list({ prefix: "file:queue:", limit: 100 });
  for (const item of keys) {
    const id = item.name.slice(item.name.lastIndexOf(":") + 1);
    const meta = await readFileMeta(store, id);
    if (meta?.state === "ready") {
      return json({
        id: meta.id,
        name: meta.name,
        senderName: meta.senderName ?? (await env.DB.prepare(
          "SELECT display_name AS name FROM teachers WHERE username = ?",
        ).bind(meta.teacher).first())?.name ?? "未知老师",
        size: meta.size,
        mimeType: meta.mimeType,
        sha256: meta.sha256,
        chunkSize: meta.chunkSize,
        chunkCount: meta.chunkCount,
        createdAt: meta.createdAt,
      });
    }
    if (meta?.state === "delivered") await store.delete(item.name);
  }
  return empty();
}

async function downloadFileChunk(request, env, url) {
  requireReceiver(request, env);
  const id = url.searchParams.get("id");
  const indexValue = url.searchParams.get("index");
  if (!validFileId(id) || !/^(0|[1-9][0-9]*)$/.test(indexValue ?? "")) {
    throw new HttpError(400, "invalid_file_chunk");
  }
  const store = fileStore(env);
  const meta = await readFileMeta(store, id);
  const index = Number(indexValue);
  if (!meta || meta.state !== "ready" || index >= meta.chunkCount) {
    throw new HttpError(404, "file_not_found");
  }
  const bytes = await store.get(fileChunkKey(id, index), { type: "arrayBuffer" });
  if (!bytes) throw new HttpError(503, "file_chunk_unavailable");
  return new Response(bytes, {
    headers: {
      ...API_HEADERS,
      "Content-Type": "application/octet-stream",
      "Content-Length": String(bytes.byteLength),
    },
  });
}

async function acknowledgeFile(request, env) {
  requireReceiver(request, env);
  const input = await readJson(request);
  if (!validFileId(input.id)) throw new HttpError(400, "invalid_file");
  const store = fileStore(env);
  const meta = await readFileMeta(store, input.id);
  if (!meta) return empty();
  if (meta.state === "delivered") {
    await store.delete(fileQueueKey(meta));
    return empty();
  }
  if (meta.state !== "ready") throw new HttpError(409, "file_not_ready");
  meta.state = "delivered";
  meta.deliveredAt = Date.now();
  await store.put(fileMetaKey(meta.id), JSON.stringify(meta), { expirationTtl: FILE_TTL_SECONDS });
  await store.delete(fileQueueKey(meta));
  return empty();
}

function requireReceiver(request, env) {
  const secret = env.RECEIVER_TOKEN;
  if (typeof secret !== "string" || !RECEIVER_TOKEN.test(secret)) {
    throw new HttpError(503, "receiver_unconfigured");
  }
  const auth = request.headers.get("Authorization") ?? "";
  const token = auth.startsWith("Bearer ") ? auth.slice(7) : "";
  if (!RECEIVER_TOKEN.test(token) || !equalSecrets(token, secret)) {
    throw new HttpError(401, "receiver_unauthorized");
  }
}

function positiveId(value) {
  const id = Number(value);
  if (!/^[1-9][0-9]*$/.test(value) || !Number.isSafeInteger(id)) {
    throw new HttpError(400, "invalid_message_id");
  }
  return id;
}

function beforeId(url) {
  const before = url.searchParams.get("before");
  return before === null ? Number.MAX_SAFE_INTEGER + 1 : positiveId(before);
}

async function page(statement) {
  const { results } = await statement.all();
  const items = results.slice(0, PAGE_SIZE);
  return json({ items, nextBefore: results.length > PAGE_SIZE ? items.at(-1).id : null });
}

async function messageHistory(request, env, url) {
  requireReceiver(request, env);
  return page(env.DB.prepare(
    "SELECT id, sender_name AS senderName, body, created_at AS createdAt " +
    "FROM messages WHERE id < ? ORDER BY id DESC LIMIT ?",
  ).bind(beforeId(url), PAGE_SIZE + 1));
}

async function classroomReplies(request, env, url) {
  requireReceiver(request, env);
  return page(env.DB.prepare(
    "SELECT id, body, created_at AS createdAt FROM replies " +
    "WHERE message_id = ? AND id < ? ORDER BY id DESC LIMIT ?",
  ).bind(positiveId(url.searchParams.get("id")), beforeId(url), PAGE_SIZE + 1));
}

async function sendReply(request, env) {
  requireReceiver(request, env);
  const input = await readJson(request);
  const body = validateMessage(input);
  if (!Number.isSafeInteger(input.id) || input.id < 1) {
    throw new HttpError(400, "invalid_message_id");
  }
  const reply = await env.DB.prepare(
    "INSERT INTO replies (message_id, body, request_id, created_at) " +
    "SELECT id, ?, ?, ? FROM messages WHERE id = ? " +
    "ON CONFLICT(message_id, request_id) DO NOTHING RETURNING id",
  ).bind(body, input.requestId, Date.now(), input.id).first();
  if (reply) return empty();

  const previous = await env.DB.prepare(
    "SELECT body FROM replies WHERE message_id = ? AND request_id = ?",
  ).bind(input.id, input.requestId).first();
  if (!previous) throw new HttpError(404, "message_not_found");
  if (previous.body !== body) throw new HttpError(409, "request_conflict");
  return empty();
}

async function teacherReplies(request, env, url) {
  const teacher = await requireTeacher(request, env);
  return page(env.DB.prepare(
    "SELECT r.id, r.body, r.created_at AS createdAt, m.body AS messageBody, " +
    "m.created_at AS messageCreatedAt FROM replies AS r " +
    "JOIN messages AS m ON m.id = r.message_id " +
    "WHERE m.teacher_username = ? AND r.id < ? ORDER BY r.id DESC LIMIT ?",
  ).bind(teacher.id, beforeId(url), PAGE_SIZE + 1));
}

async function nextMessage(request, env) {
  requireReceiver(request, env);
  const message = await env.DB.prepare(
    "SELECT id, sender_name AS senderName, body, created_at AS createdAt " +
    "FROM messages WHERE displayed_at IS NULL AND created_at > ? ORDER BY id ASC LIMIT 1",
  ).bind(Date.now() - DELIVERY_WINDOW_MS).first();

  return message ? json(message) : empty();
}

async function acknowledgeMessage(request, env) {
  requireReceiver(request, env);
  const { id } = await readJson(request);
  if (!Number.isSafeInteger(id) || id < 1) {
    throw new HttpError(400, "invalid_message_id");
  }
  await env.DB.prepare(
    "UPDATE messages SET displayed_at = ? WHERE id = ? AND displayed_at IS NULL",
  ).bind(Date.now(), id).run();
  return empty();
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    try {
      switch (request.method + " " + url.pathname) {
        case "GET /api/session":
          return json(publicSession(await requireTeacher(request, env)));
        case "POST /api/login":
          requireSameOrigin(request, url);
          return await login(request, env);
        case "POST /api/logout":
          requireSameOrigin(request, url);
          return await logout(request, env);
        case "POST /api/password":
          requireSameOrigin(request, url);
          return await changePassword(request, env);
        case "POST /api/messages":
          requireSameOrigin(request, url);
          return await sendMessage(request, env);
        case "GET /api/students":
          return await students(request, env);
        case "POST /api/file-channel":
          requireSameOrigin(request, url);
          return await openFileChannel(request, env, url.origin);
        case "POST /api/file-channel/ticket":
          requireSameOrigin(request, url);
          return await fileChannelTicket(request, env, url.origin);
        case "POST /api/files":
          requireSameOrigin(request, url);
          return await createFile(request, env);
        case "PUT /api/files/chunk":
          requireSameOrigin(request, url);
          return await uploadFileChunk(request, env, url);
        case "POST /api/files/complete":
          requireSameOrigin(request, url);
          return await completeFile(request, env);
        case "GET /api/replies":
          return await teacherReplies(request, env, url);
        case "GET /api/admin/teachers":
          return await listTeachers(request, env);
        case "POST /api/admin/teachers":
        case "PATCH /api/admin/teachers":
          requireSameOrigin(request, url);
          return await saveTeacher(request, env, request.method === "POST");
        case "GET /api/receiver/next":
          return await nextMessage(request, env);
        case "POST /api/receiver/ack":
          return await acknowledgeMessage(request, env);
        case "GET /api/receiver/history":
          return await messageHistory(request, env, url);
        case "GET /api/receiver/replies":
          return await classroomReplies(request, env, url);
        case "POST /api/receiver/replies":
          return await sendReply(request, env);
        case "GET /api/receiver/file-channel":
          return await receiverFileChannel(request, env);
        case "POST /api/receiver/file-channel":
          return await receiverFileChannel(request, env);
        case "GET /api/receiver/files/next":
          return await nextFile(request, env);
        case "GET /api/receiver/files/chunk":
          return await downloadFileChunk(request, env, url);
        case "POST /api/receiver/files/ack":
          return await acknowledgeFile(request, env);
        default:
          return json({ error: "not_found" }, 404);
      }
    } catch (error) {
      if (error instanceof HttpError) {
        return json({ error: error.message }, error.status);
      }
      console.error("Office-to-Class API error", request.method, url.pathname, error.name);
      return json({ error: "server_error" }, 500);
    }
  },

  async scheduled(controller, env) {
    await env.DB.prepare("DELETE FROM sessions WHERE expires_at <= ?").bind(controller.scheduledTime).run();
  },
};

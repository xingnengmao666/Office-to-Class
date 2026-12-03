CREATE TABLE teachers (
  username TEXT PRIMARY KEY NOT NULL,
  display_name TEXT NOT NULL,
  password_digest TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
  credential_version INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE sessions (
  token_digest TEXT PRIMARY KEY NOT NULL,
  teacher_username TEXT NOT NULL REFERENCES teachers(username) ON DELETE CASCADE,
  credential_version INTEGER NOT NULL,
  expires_at INTEGER NOT NULL
);

CREATE INDEX sessions_expiry ON sessions(expires_at);

CREATE TABLE messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  teacher_username TEXT NOT NULL REFERENCES teachers(username),
  sender_name TEXT NOT NULL,
  body TEXT NOT NULL,
  request_id TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  displayed_at INTEGER,
  UNIQUE (teacher_username, request_id)
);

CREATE INDEX messages_pending ON messages(created_at, id) WHERE displayed_at IS NULL;

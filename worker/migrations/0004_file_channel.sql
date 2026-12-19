CREATE TABLE file_channel (
  slot INTEGER PRIMARY KEY CHECK (slot = 1),
  id TEXT NOT NULL,
  token TEXT NOT NULL,
  origin TEXT NOT NULL,
  expires_at INTEGER NOT NULL,
  addresses TEXT,
  port INTEGER,
  registered_at INTEGER
);

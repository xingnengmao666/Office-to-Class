ALTER TABLE teachers
  ADD COLUMN role TEXT NOT NULL DEFAULT 'teacher' CHECK (role IN ('teacher', 'super_admin'));

-- Keep the original primary key stable for sessions and publish a separate editable login name.
ALTER TABLE teachers ADD COLUMN login_name TEXT;

CREATE UNIQUE INDEX teachers_login_name ON teachers(COALESCE(login_name, username));

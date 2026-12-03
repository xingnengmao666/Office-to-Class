"""Generate SQL for D1 account administration."""

import argparse
import hashlib
from pathlib import Path
import re
import secrets
from uuid import uuid4


USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{2,31}")


def sql_text(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)

    for action in ("create", "reset", "disable", "admin-create", "admin-reset"):
        command = actions.add_parser(action)
        command.add_argument("username")
        if action in ("create", "admin-create"):
            command.add_argument("display_name")
        command.add_argument("--out", required=True, type=Path, help="New UTF-8 SQL file")
    actions.add_parser("receiver-token", help="Generate the classroom receiver token")

    args = parser.parse_args()
    if args.action == "receiver-token":
        print(secrets.token_urlsafe(32))
        return

    username = args.username.strip().lower()
    if not USERNAME.fullmatch(username):
        parser.error("Use 3–32 characters: lowercase letters, digits, periods, underscores or hyphens.")

    role = "super_admin" if args.action.startswith("admin-") else "teacher"
    action = args.action.removeprefix("admin-")
    password = None
    if action in ("create", "reset"):
        password = secrets.token_urlsafe(24)
        digest = hashlib.sha256(password.encode("ascii")).hexdigest()

    if action == "create":
        name = " ".join(args.display_name.split())
        if not 1 <= len(name) <= 40 or any(ord(char) < 32 or ord(char) == 127 for char in name):
            parser.error("Use a display name with 1–40 printable characters.")
        statement = (
            "INSERT INTO teachers (username, login_name, display_name, password_digest, role)\n"
            f"VALUES ({sql_text(str(uuid4()))}, {sql_text(username)}, {sql_text(name)}, "
            f"{sql_text(digest)}, {sql_text(role)});\n"
        )
    elif action == "reset":
        statement = (
            f"UPDATE teachers SET password_digest = {sql_text(digest)}, active = 1,\n"
            "  credential_version = credential_version + 1\n"
            f"WHERE COALESCE(login_name, username) = {sql_text(username)} AND role = {sql_text(role)};\n"
        )
    else:
        statement = (
            "UPDATE teachers SET active = 0,\n"
            "  credential_version = credential_version + 1\n"
            f"WHERE COALESCE(login_name, username) = {sql_text(username)} AND role = 'teacher';\n"
        )

    try:
        with args.out.open("x", encoding="utf-8", newline="\n") as output:
            output.write(statement)
    except OSError as error:
        parser.error(str(error))

    print(f"Username: {username}")
    if password is not None:
        print(f"Password: {password}")


if __name__ == "__main__":
    main()

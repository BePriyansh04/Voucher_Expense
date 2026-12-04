"""Manage web UI accounts (stored hashed in users.json).

    python manage_users.py add priya --name "Priya Sharma"     (asks for the password)
    python manage_users.py reset priya                          (new password)
    python manage_users.py remove priya
    python manage_users.py list
    python manage_users.py export                               (for APP_USERS_JSON on Render free)
"""

from __future__ import annotations

import argparse
import getpass
import sys

from api.users import export_json, list_users, remove_user, set_user, users_file


def _ask_password() -> str:
    first = getpass.getpass("Password (min 8 characters): ")
    if first != getpass.getpass("Repeat password: "):
        sys.exit("Passwords do not match.")
    return first


def main() -> int:
    p = argparse.ArgumentParser(description="Manage voucher-verification web users.")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add", help="create a user")
    a.add_argument("username")
    a.add_argument("--name", default="", help="display name shown in the UI")
    r = sub.add_parser("reset", help="set a new password")
    r.add_argument("username")
    d = sub.add_parser("remove", help="delete a user")
    d.add_argument("username")
    sub.add_parser("list", help="show users")
    sub.add_parser("export", help="print accounts (hashed) for the APP_USERS_JSON env var")
    args = p.parse_args()

    try:
        if args.cmd == "add":
            set_user(args.username, _ask_password(), args.name)
            print(f"User '{args.username.lower()}' saved in {users_file()}.")
        elif args.cmd == "reset":
            if args.username.lower() not in dict(list_users()):
                sys.exit(f"No user '{args.username}'.")
            set_user(args.username, _ask_password())
            print("Password updated.")
        elif args.cmd == "export":
            # Hashes only - no passwords. Paste as the value of APP_USERS_JSON.
            print(export_json())
        elif args.cmd == "remove":
            print("Removed." if remove_user(args.username) else f"No user '{args.username}'.")
        else:
            users = list_users()
            for u, name in users:
                print(f"{u:20} {name}")
            if not users:
                print("No users yet. Add one: python manage_users.py add <username>")
    except ValueError as exc:
        sys.exit(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

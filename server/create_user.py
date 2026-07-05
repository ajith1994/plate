"""Create a user and print their API token. Run on the server machine:

    python create_user.py Jacob            # first user ever = admin
    python create_user.py Anna             # regular user
    python create_user.py Bob --admin      # another admin

Admins can also create users from the web UI. Paste the printed token into
that person's client config.yaml (or the web login). Anyone with the token
can use the assistant as that user, so treat it like a password.
"""

import secrets
import sys

import config as config_module
from db import Database


def main() -> None:
    args = [a for a in sys.argv[1:] if a != "--admin"]
    if len(args) != 1:
        sys.exit("usage: python create_user.py <name> [--admin]")
    name = args[0]
    cfg = config_module.load()
    db = Database(cfg)
    db.apply_schema()
    # The very first user is always an admin — someone has to be.
    is_admin = "--admin" in sys.argv or not db.list_users()
    token = secrets.token_urlsafe(32)
    try:
        user_id = db.create_user(name, token, is_admin)
    except Exception as e:
        sys.exit(f"Could not create user '{name}' (already exists?): {e}")
    print(f"User '{name}' created (id {user_id}{', admin' if is_admin else ''}).")
    print("Their API token (paste into client/config.yaml or the web login):")
    print(f"\n  {token}\n")


if __name__ == "__main__":
    main()

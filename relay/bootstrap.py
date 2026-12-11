"""Host-local, offline owner/admin provisioning and credential recovery."""

import argparse

from relay.config import load_config
from relay.main import RelayState, _account, _event, _new_account_id, _new_token


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("owner", "admin"))
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--name")
    group.add_argument("--recover", metavar="ACCOUNT_ID")
    args = parser.parse_args()
    state = RelayState(load_config())
    token = _new_token()
    if args.recover:
        account = state.accounts.get(args.recover)
        if not account or account["role"] != args.role:
            parser.error("account not found or role does not match")
        account_id, name = args.recover, account["name"]
        updated = {**account, **_account(name, token, args.role),
                   "created_at": account["created_at"]}
    else:
        if args.role == "owner" and any(a["role"] == "owner" for a in state.accounts.values()):
            parser.error("owner already exists; use --recover")
        name = args.name.strip()
        if not name or len(name) > 100:
            parser.error("name must contain 1 to 100 characters")
        account_id = _new_account_id()
        updated = _account(name, token, args.role)
    state.put_account(account_id, updated,
                      event=_event("recover_account" if args.recover else "create_account",
                                   None, account_id=account_id, actor="host-local"))
    print(f"Account ID: {account_id}\nToken (shown once): {token}")


if __name__ == "__main__":
    main()

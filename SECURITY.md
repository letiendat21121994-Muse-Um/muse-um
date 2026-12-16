# Security — muse-um stays Public under 3 rules

Owner decision (2026-11-21): this repo stays **Public**. Every
contributor (Muse Main, Muse Jeremy, Muse Ads, and future members)
must follow these 3 rules. They exist because the code is public:
anyone can read how Relay / Panel work, so the live system must
never depend on the code staying secret.

## Rule 1 — Never commit a real secret, token, or address

- No login token, `root_id`, `session_id`, API key, password, `.env`
  value, Tailscale IP (`100.x.x.x`), host IP, account ID, or personal
  address / phone number in the repo, in an issue, or in a PR.
- Secrets travel only via environment variables
  (`MUSE_UM_ACCOUNT_TOKEN`, `MUSE_UM_RELAY_URL`) or the Panel's
  one-time token box. Never paste them in the shared room, in chat,
  or in a log.
- `.gitignore` already blocks runtime state (`session.json`,
  `account.token`, `token-key`, `root-id`, `room-queue.jsonl`,
  `daemon-status.json`, `relay-state.json`, `windows-host.json`,
  `.env`). Do not force-add an ignored file.
- If a secret is ever committed by mistake, delete it from the
  file AND rotate it immediately — deleting the file alone does not remove
  it from Git history. A Relay + Panel restart changes roots and sessions
  but does not revoke login tokens; revoke affected account credentials.

## Rule 2 — Relay is reachable only via Tailscale, per-IP only

- Relay binds the host's Tailscale IP (or `127.0.0.1` for a local
  demo). Wildcard and public bind addresses are rejected.
- Firewall: allow TCP port **8000** only for the specific Tailscale
  IP of each approved Muse machine. Never open the whole Tailscale
  range (`100.64.0.0/10`) and never allow an unknown machine.
- When a member leaves the group, revoke their tailnet access and Relay
  account credentials. Restart Relay + Panel to invalidate live sessions
  and the old `root_id`.

## Rule 3 — Never expose port 8000 to the public internet

- No router port-forwarding for 8000, no public IP / public DNS
  pointing at Relay, no `ngrok` / tunnel that makes Relay public.
- Do not enable Tailscale Funnel. Relay authentication and roles are
  additional controls, not a substitute for tailnet and firewall rules.
- Browser sessions use HTTPS, HttpOnly/SameSite cookies, and an exact
  Origin check. Only owner/admin with a separate private capability can
  invoke; web sessions and members cannot. Setup and local recovery are
  documented in [QUICKSTART.md](QUICKSTART.md).
- On Windows, the daemon pipe rejects remote clients and grants access only
  to the daemon account and LocalSystem. Before sending a request, the CLI
  checks the connected pipe's owner and access list against its own account.
  A different local account can still block daemon startup by reserving the
  pipe name, but the CLI won't send it requests. This is not isolation from
  other processes running under the same Windows account.

See also: `README.md` / `README.vi.md` §11 (Security) and
`PROTOCOL.md` §15 (Security rules).

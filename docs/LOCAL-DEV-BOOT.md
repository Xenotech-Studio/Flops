# Local (off-server) boot of server.py

`server.py` and `backend/` historically hardcoded on-server paths
(`/home/ubuntu/...`) that don't exist on dev machines. Three env vars now
provide off-server fallbacks; **unset in production ⇒ behavior unchanged**.

| Env var | Prod default (unset) | Purpose |
|---|---|---|
| `FLOPS_SQLITE_PATH` | `/home/ubuntu/database/flops.sqlite` | SQLite DB file (`backend/database/_sqlite.py`) |
| `FLOPS_DAD2026_KEY_DIR` | `/home/ubuntu/dad2026/private` | dad2026 RSA keypair dir (`server.py`) |
| `TRANSPORT_PRIVATE_KEY_PATH` | `/home/ubuntu/secrets/transport.priv` | wire-transport RSA priv (`flops_agent.crypto.transport`) |

## One-time local setup
1. `python3 -m pip install --user PyJWT` (plus the rest of the backend deps).
2. Generate local keypairs + a sqlite dir under `.local/` (gitignored) and
   write `.local/dev-env.sh` exporting the three vars above to those paths.
3. `source .local/dev-env.sh` before `python -c "import server"` or uvicorn.

`.local/` is gitignored; nothing here is committed or affects production.

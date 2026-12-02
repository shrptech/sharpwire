# sharpwire

sharpwire gets config from NetBox to the network: the MikroTik cores and leafs first, then Proxmox VE (and, later, VyOS). It renders declarative config, detects drift, and applies human-approved plans with a rollback armed on the device.

- Design: [`docs/README.md`](docs/README.md)
- Working in this repo: [`AGENTS.md`](AGENTS.md)

## Quick start

```sh
docker compose up -d postgres
cp .env.example .env               # then fill in NetBox, RouterOS and Kanidm (docs/07)
uv sync
uv run alembic upgrade head
uv run pytest
uv run fastapi dev app/main.py     # the API and the UI on http://localhost:8000
uv run python -m app.jobs.worker   # the worker: reconciles every 5 minutes and runs applies
```

The UI needs a Kanidm OAuth2 client to log in ([docs/07](docs/07-security-and-observability.md#users)); the tests stand in for one. There's no container image or compose service for the controller yet.

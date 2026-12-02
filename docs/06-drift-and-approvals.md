# 6. Drift and approvals

Dec 1, 2026 · Draft

## Drift

Any non-empty plan means a target differs from NetBox. sharpwire never fixes that on its own: it raises an alert, and a person either approves the plan or updates NetBox to match the device.

Plans are built two ways:
- **every 5 minutes**, for every managed target;
- **on NetBox changes**, through event rules calling sharpwire's webhook (`POST /hooks/netbox`, signed with a shared secret). A change queues one reconcile of the whole fabric 10 seconds out, which the changes that follow join: every plan reads the whole intent anyway.

**NetBox setup, by hand:** a webhook to `PUBLIC_URL/hooks/netbox`, method POST, with `NETBOX_WEBHOOK_SECRET` as its secret (NetBox signs the body with HMAC-SHA512 in `X-Hook-Signature`), and an event rule on create, update and delete of devices, interfaces, cables, VLANs, VLAN groups, prefixes, IP addresses, FHRP groups and their assignments, calling it. The body is capped at 1 MiB. Until the rule exists, the 5-minute reconcile is the only trigger. sharpwire only reads NetBox in v1, so its own changes can't trigger it.

Both are the same job (`app/jobs/reconcile.py`), run by the worker (`app/jobs/worker.py`), which is also the scheduler. It builds the intent once, syncs the targets, then reads and plans each managed target in turn. A target that can't be read, or whose plan fails for any reason, gets an alert and doesn't stop the others. Only one reconcile runs at a time (a session-level advisory lock), and it reads NetBox once it holds the lock, so with several workers the last run to finish has the newest intent. A managed target nothing has planned for three intervals is overdue, counted from when it last became managed and present, so a device that comes back isn't overdue at once.

## Approvals

A person approves every plan in the minimal web UI: plan list, diff, [warnings](02-intent-model.md#plan-warnings), then approve or reject, and apply. The UI's forms go through the same code as the API (`POST /api/plans/{id}/approve`, `/reject`, `/apply`); each is in the [audit log](07-security-and-observability.md#audit-log).

The UI (`app/api/ui.py`) is server-rendered, with no JavaScript and a Content-Security-Policy that allows none: targets with their current plan and last run, plans with their diff, warnings, guard violations and unmanaged rows, runs with their log and health before and after, alerts (acknowledged with **Seen**, which is audited), and the audit log. A refused action comes back to the page as a message chosen by its error code, never text from the URL. A rejected plan isn't raised again while the device and NetBox stay as they were. Anyone in the Kanidm group `sharpwire` can do all of it ([Security](07-security-and-observability.md#users)).

## sharpstack

In v1, sharpstack takes part only through NetBox ([sharpstack integration](09-sharpstack-integration.md)): an admin creates public VLANs in NetBox, a person approves the plans, and an admin links the applied VLAN in sharpstack. The sharpstack API, change classes and freezes come [later](later.md).

# 7. Security and observability

Dec 1, 2026 · Draft

## Users

The web UI logs in through Kanidm OIDC with PKCE, using a port of sharpstack's `app/services/oidc.py` (`app/services/oidc.py`, routes in `app/api/auth.py`). It handles ES256, Kanidm's default, and RS256, derives the algorithm from the key and never from the token, and pins the discovery endpoints on first use. In v1 there is a single role: members of the Kanidm group `sharpwire` (`OIDC_GROUP`), read from the groups claim (Kanidm's SPN, `sharpwire@<domain>`, or the bare name), can see everything and approve plans. Separate roles come [later](later.md#overrides-and-roles).

- **Kanidm client:** a confidential OAuth2 client with PKCE, redirect URI `PUBLIC_URL/auth/callback`, scopes `openid profile groups`. Settings: `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` (a secret file in production), `PUBLIC_URL`.
- **Login:** `/login` keeps the PKCE verifier and nonce in `login_states` across the redirect, used once and within 10 minutes. The callback checks state, PKCE, signature, issuer, audience, expiry and nonce, then the group; only a path on sharpwire is a valid place to return to.
- **Sessions** are server-side (`user_sessions`), `SESSION_HOURS` long (12). The cookie holds a random token, HttpOnly, SameSite=Lax and Secure behind HTTPS, and only its hash is stored. Every change also needs the session's CSRF token (`X-CSRF-Token`, or a form's `csrf_token`). Logins and logouts are in the audit log.
- Tests stand in for Kanidm (`tests/api/test_login.py`); the real client is registered at deploy.

## Credentials

Target credentials are injected at deploy time as secret files (systemd credentials or a mounted secret). They're never stored in Postgres or returned by the API, and rotating one means replacing the file and restarting the controller (`app/config.py`). Credentials in Postgres come [later](later.md#alerting-and-credentials).

## Target accounts

| Target | Account | Rights |
| --- | --- | --- |
| RouterOS | Local user in a dedicated group | `read`, `write`, `api`, `rest-api`, `test`. Verified on RouterOS 7.25.1 to cover all config, the armed rollback and the export; `test` is only for the health checks' pings from the device. No `policy`, `ssh`, `winbox`, `ftp` or `reboot` |

The sharpwire account on a target logs in only from the controller's address (the user's `address` on RouterOS). The services themselves are open to the operators' ranges in the [site standard](10-site-standard.md#services).

## Alerts

v1 stores alerts in an `alerts` table and shows them in the UI. The JSON API serves them too (`GET /api/alerts`, with targets, plans, runs and the audit log), read only, behind a bearer token (`API_TOKEN`, at least 16 characters, like the webhook's `NETBOX_WEBHOOK_SECRET`). The API serves no schema or docs pages without the token, so none at all. Each alert has:
- a severity, target, related plan or run, and message;
- a dedup key and topic, following sharpstack's outbox pattern, so a repeat updates the open alert;
- automatic resolution once the condition clears;
- an acknowledgement, recorded in the audit log.

| Event | Severity |
| --- | --- |
| Rollout failed, rollback fired, run interrupted | critical |
| Reconcile overdue for a target | critical |
| A target differs from NetBox | warning |
| A target can't be read or planned, or NetBox can't be read | warning |
| A check against live state fails | warning; two VRRP masters or none is critical |

**Known gap:** nothing pages anyone, and a dead controller raises nothing. That's acceptable while every change is made by a person in the UI. Alertmanager is the first thing to add when that stops being true ([later](later.md#alerting-and-credentials)).

## Audit log

The audit log mirrors sharpstack's `audit_logs`, without tenants: rows written at the API layer with the person's Kanidm name, IP (`X-Real-IP` from the proxy in front), user agent and session. It records every approval, rejection and apply request, with the plan as it was shown (diff, hash, warnings). What an apply did, with its log, the export taken before it, the rows it removed and health before and after, is in its run (`GET /api/runs`). Entries are never changed or deleted.

**Changes need a person.** The API token only reads. Approving, rejecting and applying (`POST /api/plans/{id}/approve`, `/reject`, `/apply`) need a person logged in through Kanidm, and are refused with `login_required` otherwise.

# 7. Security and observability

Dec 1, 2026 · Draft

## Users

The web UI logs in through Kanidm OIDC with PKCE, using a port of sharpstack's `app/services/oidc.py` (`app/services/oidc.py`, routes in `app/api/auth.py`). It handles ES256, Kanidm's default, and RS256, derives the algorithm from the key and never from the token, and pins the discovery endpoints on first use. In v1 there is a single role: members of the Kanidm group `sharpwire` (`OIDC_GROUP`), read from the groups claim (Kanidm's SPN, `sharpwire@<domain>`, or the bare name), can see everything and approve plans. Separate roles come [later](later.md#overrides-and-roles).

- **Kanidm client:** a confidential OAuth2 client (PKCE is on by default), with redirect URL `PUBLIC_URL/auth/callback` and a scope map giving the group `sharpwire` the scopes `openid profile groups`. With the `kanidm` CLI: `kanidm system oauth2 create sharpwire "sharpwire" <PUBLIC_URL>`, `kanidm system oauth2 add-redirect-url sharpwire <PUBLIC_URL>/auth/callback`, `kanidm system oauth2 update-scope-map sharpwire sharpwire openid profile groups`, then `kanidm system oauth2 show-basic-secret sharpwire` for the secret (check the commands against the Kanidm version in use). `OIDC_ISSUER` is `https://<kanidm>/oauth2/openid/<client>`.
- **Settings:** `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` (a secret file in production), `PUBLIC_URL`, `TRUSTED_PROXIES`. `PUBLIC_URL`, `OIDC_ISSUER` and `NETBOX_URL` must be https, or http on localhost for development; the app refuses anything else, since each carries a secret.
- **Login:** `/login` keeps the PKCE verifier and nonce in `login_states` across the redirect, used once and within 10 minutes, and sets a short-lived cookie whose hash is on that row: only the browser that started a login can finish it. At most 1000 logins are in flight, counting only those still within their 10 minutes, and one client (an IPv4 address or an IPv6 /64, by `X-Real-IP` from a trusted proxy) starts at most 20 in that time, so one address can't use them up and lock everyone out. The per-client count is kept in the controller's memory. The worker deletes stale logins. The callback checks state, the browser, PKCE, signature, issuer, audience, expiry, nonce and `sub`, then the group; only a path on sharpwire is a valid place to return to. A refused login is logged and audited. A login that fails shows a short page saying what to do; the reason is only in the log.
- **Sessions** are server-side (`user_sessions`), `SESSION_HOURS` long (12). The cookie holds a random token, HttpOnly, SameSite=Lax and Secure behind HTTPS, and only its hash is stored. A new login ends the session it replaces; the worker deletes expired ones. To end someone's sessions at once (they left the group, say): `DELETE FROM user_sessions WHERE name = '<name>'`. Every change also needs the session's CSRF token (`X-CSRF-Token`, or a form's `csrf_token`). A form posted after its session ran out goes to login and then back to the form's page. Logging out with no session left just clears the cookie. Logins and logouts are in the audit log.
- **Responses:** a Content-Security-Policy with no scripts and no framing, `Cache-Control: no-store` on everything but the stylesheet, and HSTS behind HTTPS, on every response including a 500. The proxy in front must set `X-Real-IP`; it's believed only from `TRUSTED_PROXIES`.
- Tests stand in for Kanidm (`tests/api/test_login.py`); the real client is registered at deploy.

## Credentials

Target credentials are injected at deploy time as secret files (systemd credentials or a mounted secret). They're never stored in Postgres or returned by the API, and rotating one means replacing the file and restarting the controller (`app/config.py`). With a secrets directory set, `.env` isn't read: it would outrank the files. Every secret is a `SecretStr` in the settings, so it doesn't show when settings are logged or printed, and an empty one is refused at start. Credentials in Postgres come [later](later.md#alerting-and-credentials).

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
| Rollout failed, rollback fired, run interrupted (topic `target:<name>:apply`, withdrawn when the run is settled or a later run is kept) | critical |
| An apply refused, before or after its run started (topic `target:<name>:apply-refused`, one per target, withdrawn when a later apply to it starts or it reads in sync) | warning |
| Reconcile overdue for a target | critical |
| A target differs from NetBox | warning |
| A target can't be read or planned, or NetBox can't be read | warning |
| A check against live state fails (withdrawn when it passes, or when it needs a device that's no longer managed) | warning; two VRRP masters or none is critical |

**Known gap:** nothing pages anyone, and a dead controller raises nothing. That's acceptable while every change is made by a person in the UI. Alertmanager is the first thing to add when that stops being true ([later](later.md#alerting-and-credentials)).

## Audit log

The audit log mirrors sharpstack's `audit_logs`, without tenants: rows written at the API layer with the person's Kanidm name and subject (`actor_subject`, stable when a name changes), IP (`X-Real-IP` from a trusted proxy), user agent and session. It records every login, refused login and logout, approval, rejection, apply request, alert acknowledgement and settled run, with the plan as it was shown (diff, hash, warnings). What an apply did, with its log, the export taken before it, the rows it removed and health before and after, is in its run (`GET /api/runs`). Entries are never changed or deleted.

**Changes need a person.** The API token only reads. Approving, rejecting and applying (`POST /api/plans/{id}/approve`, `/reject`, `/apply`) need a person logged in through Kanidm, and are refused with `login_required` otherwise.

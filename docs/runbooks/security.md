# Security: login protection and the admin IP lock (N69)

Nobody is ever blocked for good. Public wifi and mobile networks share one IP between many people, so a permanent ban would punish innocent users.

## Failed logins → a wait (not a block)
- Every failed sign-in (admin, page owner, API docs) and every missing or rejected Turnstile check counts against **the visitor's IP + the account they tried**.
- **N failures within 15 minutes** (default 5, editable 3–20 in Admin → System Monitor → Security) start a wait for that IP on that account: **15 minutes, then 1 hour, then 24 hours** for repeats. The steps reset after 24 hours without a new wait. The answer is HTTP 429 with `Retry-After` and "Try again in N minutes."
- **4 × N failures from one IP across different accounts** start an IP-wide login wait.
- A successful login clears that IP + account count.
- **10 failures on one account from any IPs within an hour** lock that account for 30 minutes (attacks spread over many IPs).
- Everything else on the site keeps working during a wait; only sign-in is refused.

## Admin IP list and lock
- Admin → System Monitor → Security → **Admin IP list**. Add an IP permanently, or for 1 / 4 / 24 hours (e.g. a guest network). Expired entries stop working by themselves and are deleted nightly.
- Switch the **Admin IP lock** ON and the admin area answers only listed IPs: `/api/admin/*`, `/api/auth/admin/*`, the API docs (`/docs`, `/redoc`, `/openapi.json`) and every admin page of the website (`/auth/admin-secure-panel`, `/admin/*`, which show "not available from this network").
- **Never affected:** the public site, page-owner login, `/api/ops` token callers, `/webhook`, `/api/meta/*`, `/health`.
- Safety: the lock can only be switched ON from an IP that is already on the list, and your own IP cannot be removed while the lock is ON.
- Listed IPs are never made to wait, never account-locked and skip Turnstile.
- Start with the lock OFF: add your home IP, check it shows "you", then switch the lock ON.

## Locked yourself out? (run on the server)
```bash
cd ~/apps/nuronixis-backend
docker compose exec backend python -m app.modules.security.cli list
docker compose exec backend python -m app.modules.security.cli lock off
docker compose exec backend python -m app.modules.security.cli allow 1.2.3.4 "home pc"
docker compose exec backend python -m app.modules.security.cli allow 1.2.3.4 "guest" 4    # 4 hours
docker compose exec backend python -m app.modules.security.cli disallow 1.2.3.4
docker compose exec backend python -m app.modules.security.cli lock on
```
Home internet IPs can change. If yours does, SSH in and run `lock off`, then add the new IP.

## Cloudflare Turnstile
`TURNSTILE_SECRET_KEY` in `backend/.env` (empty = check off, local dev) and `TURNSTILE_SITE_KEY` for the frontend build. If Cloudflare can't be reached the login answers 503 and the attempt is not counted.

## nginx and Cloudflare
`CF-Connecting-IP` is trusted only from Cloudflare's ranges (`set_real_ip_from`, see https://www.cloudflare.com/ips/). Per-IP limits: login 10/min (burst 5), API 20/s (burst 60), site 30/s (burst 100); Meta's webhook is never limited. Firewall the server so ports 80/443 accept only Cloudflare.

Flood and bot protection beyond that belongs at Cloudflare: turn on **Bot Fight Mode**, add one **rate-limiting rule** on the login paths, and use **Under Attack** mode during an attack.

## Security log
Failures, waits, IP-list changes and lock changes are logged (Security tab), kept 30 days.

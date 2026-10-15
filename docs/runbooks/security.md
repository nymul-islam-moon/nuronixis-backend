# Security: brute-force protection (N68)

## Rules
- **5 failed sign-ins from one IP = permanent block** (admin login, page-owner login, API docs login, and any missing/rejected Turnstile check). Blocked until an admin unblocks it. The number is editable in Admin → System Monitor → Security (3–20).
- A successful login resets that IP's count.
- **10 failures on one account from any IPs within an hour** lock that account for 30 minutes.
- **Allowlisted IPs** are never blocked, never account-locked and skip Turnstile.
- A blocked IP gets `403` on every request. `/webhook`, `/api/meta/*` and `/health` are never blocked.
- Everything is in the security log (Security tab), kept 30 days.

## Cloudflare Turnstile
`TURNSTILE_SECRET_KEY` in `backend/.env` (empty = check off, local dev) and `VITE_TURNSTILE_SITE_KEY` for the frontend build. If Cloudflare can't be reached the login answers 503 and the attempt is not counted.

## Locked yourself out? (run on the server)
```bash
cd ~/apps/nuronixis-backend
docker compose exec backend python -m app.modules.security.cli list
docker compose exec backend python -m app.modules.security.cli unblock 1.2.3.4
docker compose exec backend python -m app.modules.security.cli allow 1.2.3.4 "office"
```

## nginx
`CF-Connecting-IP` is trusted only from Cloudflare's ranges (`set_real_ip_from`, see https://www.cloudflare.com/ips/). Per-IP limits: login 10/min (burst 5), API 20/s (burst 60), site 30/s (burst 100); Meta's webhook is never limited. Firewall the server so ports 80/443 accept only Cloudflare.

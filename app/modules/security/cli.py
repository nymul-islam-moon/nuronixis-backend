"""N69 — emergency commands, run on the server:

    docker compose exec backend python -m app.modules.security.cli list
    docker compose exec backend python -m app.modules.security.cli allow 1.2.3.4 "home pc"
    docker compose exec backend python -m app.modules.security.cli allow 1.2.3.4 "guest" 4     (4 hours)
    docker compose exec backend python -m app.modules.security.cli disallow 1.2.3.4
    docker compose exec backend python -m app.modules.security.cli lock off     (locked yourself out? turn the lock off)
    docker compose exec backend python -m app.modules.security.cli lock on
"""
import sys

from app.core.database import SessionLocal
from app.modules.security.services import security_service


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("list", "allow", "disallow", "lock"):
        print(__doc__)
        return 2
    db = SessionLocal()
    try:
        cmd = argv[0]
        if cmd == "list":
            print("admin IP lock:", "ON" if security_service.admin_lock_on(db) else "off")
            for r in security_service.list_allowed(db):
                print(f"{r['ip']:40s} {'until ' + r['expires_at'] if r['expires_at'] else 'permanent':36s} {r['note'] or ''}")
            return 0
        if cmd == "lock":
            if len(argv) < 2 or argv[1] not in ("on", "off"):
                print("Say 'on' or 'off'.")
                return 2
            security_service.set_admin_lock(db, argv[1] == "on", "server", by="server command", check=False)
            security_service.rebuild_cache(db)
            print("admin IP lock is now", argv[1].upper())
            return 0
        if len(argv) < 2:
            print("Give an IP address.")
            return 2
        ip = argv[1]
        if cmd == "allow":
            hours = int(argv[3]) if len(argv) > 3 else None
            security_service.allow_ip(db, ip, note=argv[2] if len(argv) > 2 else None, hours=hours, by="server command")
            print("added to the admin IP list" + (f" for {hours} h" if hours else " (permanent)"))
        else:
            print("removed" if security_service.disallow_ip(db, ip, by="server command") else "was not on the list")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

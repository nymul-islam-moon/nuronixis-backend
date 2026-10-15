"""N68 — emergency commands, run on the server:

    docker compose exec backend python -m app.modules.security.cli list
    docker compose exec backend python -m app.modules.security.cli unblock 1.2.3.4
    docker compose exec backend python -m app.modules.security.cli allow 1.2.3.4 "office"
"""
import sys

from app.core.database import SessionLocal
from app.modules.security.services import security_service


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("list", "unblock", "allow", "disallow"):
        print(__doc__)
        return 2
    db = SessionLocal()
    try:
        cmd = argv[0]
        if cmd == "list":
            for r in security_service.list_blocked(db):
                print(f"{r['ip']:40s} {r['blocked_at']}  {r['reason']}")
            print(f"{len(security_service.list_blocked(db))} blocked; allowlisted: "
                  + ", ".join(a["ip"] for a in security_service.list_allowed(db)) or "-")
            return 0
        if len(argv) < 2:
            print("Give an IP address.")
            return 2
        ip = argv[1]
        if cmd == "unblock":
            print("unblocked" if security_service.unblock_ip(db, ip, by="server command") else "was not blocked")
        elif cmd == "allow":
            security_service.allow_ip(db, ip, note=argv[2] if len(argv) > 2 else None, by="server command")
            print("allowlisted (and unblocked)")
        else:
            print("removed" if security_service.disallow_ip(db, ip, by="server command") else "was not allowlisted")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

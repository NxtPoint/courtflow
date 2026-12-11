# scripts/fix_squad_pack_draws.py — PAY A SQUAD-MATE'S UNPAID LESSON CHARGE FROM THE FAMILY'S PACK.
#
# WHY: until 2026-12-11 only the FIRST player on a semi-private lesson drew a pack; every other
# player (a parent's second child, say) was raised an owed pay-at-court charge, even with pack
# sessions left. The code is fixed (diary.bookings._bill_squad_head). This puts right the charges
# raised before the fix that are STILL UNPAID: each one is voided and that player's session is drawn
# from the payer's pack instead, exactly as a booking made today would be.
#
# Owner's rule (2026-12-11): ONE PACK SESSION COVERS ONE PLAYER — two children on one lesson use two.
#
# What it touches, per charge: the owed order -> void (its coach-arrears line is written off with it,
# billing.statement.void_order), then a new R0 'token' order for the same player, drawing the pack
# keyed on that player's booking_party id (so a later cancel gives the session back). Oldest first;
# when the pack runs dry the rest are left as they are and listed.
#
# What it does NOT touch: charges already PAID (the family paid the per-head price and the pack still
# holds those sessions for later lessons), and anything not on a lesson whose first player was
# already paid from a pack. Sends no email.
#
# RUN IT (docs/specs/DATA-ACCESS.md): Render -> courtflow-api -> Shell:
#     python -m scripts.fix_squad_pack_draws --names "First Surname"            # preview, rolls back
#     python -m scripts.fix_squad_pack_draws --names "First Surname" --commit   # do it
#     python -m scripts.fix_squad_pack_draws --all                              # everyone, preview
#
# Names are passed at run time so no customer data lives in the repo.

import argparse
import io
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

REASON = "Squad-mate paid from the family pack (repair 2026-12-11)"


def _load_env():
    envf = os.path.join(REPO, ".env.local")
    if os.path.isfile(envf) and not os.getenv("DATABASE_URL"):
        for line in io.open(envf, encoding="utf-8"):
            line = line.strip()
            if line.startswith("DATABASE_URL=") and not line.startswith("#"):
                os.environ["DATABASE_URL"] = line.split("=", 1)[1].strip().strip('"').strip("'")
    if not os.getenv("DATABASE_URL"):
        print("DATABASE_URL is not set. On Render it already is; locally use .env.local.")
        sys.exit(2)


def _r(minor):
    return "R%.2f" % (int(minor or 0) / 100.0)


def _a(v):
    return (str(v) if v is not None else "-").encode("ascii", "replace").decode("ascii")


FIND_SQL = (
    "SELECT u.id, m.club_id, NULLIF(TRIM(CONCAT_WS(' ', u.first_name, u.surname)), '') AS name "
    "FROM iam.user u JOIN iam.membership m ON m.user_id = u.id "
    "WHERE LOWER(TRIM(CONCAT_WS(' ', u.first_name, u.surname))) LIKE :q ORDER BY name")

# The payer's UNPAID owed charges on a lesson whose first player was paid from a pack (a token
# order on the same booking) — the exact shape the old code produced for a second head.
CANDIDATES_SQL = (
    "SELECT DISTINCT o.id AS order_id, o.amount_minor, o.settlement_mode, o.created_at, "
    "       b.id AS booking_id, b.starts_at, b.ends_at, b.resource_id, b.coach_user_id, "
    "       b.product_id, b.status AS booking_status "
    "FROM billing.\"order\" o "
    "JOIN billing.order_line ol ON ol.order_id = o.id "
    "JOIN diary.booking b ON b.id = ol.booking_id "
    "WHERE o.club_id = :c AND o.user_id = :u AND o.status = 'open' "
    "  AND o.settlement_mode <> 'token' AND o.amount_minor > 0 "
    "  AND b.booking_type = 'lesson' AND b.status <> 'cancelled' "
    "  AND EXISTS (SELECT 1 FROM billing.order_line ol2 "
    "              JOIN billing.\"order\" o2 ON o2.id = ol2.order_id "
    "              WHERE ol2.booking_id = b.id AND o2.id <> o.id "
    "                AND o2.settlement_mode = 'token' AND o2.status <> 'void') "
    "ORDER BY b.starts_at")

# --all: every payer holding at least one such charge, club-wide (same shape as CANDIDATES_SQL).
ALL_PAYERS_SQL = (
    "SELECT DISTINCT u.id, o.club_id, "
    "       NULLIF(TRIM(CONCAT_WS(' ', u.first_name, u.surname)), '') AS name "
    "FROM billing.\"order\" o "
    "JOIN iam.user u ON u.id = o.user_id "
    "JOIN billing.order_line ol ON ol.order_id = o.id "
    "JOIN diary.booking b ON b.id = ol.booking_id "
    "WHERE o.status = 'open' AND o.settlement_mode <> 'token' AND o.amount_minor > 0 "
    "  AND b.booking_type = 'lesson' AND b.status <> 'cancelled' "
    "  AND EXISTS (SELECT 1 FROM billing.order_line ol2 "
    "              JOIN billing.\"order\" o2 ON o2.id = ol2.order_id "
    "              WHERE ol2.booking_id = b.id AND o2.id <> o.id "
    "                AND o2.settlement_mode = 'token' AND o2.status <> 'void') "
    "ORDER BY name")

# The squad-mate this charge is for: a partner seat on the booking with no pack draw of its own.
PARTY_SQL = (
    "SELECT bp.id, bp.user_id, NULLIF(TRIM(CONCAT_WS(' ', u.first_name, u.surname)), '') AS name "
    "FROM diary.booking_party bp LEFT JOIN iam.user u ON u.id = bp.user_id "
    "WHERE bp.booking_id = :b AND bp.club_id = :c AND bp.party_role = 'partner' "
    "  AND NOT EXISTS (SELECT 1 FROM billing.token_ledger tl "
    "                  WHERE tl.booking_id = bp.id AND tl.kind = 'draw') "
    "ORDER BY bp.created_at LIMIT 1")


def repair(s, name, people=None):
    from sqlalchemy import text
    from billing import bundles
    from billing.statement import void_order
    from diary.bookings import _create_order_guarded

    if people is None:
        people = s.execute(text(FIND_SQL), {"q": "%" + name.strip().lower() + "%"}).mappings().all()
    print("=" * 78)
    print("PAYER: %s  (%d match%s)" % (_a(name), len(people), "" if len(people) == 1 else "es"))
    fixed = 0
    for u in people:
        rows = s.execute(text(CANDIDATES_SQL), {"c": u["club_id"], "u": u["id"]}).mappings().all()
        print("-" * 78)
        print("%s  id=%s   %d unpaid squad-mate charge(s)" % (_a(u["name"]), str(u["id"])[:8], len(rows)))
        for r in rows:
            when = r["starts_at"].strftime("%Y-%m-%d %H:%M")
            party = s.execute(text(PARTY_SQL), {"b": r["booking_id"], "c": u["club_id"]}).mappings().first()
            if not party:
                print("    %s  order %s %s  SKIP - no unpaid squad-mate seat found on this lesson"
                      % (when, str(r["order_id"])[:8], _r(r["amount_minor"])))
                continue
            minutes = int((r["ends_at"] - r["starts_at"]).total_seconds() // 60)
            wallet = bundles.match_wallet(
                s, club_id=u["club_id"], user_id=u["id"], service_kind="lesson",
                duration_minutes=minutes, coach_user_id=r["coach_user_id"], product_id=r["product_id"])
            if wallet is None and party["user_id"]:
                wallet = bundles.match_wallet(
                    s, club_id=u["club_id"], user_id=party["user_id"], service_kind="lesson",
                    duration_minutes=minutes, coach_user_id=r["coach_user_id"],
                    product_id=r["product_id"])
            if wallet is None:
                print("    %s  order %s %s  %s  LEFT AS IS - no pack session left"
                      % (when, str(r["order_id"])[:8], _r(r["amount_minor"]), _a(party["name"])))
                continue
            before = int(wallet["minutes_remaining"])
            v = void_order(s, club_id=u["club_id"], order_id=r["order_id"], reason=REASON)
            if not v.get("ok"):
                print("    %s  order %s  SKIP - could not void (%s)" % (when, str(r["order_id"])[:8], v))
                continue
            eo = _create_order_guarded(
                s, club_id=u["club_id"], user_id=u["id"], booking_id=r["booking_id"],
                booking_type="lesson", settlement_mode="token",
                parties=[{"user_id": party["user_id"], "party_role": "partner"}],
                resource_id=r["resource_id"], starts_at=r["starts_at"], ends_at=r["ends_at"],
                duration_minutes=minutes, coach_user_id=r["coach_user_id"], product_id=r["product_id"],
                token_wallet=wallet, token_ref=str(party["id"]))
            drawn = s.execute(text("SELECT -delta FROM billing.token_ledger WHERE booking_id = :p "
                                   "AND kind = 'draw'"), {"p": str(party["id"])}).scalar()
            if not eo.get("order_id") or not drawn:
                # Never leave a voided charge with nothing in its place.
                raise RuntimeError("pack draw failed for order %s - nothing saved" % r["order_id"])
            fixed += 1
            print("    %s  %-20s order %s %s -> void; pack %s drew %s min (%s -> %s left), new order %s"
                  % (when, _a(party["name"])[:20], str(r["order_id"])[:8], _r(r["amount_minor"]),
                     str(wallet["id"])[:8], drawn, before, before - int(drawn), eo["order_id"][:8]))
    return fixed


def main():
    ap = argparse.ArgumentParser(description="Pay unpaid squad-mate lesson charges from the family pack (dry-run default).")
    ap.add_argument("--names", nargs="+", help="the PAYER (parent / account holder)")
    ap.add_argument("--all", action="store_true", help="every payer in the club with such a charge")
    ap.add_argument("--commit", action="store_true", help="write the changes (default: preview + roll back)")
    a = ap.parse_args()
    _load_env()
    # A repair is not a sale: silence the "pack running low" marketing nudge a draw can fire
    # (and emit() sends on daemon threads that a script's exit would kill half-way anyway).
    try:
        import marketing_crm.tracking as _t
        _t.emit = lambda *a, **k: False
    except Exception:
        pass
    from db import session_scope
    print("\nSquad-mate charges -> pack      (%s)" % ("COMMIT" if a.commit else "DRY RUN - nothing is saved"))
    total = 0
    if not a.names and not a.all:
        ap.error("give --names or --all")
    with session_scope() as s:
        if a.all:
            from sqlalchemy import text
            payers = s.execute(text(ALL_PAYERS_SQL)).mappings().all()
            print("%d payer(s) with an unpaid squad-mate charge on a pack-paid lesson." % len(payers))
            for p in payers:
                total += repair(s, p["name"] or str(p["id"])[:8], people=[p])
        for n in (a.names or []):
            total += repair(s, n)
        if not a.commit:
            s.rollback()
    print("=" * 78)
    print("%d charge(s) moved onto a pack. %s" % (
        total, "SAVED." if a.commit else "DRY RUN - everything above was rolled back. Re-run with --commit."))


if __name__ == "__main__":
    main()

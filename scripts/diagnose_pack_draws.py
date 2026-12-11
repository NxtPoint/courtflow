# scripts/diagnose_pack_draws.py — WAS A CLIENT CHARGED FOR A LESSON THEIR PACK SHOULD HAVE PAID?
#
# WHY: 2026-12-11 a coach reported two clients holding semi-private packs being billed for their
# lessons. Every player after the first on a semi-private lesson (and every player added later) was
# hard-coded to an owed desk charge, never checking their own pack. This lists, per named client:
# their packs (and what is left), then every lesson they were on, with the charge on THEIR head and
# whether a pack paid it — and flags each charge a matching pack could have covered.
#
# READ-ONLY. Every statement is a SELECT. Nothing to commit.
#
# RUN IT (docs/specs/DATA-ACCESS.md): Render -> courtflow-api -> Shell:
#     python -m scripts.diagnose_pack_draws --names "First Surname" "First Surname"
#     python -m scripts.diagnose_pack_draws --names "First Surname" --days 120
#
# Names are passed at run time so no customer data lives in the repo.

import argparse
import io
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)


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
    """ASCII-only output (DATA-ACCESS.md): a Windows console garbles anything else."""
    return (str(v) if v is not None else "-").encode("ascii", "replace").decode("ascii")


FIND_SQL = (
    "SELECT u.id, m.club_id, NULLIF(TRIM(CONCAT_WS(' ', u.first_name, u.surname)), '') AS name, "
    "       u.email, d.guardian_user_id "
    "FROM iam.user u "
    "JOIN iam.membership m ON m.user_id = u.id "
    "LEFT JOIN LATERAL (SELECT guardian_user_id FROM iam.dependent dd "
    "                   WHERE dd.dependent_user_id = u.id AND dd.is_active = true "
    "                   ORDER BY dd.created_at LIMIT 1) d ON true "
    "WHERE LOWER(TRIM(CONCAT_WS(' ', u.first_name, u.surname))) LIKE :q "
    "ORDER BY name, m.club_id")

WALLETS_SQL = (
    "SELECT w.id, w.user_id, w.service_kind, w.status, w.product_id, w.coach_user_id, "
    "       w.minutes_total, w.minutes_remaining, w.base_minutes, w.expires_at, w.created_at, "
    "       p.name AS product_name, bp.label AS plan_label, bp.price_minor AS plan_price, "
    "       bp.sessions_count AS plan_sessions "
    "FROM billing.token_wallet w "
    "LEFT JOIN billing.product p ON p.id = w.product_id "
    "LEFT JOIN billing.bundle_plan bp ON bp.id = w.bundle_plan_id "
    "WHERE w.club_id = :c AND w.user_id = ANY(CAST(:uids AS uuid[])) "
    "ORDER BY w.created_at")

# Every lesson this player was on, as primary player/booker or as a squad partner, with THEIR head's
# order (the order line that names the booking and is owned by the player or their payer).
LESSONS_SQL = (
    "SELECT DISTINCT ON (b.id, o.id) b.id AS booking_id, b.starts_at, b.status AS booking_status, "
    "       b.product_id AS booked_product, b.coach_user_id, p.name AS service, "
    "       o.id AS order_id, o.user_id AS order_owner, o.status AS order_status, "
    "       o.settlement_mode, o.amount_minor, "
    "       EXISTS (SELECT 1 FROM billing.token_ledger tl WHERE tl.kind = 'draw' "
    "               AND (tl.booking_id = b.id OR tl.booking_id IN "
    "                    (SELECT bp2.id FROM diary.booking_party bp2 WHERE bp2.booking_id = b.id "
    "                       AND bp2.user_id = ANY(CAST(:uids AS uuid[]))))"
    "               AND tl.wallet_id IN (SELECT id FROM billing.token_wallet "
    "                                    WHERE user_id = ANY(CAST(:uids AS uuid[])))) AS pack_drawn "
    "FROM diary.booking b "
    "LEFT JOIN billing.product p ON p.id = b.product_id "
    "JOIN billing.order_line ol ON ol.booking_id = b.id "
    "JOIN billing.\"order\" o ON o.id = ol.order_id "
    "WHERE b.club_id = :c AND b.booking_type = 'lesson' "
    "  AND b.starts_at >= now() - make_interval(days => :days) "
    "  AND o.user_id = ANY(CAST(:uids AS uuid[])) "
    "  AND (b.booked_by_user_id = ANY(CAST(:uids AS uuid[])) OR EXISTS ("
    "       SELECT 1 FROM diary.booking_party bp WHERE bp.booking_id = b.id "
    "         AND bp.user_id = ANY(CAST(:uids AS uuid[])))) "
    "ORDER BY b.id, o.id, b.starts_at")


PLAYERS_SQL = (
    "SELECT x.role, NULLIF(TRIM(CONCAT_WS(' ', u.first_name, u.surname)), '') AS name, "
    "       NULLIF(TRIM(CONCAT_WS(' ', g.first_name, g.surname)), '') AS guardian "
    "FROM (SELECT b.booked_by_user_id AS uid, 'booked for' AS role, 0 AS o FROM diary.booking b "
    "      WHERE b.id = :b "
    "      UNION ALL SELECT bp.user_id, bp.party_role, 1 FROM diary.booking_party bp "
    "      WHERE bp.booking_id = :b AND bp.user_id IS NOT NULL) x "
    "JOIN iam.user u ON u.id = x.uid "
    "LEFT JOIN LATERAL (SELECT guardian_user_id FROM iam.dependent dd "
    "                   WHERE dd.dependent_user_id = u.id AND dd.is_active = true "
    "                   ORDER BY dd.created_at LIMIT 1) d ON true "
    "LEFT JOIN iam.user g ON g.id = d.guardian_user_id "
    "ORDER BY x.o")


def _wallet_covers(w, lesson):
    """Mirrors billing.bundles.match_wallet's rules (bar balance/expiry timing)."""
    if w["service_kind"] != "lesson":
        return False
    if w["coach_user_id"] and lesson["coach_user_id"] and str(w["coach_user_id"]) != str(lesson["coach_user_id"]):
        return False
    if w["product_id"] and lesson["booked_product"] and str(w["product_id"]) != str(lesson["booked_product"]):
        return False
    return True


def report(s, name, days):
    from sqlalchemy import text
    people = s.execute(text(FIND_SQL), {"q": "%" + name.strip().lower() + "%"}).mappings().all()
    print("=" * 78)
    print("CLIENT: %s  (%d match%s)" % (_a(name), len(people), "" if len(people) == 1 else "es"))
    for u in people:
        uids = [str(u["id"])] + ([str(u["guardian_user_id"])] if u["guardian_user_id"] else [])
        print("-" * 78)
        print("%s <%s>  id=%s%s" % (_a(u["name"]), _a(u["email"]), str(u["id"])[:8],
                                   ("  [child; bills to guardian %s]" % str(u["guardian_user_id"])[:8])
                                   if u["guardian_user_id"] else ""))
        ws = s.execute(text(WALLETS_SQL), {"c": u["club_id"], "uids": uids}).mappings().all()
        print("  PACKS:")
        if not ws:
            print("    (none)")
        for w in ws:
            print("    %s  %-8s %-9s %s (%s for %s)  left %s of %s min  expires %s  service=%s coach=%s" % (
                str(w["id"])[:8], _a(w["service_kind"]), _a(w["status"]), _a(w["plan_label"]),
                _r(w["plan_price"]), _a(w["plan_sessions"]),
                w["minutes_remaining"], w["minutes_total"], _a(w["expires_at"]),
                _a(w["product_name"] or "(any)"), str(w["coach_user_id"] or "any")[:8]))
        rows = s.execute(text(LESSONS_SQL), {"c": u["club_id"], "uids": uids, "days": days}).mappings().all()
        print("  LESSONS (last %d days) - the charge on THIS client's head:" % days)
        flagged = 0
        seen = set()
        for l in sorted(rows, key=lambda x: (x["starts_at"], x["settlement_mode"] != "token")):
            if l["booking_id"] not in seen:
                seen.add(l["booking_id"])
                ps = s.execute(text(PLAYERS_SQL), {"b": l["booking_id"]}).mappings().all()
                print("    -- lesson %s  players: %s" % (str(l["booking_id"])[:8], "; ".join(
                    "%s (%s%s)" % (_a(x["name"]), _a(x["role"]),
                                   (", child of " + _a(x["guardian"])) if x["guardian"] else "")
                    for x in ps)))
            covered_by = [w for w in ws if _wallet_covers(w, l)]
            charged = int(l["amount_minor"] or 0) > 0 and l["order_status"] not in ("void",)
            flag = ""
            if (charged and covered_by and l["settlement_mode"] != "token"
                    and l["booking_status"] != "cancelled"):
                flag = ("  <-- 2nd player CHARGED; the pack paid only one head" if l["pack_drawn"]
                        else "  <-- CHARGED, though a pack matches today (check it existed then)")
                flagged += 1
            print("    %s  %-22s %-9s order %s %-12s %-15s %s%s%s" % (
                l["starts_at"].strftime("%Y-%m-%d %H:%M"), _a(l["service"])[:22],
                _a(l["booking_status"]), str(l["order_id"])[:8], _a(l["order_status"]),
                _a(l["settlement_mode"]), _r(l["amount_minor"]),
                "  [paid by pack]" if l["settlement_mode"] == "token" else "", flag))
        print("  => %d lesson charge(s) a matching pack could have paid." % flagged)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--names", nargs="+", required=True)
    ap.add_argument("--days", type=int, default=90)
    a = ap.parse_args()
    _load_env()
    from db import session_scope
    with session_scope() as s:
        for n in a.names:
            report(s, n, a.days)
        s.rollback()


if __name__ == "__main__":
    main()

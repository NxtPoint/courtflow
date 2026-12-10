# scripts/audit_misfiled_children.py — every child filed under the WRONG family, and the money on it.
#
# WHY (2026-12-10): Allon's squad invoice INV-000131 billed Simonne Bugai for four other families'
# children. Root cause is in the booking screen, not the coach: for a CLASS, "Who's playing?" lists
# only the client's own children, and the ONLY way to add a player is "+ Add a child", which files
# the child UNDER the client being booked. There is no "add another member" step for a class (the
# squad-lesson screen has one). So a coach booking a whole squad on one client's account had no
# choice but to create the other kids as that client's children — and a child bills to whoever they
# are filed under. The same kids then exist twice: their real account, plus a copy under the wrong parent.
#
# This finds every such child club-wide and prints what has been billed, paid and invoiced on them.
#
#   SUSPECT A (strong): the child's name also exists as ANOTHER record in the club — their own
#             account, or a child of a different parent. A duplicate is near-proof of misfiling.
#   SUSPECT B (weak):   surname differs from the parent's. Mothers/step-families do this legitimately;
#             listed so a person can judge, never acted on automatically.
#
# READ-ONLY. Run (DATA-ACCESS.md): Render -> courtflow-api -> Shell:
#     python -m scripts.audit_misfiled_children
#     python -m scripts.audit_misfiled_children --all     # also list SUSPECT B
#
# The CLUB is each child's own iam.dependent.club_id; nothing is picked first-by-created_at.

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
    return (str(v) if v is not None else "-").encode("ascii", "replace").decode("ascii")


def _short(u):
    return str(u)[:8] if u else "-"


def _norm(x):
    return " ".join((x or "").lower().split())


CHILDREN_SQL = """
SELECT d.club_id, d.dependent_user_id AS kid, d.first_name, d.surname,
       (d.created_at AT TIME ZONE 'Africa/Johannesburg') AS added,
       d.guardian_user_id AS parent,
       NULLIF(TRIM(CONCAT_WS(' ', g.first_name, g.surname)), '') AS parent_name,
       g.surname AS parent_surname, g.email AS parent_email
FROM iam.dependent d JOIN iam.user g ON g.id = d.guardian_user_id
WHERE d.is_active = true
ORDER BY d.guardian_user_id, d.created_at
"""

# Every OTHER record in the club with the same first name + surname: an own-account member, or a
# child of a different parent.
TWINS_SQL = """
SELECT u.id, u.email, (u.clerk_user_id IS NOT NULL) AS can_login,
       dd.guardian_user_id AS other_parent,
       NULLIF(TRIM(CONCAT_WS(' ', g.first_name, g.surname)), '') AS other_parent_name, g.email AS other_parent_email
FROM iam.user u
LEFT JOIN iam.dependent dd ON dd.dependent_user_id = u.id AND dd.is_active = true
LEFT JOIN iam.user g ON g.id = dd.guardian_user_id
WHERE u.id <> :kid
  AND lower(TRIM(COALESCE(u.first_name,''))) = :f AND lower(TRIM(COALESCE(u.surname,''))) = :s
  AND (EXISTS (SELECT 1 FROM iam.membership m WHERE m.user_id = u.id AND m.club_id = :c)
       OR dd.club_id = :c)
"""

# Money billed for THIS child: class seats (enrolment.user_id = child) and lesson/court seats
# (booking_party.user_id = child), with every order on it, who owns it, and the invoice it sits on.
MONEY_SQL = """
WITH seats AS (
  SELECT 'class' AS kind, e.id AS seat_id, e.status AS seat_status, e.order_id,
         (cs.starts_at AT TIME ZONE 'Africa/Johannesburg') AS starts, e.created_by_user_id AS entered_by,
         cs.coach_user_id AS coach
  FROM diary.enrolment e JOIN diary.class_session cs ON cs.id = e.class_session_id
  WHERE e.user_id = :kid AND e.club_id = :c
  UNION ALL
  SELECT 'booking', b.id, b.status, o.id,
         (b.starts_at AT TIME ZONE 'Africa/Johannesburg'), b.booked_by_user_id, b.coach_user_id
  FROM diary.booking_party bp JOIN diary.booking b ON b.id = bp.booking_id
  LEFT JOIN LATERAL (SELECT DISTINCT ol.order_id AS id FROM billing.order_line ol
                     JOIN billing."order" oo ON oo.id = ol.order_id
                     WHERE (ol.booking_id = b.id OR oo.id = b.order_id) AND oo.user_id = :parent) o ON true
  WHERE bp.user_id = :kid AND bp.club_id = :c
)
SELECT s.kind, s.seat_status, s.starts, s.order_id, o.user_id AS order_owner, o.status AS order_status,
       o.amount_minor, o.settled_by_order_id,
       NULLIF(TRIM(CONCAT_WS(' ', eb.first_name, eb.surname)), '') AS entered_by,
       NULLIF(TRIM(CONCAT_WS(' ', co.first_name, co.surname)), '') AS coach,
       (SELECT string_agg(i.invoice_number, ',') FROM billing.invoice_line il
          JOIN billing.invoice i ON i.id = il.invoice_id
          WHERE il.order_id = s.order_id AND i.status = 'issued') AS invoices
FROM seats s
LEFT JOIN billing."order" o ON o.id = s.order_id
LEFT JOIN iam.user eb ON eb.id = s.entered_by
LEFT JOIN iam.user co ON co.id = s.coach
ORDER BY s.starts
"""


def main():
    ap = argparse.ArgumentParser(description="Children filed under the wrong family, and the money on them (read-only).")
    ap.add_argument("--all", action="store_true", help="also list SUSPECT B (surname differs, no duplicate)")
    args = ap.parse_args()

    _load_env()
    import db
    from sqlalchemy import text

    print("\nMis-filed children audit            (READ-ONLY)")
    print("=" * 78)
    totals = {"open": 0, "paid": 0, "other": 0}
    per_parent = {}
    found = 0
    with db.session_scope() as s:
        kids = s.execute(text(CHILDREN_SQL)).mappings().fetchall()
        print("   %d active children on record.\n" % len(kids))
        for k in kids:
            twins = s.execute(text(TWINS_SQL), {
                "kid": k["kid"], "f": _norm(k["first_name"]), "s": _norm(k["surname"]),
                "c": k["club_id"]}).mappings().fetchall()
            surname_differs = bool(k["surname"]) and _norm(k["surname"]) != _norm(k["parent_surname"])
            tier = "A" if twins else ("B" if surname_differs else None)
            if not tier or (tier == "B" and not args.all):
                continue
            found += 1
            print("-" * 78)
            print("[%s] %s %s  (%s, added %s)" % (tier, _a(k["first_name"]), _a(k["surname"] or ""),
                                                 _short(k["kid"]), str(k["added"])[:16]))
            print("    filed under: %s <%s>" % (_a(k["parent_name"]), _a(k["parent_email"])))
            for t in twins:
                if t["other_parent"]:
                    print("    ALSO exists as child of %s <%s>  (%s)"
                          % (_a(t["other_parent_name"]), _a(t["other_parent_email"]), _short(t["id"])))
                else:
                    print("    ALSO exists as own account <%s>%s  (%s)"
                          % (_a(t["email"]), "" if t["can_login"] else " [no login]", _short(t["id"])))
            money = s.execute(text(MONEY_SQL), {"kid": k["kid"], "c": k["club_id"],
                                                "parent": k["parent"]}).mappings().fetchall()
            if not money:
                print("    no seats billed.")
            for m in money:
                st = m["order_status"] or "-"
                print("    %-7s %s  seat %-10s order %s %-8s %9s  coach %s  entered by %s%s%s"
                      % (m["kind"], str(m["starts"])[:16], m["seat_status"], _short(m["order_id"]), st,
                         _r(m["amount_minor"]), _a(m["coach"]), _a(m["entered_by"]),
                         ("  inv " + m["invoices"]) if m["invoices"] else "",
                         "  (paid via Pay all)" if m["settled_by_order_id"] else ""))
                if tier == "A" and m["order_id"] and str(m["order_owner"]) == str(k["parent"]):
                    b = "open" if st == "open" else ("paid" if st == "paid" else "other")
                    totals[b] += int(m["amount_minor"] or 0)
                    pp = per_parent.setdefault(k["parent_name"] or str(k["parent"]), {"open": 0, "paid": 0, "kids": set()})
                    if b in ("open", "paid"):
                        pp[b] += int(m["amount_minor"] or 0)
                    pp["kids"].add("%s %s" % (k["first_name"], k["surname"] or ""))
        s.rollback()

    print("\n" + "=" * 78)
    print("IMPACT (SUSPECT A only - duplicates):  %d children listed" % found)
    print("   billed to the wrong parent:  owed %s   already paid %s   other (void/refunded) %s"
          % (_r(totals["open"]), _r(totals["paid"]), _r(totals["other"])))
    for name, pp in sorted(per_parent.items()):
        print("   %-28s owed %10s  paid %10s  for: %s"
              % (_a(name), _r(pp["open"]), _r(pp["paid"]), _a(", ".join(sorted(pp["kids"])))))
    print("\nNothing was written.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

# scripts/audit_uninvoiced_charges.py — WHICH UNPAID CHARGES ARE ON NO INVOICE?
#
# WHY: until 2026-12-11 a charge for a month that had ALREADY been invoiced (a lesson logged after
# the fact, a squad-mate added late) was billed by nothing, ever — each later month-end skipped it as
# "not this month". From then on the next month-end invoice picks such a charge up as a line
# (billing.invoicing.open_order_ids). This lists what the NEXT run will newly bill, per client, so
# nothing old lands on a client's invoice unseen.
#
# READ-ONLY. Every statement is a SELECT.
#
# RUN IT (docs/specs/DATA-ACCESS.md): Render -> courtflow-api -> Shell:
#     python -m scripts.audit_uninvoiced_charges

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)


def _a(v):
    return (str(v) if v is not None else "-").encode("ascii", "replace").decode("ascii")


def main():
    if not os.getenv("DATABASE_URL"):
        print("DATABASE_URL is not set. On Render it already is.")
        sys.exit(2)
    from sqlalchemy import text
    from db import session_scope
    from billing.invoicing import DELIVERED_AT_SQL, _NOT_INVOICED_SQL, order_owners
    sql = text(
        "SELECT o.id, o.club_id, o.user_id, o.amount_minor, o.created_at, "
        f"       to_char(({DELIVERED_AT_SQL} AT TIME ZONE COALESCE((SELECT timezone FROM club.club "
        "         WHERE id = o.club_id),'Africa/Johannesburg')), 'YYYY-MM-DD') AS delivered, "
        "       NULLIF(TRIM(CONCAT_WS(' ', u.first_name, u.surname)), '') AS client, "
        "       (SELECT ol.description FROM billing.order_line ol WHERE ol.order_id = o.id "
        "         ORDER BY ol.created_at LIMIT 1) AS what, "
        "       to_char(o.created_at AT TIME ZONE 'Africa/Johannesburg', 'YYYY-MM-DD') AS created, "
        "       (SELECT i.invoice_number || ' (' || i.status || ')' "
        "          FROM billing.invoice_line il JOIN billing.invoice i ON i.id = il.invoice_id "
        "         WHERE il.order_id = o.id ORDER BY i.created_at DESC LIMIT 1) AS last_inv "
        'FROM billing."order" o LEFT JOIN iam."user" u ON u.id = o.user_id '
        "WHERE o.status = 'open' AND o.settled_by_order_id IS NULL AND o.covered_order_ids IS NULL "
        "  AND o.amount_minor > 0 "
        f"  AND {_NOT_INVOICED_SQL} "
        f"  AND to_char(({DELIVERED_AT_SQL} AT TIME ZONE COALESCE((SELECT timezone FROM club.club "
        "         WHERE id = o.club_id),'Africa/Johannesburg')), 'YYYY-MM') "
        "      < to_char(now() AT TIME ZONE 'Africa/Johannesburg', 'YYYY-MM') "
        "ORDER BY client, delivered")
    with session_scope() as s:
        rows = s.execute(sql).mappings().all()
        coach = {}
        names = {}
        if rows:
            by_club = {}
            for r in rows:
                by_club.setdefault(str(r["club_id"]), []).append(str(r["id"]))
            for c, ids in by_club.items():
                coach.update(order_owners(s, club_id=c, order_ids=ids))
            for uid in {v for v in coach.values() if v}:
                names[uid] = s.execute(text(
                    "SELECT NULLIF(TRIM(CONCAT_WS(' ', first_name, surname)), '') FROM iam.user "
                    "WHERE id = CAST(:u AS uuid)"), {"u": uid}).scalar()
        s.rollback()
    print("Unpaid charges from EARLIER months that are on no invoice - the next month-end bills them.")
    print("-" * 100)
    total = 0
    for r in rows:
        total += int(r["amount_minor"] or 0)
        who = coach.get(str(r["id"]))
        print("%-24s %s  R%8.2f  %-10s %-12s created %s  was on: %-22s order %s" % (
            _a(r["client"])[:24], r["delivered"], int(r["amount_minor"]) / 100.0, _a(r["what"])[:10],
            _a(names.get(who) or "club")[:12], r["created"], _a(r["last_inv"] or "never invoiced")[:22],
            str(r["id"])[:8]))
    print("-" * 100)
    print("%d charge(s), R%.2f in total." % (len(rows), total / 100.0))


if __name__ == "__main__":
    main()

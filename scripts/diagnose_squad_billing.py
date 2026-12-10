# scripts/diagnose_squad_billing.py — WHO PAID FOR EACH CHILD ON A SQUAD (semi-private) LESSON.
#
# WHY: 2026-12-10 Allon reported INV-000131 (1 Dec month-end) billing ONE parent for every child on
# his Children's intermediate squad: 11 x R180 across 05/19/26 Nov. The engine bills per head and
# sends each head to whoever PAYS (diary.bookings._bill_owner): the player if they have their own
# account, else their GUARDIAN (iam.dependent). So a parent can only receive another family's
# children if those children are recorded as THEIR dependents — e.g. added with "+ Add a child"
# while booking on that parent's behalf. This script shows, line by line, which child each charge
# is for and why it landed on that account, then looks the named children up club-wide so a
# duplicate (the same child under two families) is visible.
#
# READ-ONLY. Every statement is a SELECT. Nothing to commit.
#
# RUN IT (docs/specs/DATA-ACCESS.md): Render -> courtflow-api -> Shell:
#     python -m scripts.diagnose_squad_billing INV-000131
#     python -m scripts.diagnose_squad_billing INV-000131 --names "Levi Fine" "James Bernic" "Casey Meyersfeld"
#
# The CLUB is taken from the invoice, never guessed.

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


def _short(u):
    return str(u)[:8] if u else "-"


USER_SQL = (
    "SELECT u.id, NULLIF(TRIM(CONCAT_WS(' ', u.first_name, u.surname)), '') AS name, u.email, "
    "       (u.clerk_user_id IS NOT NULL) AS can_login, "
    "       d.guardian_user_id, "
    "       NULLIF(TRIM(CONCAT_WS(' ', g.first_name, g.surname)), '') AS guardian_name, "
    "       g.email AS guardian_email, d.created_at AS dep_created "
    "FROM iam.user u "
    "LEFT JOIN LATERAL (SELECT * FROM iam.dependent dd WHERE dd.dependent_user_id = u.id "
    "                   AND dd.is_active = true ORDER BY dd.created_at LIMIT 1) d ON true "
    "LEFT JOIN iam.user g ON g.id = d.guardian_user_id ")


def _user(s, uid):
    from sqlalchemy import text
    return s.execute(text(USER_SQL + "WHERE u.id = :u"), {"u": uid}).mappings().first() if uid else None


def _who(u):
    if not u:
        return "(unknown user)"
    if u["guardian_user_id"]:
        return "%s  [child of %s <%s>]" % (_a(u["name"]), _a(u["guardian_name"]), _a(u["guardian_email"]))
    return "%s <%s>%s" % (_a(u["name"]), _a(u["email"]), "" if u["can_login"] else "  [no login]")


def section_invoice(s, number):
    from sqlalchemy import text
    inv = s.execute(text(
        "SELECT i.id, i.club_id, i.invoice_number, i.user_id, i.status, i.total_minor, i.period_label, "
        "       (i.issued_at AT TIME ZONE 'Africa/Johannesburg') AS issued "
        "FROM billing.invoice i WHERE upper(i.invoice_number) = upper(:n)"), {"n": number}).mappings().fetchall()
    if not inv:
        print("   No invoice numbered %r." % number)
        return None
    if len(inv) > 1:
        print("   %d invoices carry %r (one per club) - this script reads the first:" % (len(inv), number))
    inv = inv[0]
    payer = _user(s, inv["user_id"])
    print("   %s  %s  issued %s  period %s  total %s"
          % (inv["invoice_number"], inv["status"], str(inv["issued"])[:16], inv["period_label"], _r(inv["total_minor"])))
    print("   billed to: %s" % _who(payer))

    lines = s.execute(text(
        "SELECT il.order_id, il.description, il.amount_minor, o.status AS ostatus, o.user_id AS order_owner, "
        "       ol.booking_id, b.order_id AS primary_order, "
        "       (b.starts_at AT TIME ZONE 'Africa/Johannesburg') AS starts "
        "FROM billing.invoice_line il "
        "LEFT JOIN billing.\"order\" o ON o.id = il.order_id "
        "LEFT JOIN LATERAL (SELECT booking_id FROM billing.order_line x WHERE x.order_id = il.order_id "
        "                   AND x.booking_id IS NOT NULL ORDER BY x.created_at LIMIT 1) ol ON true "
        "LEFT JOIN diary.booking b ON b.id = ol.booking_id "
        "WHERE il.invoice_id = :i ORDER BY b.starts_at NULLS LAST, il.created_at"),
        {"i": inv["id"]}).mappings().fetchall()

    print("\nINVOICE LINES -> the lesson each charge is for")
    print("-" * 78)
    bookings = []
    for ln in lines:
        tag = "primary seat" if ln["primary_order"] and str(ln["primary_order"]) == str(ln["order_id"]) else "extra seat"
        print("   %s  %-34s %9s  order %s (%s)  booking %s  %s"
              % (str(ln["starts"])[:16] if ln["starts"] else "no booking      ", _a(ln["description"])[:34],
                 _r(ln["amount_minor"]), _short(ln["order_id"]), ln["ostatus"], _short(ln["booking_id"]), tag))
        if ln["booking_id"] and ln["booking_id"] not in bookings:
            bookings.append(ln["booking_id"])
    return inv, bookings


def section_bookings(s, bookings):
    """Each lesson's PLAYERS and the payer the engine resolves for each. The question the report
    asks is answered here: a child whose payer is the invoice's account is a child recorded under it."""
    from sqlalchemy import text
    print("\nTHE SQUADS -> every player on each lesson, and the account their seat bills to")
    print("-" * 78)
    for bid in bookings:
        b = s.execute(text(
            "SELECT b.id, b.status, (b.starts_at AT TIME ZONE 'Africa/Johannesburg') AS starts, b.booked_by_user_id "
            "FROM diary.booking b WHERE b.id = :b"), {"b": bid}).mappings().first()
        print("\n   booking %s  %s  %s   entered by: %s"
              % (_short(bid), str(b["starts"])[:16], b["status"], _who(_user(s, b["booked_by_user_id"]))))
        parties = s.execute(text(
            "SELECT bp.user_id, bp.party_role, bp.guest_name FROM diary.booking_party bp "
            "WHERE bp.booking_id = :b ORDER BY bp.created_at"), {"b": bid}).mappings().fetchall()
        for p in parties:
            u = _user(s, p["user_id"])
            print("      %-8s %s" % (p["party_role"], _who(u) if u else "guest: " + _a(p["guest_name"])))
        orders = s.execute(text(
            "SELECT DISTINCT o.id, o.user_id, o.status, o.amount_minor FROM billing.order_line ol "
            "JOIN billing.\"order\" o ON o.id = ol.order_id WHERE ol.booking_id = :b"),
            {"b": bid}).mappings().fetchall()
        owners = {}
        for o in orders:
            owners.setdefault(str(o["user_id"]), []).append(o)
        for owner, os_ in owners.items():
            ou = _user(s, owner)
            print("      -> %d seat order(s) owned by %s  (%s)"
                  % (len(os_), _a(ou["name"] if ou else owner), ", ".join("%s %s" % (o["status"], _r(o["amount_minor"])) for o in os_)))


def section_names(s, club_id, names):
    """Every record in this club matching each named child — a child recorded under TWO families
    (once under the wrong parent, once under the right one) shows up as two rows here."""
    from sqlalchemy import text
    print("\nNAMED CHILDREN -> every matching record in this club")
    print("-" * 78)
    for n in names:
        parts = n.strip().split()
        first, last = parts[0], (parts[-1] if len(parts) > 1 else "")
        rows = s.execute(text(
            USER_SQL +
            "WHERE lower(COALESCE(u.first_name,'')) LIKE :f AND lower(COALESCE(u.surname,'')) LIKE :l "
            "  AND (EXISTS (SELECT 1 FROM iam.membership m WHERE m.user_id = u.id AND m.club_id = :c) "
            "       OR EXISTS (SELECT 1 FROM iam.dependent dd WHERE dd.dependent_user_id = u.id AND dd.club_id = :c)) "
            "ORDER BY u.created_at"),
            {"f": first.lower() + "%", "l": last.lower() + "%", "c": club_id}).mappings().fetchall()
        print("   %s:" % _a(n))
        if not rows:
            print("      no record.")
        for u in rows:
            print("      %s  %s" % (_short(u["id"]), _who(u)))
        # Surname-only: the child's real parent, if they have an account of their own.
        if last:
            fam = s.execute(text(
                USER_SQL +
                "WHERE lower(COALESCE(u.surname,'')) LIKE :l AND u.clerk_user_id IS NOT NULL "
                "  AND EXISTS (SELECT 1 FROM iam.membership m WHERE m.user_id = u.id AND m.club_id = :c)"),
                {"l": last.lower() + "%", "c": club_id}).mappings().fetchall()
            for u in fam:
                print("      possible parent: %s" % _who(u))


def section_club_scan(s, club_id, payer_id):
    """Every OTHER dependent recorded under this payer — if more children sit under the account than
    the family actually has, the extras are the mis-filed ones."""
    from sqlalchemy import text
    print("\nALL CHILDREN RECORDED UNDER THE BILLED ACCOUNT")
    print("-" * 78)
    rows = s.execute(text(
        "SELECT d.dependent_user_id, d.first_name, d.surname, "
        "       (d.created_at AT TIME ZONE 'Africa/Johannesburg') AS added, "
        "       NULLIF(TRIM(CONCAT_WS(' ', cb.first_name, cb.surname)), '') AS added_by "
        "FROM iam.dependent d LEFT JOIN iam.user cb ON cb.id = d.created_by_user_id "
        "WHERE d.guardian_user_id = :g AND d.club_id = :c AND d.is_active = true ORDER BY d.created_at"),
        {"g": payer_id, "c": club_id}).mappings().fetchall() if _has_col(s, "dependent", "created_by_user_id") else \
        s.execute(text(
            "SELECT d.dependent_user_id, d.first_name, d.surname, "
            "       (d.created_at AT TIME ZONE 'Africa/Johannesburg') AS added, NULL AS added_by "
            "FROM iam.dependent d WHERE d.guardian_user_id = :g AND d.club_id = :c AND d.is_active = true "
            "ORDER BY d.created_at"), {"g": payer_id, "c": club_id}).mappings().fetchall()
    if not rows:
        print("   none.")
    for r in rows:
        print("   %s  %-28s added %s%s" % (_short(r["dependent_user_id"]), _a("%s %s" % (r["first_name"], r["surname"] or "")),
                                        str(r["added"])[:16], ("  by " + _a(r["added_by"])) if r["added_by"] else ""))


def _has_col(s, table, col):
    from sqlalchemy import text
    return bool(s.execute(text(
        "SELECT 1 FROM information_schema.columns WHERE table_schema='iam' AND table_name=:t AND column_name=:c"),
        {"t": table, "c": col}).scalar())


def main():
    ap = argparse.ArgumentParser(description="Who each squad seat on an invoice bills to, and why (read-only).")
    ap.add_argument("invoice", help="invoice number, e.g. INV-000131")
    ap.add_argument("--names", nargs="*", default=[], help='children to look up club-wide, e.g. "Levi Fine"')
    args = ap.parse_args()

    _load_env()
    import db

    print("\nSquad billing check            (READ-ONLY)")
    print("=" * 78)
    with db.session_scope() as s:
        got = section_invoice(s, args.invoice)
        if not got:
            return 2
        inv, bookings = got
        section_bookings(s, bookings)
        section_club_scan(s, inv["club_id"], inv["user_id"])
        if args.names:
            section_names(s, inv["club_id"], args.names)
        s.rollback()
    print("\n" + "=" * 78)
    print("Nothing was written.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

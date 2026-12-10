# scripts/fix_misfiled_children.py — move class seats billed to the WRONG family onto the child's
# real account, then void + re-issue the invoices that carried them.
#
# WHY (2026-12-10): the class booking screen's only add-player button ("+ Add a child") files the
# child under the client being booked, so a coach booking a squad on one parent's account created the
# other families' kids as THAT parent's children, and every seat billed to that parent.
# scripts/audit_misfiled_children.py finds them; this corrects the ones whose real account is known.
#
# The moves are given ON THE COMMAND LINE, never written into this file: customer data stays out of
# the repo. Each --move is COPY:REAL, two iam.user id prefixes read off the audit's output.
#
# WHAT IT DOES, per misfiled copy -> real account:
#   1. every class ENROLMENT on the copy moves to the real child (enrolment.user_id) and is paid by
#      whoever pays for them (their guardian if they are a child on record, else themselves);
#   2. each seat's ORDER moves to that payer, ONLY if it is still owned by the wrong parent and is
#      not paid (a PAID seat is reported and left alone — that needs a refund/credit, a human call);
#   3. the coach_arrears row for the seat follows the order (client = the payer), so the coach's
#      book stays in lockstep with the debt;
#   4. the copy is deactivated (iam.dependent.is_active=false) once nothing is left on it.
# Then every ISSUED invoice that carried a moved charge is voided WITHOUT cancelling its charges
# (void_invoice cascade=False, the re-issue path) and each affected account — the wrong parent AND
# the new payers — gets a fresh invoice for that period. Nothing is emailed unless --email.
#
# A seat the real child ALREADY holds in the same session is a clash: reported, skipped, never merged.
#
# DRY-RUN BY DEFAULT — it does the whole job inside a transaction, prints the before/after, and
# ROLLS BACK. Invoice numbers come from a counter row, so a dry run burns none.
#
#     python -m scripts.fix_misfiled_children --move 09272f13:5fac0f9e --move ...            # preview
#     python -m scripts.fix_misfiled_children --move ... --commit                            # do it, no emails
#     python -m scripts.fix_misfiled_children --move ... --commit --email
#
# Idempotent: a re-run finds the copies already emptied and the invoices already re-issued, and
# does nothing.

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


def _resolve(s, prefix):
    from sqlalchemy import text
    rows = s.execute(text("SELECT id FROM iam.user WHERE id::text LIKE :p"),
                     {"p": prefix + "%"}).scalars().all()
    return str(rows[0]) if len(rows) == 1 else None


def _name(s, uid):
    from sqlalchemy import text
    r = s.execute(text("SELECT NULLIF(TRIM(CONCAT_WS(' ', first_name, surname)), '') AS n, email "
                       "FROM iam.user WHERE id = :u"), {"u": uid}).mappings().first()
    return ("%s <%s>" % (_a(r["n"]), _a(r["email"]))) if r else uid[:8]


def move_one(s, copy_id, real_id, label, touched_invoices, payers):
    from sqlalchemy import text
    from iam.repositories import guardian_user_id_for
    dep = s.execute(text(
        "SELECT club_id, guardian_user_id FROM iam.dependent "
        "WHERE dependent_user_id = :d AND is_active = true"), {"d": copy_id}).mappings().first()
    if not dep:
        print("   already done (copy no longer active).")
        return
    club_id, wrong_parent = str(dep["club_id"]), str(dep["guardian_user_id"])
    if not s.execute(text("SELECT 1 FROM iam.membership WHERE user_id = :u AND club_id = :c "
                          "UNION SELECT 1 FROM iam.dependent WHERE dependent_user_id = :u AND club_id = :c "
                          "AND is_active = true"), {"u": real_id, "c": club_id}).first():
        print("   SKIPPED: the real account is not in this club.")
        return
    payer = str(guardian_user_id_for(s, real_id) or real_id)
    print("   wrong parent: %s" % _name(s, wrong_parent))
    print("   moves to:     %s   (billed to %s)" % (_name(s, real_id), _name(s, payer)))

    seats = s.execute(text(
        "SELECT e.id, e.class_session_id, e.status, e.order_id, "
        "       (cs.starts_at AT TIME ZONE 'Africa/Johannesburg') AS starts "
        "FROM diary.enrolment e JOIN diary.class_session cs ON cs.id = e.class_session_id "
        "WHERE e.user_id = :d AND e.club_id = :c ORDER BY cs.starts_at"),
        {"d": copy_id, "c": club_id}).mappings().fetchall()
    left = 0
    for e in seats:
        clash = s.execute(text(
            "SELECT 1 FROM diary.enrolment WHERE class_session_id = :cs AND user_id = :u "
            "AND status NOT IN ('cancelled')"), {"cs": e["class_session_id"], "u": real_id}).first()
        if clash and e["status"] != "cancelled":
            print("   %s  CLASH: the real child already holds a seat in this session - skipped" % str(e["starts"])[:16])
            left += 1
            continue
        o = s.execute(text('SELECT id, user_id, status, amount_minor FROM billing."order" WHERE id = :o'),
                      {"o": e["order_id"]}).mappings().first() if e["order_id"] else None
        if o and o["status"] == "paid" and str(o["user_id"]) == wrong_parent:
            print("   %s  PAID by the wrong parent (%s) - left alone, needs a refund or credit decision"
                  % (str(e["starts"])[:16], _r(o["amount_minor"])))
            left += 1
            continue
        s.execute(text("UPDATE diary.enrolment SET user_id = :u, payer_user_id = :p, updated_at = now() "
                       "WHERE id = :e AND club_id = :c AND user_id = :d"),
                  {"u": real_id, "p": payer, "e": e["id"], "c": club_id, "d": copy_id})
        moved_order = ""
        if o and str(o["user_id"]) == wrong_parent:
            s.execute(text('UPDATE billing."order" SET user_id = :p, updated_at = now() '
                           "WHERE id = :o AND club_id = :c AND user_id = :w"),
                      {"p": payer, "o": o["id"], "c": club_id, "w": wrong_parent})
            s.execute(text("UPDATE billing.coach_arrears SET client_user_id = :p, updated_at = now() "
                           "WHERE club_id = :c AND enrolment_id = :e AND client_user_id = :w"),
                      {"p": payer, "c": club_id, "e": e["id"], "w": wrong_parent})
            moved_order = "  charge %s %s -> new payer" % (o["status"], _r(o["amount_minor"]))
            for inv in s.execute(text(
                    "SELECT DISTINCT i.id, i.invoice_number, i.period_label, i.user_id FROM billing.invoice_line il "
                    "JOIN billing.invoice i ON i.id = il.invoice_id "
                    "WHERE il.order_id = :o AND i.status = 'issued'"), {"o": o["id"]}).mappings():
                touched_invoices[str(inv["id"])] = dict(inv)
                moved_order += "  (was on %s)" % inv["invoice_number"]
            payers.add((club_id, wrong_parent))
            payers.add((club_id, payer))
        print("   %s  seat %-10s moved%s" % (str(e["starts"])[:16], e["status"], moved_order))

    other = s.execute(text("SELECT count(*) FROM diary.booking_party WHERE user_id = :d"), {"d": copy_id}).scalar()
    if other:
        print("   NOTE: %d lesson/court seat(s) on the copy are not handled here - left as they are." % other)
        left += int(other)
    if not left:
        s.execute(text("UPDATE iam.dependent SET is_active = false, updated_at = now() "
                       "WHERE dependent_user_id = :d AND club_id = :c AND guardian_user_id = :w"),
                  {"d": copy_id, "c": club_id, "w": wrong_parent})
        print("   copy removed from %s's account." % _name(s, wrong_parent).split(" <")[0])
    else:
        print("   copy KEPT on the wrong account (%d seat(s) still on it)." % left)


def main():
    ap = argparse.ArgumentParser(description="Move misfiled children's class seats to the right family (dry-run default).")
    ap.add_argument("--commit", action="store_true", help="write the changes (default: preview + roll back)")
    ap.add_argument("--email", action="store_true", help="email each re-issued invoice (only with --commit)")
    ap.add_argument("--move", action="append", default=[], metavar="COPY:REAL",
                    help="misfiled copy id prefix : real account id prefix (repeat per child)")
    args = ap.parse_args()

    _load_env()
    import db
    from sqlalchemy import text
    from billing.invoicing import void_invoice, issue_statement_invoice

    moves = []
    for m in args.move:
        if ":" not in m:
            print("   bad --move %r (want COPY:REAL)" % m)
            return 2
        a, b = m.split(":", 1)
        moves.append((a.strip(), b.strip(), "copy %s -> %s" % (a.strip(), b.strip())))
    if not moves:
        print("   nothing to do: give one --move COPY:REAL per child.")
        return 2

    print("\nFix misfiled children            (%s)" % ("COMMIT" if args.commit else "DRY RUN - nothing is saved"))
    print("=" * 78)
    to_email = []
    with db.session_scope() as s:
        touched, payers = {}, set()
        for copy_p, real_p, label in moves:
            print("\n%s" % label)
            copy_id, real_id = _resolve(s, copy_p), _resolve(s, real_p)
            if not copy_id or not real_id:
                print("   SKIPPED: %s did not resolve to exactly one record." % (copy_p if not copy_id else real_p))
                continue
            move_one(s, copy_id, real_id, label, touched, payers)

        print("\n" + "-" * 78)
        print("INVOICES")
        periods = set()
        for inv in touched.values():
            res = void_invoice(s, club_id=s.execute(text("SELECT club_id FROM billing.invoice WHERE id=:i"),
                                                     {"i": inv["id"]}).scalar(),
                               invoice_id=inv["id"], cascade=False, reason="re-issued: seats moved to the right family")
            print("   voided %s (charges kept for re-issue)  %s" % (inv["invoice_number"], "ok" if res.get("ok") else res))
            if inv["period_label"]:
                periods.add(inv["period_label"])
        for club_id, uid in sorted(payers):
            for period in sorted(periods):
                res = issue_statement_invoice(s, club_id=club_id, user_id=uid, period_label=period,
                                              scope_to_period=True)
                if res.get("ok"):
                    for d in res.get("invoices") or [res]:
                        print("   issued %s  %s  %s  to %s"
                              % (d.get("invoice_number"), period, _r(d.get("total_minor")), _name(s, uid)))
                        to_email.append({"club_id": club_id, "user_id": uid, "invoice_id": d.get("invoice_id"),
                                         "invoice_number": d.get("invoice_number"),
                                         "amount_minor": int(d.get("total_minor") or 0), "label": d.get("label")})
                else:
                    print("   nothing to issue for %s in %s (%s)" % (_name(s, uid), period, res.get("error")))
        if not args.commit:
            s.rollback()

    if args.commit and args.email:
        from marketing_crm.tracking import emit
        for e in to_email:
            emit("invoice_issued", dict(e, currency="ZAR"))
        # emit() sends on daemon threads: without this wait the script exits and kills every send
        # (exactly what happened on the first --email run, 2026-12-10).
        from scripts.send_invoice_emails import wait_for_emits
        wait_for_emits()
        print("\n   emailed %d invoice(s)." % len(to_email))
    print("\n" + "=" * 78)
    print("SAVED.\n" if args.commit else "DRY RUN - everything above was rolled back. Re-run with --commit.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

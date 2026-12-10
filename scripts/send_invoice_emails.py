# scripts/send_invoice_emails.py — email issued invoices that never went out, and say which did.
#
# WHY (2026-12-10): fix_misfiled_children --email fired its invoice emails through emit(), which
# hands the work to a DAEMON thread and returns at once — and the script then exited, killing those
# threads before any email was sent. A web request never notices (the server keeps running); a
# one-shot script does. This checks, per invoice, whether an `invoice_issued` notification exists and
# what its email_status is (core.notification), and sends only the ones that did not go — WAITING
# for each send to finish before the process exits.
#
# DRY-RUN BY DEFAULT: lists each invoice and whether it was emailed. --commit sends the missing ones.
#
#     python -m scripts.send_invoice_emails INV-000123 INV-000124
#     python -m scripts.send_invoice_emails INV-000123 INV-000124 --commit
#
# Idempotent: an invoice whose email shows as `sent` is never sent again (use --force to resend).

import argparse
import io
import os
import sys
import threading
import time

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


def wait_for_emits(timeout=120):
    """emit() runs on daemon threads; a script must wait for them or its process exit kills the send."""
    deadline = time.time() + timeout
    for t in threading.enumerate():
        if t is threading.main_thread() or not t.daemon:
            continue
        t.join(max(0.0, deadline - time.time()))


def _status(s, inv_id, number):
    from sqlalchemy import text
    return s.execute(text(
        "SELECT email_status, (created_at AT TIME ZONE 'Africa/Johannesburg') AS at FROM core.notification "
        "WHERE kind = 'invoice_issued' AND (data->>'invoice_id' = :i OR data->>'invoice_number' = :n) "
        "ORDER BY created_at DESC"), {"i": str(inv_id), "n": number}).mappings().fetchall()


def _label(notes):
    n = (notes or "").split(". ")[0]
    return n if n.startswith("Coaching with") or n == "Club charges" else None


def main():
    ap = argparse.ArgumentParser(description="Email issued invoices that were never sent (dry-run default).")
    ap.add_argument("invoices", nargs="+", help="invoice numbers")
    ap.add_argument("--commit", action="store_true", help="send the ones not yet sent")
    ap.add_argument("--force", action="store_true", help="also resend ones already marked sent")
    args = ap.parse_args()

    _load_env()
    import db
    from sqlalchemy import text

    print("\nInvoice emails            (%s)" % ("SENDING" if args.commit else "CHECK ONLY - nothing is sent"))
    print("=" * 78)
    to_send = []
    with db.session_scope() as s:
        for num in args.invoices:
            inv = s.execute(text(
                "SELECT i.id, i.club_id, i.user_id, i.invoice_number, i.status, i.total_minor, i.currency_code, "
                "       i.notes, NULLIF(TRIM(CONCAT_WS(' ', u.first_name, u.surname)), '') AS name, u.email "
                "FROM billing.invoice i LEFT JOIN iam.user u ON u.id = i.user_id "
                "WHERE upper(i.invoice_number) = upper(:n)"), {"n": num}).mappings().first()
            if not inv:
                print("   %-11s not found" % num)
                continue
            sent = _status(s, inv["id"], inv["invoice_number"])
            state = ", ".join("%s %s" % (r["email_status"], str(r["at"])[:16]) for r in sent) or "never emailed"
            print("   %-11s %-7s %9s  %s <%s>   email: %s"
                  % (inv["invoice_number"], inv["status"], _r(inv["total_minor"]), _a(inv["name"]), _a(inv["email"]), state))
            if inv["status"] != "issued":
                continue
            if any(r["email_status"] == "sent" for r in sent) and not args.force:
                continue
            to_send.append(inv)
        s.rollback()

    if not args.commit:
        print("\n   %d invoice(s) would be emailed. Re-run with --commit to send.\n" % len(to_send))
        return 0

    from marketing_crm.tracking import emit
    for inv in to_send:
        emit("invoice_issued", {"club_id": str(inv["club_id"]), "user_id": str(inv["user_id"]),
                                "invoice_id": str(inv["id"]), "invoice_number": inv["invoice_number"],
                                "amount_minor": int(inv["total_minor"] or 0), "label": _label(inv["notes"]),
                                "currency": inv["currency_code"] or "ZAR"})
    wait_for_emits()

    print("\nAFTER")
    with db.session_scope() as s:
        for inv in to_send:
            sent = _status(s, inv["id"], inv["invoice_number"])
            print("   %-11s email: %s" % (inv["invoice_number"],
                                         sent[0]["email_status"] if sent else "NO NOTIFICATION - check the logs"))
    print("\n" + "=" * 78 + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

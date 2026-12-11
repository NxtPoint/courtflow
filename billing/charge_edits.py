# billing/charge_edits.py — the charge edits a COACH may make on his own clients' charges, and the
# one edit neither he nor the owner could make before: PAY A CHARGE FROM THE CLIENT'S PACK.
#
# WHY (2026-12-11): a coach could only discount or waive his COACHING line. Every other correction —
# remove a charge raised in error, take a lesson off a pack the client had already bought — was an
# owner-only action, so a coach running a busy book messaged the owner all day to make them. And a
# semi-private lesson's SECOND player's charge was not even visible on the lesson record, so it
# could not be corrected from there by anyone.
#
# The edits themselves are NOT new rules: void / write-off / discount are billing.statement's, with
# the coach-arrears lockstep they already carry. This module adds only
#   * coach_owns_order — the ONE ownership test (the invoice split's order_owners: the lesson's
#     coach, the class's coach, or the coach whose pack it is), and
#   * pay_order_from_pack — settle an UNPAID lesson/class charge from a matching pack, exactly as if
#     the booking had drawn it: the session comes off the pack keyed on the same reference a booking
#     uses (booking id / squad-mate's seat / enrolment), so cancelling later gives it back.

from typing import Any, Dict, Optional

from sqlalchemy import text


def coach_owns_order(session, *, club_id, order_id, coach_user_id) -> bool:
    """True when this order is the coach's charge (his lesson, his class, or a pack he sold)."""
    if not (order_id and coach_user_id):
        return False
    from billing.invoicing import order_owners
    owner = order_owners(session, club_id=club_id, order_ids=[str(order_id)]).get(str(order_id))
    return bool(owner and str(owner) == str(coach_user_id))


def _head(session, *, club_id, order):
    """What this charge is for, and the reference its pack draw is keyed on.
    Returns dict(kind, ref, player, coach, product, minutes) or {'error': ...}."""
    line = session.execute(
        text("SELECT booking_id, enrolment_id FROM billing.order_line WHERE order_id = :o "
             "AND (booking_id IS NOT NULL OR enrolment_id IS NOT NULL) ORDER BY created_at LIMIT 1"),
        {"o": str(order["id"])}).mappings().first()
    if not line:
        return {"error": "NOT_A_SESSION"}
    if line["booking_id"]:
        bk = session.execute(
            text("SELECT id, booking_type, coach_user_id, product_id, starts_at, ends_at, order_id, "
                 "booked_by_user_id FROM diary.booking WHERE id = :b AND club_id = :c"),
            {"b": str(line["booking_id"]), "c": str(club_id)}).mappings().first()
        if not bk or bk["booking_type"] != "lesson":
            return {"error": "NOT_A_SESSION"}
        minutes = int((bk["ends_at"] - bk["starts_at"]).total_seconds() // 60)
        base = {"kind": "lesson", "coach": bk["coach_user_id"], "product": bk["product_id"],
                "minutes": minutes}
        if bk["order_id"] and str(bk["order_id"]) == str(order["id"]):
            return dict(base, ref=str(bk["id"]), player=bk["booked_by_user_id"], booking_id=str(bk["id"]),
                        primary=True)
        # A squad-mate's own charge: their seat on the booking, billed to this payer (themselves or
        # their guardian), not yet drawn from any pack.
        party = session.execute(
            text("SELECT bp.id, bp.user_id FROM diary.booking_party bp "
                 "WHERE bp.booking_id = :b AND bp.club_id = :c AND bp.party_role = 'partner' "
                 "  AND (bp.user_id = :payer OR EXISTS (SELECT 1 FROM iam.dependent d "
                 "        WHERE d.dependent_user_id = bp.user_id AND d.guardian_user_id = :payer "
                 "          AND d.is_active = true)) "
                 "  AND NOT EXISTS (SELECT 1 FROM billing.token_ledger tl "
                 "                  WHERE tl.booking_id = bp.id AND tl.kind = 'draw') "
                 "ORDER BY bp.created_at LIMIT 1"),
            {"b": str(bk["id"]), "c": str(club_id), "payer": str(order["user_id"])}).mappings().first()
        if not party:
            return {"error": "NO_PLAYER_SEAT"}
        return dict(base, ref=str(party["id"]), player=party["user_id"], booking_id=str(bk["id"]),
                    primary=False)
    en = session.execute(
        text("SELECT e.id, e.user_id, cs.coach_user_id, r.product_id "
             "FROM diary.enrolment e JOIN diary.class_session cs ON cs.id = e.class_session_id "
             "LEFT JOIN diary.resource r ON r.id = cs.resource_id "
             "WHERE e.id = :e AND e.club_id = :c"),
        {"e": str(line["enrolment_id"]), "c": str(club_id)}).mappings().first()
    if not en:
        return {"error": "NOT_A_SESSION"}
    return {"kind": "class", "ref": str(en["id"]), "player": en["user_id"], "coach": en["coach_user_id"],
            "product": en["product_id"], "minutes": None, "booking_id": None, "primary": False}


def _find_pack(session, *, club_id, payer, head, lock):
    """The pack that would pay for this head: the payer's first, then the player's own. `lock`
    takes the FOR UPDATE match the booking path uses; without it, a read-only availability check."""
    from billing import bundles
    for uid in dict.fromkeys([str(payer), str(head.get("player") or payer)]):
        if lock:
            w = bundles.match_wallet(session, club_id=club_id, user_id=uid, service_kind=head["kind"],
                                     duration_minutes=head["minutes"], coach_user_id=head["coach"],
                                     product_id=head["product"])
        else:
            w = session.execute(
                text("SELECT id FROM billing.token_wallet WHERE club_id = :c AND user_id = :u "
                     "AND service_kind = :sk AND status = 'active' AND minutes_remaining > 0 "
                     "AND (expires_at IS NULL OR expires_at >= CURRENT_DATE) "
                     "AND (coach_user_id IS NULL OR CAST(:coach AS uuid) IS NULL "
                     "     OR coach_user_id = CAST(:coach AS uuid)) "
                     "AND (product_id IS NULL OR CAST(:product AS uuid) IS NULL "
                     "     OR product_id = CAST(:product AS uuid)) LIMIT 1"),
                {"c": str(club_id), "u": uid, "sk": head["kind"],
                 "coach": str(head["coach"]) if head["coach"] else None,
                 "product": str(head["product"]) if head["product"] else None}).mappings().first()
        if w:
            return dict(w)
    return None


def pack_can_pay(session, *, club_id, order_id) -> bool:
    """Read-only: would 'Pay from pack' succeed for this charge right now? (Drives the button.)"""
    try:
        with session.begin_nested():
            o = session.execute(
                text('SELECT id, user_id, status FROM billing."order" WHERE club_id = :c AND id = :o'),
                {"c": str(club_id), "o": str(order_id)}).mappings().first()
            if not o or o["status"] not in ("open", "awaiting_payment"):
                return False
            head = _head(session, club_id=club_id, order=o)
            if head.get("error"):
                return False
            return _find_pack(session, club_id=club_id, payer=o["user_id"], head=head, lock=False) is not None
    except Exception:
        return False


def pay_order_from_pack(session, *, club_id, order_id, coach_user_id=None,
                        actor_user_id=None) -> Dict[str, Any]:
    """Settle an UNPAID lesson/class charge from the client's matching pack.

    The pack is drawn keyed on the reference a booking would have used, so a later cancel credits
    it back, and the charge is settled IN PLACE (same order id — the booking, its held court and any
    invoice line still point at it): amount 0 with the old price kept in original_amount_minor,
    settlement 'token', status 'paid', and its owed coach line dropped (the coach is paid through
    the pack sale, exactly as for a lesson booked on a pack). An invoice already issued shows the
    line as paid from the pack.

    `coach_user_id` = the acting coach: the charge must be his. Returns {ok, wallet_id, minutes} or
    {ok: False, error}."""
    o = session.execute(
        text('SELECT id, user_id, status FROM billing."order" WHERE club_id = :c AND id = :o FOR UPDATE'),
        {"c": str(club_id), "o": str(order_id)}).mappings().first()
    if not o:
        return {"ok": False, "error": "NOT_FOUND"}
    if coach_user_id and not coach_owns_order(session, club_id=club_id, order_id=order_id,
                                              coach_user_id=coach_user_id):
        return {"ok": False, "error": "FORBIDDEN"}
    if o["status"] not in ("open", "awaiting_payment"):
        return {"ok": False, "error": "NOT_OPEN"}
    head = _head(session, club_id=club_id, order=o)
    if head.get("error"):
        return {"ok": False, "error": head["error"]}
    wallet = _find_pack(session, club_id=club_id, payer=o["user_id"], head=head, lock=True)
    if wallet is None:
        return {"ok": False, "error": "NO_PACK"}
    from billing import bundles
    from billing.statement import invalidate_live_settlement_for
    before = int(wallet.get("minutes_remaining") or 0)
    if not bundles.draw_token(session, club_id=club_id, wallet=wallet, booking_id=head["ref"],
                              reason="paid from pack", duration_minutes=head["minutes"]):
        return {"ok": False, "error": "ALREADY_DRAWN"}
    invalidate_live_settlement_for(session, club_id=club_id, order_id=order_id)
    session.execute(
        text("UPDATE billing.order_line SET original_amount_minor = COALESCE(original_amount_minor, "
             "amount_minor), amount_minor = 0 WHERE order_id = :o"), {"o": str(order_id)})
    session.execute(
        text('UPDATE billing."order" SET amount_minor = 0, settlement_mode = \'token\', '
             "status = 'paid', void_reason = :why, updated_at = now() WHERE id = :o"),
        {"o": str(order_id), "why": "Paid from pack"})
    session.execute(
        text("UPDATE billing.coach_arrears SET status = 'written_off', updated_at = now() "
             "WHERE club_id = :c AND status = 'owed' AND order_line_id IN "
             "(SELECT id FROM billing.order_line WHERE order_id = :o)"),
        {"c": str(club_id), "o": str(order_id)})
    if head.get("primary") and head.get("booking_id"):
        session.execute(
            text("UPDATE diary.booking SET settlement_mode = 'token', updated_at = now() "
                 "WHERE id = :b AND club_id = :c"), {"b": head["booking_id"], "c": str(club_id)})
    after = session.execute(text("SELECT minutes_remaining FROM billing.token_wallet WHERE id = :w"),
                            {"w": str(wallet["id"])}).scalar()
    return {"ok": True, "wallet_id": str(wallet["id"]), "minutes": before - int(after or 0),
            "minutes_left": int(after or 0)}


def booking_charges(session, *, club_id, booking_id, coach_user_id=None) -> list:
    """EVERY player's charge on one lesson — a semi-private bills one order per head, and the record
    used to show only the first, so a squad-mate's charge could be neither seen nor corrected there.
    Each carries what may be done to it now (`can`). `coach_user_id` scopes `can` to his own."""
    rows = session.execute(
        text("SELECT DISTINCT o.id, o.user_id, o.status, o.settlement_mode, o.amount_minor, o.created_at, "
             "       NULLIF(TRIM(CONCAT_WS(' ', u.first_name, u.surname)), '') AS payer_name "
             'FROM billing."order" o JOIN billing.order_line ol ON ol.order_id = o.id '
             'LEFT JOIN iam."user" u ON u.id = o.user_id '
             "WHERE ol.booking_id = :b AND o.club_id = :c ORDER BY o.created_at"),
        {"b": str(booking_id), "c": str(club_id)}).mappings().all()
    out = []
    for r in rows:
        oid = str(r["id"])
        open_ = r["status"] in ("open", "awaiting_payment")
        mine = (coach_user_id is None) or coach_owns_order(session, club_id=club_id, order_id=oid,
                                                          coach_user_id=coach_user_id)
        out.append({
            "order_id": oid, "payer_name": r["payer_name"], "status": r["status"],
            "settlement_mode": r["settlement_mode"], "amount_minor": int(r["amount_minor"] or 0),
            "can": {"void": open_ and mine, "write_off": open_ and mine,
                    "discount": open_ and mine and int(r["amount_minor"] or 0) > 0,
                    "pay_from_pack": open_ and mine and pack_can_pay(session, club_id=club_id,
                                                                     order_id=oid)},
        })
    return out

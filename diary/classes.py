# diary/classes.py — class enrolment / waitlist (docs/03 §2.3, §6).
#
# A class_session is a scheduled instance (recurring via diary.recurrence -> generated
# sessions). A member enrols -> diary.enrolment row; capacity enforced; over-capacity ->
# waitlisted. On a cancellation the earliest waitlisted enrolment auto-promotes to
# enrolled (FIFO via enrolment.waitlist_seq) and never exceeds capacity (docs/03 §10).
#
# Concurrency: capacity is enforced by counting enrolled rows under a row lock on the
# class_session (SELECT ... FOR UPDATE) so two simultaneous enrols can't both slip into
# the last seat. The UNIQUE(class_session_id, user_id) stops double-enrolment.
#
# Emits (guarded, via diary.events): class_enrolled, class_waitlisted, waitlist_slot_open.

import logging
from datetime import datetime, timedelta, time as _time, timezone

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from diary import events
from diary.bookings import _create_order_guarded, _parse_dt

log = logging.getLogger("diary.classes")

# Unpaid ONLINE class seat: how long the seat is held before lazy expiry frees it. Mirrors the court
# hold (diary.bookings.HOLD_MINUTES_DEFAULT) so a class checkout behaves like a court checkout.
ONLINE_HOLD_MINUTES = 30


def _err(error, status, **extra):
    d = {"ok": False, "error": error, "status": status}
    d.update(extra)
    return d


def _session_row(session, club_id, class_session_id, lock=False):
    sql = ("SELECT id, club_id, resource_id, coach_user_id, starts_at, ends_at, capacity, "
           "       price_id, status, court_resource_id, court_booking_id "
           "FROM diary.class_session WHERE club_id=:c AND id=:id")
    if lock:
        sql += " FOR UPDATE"
    row = session.execute(text(sql), {"c": club_id, "id": class_session_id}).mappings().first()
    return dict(row) if row else None


def _coach_runs_session(session, club_id, cs, coach_user_id) -> bool:
    """True when `coach_user_id` runs this class session — its own coach, or (for a session with
    none) the class's coach. The gate on a coach back-capturing a seat in a class that has started."""
    if not coach_user_id:
        return False
    if cs.get("coach_user_id"):
        return str(cs["coach_user_id"]) == str(coach_user_id)
    return session.execute(
        text("SELECT 1 FROM diary.resource WHERE club_id = :c AND id = :r AND coach_user_id = :u"),
        {"c": str(club_id), "r": str(cs["resource_id"]), "u": str(coach_user_id)}).first() is not None


def _class_product_id(session, club_id, price_id):
    """The billing.product this class's price belongs to — so a PER-SERVICE class pack draws only for
    THIS class's own product (Cardio pack ≠ Yoga pack), never any class of the same coach. Guarded →
    None (no price / billing absent) so the match falls back to kind+coach (legacy)."""
    if not price_id:
        return None
    try:
        return session.execute(
            text("SELECT product_id FROM billing.price WHERE club_id=:c AND id=:p"),
            {"c": club_id, "p": str(price_id)},
        ).scalar()
    except Exception:
        return None


def _enrolled_count(session, class_session_id):
    return session.execute(
        text("SELECT count(*) FROM diary.enrolment "
             "WHERE class_session_id=:id AND status='enrolled'"),
        {"id": class_session_id},
    ).scalar() or 0


def _class_product_for_session(session, club_id, cs):
    """The billing.product for a class SESSION — via its frozen price_id, else via the class
    resource's own durable service link. The second path is what saves a session whose price_id is
    NULL (scheduled after a service rename) from being priced and gated as some other class."""
    pid = _class_product_id(session, club_id, (cs or {}).get("price_id"))
    if pid:
        return str(pid)
    if not cs:
        return None
    return _class_service_product_id(
        session, club_id=club_id, resource_id=cs.get("resource_id"),
        name=cs.get("class_name") or cs.get("name"), coach_user_id=cs.get("coach_user_id"))


def _class_effective_price_id(session, club_id, cs):
    """The price to actually charge for this class session, or None if it has none.

    Prefers the session's FROZEN price_id — but only while that price row is still ACTIVE. Removing a
    variation from a service (the "Remove" button on the variations card) deactivates the price row,
    and billing's price read requires active=true, so the order was silently written at R0 while the
    class list still displayed the old amount. Falls back to the service's current active price
    rather than billing nothing."""
    frozen = (cs or {}).get("price_id")
    if frozen:
        try:
            ok = session.execute(
                text("SELECT 1 FROM billing.price WHERE club_id = :c AND id = :p AND active = true"),
                {"c": club_id, "p": str(frozen)},
            ).first()
            if ok:
                return str(frozen)
        except Exception:
            return str(frozen)          # can't check → keep today's behaviour, never block a class
    product_id = _class_product_for_session(session, club_id, cs)
    if not product_id:
        return None
    try:
        return session.execute(
            text("SELECT id FROM billing.price WHERE club_id = :c AND product_id = :p "
                 "AND active = true ORDER BY created_at LIMIT 1"),
            {"c": club_id, "p": product_id},
        ).scalar()
    except Exception:
        return None


def _class_payment_modes(session, club_id, cs):
    """The class SERVICE's allowed payment methods (a subset) or None (no per-service restriction).
    Scoped to THIS class's own product — resolved from the session, so a NULL price_id falls back to
    the resource's service link and NOT to `kind='class'`. A kind-level read picks the club's OLDEST
    class product and applies a completely unrelated class's rules (or none at all)."""
    try:
        product_id = _class_product_for_session(session, club_id, cs)
        if not product_id:
            return None
        from diary.pricing import payment_modes_for
        return payment_modes_for(session, club_id=club_id, kind="class", product_id=product_id)
    except Exception:
        return None


def enrol(session, *, club_id, class_session_id, user_id, settlement_mode="at_court",
          audience="member", payer_user_id=None, role="member", created_by_user_id=None):
    """Enrol a player; over-capacity -> waitlisted. Capacity-safe via FOR UPDATE on the
    session row. Idempotent-ish: a prior cancelled enrolment is reactivated; an existing
    active/waitlisted enrolment is returned as-is.

    `payer_user_id` (My Account / dependents): when a GUARDIAN enrols a CHILD, the enrolment's
    `user_id` is the child (activity → player) while the ORDER is billed to the guardian (spend →
    payer). Defaults to user_id so a normal self-enrolment bills the player themselves — no change."""
    # With no payer given, a login-less CHILD bills their OWN guardian, never the child's account and
    # never whoever is doing the booking. Staff putting another family's child into a squad
    # (2026-12-10) pass the child alone; the paying family is resolved HERE so every caller obeys it.
    if not payer_user_id:
        from iam.repositories import guardian_user_id_for
        payer_user_id = guardian_user_id_for(session, str(user_id))
    payer_user_id = payer_user_id or user_id
    cs = _session_row(session, club_id, class_session_id, lock=True)
    if not cs:
        return _err("SESSION_NOT_FOUND", 404)
    if cs["status"] != "scheduled":
        return _err("SESSION_CLOSED", 409, status_value=cs["status"])
    # THE COACHES' CONTRACT, with ONE exception (owner's call, 2026-10-31): a coach may BACK-CAPTURE
    # a seat in a class HE RUNS after it has started — a class is a roll-call, and players who turn
    # up without booking are only known afterwards. Lessons stay closed (create_booking). The late
    # entry is on the record: created_by_user_id + created_at later than the session's start.
    # Anyone else's class is still refused, so a coach cannot bill a client into a session he did not
    # take. Admins can always.
    if ((role or "") == "coach" and _parse_dt(cs["starts_at"]) <= datetime.now(timezone.utc)
            and not _coach_runs_session(session, club_id, cs, created_by_user_id)):
        return _err("CLASS_ALREADY_STARTED", 422,
                    message="A class can't be captured once it has started unless you run it. "
                            "Ask the club office to add it.")

    # PAYMENT GATE — a class is a SERVICE, so enrolment must respect the same rules as a court/lesson
    # booking (create_booking), else a member could post a mode that bypasses the gate:
    #   • 'membership_covered' / 'free' → an R0 seat (a membership covers COURTS only; 'free' is admin-
    #     only). Downgrade covered → at_court, and let _settlement_allowed refuse 'free' for a member.
    #   • a money mode the club disabled OR that THIS class's service doesn't offer (a card-only class
    #     taken pay-at-court) → refuse. Staff (admin/coach) override, exactly as create_booking does.
    if settlement_mode == "membership_covered":
        settlement_mode = "at_court"   # classes are NEVER membership-covered (court-only benefit)
    if role in ("member", "guest"):
        from diary.bookings import _settlement_allowed, _policy
        if not _settlement_allowed(settlement_mode, _policy(session, club_id), role):
            return _err("SETTLEMENT_NOT_ALLOWED", 422, settlement_mode=settlement_mode)
        if settlement_mode in ("online", "at_court", "monthly_account"):
            pm = _class_payment_modes(session, club_id, cs)
            if pm is not None and settlement_mode not in pm:
                return _err("SETTLEMENT_NOT_ALLOWED", 422, settlement_mode=settlement_mode,
                            message="this class doesn't offer that payment method")

    # A BILLABLE seat must have a CONFIGURED price — the same up-front guard create_booking applies
    # (PRICE_NOT_CONFIGURED). Without it, a class whose price variation was REMOVED (the price row is
    # deactivated, and billing's price read requires active=true) enrolled members at R0 while the
    # class list still displayed the old amount: shown != charged, zero revenue, zero commission,
    # silently, across every already-scheduled session. Covered/token/free seats are legitimately R0.
    if settlement_mode not in ("token", "free"):
        if not _class_effective_price_id(session, club_id, cs):
            return _err("PRICE_NOT_CONFIGURED", 422,
                        message="this class has no configured price — set one on its service first")

    # Free any lapsed unpaid-online seats on THIS session first, so a new enrolee can take a freed
    # seat instead of queueing on the waitlist behind someone's abandoned checkout.
    release_expired_enrolments(session, club_id=club_id, class_session_id=class_session_id)

    existing = session.execute(
        text("SELECT id, status FROM diary.enrolment "
             "WHERE class_session_id=:cs AND user_id=:u"),
        {"cs": class_session_id, "u": user_id},
    ).mappings().first()

    capacity = cs["capacity"] or 0
    enrolled = _enrolled_count(session, class_session_id)
    target = "enrolled" if (capacity == 0 or enrolled < capacity) else "waitlisted"

    if existing and existing["status"] in ("enrolled", "waitlisted"):
        return {"ok": True, "enrolment": _enrolment_dict(session, existing["id"]),
                "status_value": existing["status"]}

    # Capture the billing intent on the enrolment (payer / mode / audience) so a WAITLIST promotion
    # can settle the seat exactly as an enrol would — even for a parent-paid child.
    intent = {"payer": payer_user_id, "mode": settlement_mode, "aud": audience}
    # An ONLINE seat is HELD pending the Yoco payment; abandonment lazily frees it (see
    # release_expired_enrolments). Firm modes (at-court/monthly/token/membership) get no hold, and a
    # waitlisted seat holds nothing (it bills only on promotion). CAST guards the psycopg :param-IS-NULL.
    hold_mins = ONLINE_HOLD_MINUTES if (settlement_mode == "online" and target == "enrolled") else None
    held_expr = ("CASE WHEN CAST(:hold_mins AS int) IS NULL THEN NULL "
                 "ELSE now() + make_interval(mins => :hold_mins) END")
    if existing:  # reactivate a previously cancelled enrolment (refresh the billing intent)
        session.execute(
            text("UPDATE diary.enrolment SET status=:st, payer_user_id=:payer, "
                 "settlement_mode=:mode, audience=:aud, held_until=" + held_expr + ", "
                 "updated_at=now() WHERE id=:id"),
            dict(intent, st=target, id=existing["id"], hold_mins=hold_mins),
        )
        enrol_id = existing["id"]
    else:
        row = session.execute(
            text("INSERT INTO diary.enrolment (club_id, class_session_id, user_id, status, "
                 "payer_user_id, settlement_mode, audience, held_until, created_by_user_id) "
                 "VALUES (:c, :cs, :u, :st, :payer, :mode, :aud, " + held_expr + ", :actor) "
                 "RETURNING id"),
            dict(intent, c=club_id, cs=class_session_id, u=user_id, st=target, hold_mins=hold_mins,
                 actor=created_by_user_id or user_id),
        ).mappings().first()
        enrol_id = row["id"]

    # Order only for a real (enrolled) seat; waitlist doesn't bill until promoted.
    order = None
    if target == "enrolled":
        # Token settlement (docs/specs/02): PRE-FLIGHT match a prepaid CLASS wallet for the PAYER
        # before billing. The token is keyed off the enrolment_id (a class has no booking_id). If
        # token settlement is asked but no wallet matches, reject cleanly (NO_TOKEN) so the seat is
        # rolled back and the UI falls back to PAYG. A class pack is COACH-SCOPED (owner rule: it
        # belongs to the coach who sold it), so we match on THIS class's coach — a pack for coach X
        # only draws for X's classes, never coach Y's (whose classes bill instead). Duration is
        # agnostic (a class = one per-session unit).
        token_wallet = None
        if settlement_mode == "token":
            from diary.bookings import _match_token_wallet_guarded
            token_wallet = _match_token_wallet_guarded(
                session, club_id=club_id, user_id=payer_user_id, booking_type="class",
                duration_minutes=None, coach_user_id=cs["coach_user_id"],
                product_id=_class_product_for_session(session, club_id, cs))
            if token_wallet is None:
                return _err("NO_TOKEN", 422,
                            message="no matching prepaid class token — choose another way to pay")
        order = _create_order_guarded(
            session, club_id=club_id, user_id=payer_user_id, booking_id=None,
            booking_type="class", settlement_mode=settlement_mode, parties=[],
            resource_id=cs["resource_id"], starts_at=cs["starts_at"], ends_at=cs["ends_at"],
            enrolment_id=str(enrol_id), audience=audience, token_wallet=token_wallet,
            token_ref=str(enrol_id),
            # Charge THIS class's own rate. _class_effective_price_id re-resolves when the frozen
            # price row has been retired, so a removed variation can never bill R0.
            price_id=_class_effective_price_id(session, club_id, cs),
        )
        if order.get("order_id"):
            session.execute(
                text("UPDATE diary.enrolment SET order_id=:o WHERE id=:id"),
                {"o": order["order_id"], "id": enrol_id},
            )

    enrolment = _enrolment_dict(session, enrol_id)
    payload = _payload(cs, enrolment)
    if target == "enrolled":
        # An ONLINE seat is HELD pending the Yoco payment — do NOT send the "you're enrolled"
        # confirmation until the charge actually succeeds (else the client gets a confirmation while
        # payment is still pending, and the seat may lazy-expire unpaid). The confirmation is emitted
        # ON PAYMENT instead (billing.events → diary.classes.confirm_paid_enrolments). Firm modes
        # (at-court / monthly / token / covered) confirm immediately, so they emit now.
        if settlement_mode != "online":
            events.emit("class_enrolled", payload)
            _emit_coach_booked(session, cs, enrolment)      # …and tell the COACH, once
    else:
        events.emit("class_waitlisted", payload)
    resp = {"ok": True, "enrolment": enrolment, "status_value": target}
    # Surface the order so the client can be driven through the SAME paywall as a court/lesson: an
    # 'online' enrolment creates an awaiting_payment order → the frontend redirects to Yoco. Without
    # this the enrolment silently succeeded with an UNPAID order (classes bypassed the paywall).
    if order and order.get("order_id"):
        resp["order_id"] = order["order_id"]
        resp["order_status"] = order.get("status")
        resp["checkout"] = order.get("checkout")
    return resp


def _reinstate_late_paid_enrolments(session, *, club_id, order_id):
    """Re-enrol seats that lazy expiry cancelled before this order's payment landed. Returns the
    count re-instated. Capacity is re-checked under the session lock — a waitlister may already hold
    the seat, in which case we do NOT bump them; the payment becomes a refund case and is logged.
    Guarded end to end: this runs inside the payment path and must never break a settlement."""
    n = 0
    try:
        rows = session.execute(
            text("SELECT e.id, e.class_session_id FROM diary.enrolment e "
                 "JOIN billing.order_line ol ON ol.enrolment_id = e.id "
                 "WHERE ol.order_id = :o AND e.club_id = :c AND e.status = 'cancelled'"),
            {"o": str(order_id), "c": str(club_id)},
        ).mappings().all()
    except Exception:
        return 0
    for r in rows:
        try:
            cs = _session_row(session, club_id, str(r["class_session_id"]), lock=True)
            if not cs or cs.get("status") == "cancelled":
                continue
            capacity = cs["capacity"] or 0
            if capacity and _enrolled_count(session, str(r["class_session_id"])) >= capacity:
                log.warning("late class payment but the seat is GONE (class full) — REFUND DUE: "
                            "order=%s enrolment=%s session=%s",
                            order_id, r["id"], r["class_session_id"])
                continue
            session.execute(
                text("UPDATE diary.enrolment SET status='enrolled', held_until=NULL, "
                     "updated_at=now() WHERE id=:id AND status='cancelled'"),
                {"id": r["id"]},
            )
            log.info("re-instated a class seat on late payment: order=%s enrolment=%s",
                     order_id, r["id"])
            try:
                enrolment = _enrolment_dict(session, r["id"])
                if enrolment:
                    events.emit("class_enrolled", _payload(cs, enrolment))
                    # The re-instate clears held_until, so confirm_paid_enrolments' own query no
                    # longer sees this seat — the coach must be told from HERE or not at all.
                    _emit_coach_booked(session, cs, enrolment)
            except Exception:
                pass
            n += 1
        except Exception:
            log.exception("late-payment re-instate skipped for enrolment %s", r.get("id"))
    return n


def confirm_paid_enrolments(session, *, club_id, order_id):
    """Called on a class order's PAYMENT SUCCESS (billing.events → webhook AND reconcile): clear the
    online hold on the paid enrolment(s) and emit the class_enrolled confirmation NOW — the online
    enrol path deliberately DEFERRED it until payment (so no 'you're enrolled' email fires while a
    Yoco charge is still pending). Idempotent + guarded: a re-run finds no still-held enrolment and
    emits nothing. Returns the count confirmed."""
    try:
        # LATE-PAYMENT RE-INSTATE. If the 30-minute hold lapsed before the Yoco webhook landed
        # (routine on a sleeping free-tier service), lazy expiry has already cancelled the seat and
        # voided the order — and the member would be charged for nothing, with no seat and no email.
        # Bookings are protected from exactly this (billing.events._confirm_held_bookings re-instates
        # a booking cancelled as hold_expired); classes never were. Re-enrol the cancelled seat when
        # its own paid order arrives — but ONLY if capacity still allows, since a waitlister may have
        # taken it in the meantime. If it doesn't, leave it cancelled and log loudly: that is a
        # refund case for a human, and silently keeping the money is the one outcome we won't have.
        _reinstate_late_paid_enrolments(session, club_id=club_id, order_id=order_id)
        rows = session.execute(
            text("SELECT e.id, e.class_session_id FROM diary.enrolment e "
                 "JOIN billing.order_line ol ON ol.enrolment_id = e.id "
                 "WHERE ol.order_id = :o AND e.club_id = :c AND e.status = 'enrolled' "
                 "  AND e.held_until IS NOT NULL"),
            {"o": str(order_id), "c": str(club_id)},
        ).mappings().all()
    except Exception:
        return 0
    n = 0
    for r in rows:
        session.execute(
            text("UPDATE diary.enrolment SET held_until = NULL, updated_at = now() WHERE id = :id"),
            {"id": r["id"]},
        )
        try:
            cs = _session_row(session, club_id, str(r["class_session_id"]))
            enrolment = _enrolment_dict(session, r["id"])
            if cs and enrolment:
                events.emit("class_enrolled", _payload(cs, enrolment))
                # The online seat's coach notification belongs HERE, not at enrol — before payment
                # there is no seat to tell him about, and it may still lapse.
                _emit_coach_booked(session, cs, enrolment)
        except Exception:
            pass
        n += 1
    return n


def cancel_enrolment(session, *, club_id, class_session_id, user_id, actor_user_id=None,
                     role=None):
    """Cancel an enrolment and auto-promote the earliest waitlisted player (FIFO). Never
    exceeds capacity (we only promote when a confirmed seat actually frees)."""
    cs = _session_row(session, club_id, class_session_id, lock=True)
    if not cs:
        return _err("SESSION_NOT_FOUND", 404)
    row = session.execute(
        text("SELECT id, status, order_id FROM diary.enrolment "
             "WHERE class_session_id=:cs AND user_id=:u"),
        {"cs": class_session_id, "u": user_id},
    ).mappings().first()
    if not row or row["status"] in ("cancelled",):
        return _err("ENROLMENT_NOT_FOUND", 404)

    # A member/guest may NOT cancel a seat once the class has STARTED — mirrors cancel_booking:
    # otherwise a delivered-but-owed seat could be cancelled after the fact, voiding its owed order
    # and erasing the debt. Admins/coaches may still cancel a started seat (paid orders keep the
    # separate-refund prompt). Waitlisted seats hold no debt, so this only guards a live seat.
    if (role in ("member", "guest") and row["status"] in ("enrolled", "held")
            and _parse_dt(cs["starts_at"]) <= datetime.now(timezone.utc)):
        return _err("CANNOT_CANCEL_STARTED", 409)
    # THE COACHES' CONTRACT: a coach may take a client out of a class until it ENDS, never after —
    # cancelling the seat voids its charge, so on a class that ran it un-bills a delivered session.
    # A seat that should not be charged is WRITTEN OFF instead (with a reason, on the record).
    if ((role or "") == "coach" and row["status"] != "waitlisted"
            and _parse_dt(cs["ends_at"]) <= datetime.now(timezone.utc)):
        return _err("CLASS_ENDED", 409,
                    message="This class has ended, so the seat can no longer be cancelled. "
                            "Write the charge off instead, or ask the club office.")

    was_enrolled = row["status"] == "enrolled"
    session.execute(
        text("UPDATE diary.enrolment SET status='cancelled', updated_at=now() WHERE id=:id"),
        {"id": row["id"]},
    )

    # Drop the debt for a cancelled class: void the UNPAID order so it doesn't linger as 'owed'
    # (mirrors cancel_booking; void_order no-ops on a PAID order — that stays for the refund path).
    if row.get("order_id"):
        try:
            from billing.statement import void_order
            void_order(session, club_id=club_id, order_id=row["order_id"], reason="class cancelled")
        except Exception:
            log.debug("class order void skipped", exc_info=False)

    # Token credit-back (docs/specs/02): if this enrolment was settled by a prepaid CLASS token,
    # return it to the wallet. Idempotent per (wallet, enrolment) — a re-cancel credits nothing.
    try:
        from diary.bookings import _credit_token_guarded
        _credit_token_guarded(session, club_id=club_id, booking_id=str(row["id"]),
                              reason="enrolment cancelled")
    except Exception:
        pass

    promoted = None
    if was_enrolled:
        promoted = _promote_waitlist(session, club_id=club_id, cs=cs)
    return {"ok": True, "promoted": promoted}


def _order_is_paid(session, order_id):
    """True if this order is settled. Guarded -> False, the safe direction: an unreadable order is
    treated as unpaid, so the worst case is voiding an owed order rather than skipping a refund."""
    if not order_id:
        return False
    try:
        return session.execute(
            text('SELECT status FROM billing."order" WHERE id = :o'), {"o": str(order_id)},
        ).scalar() == "paid"
    except Exception:
        return False


def _order_is_live(session, order_id):
    """True if this order still represents real money (open / awaiting_payment / paid). A voided or
    written-off order is DEAD — a stale enrolment.order_id pointing at one must never be mistaken for
    'already billed'. Guarded: on any read failure assume LIVE, so a hiccup can only ever cause a
    refused double-bill, never a silent free seat."""
    if not order_id:
        return False
    try:
        st = session.execute(
            text('SELECT status FROM billing."order" WHERE id = :o'), {"o": str(order_id)}).scalar()
    except Exception:
        return True
    return st in ("open", "awaiting_payment", "paid", "part_refunded")


def _bill_promoted_enrolment(session, *, club_id, cs, enrol):
    """Bill a seat just promoted off the waitlist — the waitlist itself never billed. A 'token' intent
    draws a still-matching prepaid class wallet (else falls back to at-court rather than rejecting a
    promotion). Guarded — a billing hiccup never blocks the promotion.

    Returns {"held": bool} — True when the seat was billed ONLINE and is therefore reserved pending
    payment rather than confirmed, so the caller defers the confirmation.

    AN 'ONLINE' INTENT IS NO LONGER SILENTLY REWRITTEN TO AT-COURT. It used to be, on the reasoning
    that an async promotion can't drive a checkout — but on a class the club sells CARD-ONLY that
    handed out a confirmed seat plus a "you're enrolled" email against an owed order that nobody
    could collect, straight past the payment gate `enrol` enforces two functions up. It is the same
    seat, sold the same way, so it gets the same treatment as the online enrol path: an
    awaiting_payment order, a held seat, and the confirmation deferred until the charge lands
    (confirm_paid_enrolments). If the hold lapses unpaid, release_expired_enrolments frees it and
    promotes the next person — which is exactly what should happen to an unpaid seat.

    A class that DOES accept at-court still converts, because there the club really can collect at
    the desk and a held seat would just be friction."""
    # ALREADY-BILLED GUARD — must test that the linked order is still LIVE, not merely that a
    # order_id is present. Cancelling an enrolment VOIDS its order but leaves enrolment.order_id
    # pointing at the dead row (nothing in the repo NULLs it). Re-enrolling into a now-full class
    # reactivates that same row as 'waitlisted' with the stale id, so a non-NULL test made promotion
    # skip billing entirely: seat enrolled, confirmation email sent, NOTHING charged and no coach
    # commission — a silent free class. Only a live order means "already billed".
    if enrol.get("order_id") and _order_is_live(session, enrol.get("order_id")):
        return {"held": False}
    mode = enrol.get("settlement_mode") or "at_court"
    if mode == "online":
        # Only downgrade to "collect at the desk" when this class actually OFFERS that.
        pm = _class_payment_modes(session, club_id, cs)
        if pm is None or "at_court" in pm:
            mode = "at_court"
    payer = enrol.get("payer_user_id") or enrol.get("user_id")
    audience = enrol.get("audience") or "member"
    enrol_id = str(enrol["id"])
    token_wallet = None
    if mode == "token":
        try:
            from diary.bookings import _match_token_wallet_guarded
            token_wallet = _match_token_wallet_guarded(
                session, club_id=club_id, user_id=payer, booking_type="class",
                duration_minutes=None, coach_user_id=cs["coach_user_id"],
                product_id=_class_product_for_session(session, club_id, cs))  # coach+product-scoped pack
        except Exception:
            token_wallet = None
        if token_wallet is None:
            mode = "at_court"                    # intended a token but none left → owe it, don't reject
    try:
        order = _create_order_guarded(
            session, club_id=club_id, user_id=payer, booking_id=None, booking_type="class",
            settlement_mode=mode, parties=[], resource_id=cs["resource_id"],
            starts_at=cs["starts_at"], ends_at=cs["ends_at"], enrolment_id=enrol_id,
            audience=audience, token_wallet=token_wallet, token_ref=enrol_id,
            price_id=_class_effective_price_id(session, club_id, cs))   # THIS class's own rate
        if order.get("order_id"):
            session.execute(
                text("UPDATE diary.enrolment SET order_id=:o WHERE id=:id"),
                {"o": order["order_id"], "id": enrol_id})
        if mode == "online":
            # Reserve, don't confirm. held_until puts the seat on exactly the same lazy-expiry rails
            # as an online self-enrolment, so an unpaid promotion frees the seat for the next player.
            session.execute(
                text("UPDATE diary.enrolment SET settlement_mode='online', "
                     "held_until = now() + make_interval(mins => :m), updated_at=now() "
                     "WHERE id=:id"),
                {"m": ONLINE_HOLD_MINUTES, "id": enrol_id})
            return {"held": True}
    except Exception:
        log.debug("promoted-enrolment billing skipped", exc_info=False)
    return {"held": False}


def _promote_waitlist(session, *, club_id, cs):
    """Promote the earliest waitlisted enrolment to enrolled IFF a seat is free, and bill the seat
    (the waitlist itself didn't). Runs under the session lock the caller holds."""
    capacity = cs["capacity"] or 0
    if capacity:
        enrolled = _enrolled_count(session, cs["id"])
        if enrolled >= capacity:
            return None
    nxt = session.execute(
        text("SELECT id, user_id, order_id, payer_user_id, settlement_mode, audience "
             "FROM diary.enrolment WHERE class_session_id=:cs AND status='waitlisted' "
             "ORDER BY waitlist_seq LIMIT 1"),
        {"cs": cs["id"]},
    ).mappings().first()
    if not nxt:
        return None
    session.execute(
        text("UPDATE diary.enrolment SET status='enrolled', updated_at=now() WHERE id=:id"),
        {"id": nxt["id"]},
    )
    billed = _bill_promoted_enrolment(session, club_id=club_id, cs=cs, enrol=nxt) or {}
    enrolment = _enrolment_dict(session, nxt["id"])
    events.emit("waitlist_slot_open", _payload(cs, enrolment))
    if billed.get("held"):
        # The seat is RESERVED pending payment on a card-only class — say exactly that. Emitting
        # class_enrolled here would tell the player they were in while their order sat unpaid; the
        # real confirmation fires from confirm_paid_enrolments when the charge lands.
        events.emit("class_seat_awaiting_payment", _payload(cs, enrolment))
    else:
        events.emit("class_enrolled", _payload(cs, enrolment))
        _emit_coach_booked(session, cs, enrolment)
    return str(nxt["id"])


def release_expired_enrolments(session, *, club_id, class_session_id=None):
    """Lazy expiry of UNPAID online class seats — the class analogue of release_expired_holds for
    courts. An 'online' enrolment holds its seat (status='enrolled') the moment it's created, stamped
    with held_until; if the client abandons the Yoco checkout the seat would otherwise sit unpaid
    forever. Here we cancel each enrolment whose hold lapsed AND whose order is STILL awaiting_payment
    (a seat that got paid — or was manually collected/converted — is NEVER touched), void the pending
    order, and promote the waitlist into the freed seat. Runs at the top of the class read + enrol
    paths (session_scope commits), so freed seats reappear with no cron. Returns the count released."""
    where = ["e.club_id = :c", "e.status = 'enrolled'", "e.held_until IS NOT NULL",
             "e.held_until < now()", "o.status = 'awaiting_payment'"]
    params = {"c": club_id}
    if class_session_id:
        where.append("e.class_session_id = :cs")
        params["cs"] = class_session_id
    rows = session.execute(
        text('SELECT e.id, e.class_session_id FROM diary.enrolment e '
             'JOIN billing."order" o ON o.id = e.order_id '
             'WHERE ' + " AND ".join(where)),
        params,
    ).mappings().all()
    if not rows:
        return 0
    # Group by session so we lock each session once and promote AFTER freeing all its lapsed seats.
    by_session = {}
    for r in rows:
        by_session.setdefault(r["class_session_id"], []).append(r["id"])
    released = 0
    for cs_id, enrol_ids in by_session.items():
        cs = _session_row(session, club_id, cs_id, lock=True)
        if not cs:
            continue
        for eid in enrol_ids:
            oid = session.execute(
                text("SELECT order_id FROM diary.enrolment WHERE id=:id"), {"id": eid}).scalar()
            session.execute(
                text("UPDATE diary.enrolment SET status='cancelled', held_until=NULL, "
                     "updated_at=now() WHERE id=:id"),
                {"id": eid})
            # Void the still-unpaid order (void_order no-ops if it somehow got paid between the
            # SELECT above and here — the paid seat then simply stays cancelled-but-that-won't-happen).
            if oid:
                try:
                    from billing.statement import void_order
                    void_order(session, club_id=club_id, order_id=oid,
                               reason="online class hold expired (unpaid)")
                except Exception:
                    log.debug("expired-hold order void skipped", exc_info=False)
            released += 1
        # A freed seat may let a waitlisted player in — billed as an owed at-court seat (async
        # promotion can't drive an online checkout), exactly as a normal cancellation would.
        _promote_waitlist(session, club_id=club_id, cs=cs)
    return released


def list_sessions(session, *, club_id, date_from=None, date_to=None, resource_id=None):
    """Class sessions with capacity + spots_left (docs/03 §8 GET /classes)."""
    # Lazy expiry (mirrors courts releasing holds inside compute_availability): free any lapsed
    # unpaid-online seats first so spots_left reflects real availability without a cron.
    release_expired_enrolments(session, club_id=club_id)
    where = ["cs.club_id = :c", "cs.status = 'scheduled'"]
    params = {"c": club_id}
    if date_from:
        where.append("cs.starts_at >= :df"); params["df"] = date_from
    if date_to:
        # date_to is usually a bare day (YYYY-MM-DD); a naked "<=" coerces it to 00:00 and drops every
        # intraday session (a single-day query then matches ONLY 00:00 sessions → classes never show).
        # Inclusive day: everything before the START of the day AFTER date_to.
        where.append("cs.starts_at < CAST(:dt AS date) + INTERVAL '1 day'"); params["dt"] = date_to
    if resource_id:
        where.append("cs.resource_id = :rid"); params["rid"] = resource_id
    rows = session.execute(
        text("SELECT cs.id, cs.resource_id, r.name AS class_name, cs.coach_user_id, "
             "       cs.starts_at, cs.ends_at, cs.capacity, cs.price_id, pp.id AS product_id, "
             "       pr.amount_minor AS price_minor, pp.payment_modes AS payment_modes, "
             "       cu.first_name AS coach_first, cu.surname AS coach_surname, "
             "       cp.display_name AS coach_display, "
             "       (SELECT count(*) FROM diary.enrolment e "
             "          WHERE e.class_session_id = cs.id AND e.status='enrolled') AS enrolled, "
             "       (SELECT count(*) FROM diary.enrolment e "
             "          WHERE e.class_session_id = cs.id AND e.status='waitlisted') AS waitlisted "
             "FROM diary.class_session cs "
             "LEFT JOIN diary.resource r ON r.id = cs.resource_id "
             "LEFT JOIN billing.price pr ON pr.id = cs.price_id "
             "LEFT JOIN billing.product pp ON pp.id = pr.product_id "
             "LEFT JOIN iam.user cu ON cu.id = cs.coach_user_id "
             "LEFT JOIN iam.coach_profile cp ON cp.user_id = cs.coach_user_id "
             "       AND cp.club_id = cs.club_id "
             "WHERE " + " AND ".join(where) + " ORDER BY cs.starts_at"),
        params,
    ).mappings().all()
    out = []
    for r in rows:
        d = dict(r)
        cap = d.get("capacity") or 0
        d["spots_left"] = max(cap - (d["enrolled"] or 0), 0) if cap else None
        d["coach_name"] = (d.pop("coach_display", None)
                           or " ".join(x for x in (d.pop("coach_first", None),
                                                   d.pop("coach_surname", None)) if x).strip()
                           or None)
        d.pop("coach_first", None); d.pop("coach_surname", None); d.pop("coach_display", None)
        for k in ("id", "resource_id", "coach_user_id", "price_id", "product_id"):
            if d.get(k) is not None:
                d[k] = str(d[k])
        for k in ("starts_at", "ends_at"):
            if d.get(k) is not None:
                d[k] = d[k].isoformat()
        out.append(d)
    return out


def _enrolment_dict(session, enrol_id):
    row = session.execute(
        text("SELECT id, club_id, class_session_id, user_id, status, order_id, enrolled_at "
             "FROM diary.enrolment WHERE id=:id"),
        {"id": enrol_id},
    ).mappings().first()
    if not row:
        return None
    d = dict(row)
    for k in ("id", "club_id", "class_session_id", "user_id", "order_id"):
        if d.get(k) is not None:
            d[k] = str(d[k])
    if d.get("enrolled_at") is not None:
        d["enrolled_at"] = d["enrolled_at"].isoformat()
    return d


def _payload(cs, enrolment):
    return {
        "club_id": str(cs["club_id"]),
        "user_id": (enrolment or {}).get("user_id"),
        "class_session_id": str(cs["id"]),
        "starts_at": cs["starts_at"].isoformat() if hasattr(cs["starts_at"], "isoformat") else cs["starts_at"],
        "ends_at": cs["ends_at"].isoformat() if hasattr(cs["ends_at"], "isoformat") else cs["ends_at"],
    }


def _emit_coach_booked(session, cs, enrolment):
    """Tell the class's COACH that a seat was taken, addressed to him.

    THE ONE PLACE a class tells its coach — the mirror of `_emit_coach_booked` for lessons. No class
    event was ever addressed to him: he only ever saw a blind copy of the player's own receipt, which
    is written for them. Best-effort; a notification must never break an enrolment."""
    try:
        coach_uid = (cs or {}).get("coach_user_id")
        if not coach_uid:
            return
        payload = _payload(cs, enrolment)
        payload["user_id"] = str(coach_uid)          # route it to the COACH, not the player
        payload["class_name"] = _class_display_name(session, cs)
        payload["player_name"] = _player_name(session, (enrolment or {}).get("user_id"))
        payload["spots_left"] = max(0, int(cs.get("capacity") or 0)
                                    - _enrolled_count(session, cs["id"])) if cs.get("capacity") else None
        events.emit("class_booked", payload)
    except Exception:
        log.debug("coach class_booked emit failed", exc_info=False)


def _class_display_name(session, cs):
    """The class's CURRENT name — via the durable product link, never the resource's own (which can
    lag a service rename). Guarded -> the resource name."""
    try:
        pid = _class_product_for_session(session, cs["club_id"], cs)
        if pid:
            n = session.execute(text("SELECT name FROM billing.product WHERE id = :p"),
                                {"p": str(pid)}).scalar()
            if n:
                return n
    except Exception:
        pass
    try:
        return session.execute(text("SELECT name FROM diary.resource WHERE id = :r"),
                               {"r": str(cs["resource_id"])}).scalar()
    except Exception:
        return None


def _player_name(session, user_id):
    """The player's display name for the coach's notification. Guarded -> None."""
    if not user_id:
        return None
    try:
        return session.execute(
            text("SELECT NULLIF(TRIM(CONCAT_WS(' ', first_name, surname)), '') "
                 'FROM iam."user" WHERE id = CAST(:u AS uuid)'), {"u": str(user_id)},
        ).scalar()
    except Exception:
        return None


# ===========================================================================
# class TYPES (admin/coach create) + session SCHEDULING + roster/attendance.
#
# A "class type" is the template a member enrols in occurrences of:
#   diary.resource(kind='class', coach_user_id, capacity)
#   + billing.product(kind='class', coach_user_id)
#   + billing.price(audience='any', unit='per_session', duration_minutes).
# Scheduling generates diary.class_session rows (one per occurrence), idempotent on
# (resource_id, starts_at) so re-running a schedule skips duplicates. Enrolment +
# waitlist + promotion are the existing functions above — unchanged.
# ===========================================================================

_TZ_CACHE = {}


def _club_tz(session, club_id):
    """The club's IANA timezone (default Africa/Johannesburg). Cached per club_id."""
    key = str(club_id)
    if key in _TZ_CACHE:
        return _TZ_CACHE[key]
    tz_name = session.execute(
        text("SELECT timezone FROM club.club WHERE id = :c"), {"c": club_id},
    ).scalar() or "Africa/Johannesburg"
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(tz_name)
    except Exception:
        from datetime import timezone as _utc
        tz = _utc.utc
    _TZ_CACHE[key] = tz
    return tz


def _club_currency(session, club_id):
    return session.execute(
        text("SELECT currency_code FROM club.club WHERE id = :c"), {"c": club_id},
    ).scalar() or "ZAR"


def _parse_time(s):
    """'HH:MM' (or 'HH:MM:SS') -> datetime.time. Raises ValueError on a bad value."""
    parts = str(s).strip().split(":")
    hh = int(parts[0]); mm = int(parts[1]) if len(parts) > 1 else 0
    ss = int(parts[2]) if len(parts) > 2 else 0
    return _time(hour=hh, minute=mm, second=ss)


def _parse_date(s):
    """'YYYY-MM-DD' -> datetime.date."""
    return datetime.strptime(str(s).strip()[:10], "%Y-%m-%d").date()


def class_type_dict(session, *, club_id, resource_id):
    """The {resource_id,name,coach_user_id,capacity,price_id,price_amount_minor,
    duration_minutes} contract shape for one class type, or None."""
    # Resolve the product by the DURABLE link (resource.product_id), never a name join, and DISPLAY
    # the product's current name — so a service rename can't blank the price or show a stale name.
    row = session.execute(
        text("""
            SELECT r.id AS resource_id, COALESCE(p.name, r.name) AS name,
                   r.coach_user_id, r.capacity,
                   pr.id AS price_id, pr.amount_minor AS price_amount_minor,
                   pr.duration_minutes
            FROM diary.resource r
            LEFT JOIN billing.product p
                   ON p.club_id = r.club_id AND p.kind = 'class' AND p.active = true
                  AND (p.id = r.product_id
                       OR (r.product_id IS NULL
                           AND p.coach_user_id IS NOT DISTINCT FROM r.coach_user_id
                           AND lower(p.name) = lower(r.name)))
            LEFT JOIN billing.price pr
                   ON pr.product_id = p.id AND pr.club_id = p.club_id AND pr.active = true
            WHERE r.club_id = :c AND r.id = :r AND r.kind = 'class'
            ORDER BY pr.created_at
            LIMIT 1
        """),
        {"c": club_id, "r": resource_id},
    ).mappings().first()
    if not row:
        return None
    d = dict(row)
    for k in ("resource_id", "coach_user_id", "price_id"):
        if d.get(k) is not None:
            d[k] = str(d[k])
    return d


def create_class_type(session, *, club_id, name, capacity, price_amount_minor,
                      duration_minutes, coach_user_id=None, description=None):
    """Create a class type = resource(kind='class') + product(kind='class') + price.
    Returns {class:{...}}. Plain SQL (we don't import billing modules — docs lane rules).

    A class MUST have a coach: every enrolment pays the coach who runs it (owner rule 2026-07), so
    without a coach the class's revenue can't attribute (no commission / arrears). Raise
    ValueError('COACH_REQUIRED') when it's missing/empty (the route/UI provide + validate it)."""
    if not name:
        return _err("NAME_REQUIRED", 400)
    if not coach_user_id or not str(coach_user_id).strip():
        raise ValueError("COACH_REQUIRED")
    cap = int(capacity or 0)
    dur = int(duration_minutes or 0)
    amt = int(price_amount_minor or 0)
    rid = session.execute(
        text("INSERT INTO diary.resource (club_id, kind, name, coach_user_id, capacity) "
             "VALUES (:c, 'class', :n, :coach, :cap) RETURNING id"),
        {"c": club_id, "n": name, "coach": coach_user_id, "cap": cap},
    ).scalar_one()
    pid = session.execute(
        text("INSERT INTO billing.product (club_id, kind, name, description, coach_user_id, "
             "active) VALUES (:c, 'class', :n, :d, :coach, true) RETURNING id"),
        {"c": club_id, "n": name, "d": description, "coach": coach_user_id},
    ).scalar_one()
    # LINK THE RESOURCE TO ITS PRODUCT AT BIRTH — the same explicit allocation courts use. Without
    # it, every later lookup had to JOIN ON NAMES, and renaming the service (which updates only
    # billing.product.name) silently orphaned the class: price_id NULL, then a kind-level fallback
    # billed it at another class's rate under another class's payment rules.
    session.execute(
        text("UPDATE diary.resource SET product_id = :p, updated_at = now() WHERE id = :r"),
        {"p": pid, "r": rid},
    )
    price_id = session.execute(
        text("INSERT INTO billing.price (club_id, product_id, audience, amount_minor, "
             "currency_code, unit, duration_minutes, active) "
             "VALUES (:c, :p, 'any', :amt, :cur, 'per_session', :dur, true) RETURNING id"),
        {"c": club_id, "p": pid, "amt": amt, "cur": _club_currency(session, club_id),
         "dur": dur},
    ).scalar_one()
    return {"ok": True, "class": {
        "resource_id": str(rid), "name": name,
        "coach_user_id": str(coach_user_id) if coach_user_id else None,
        "capacity": cap, "price_id": str(price_id),
        "price_amount_minor": amt, "duration_minutes": dur,
    }}


def list_class_types(session, *, club_id, coach_user_id=None):
    """List class types (one row per class resource) with the joined product/price + a count
    of upcoming non-cancelled sessions. Filter to a coach's own when coach_user_id is set."""
    where = ["r.club_id = :c", "r.kind = 'class'", "r.is_active = true"]
    params = {"c": club_id}
    if coach_user_id is not None:
        where.append("r.coach_user_id = :coach"); params["coach"] = coach_user_id
    # The backing product is resolved by the DURABLE link (diary.resource.product_id), NOT by a name
    # join. A class renamed in the service editor changes billing.product.name only; the old name
    # join (lower(p.name)=lower(r.name)) then matched NOTHING, so the class showed a blank price/
    # length ("—") and the STALE resource name in the diary while Services showed the new name — the
    # exact drift CLAUDE.md warns about. product_id first; a name+coach match is kept only as a
    # fallback for legacy rows that were never linked. The DISPLAY name is the product's current name
    # (COALESCE to the resource name for an unlinked legacy row).
    rows = session.execute(
        text("""
            SELECT r.id AS resource_id, COALESCE(p.name, r.name) AS name,
                   r.coach_user_id, r.capacity,
                   pr.id AS price_id, pr.amount_minor AS price_amount_minor,
                   pr.duration_minutes,
                   cu.first_name AS coach_first, cu.surname AS coach_surname,
                   cp.display_name AS coach_display,
                   (SELECT count(*) FROM diary.class_session cs
                      WHERE cs.club_id = r.club_id AND cs.resource_id = r.id
                        AND cs.status = 'scheduled' AND cs.starts_at >= now())
                       AS upcoming_sessions,
                   -- The courts this class's UPCOMING sessions hold (for the edit form's prefill).
                   (SELECT array_agg(DISTINCT csc.court_resource_id)
                      FROM diary.class_session cs2
                      JOIN diary.class_session_court csc ON csc.class_session_id = cs2.id
                      WHERE cs2.club_id = r.club_id AND cs2.resource_id = r.id
                        AND cs2.status = 'scheduled' AND cs2.starts_at >= now()
                        AND csc.court_resource_id IS NOT NULL) AS court_resource_ids
            FROM diary.resource r
            LEFT JOIN billing.product p
                   ON p.club_id = r.club_id AND p.kind = 'class' AND p.active = true
                  AND (p.id = r.product_id
                       OR (r.product_id IS NULL
                           AND p.coach_user_id IS NOT DISTINCT FROM r.coach_user_id
                           AND lower(p.name) = lower(r.name)))
            LEFT JOIN billing.price pr
                   ON pr.product_id = p.id AND pr.club_id = p.club_id AND pr.active = true
            LEFT JOIN iam.user cu ON cu.id = r.coach_user_id
            LEFT JOIN iam.coach_profile cp
                   ON cp.user_id = r.coach_user_id AND cp.club_id = r.club_id
            WHERE """ + " AND ".join(where) + """
            ORDER BY r.rank, r.name
        """),
        params,
    ).mappings().all()
    out = []
    seen = set()
    for r in rows:
        d = dict(r)
        if d["resource_id"] in seen:  # one row per resource even if >1 price
            continue
        seen.add(d["resource_id"])
        coach_name = (d.pop("coach_display", None)
                      or " ".join(x for x in (d.pop("coach_first", None),
                                              d.pop("coach_surname", None)) if x).strip()
                      or None)
        d["coach_name"] = coach_name
        d.pop("coach_first", None); d.pop("coach_surname", None); d.pop("coach_display", None)
        for k in ("resource_id", "coach_user_id", "price_id"):
            if d.get(k) is not None:
                d[k] = str(d[k])
        d["court_resource_ids"] = [str(x) for x in (d.get("court_resource_ids") or [])]
        out.append(d)
    return out


def _resource_for_schedule(session, *, club_id, resource_id):
    return session.execute(
        text("SELECT id, club_id, name, coach_user_id, capacity FROM diary.resource "
             "WHERE club_id = :c AND id = :r AND kind = 'class'"),
        {"c": club_id, "r": resource_id},
    ).mappings().first()


def _class_service_product_id(session, *, club_id, resource_id, name, coach_user_id):
    """The billing.product a class resource belongs to — THE durable link.

    Resolution order:
      1. `diary.resource.product_id` — the same explicit allocation courts use. Authoritative.
      2. A name+coach match (legacy rows created before the link existed) — and when that hits we
         BACKFILL resource.product_id so the class can never drift again.

    WHY: this used to be a NAME JOIN ONLY. Renaming a class service updates billing.product.name and
    nothing syncs diary.resource.name, so every session scheduled after a rename resolved to NO
    product -> price_id NULL -> the order fell back to a kind-level lookup and was billed at some
    OTHER class's rate under some other class's payment rules. Two live enrolments were billed
    'Adult beginner group' against 'Social Tennis' and 'Cardio Tennis'. A name is not an identifier.
    """
    try:
        pid = session.execute(
            text("SELECT product_id FROM diary.resource WHERE id = :r AND club_id = :c"),
            {"r": resource_id, "c": club_id},
        ).scalar()
        if pid:
            return str(pid)
    except Exception:
        pass
    row = session.execute(
        text("""
            SELECT p.id
            FROM billing.product p
            WHERE p.club_id = :c AND p.kind = 'class' AND p.active = true
              AND lower(p.name) = lower(:n)
              AND p.coach_user_id IS NOT DISTINCT FROM :coach
            ORDER BY p.created_at LIMIT 1
        """),
        {"c": club_id, "n": name, "coach": coach_user_id},
    ).mappings().first()
    if not row:
        return None
    # Self-heal: pin the link so a later rename can't break this class again.
    try:
        session.execute(
            text("UPDATE diary.resource SET product_id = :p, updated_at = now() "
                 "WHERE id = :r AND club_id = :c AND product_id IS NULL"),
            {"p": row["id"], "r": resource_id, "c": club_id},
        )
    except Exception:
        log.debug("class product backfill skipped", exc_info=False)
    return str(row["id"])


def _class_price_id(session, *, club_id, resource_id, name, coach_user_id):
    """(price_id, duration_minutes) for a class resource's own service — resolved through the
    durable product link, never a bare name join."""
    product_id = _class_service_product_id(session, club_id=club_id, resource_id=resource_id,
                                           name=name, coach_user_id=coach_user_id)
    if not product_id:
        return (None, None)
    row = session.execute(
        text("SELECT id, duration_minutes FROM billing.price "
             "WHERE club_id = :c AND product_id = :p AND active = true "
             "ORDER BY created_at LIMIT 1"),
        {"c": club_id, "p": product_id},
    ).mappings().first()
    return (str(row["id"]) if row else None,
            (row["duration_minutes"] if row else None))


def _reserve_court_for_class(session, *, club_id, court_resource_id, coach_user_id, name,
                             starts_at, ends_at):
    """Hold ONE physical court for a class occurrence by inserting a court-blocking diary.booking
    (booking_type='class'), so the court is reserved EXACTLY like a member court booking — same GiST
    exclusion, so it shows on the court grid and can't be double-booked. Returns the booking id, or
    None if the court is already busy at that time (savepoint-guarded so a clash never poisons the txn)."""
    try:
        with session.begin_nested():
            row = session.execute(
                text("INSERT INTO diary.booking (club_id, booking_type, resource_id, coach_user_id, "
                     "starts_at, ends_at, status, notes) "
                     "VALUES (:c, 'class', :r, :coach, :sa, :ea, 'confirmed', :notes) RETURNING id"),
                {"c": club_id, "r": court_resource_id, "coach": coach_user_id,
                 "sa": starts_at, "ea": ends_at, "notes": "Class: " + (name or "")},
            ).mappings().first()
            return str(row["id"])
    except IntegrityError:
        return None


def _free_courts(session, club_id, starts, ends, exclude=None):
    """Active courts with no held/confirmed booking and no time-off overlapping [starts, ends),
    ordered rank/name, minus `exclude` (a set of str ids). The set version of _first_free_court used
    by the class auto-repick so it can skip courts already held this occurrence AND courts another
    desired entry will claim."""
    exclude = exclude or set()
    rows = session.execute(
        text("SELECT id FROM diary.resource r "
             "WHERE r.club_id = :c AND r.kind = 'court' AND r.is_active = true "
             "  AND NOT EXISTS (SELECT 1 FROM diary.booking b "
             "      WHERE b.club_id = :c AND b.resource_id = r.id "
             "        AND b.status IN ('held','confirmed') "
             "        AND b.ends_at > :s AND b.starts_at < :e) "
             "  AND NOT EXISTS (SELECT 1 FROM diary.time_off t "
             "      WHERE t.club_id = :c AND t.resource_id = r.id "
             "        AND t.ends_at > :s AND t.starts_at < :e) "
             "ORDER BY r.rank, r.name"),
        {"c": club_id, "s": starts, "e": ends},
    ).scalars().all()
    return [str(x) for x in rows if str(x) not in exclude]


def _reserve_courts_for_class(session, *, club_id, court_resource_ids, coach_user_id, name,
                              starts_at, ends_at):
    """Reserve a LIST of desired courts for ONE class occurrence. For each desired court: try to hold
    it (GiST-guarded via _reserve_court_for_class); if it's BUSY, auto-repick a free court — the owner's
    rule. The repick PREFERS a free court that isn't another entry in the desired list (so substituting
    a busy court never cannibalises a court a later desired entry will legitimately claim); only if none
    such is free does it fall back to any free court. A desired court is DROPPED only when no court is
    free anywhere at that time.

    Returns a list of (court_resource_id, court_booking_id) actually reserved (order follows the desired
    list, substitutions in place). `used` stops the same court being held twice in one occurrence."""
    desired_set = {str(c) for c in court_resource_ids if c}
    reserved = []
    used = set()
    for desired in court_resource_ids:
        if not desired or str(desired) in used:
            continue
        court_id = str(desired)
        bid = _reserve_court_for_class(session, club_id=club_id, court_resource_id=desired,
                                       coach_user_id=coach_user_id, name=name,
                                       starts_at=starts_at, ends_at=ends_at)
        if bid is None:
            # Busy → prefer a free court OUTSIDE the desired list; else any free court not yet used.
            candidates = _free_courts(session, club_id, starts_at, ends_at, exclude=used | desired_set)
            if not candidates:
                candidates = _free_courts(session, club_id, starts_at, ends_at, exclude=used)
            sub = candidates[0] if candidates else None
            if sub is None:
                continue                              # nothing free anywhere → drop this desired court
            bid = _reserve_court_for_class(session, club_id=club_id, court_resource_id=sub,
                                           coach_user_id=coach_user_id, name=name,
                                           starts_at=starts_at, ends_at=ends_at)
            if bid is None:
                continue
            court_id = sub
        used.add(court_id)
        reserved.append((court_id, bid))
    return reserved


def _coach_busy_at(session, *, club_id, coach_user_id, starts_at, ends_at, exclude_session_id=None):
    """True if the coach can't run a class at [starts_at, ends_at): they already RUN another scheduled
    class OR have a held/confirmed LESSON overlapping. This is the schedule-time half of the coach∩class
    guard (the lesson-side lives in diary.bookings._coach_class_conflict) — it stops a class being laid
    over the coach's own lesson. A class's OWN court-blocking booking (booking_type='class') is NOT a
    lesson, so it never counts the coach busy against itself. exclude_session_id skips the session being
    edited/re-scheduled."""
    if not coach_user_id:
        return False
    class_clash = session.execute(
        text("SELECT 1 FROM diary.class_session "
             "WHERE club_id = :c AND coach_user_id = :u AND status = 'scheduled' "
             "  AND ends_at > :s AND starts_at < :e "
             "  AND (CAST(:excl AS uuid) IS NULL OR id <> CAST(:excl AS uuid)) LIMIT 1"),
        {"c": club_id, "u": coach_user_id, "s": starts_at, "e": ends_at,
         "excl": str(exclude_session_id) if exclude_session_id else None},
    ).first()
    if class_clash:
        return True
    # A lesson they DELIVER, or a court they hold THEMSELVES. The court half matters because a coach's
    # own court booking sits on the court's resource and collides with nothing else the coach has —
    # without it a class could be laid straight over a court the coach is personally playing on.
    # A class's own court-blocking rows are booking_type='class', so they never count here.
    booking_clash = session.execute(
        text("SELECT 1 FROM diary.booking "
             "WHERE club_id = :c AND status IN ('held','confirmed') "
             "  AND ends_at > :s AND starts_at < :e "
             "  AND ((booking_type = 'lesson' AND coach_user_id = CAST(:u AS uuid)) "
             "    OR (booking_type = 'court'  AND booked_by_user_id = CAST(:u AS uuid))) LIMIT 1"),
        {"c": club_id, "u": str(coach_user_id), "s": starts_at, "e": ends_at},
    ).first()
    return bool(booking_clash)


def _valid_court(session, *, club_id, court_resource_id):
    return bool(session.execute(
        text("SELECT 1 FROM diary.resource WHERE club_id=:c AND id=:r "
             "AND kind='court' AND is_active=true"),
        {"c": club_id, "r": court_resource_id},
    ).first())


def schedule_sessions(session, *, club_id, resource_id, weekdays=None, start_time=None,
                      date_from=None, date_until=None, dates=None, duration_minutes=None,
                      capacity=None, price_id=None, court_resource_id=None,
                      court_resource_ids=None):
    """Generate diary.class_session rows for a class resource. Two modes:
      recurring: {weekdays:[0-6], start_time:'HH:MM', date_from, date_until}
      one-off:   {dates:['YYYY-MM-DD'], start_time:'HH:MM'}
    Idempotent on (resource_id, starts_at) — an existing session at that start is skipped.
    coach_user_id + (default) capacity + price come from the class type. When court_resource_ids is
    given (a list; the legacy scalar court_resource_id is accepted as a 1-element list), EACH
    occurrence reserves those courts — a busy court is auto-repicked to another free court (owner's
    rule); an occurrence is skipped (court_busy) only when courts were desired but NONE is free
    anywhere at that time. Before creating an occurrence the coach must be FREE (no overlapping class
    or held/confirmed lesson) — else it's skipped (coach_busy).
    Returns {created, skipped, court_busy, coach_busy}."""
    res = _resource_for_schedule(session, club_id=club_id, resource_id=resource_id)
    if not res:
        return _err("CLASS_NOT_FOUND", 404)

    # Normalise the desired courts (list preferred; scalar kept for back-compat = 1-element list).
    courts = []
    if court_resource_ids:
        courts = [c for c in court_resource_ids if c]
    elif court_resource_id:
        courts = [court_resource_id]

    # Validate each linked court belongs to this club and is a real, active court.
    for c in courts:
        if not _valid_court(session, club_id=club_id, court_resource_id=c):
            return _err("COURT_NOT_FOUND", 404)

    default_price_id, price_dur = _class_price_id(
        session, club_id=club_id, resource_id=resource_id,
        name=res["name"], coach_user_id=res["coach_user_id"])
    eff_price_id = price_id or default_price_id
    eff_capacity = int(capacity) if capacity is not None else int(res["capacity"] or 0)
    eff_dur = int(duration_minutes) if duration_minutes else int(price_dur or 0)
    if not eff_dur:
        return _err("DURATION_REQUIRED", 400)

    tz = _club_tz(session, club_id)
    try:
        st = _parse_time(start_time) if start_time else None
    except (ValueError, TypeError, IndexError):
        return _err("BAD_START_TIME", 400)

    # Build the list of local-date occurrences.
    occ_dates = []
    if dates:
        try:
            occ_dates = [_parse_date(d) for d in dates]
        except (ValueError, TypeError):
            return _err("BAD_DATES", 400)
    elif weekdays is not None and date_from and date_until:
        try:
            d0 = _parse_date(date_from); d1 = _parse_date(date_until)
        except (ValueError, TypeError):
            return _err("BAD_DATE_RANGE", 400)
        wd = {int(w) for w in weekdays}  # 0=Mon..6=Sun (Python weekday())
        cur = d0
        guard = 0
        while cur <= d1 and guard < 1000:
            if cur.weekday() in wd:
                occ_dates.append(cur)
            cur += timedelta(days=1)
            guard += 1
    else:
        return _err("SCHEDULE_SPEC_REQUIRED", 400)

    if st is None:
        return _err("START_TIME_REQUIRED", 400)

    created = 0
    skipped = 0
    court_busy = 0
    coach_busy = 0
    for d in occ_dates:
        starts_at = datetime(d.year, d.month, d.day, st.hour, st.minute, st.second, tzinfo=tz)
        ends_at = starts_at + timedelta(minutes=eff_dur)
        exists = session.execute(
            # A CANCELLED session is not "already there". It used to count, so a class cancelled by
            # mistake could never be scheduled again at its own time — the request was skipped
            # silently and the coach was left with a hole in the term he could not fill.
            text("SELECT 1 FROM diary.class_session "
                 "WHERE club_id = :c AND resource_id = :r AND starts_at = :sa "
                 "  AND status <> 'cancelled'"),
            {"c": club_id, "r": resource_id, "sa": starts_at},
        ).first()
        if exists:
            skipped += 1
            continue
        # The coach must be free — no overlapping class or held/confirmed lesson. Skip the occurrence
        # otherwise so a class is never laid over the coach's own lesson (neither can be double-booked).
        if _coach_busy_at(session, club_id=club_id, coach_user_id=res["coach_user_id"],
                          starts_at=starts_at, ends_at=ends_at):
            coach_busy += 1
            continue
        # Reserve the desired courts FIRST (busy → auto-repick another free court). If courts were
        # desired but NONE is free anywhere, skip the whole occurrence (court_busy) — a class that
        # needs a court can't run without one (mirrors the old single-court skip). No shadow booking
        # is written when the reserve list comes back empty.
        court_rows = []
        if courts:
            court_rows = _reserve_courts_for_class(
                session, club_id=club_id, court_resource_ids=courts,
                coach_user_id=res["coach_user_id"], name=res["name"],
                starts_at=starts_at, ends_at=ends_at)
            if not court_rows:
                court_busy += 1
                continue
        first_court = court_rows[0][0] if court_rows else None
        first_bid = court_rows[0][1] if court_rows else None
        sid = session.execute(
            text("INSERT INTO diary.class_session (club_id, resource_id, coach_user_id, "
                 "starts_at, ends_at, capacity, price_id, status, court_resource_id, court_booking_id) "
                 "VALUES (:c, :r, :coach, :sa, :ea, :cap, :pid, 'scheduled', :court, :cbid) RETURNING id"),
            {"c": club_id, "r": resource_id, "coach": res["coach_user_id"],
             "sa": starts_at, "ea": ends_at, "cap": eff_capacity, "pid": eff_price_id,
             "court": first_court, "cbid": first_bid},
        ).scalar_one()
        for court_id, bid in court_rows:
            session.execute(
                text("INSERT INTO diary.class_session_court (club_id, class_session_id, "
                     "court_resource_id, court_booking_id) VALUES (:c, :cs, :court, :bid)"),
                {"c": club_id, "cs": sid, "court": court_id, "bid": bid},
            )
        created += 1
    return {"ok": True, "created": created, "skipped": skipped,
            "court_busy": court_busy, "coach_busy": coach_busy}


# _class_product_for_resource (a NAME-based product lookup) was DELETED 2026-07-26. It was the last
# name-based class resolver, and its only caller (update_class_type) now uses the durable
# _class_service_product_id (resource.product_id). A class's identity is its product_id link, never
# its name — so nothing may look a class up by name again.


def _cancel_session_court_booking(session, *, club_id, booking_id, reason="class court reassigned"):
    if not booking_id:
        return
    session.execute(
        text("UPDATE diary.booking SET status='cancelled', cancelled_at=now(), "
             "cancellation_reason=:reason, updated_at=now() WHERE club_id=:c AND id=:id"),
        {"c": club_id, "id": str(booking_id), "reason": reason},
    )


def update_class_type(session, *, club_id, resource_id, coach_user_id, name=None,
                      capacity=None, description=None, court_resource_ids=None,
                      court_resource_id=None):
    """Edit a class type. coach_user_id is REQUIRED (a class must attribute to a coach — commission /
    arrears). Changing the coach updates, IN LOCKSTEP: diary.resource.coach_user_id, the class's
    billing.product(kind='class').coach_user_id (so commission attributes to the new coach), and every
    FUTURE class_session.coach_user_id + those sessions' shadow court bookings' coach_user_id.
    Changing courts re-reserves every FUTURE session onto the new court list (cancel old holds, reserve
    new — with the same auto-repick). Best-effort: reports (never hard-fails on) any future session at
    which the new coach is already busy. Returns {class, coach_conflicts:[iso,...]}."""
    if not coach_user_id or not str(coach_user_id).strip():
        raise ValueError("COACH_REQUIRED")
    res = _resource_for_schedule(session, club_id=club_id, resource_id=resource_id)
    if not res:
        return _err("CLASS_NOT_FOUND", 404)
    new_coach = str(coach_user_id)
    old_name = res["name"]
    new_name = name if name is not None else old_name
    new_capacity = int(capacity) if capacity is not None else int(res["capacity"] or 0)

    # Resolve the backing product BEFORE we change name/coach — via the DURABLE link
    # (diary.resource.product_id), not a name match, so a class already renamed in the service editor
    # (product.name changed, resource.name stale) still finds its product and stays in lockstep.
    prod_id = _class_service_product_id(session, club_id=club_id, resource_id=resource_id,
                                        name=old_name, coach_user_id=res["coach_user_id"])

    # 1) The class resource.
    session.execute(
        text("UPDATE diary.resource SET coach_user_id=:coach, name=:n, capacity=:cap, updated_at=now() "
             "WHERE club_id=:c AND id=:r AND kind='class'"),
        {"coach": new_coach, "n": new_name, "cap": new_capacity, "c": club_id, "r": resource_id},
    )
    # 2) The billing.product — coach LOCKSTEP (+ name/description so the join stays intact).
    if prod_id:
        session.execute(
            text("UPDATE billing.product SET coach_user_id=:coach, name=:n, "
                 "description=COALESCE(:d, description), updated_at=now() WHERE club_id=:c AND id=:p"),
            {"coach": new_coach, "n": new_name, "d": description, "c": club_id, "p": prod_id},
        )
    # 3) Future sessions' coach + their shadow court bookings' coach (link table AND legacy scalar).
    session.execute(
        text("UPDATE diary.class_session SET coach_user_id=:coach, updated_at=now() "
             "WHERE club_id=:c AND resource_id=:r AND status='scheduled' AND starts_at >= now()"),
        {"coach": new_coach, "c": club_id, "r": resource_id},
    )
    session.execute(
        text("UPDATE diary.booking SET coach_user_id=:coach, updated_at=now() "
             "WHERE club_id=:c AND booking_type='class' AND status IN ('held','confirmed') "
             "  AND id IN (SELECT csc.court_booking_id FROM diary.class_session_court csc "
             "             JOIN diary.class_session cs ON cs.id = csc.class_session_id "
             "             WHERE cs.club_id=:c AND cs.resource_id=:r AND cs.status='scheduled' "
             "               AND cs.starts_at >= now() AND csc.court_booking_id IS NOT NULL)"),
        {"coach": new_coach, "c": club_id, "r": resource_id},
    )
    session.execute(   # legacy single-court sessions (scalar only, no link rows)
        text("UPDATE diary.booking SET coach_user_id=:coach, updated_at=now() "
             "WHERE club_id=:c AND booking_type='class' AND status IN ('held','confirmed') "
             "  AND id IN (SELECT cs.court_booking_id FROM diary.class_session cs "
             "             WHERE cs.club_id=:c AND cs.resource_id=:r AND cs.status='scheduled' "
             "               AND cs.starts_at >= now() AND cs.court_booking_id IS NOT NULL)"),
        {"coach": new_coach, "c": club_id, "r": resource_id},
    )

    # 4) Court reassignment (only when the caller sent a court spec — None = leave courts untouched).
    if court_resource_ids is not None or court_resource_id is not None:
        new_courts = []
        if court_resource_ids is not None:
            new_courts = [c for c in court_resource_ids if c]
        elif court_resource_id:
            new_courts = [court_resource_id]
        for c in new_courts:
            if not _valid_court(session, club_id=club_id, court_resource_id=c):
                return _err("COURT_NOT_FOUND", 404)
        future = session.execute(
            text("SELECT id, starts_at, ends_at FROM diary.class_session "
                 "WHERE club_id=:c AND resource_id=:r AND status='scheduled' AND starts_at >= now() "
                 "ORDER BY starts_at"),
            {"c": club_id, "r": resource_id},
        ).mappings().all()
        for fs in future:
            # Free every currently-held court for this session (link rows + legacy scalar), then drop
            # the link rows, then re-reserve the new list on the now-free slot.
            old_bids = session.execute(
                text("SELECT court_booking_id FROM diary.class_session_court "
                     "WHERE class_session_id=:cs AND court_booking_id IS NOT NULL"),
                {"cs": fs["id"]},
            ).scalars().all()
            for bid in old_bids:
                _cancel_session_court_booking(session, club_id=club_id, booking_id=bid)
            scalar_old = session.execute(
                text("SELECT court_booking_id FROM diary.class_session WHERE id=:cs"),
                {"cs": fs["id"]},
            ).scalar()
            _cancel_session_court_booking(session, club_id=club_id, booking_id=scalar_old)
            session.execute(
                text("DELETE FROM diary.class_session_court WHERE class_session_id=:cs"),
                {"cs": fs["id"]},
            )
            new_rows = _reserve_courts_for_class(
                session, club_id=club_id, court_resource_ids=new_courts,
                coach_user_id=new_coach, name=new_name,
                starts_at=fs["starts_at"], ends_at=fs["ends_at"]) if new_courts else []
            for court_id, bid in new_rows:
                session.execute(
                    text("INSERT INTO diary.class_session_court (club_id, class_session_id, "
                         "court_resource_id, court_booking_id) VALUES (:c, :cs, :court, :bid)"),
                    {"c": club_id, "cs": fs["id"], "court": court_id, "bid": bid},
                )
            session.execute(
                text("UPDATE diary.class_session SET court_resource_id=:court, court_booking_id=:bid, "
                     "updated_at=now() WHERE id=:cs"),
                {"court": (new_rows[0][0] if new_rows else None),
                 "bid": (new_rows[0][1] if new_rows else None), "cs": fs["id"]},
            )

    # 5) Best-effort conflict note: any future session where the new coach is now busy (excl. itself).
    conflicts = []
    future_all = session.execute(
        text("SELECT id, starts_at, ends_at FROM diary.class_session "
             "WHERE club_id=:c AND resource_id=:r AND status='scheduled' AND starts_at >= now()"),
        {"c": club_id, "r": resource_id},
    ).mappings().all()
    for fs in future_all:
        if _coach_busy_at(session, club_id=club_id, coach_user_id=new_coach,
                          starts_at=fs["starts_at"], ends_at=fs["ends_at"],
                          exclude_session_id=fs["id"]):
            conflicts.append(fs["starts_at"].isoformat() if hasattr(fs["starts_at"], "isoformat")
                             else str(fs["starts_at"]))

    updated = class_type_dict(session, club_id=club_id, resource_id=resource_id) or {}
    updated["court_resource_ids"] = _session_default_courts(session, club_id=club_id,
                                                            resource_id=resource_id)
    return {"ok": True, "class": updated, "coach_conflicts": conflicts}


def _session_default_courts(session, *, club_id, resource_id):
    """The court ids of the NEXT upcoming session of this class (a reasonable 'current default' for the
    editor to pre-fill). Reads the link table, falling back to the scalar. [] when none."""
    nxt = session.execute(
        text("SELECT id, court_resource_id FROM diary.class_session "
             "WHERE club_id=:c AND resource_id=:r AND status='scheduled' AND starts_at >= now() "
             "ORDER BY starts_at LIMIT 1"),
        {"c": club_id, "r": resource_id},
    ).mappings().first()
    if not nxt:
        return []
    rows = session.execute(
        text("SELECT court_resource_id FROM diary.class_session_court WHERE class_session_id=:cs "
             "ORDER BY created_at"),
        {"cs": nxt["id"]},
    ).scalars().all()
    if rows:
        return [str(x) for x in rows]
    return [str(nxt["court_resource_id"])] if nxt.get("court_resource_id") else []


def enrolment_story(session, *, club_id, enrolment_id, scope, user_id=None):
    """The unified transaction record for a CLASS enrolment — the class sibling of booking_story, in the
    SAME shape (summary + charge + chronological log + action eligibility) so the one widget renders it.
    scope in client|coach|owner: client = the player OR their guardian; coach = a class they run; owner =
    any enrolment in the club. Returns None if not found / not visible to this viewer."""
    r = session.execute(
        text('SELECT e.id, e.status, e.class_session_id, e.user_id AS player_user_id, e.order_id, '
             '       e.settlement_mode, cs.starts_at, cs.ends_at, cs.coach_user_id, '
             '       res.name AS class_name, '
             "       COALESCE(cp.display_name, NULLIF(TRIM(COALESCE(cu.first_name,'')||' '||COALESCE(cu.surname,'')),'')) AS coach_name, "
             "       NULLIF(TRIM(COALESCE(pu.first_name,'')||' '||COALESCE(pu.surname,'')),'') AS player_name "
             'FROM diary.enrolment e '
             'JOIN diary.class_session cs ON cs.id = e.class_session_id '
             'LEFT JOIN diary.resource res ON res.id = cs.resource_id '
             'LEFT JOIN iam."user" cu ON cu.id = cs.coach_user_id '
             'LEFT JOIN iam.coach_profile cp ON cp.user_id = cs.coach_user_id AND cp.club_id = cs.club_id '
             'LEFT JOIN iam."user" pu ON pu.id = e.user_id '
             'WHERE e.id = :e AND e.club_id = :c'),
        {"e": str(enrolment_id), "c": str(club_id)},
    ).mappings().first()
    if not r:
        return None
    if scope == "client":
        if str(r["player_user_id"]) != str(user_id) and not is_guardian_of(session, user_id, r["player_user_id"]):
            return None
    elif scope == "coach":
        if str(r["coach_user_id"]) != str(user_id):
            return None
    # owner sees any enrolment in the club.
    from diary.bookings import _booking_charge, _event_log
    charge = _booking_charge(session, club_id, r["order_id"], r["settlement_mode"] or "at_court")
    log = _event_log(session, club_id, scope=scope,
                     user_id=(user_id if scope in ("client", "coach") else None),
                     order_id=r["order_id"], booking_id=None)
    status = r["status"]
    starts, ends = r["starts_at"], r["ends_at"]
    dur = int((ends - starts).total_seconds() // 60) if (starts and ends) else None
    is_future = bool(starts and starts > datetime.now(timezone.utc))
    is_you = (scope == "client" and str(r["player_user_id"]) == str(user_id))
    state = charge.get("state")
    # The coaching money for THIS seat (the coach's arrears line), exactly as coach_booking_story
    # carries it for a lesson — without it a coach could discount or write off a lesson but had no
    # way at all to amend a CLASS seat before the invoice went out. Accrue first (idempotent).
    arrears = None
    if scope == "coach":
        try:
            from billing.commission import accrue_arrears_for_club
            accrue_arrears_for_club(session, club_id=club_id)
        except Exception:
            pass
        arr = session.execute(
            text("SELECT id, status, gross_minor FROM billing.coach_arrears "
                 "WHERE club_id = :c AND enrolment_id = :e LIMIT 1"),
            {"c": str(club_id), "e": str(r["id"])}).mappings().first()
        arrears = ({"id": str(arr["id"]), "status": arr["status"],
                    "gross_minor": int(arr["gross_minor"] or 0)} if arr else None)
    owed_line = bool(arrears and arrears["status"] == "owed")
    ended = bool(ends and ends <= datetime.now(timezone.utc))
    can = {
        "add_to_calendar": False,   # class .ics not built yet
        # A coach may take a client out until the class ENDS (the coaches' contract) — the button is
        # not offered where the server would refuse.
        "cancel": status in ("enrolled", "waitlisted") and not (scope == "coach" and ended),
        "collect": owed_line, "discount": owed_line,
        "write_off": owed_line or (scope == "owner" and state == "owed"),
        "pay": scope == "client" and state in ("owed", "pending"),
        "settle": scope == "client" and state == "owed",
        "receipt": state in ("paid", "refunded", "part_refunded"),
        "request_refund": scope == "client" and bool(charge.get("refundable")),
        "refund": scope == "owner" and bool(charge.get("refundable")),
        "desk_pay": scope == "owner" and state == "owed",
        "void": scope == "owner" and state == "owed",
    }
    return {
        "arrears": arrears,
        "record_id": "enrolment:" + str(r["id"]),
        "id": str(r["id"]),
        "kind": "class",
        "booking_type": "class",
        "class_session_id": str(r["class_session_id"]),
        "status": status,
        "starts_at": starts.isoformat() if starts else None,
        "ends_at": ends.isoformat() if ends else None,
        "duration_minutes": dur,
        "is_future": is_future,
        "class_name": r["class_name"],
        "coach_name": r["coach_name"],
        "players": [{"name": "You" if is_you else (r["player_name"] or "Player"),
                     "kind": "you" if is_you else "player"}],
        "player_name": r["player_name"],
        "player_user_id": str(r["player_user_id"]) if r["player_user_id"] else None,
        "charge": charge,
        "log": log,
        "can": can,
    }


def is_guardian_of(session, guardian_user_id, dependent_user_id):
    """True if guardian_user_id is the registered guardian of dependent_user_id (iam.dependent) —
    lets a parent manage (e.g. cancel) a class booked for their child."""
    return bool(session.execute(
        text("SELECT 1 FROM iam.dependent WHERE guardian_user_id = :g AND dependent_user_id = :d LIMIT 1"),
        {"g": guardian_user_id, "d": dependent_user_id},
    ).first())


def list_my_enrolments(session, *, club_id, user_id):
    """A member's OWN class enrolments — classes they're a PLAYER in AND classes they booked for a
    DEPENDENT (junior classes are often a parent enrolling a child; the enrolment.user_id is the child
    but the guardian manages it). Enrolled + waitlisted only, with the session time / class name /
    coach so the client sees them in 'Your sessions' and can cancel. club-scoped."""
    # Lazy expiry FIRST so a client viewing their own sessions clears any of their OWN abandoned
    # unpaid-online seats (they'd otherwise linger looking booked until someone else opened the class).
    release_expired_enrolments(session, club_id=club_id)
    rows = session.execute(
        text("SELECT e.id AS enrolment_id, e.status, e.class_session_id, e.user_id AS player_user_id, "
             "       cs.starts_at, cs.ends_at, r.name AS class_name, cs.coach_user_id, e.settlement_mode, "
             "       o.status AS order_status, "
             "       cu.first_name AS coach_first, cu.surname AS coach_surname, cp.display_name AS coach_display, "
             "       pu.first_name AS player_first, pu.surname AS player_surname "
             "FROM diary.enrolment e "
             "JOIN diary.class_session cs ON cs.id = e.class_session_id "
             "LEFT JOIN diary.resource r ON r.id = cs.resource_id "
             "LEFT JOIN billing.\"order\" o ON o.id = e.order_id "
             "LEFT JOIN iam.user cu ON cu.id = cs.coach_user_id "
             "LEFT JOIN iam.coach_profile cp ON cp.user_id = cs.coach_user_id AND cp.club_id = cs.club_id "
             "LEFT JOIN iam.user pu ON pu.id = e.user_id "
             "WHERE e.club_id = :c AND e.status IN ('enrolled','waitlisted') "
             "  AND (e.user_id = :u "
             "       OR e.user_id IN (SELECT d.dependent_user_id FROM iam.dependent d "
             "                        WHERE d.guardian_user_id = :u)) "
             "ORDER BY cs.starts_at DESC"),
        {"c": club_id, "u": user_id},
    ).mappings().all()
    out = []
    for r in rows:
        d = dict(r)
        d["coach_name"] = (d.pop("coach_display", None)
                           or " ".join(x for x in (d.pop("coach_first", None), d.pop("coach_surname", None)) if x).strip()
                           or None)
        d["player_name"] = " ".join(x for x in (d.pop("player_first", None), d.pop("player_surname", None)) if x).strip() or None
        for k in ("enrolment_id", "class_session_id", "coach_user_id", "player_user_id"):
            if d.get(k) is not None:
                d[k] = str(d[k])
        for k in ("starts_at", "ends_at"):
            if d.get(k) is not None:
                d[k] = d[k].isoformat()
        # An online seat with a still-unpaid order isn't a confirmed booking — flag it so the client sees
        # "Awaiting payment", not a firm session (it lazily auto-cancels if the payment is abandoned).
        d["awaiting_payment"] = (d.pop("order_status", None) == "awaiting_payment")
        d["can_cancel"] = True
        out.append(d)
    return out


def list_type_sessions(session, *, club_id, resource_id, date_from=None, date_to=None):
    """Sessions for one class type (any status), with enrolled/waitlisted/spots_left. Used by
    the admin/coach 'manage this class' view (GET .../sessions)."""
    where = ["cs.club_id = :c", "cs.resource_id = :r"]
    params = {"c": club_id, "r": resource_id}
    if date_from:
        where.append("cs.starts_at >= CAST(:df AS timestamptz)"); params["df"] = date_from
    if date_to:
        # inclusive day (see list_sessions): a bare-date date_to must not truncate to midnight.
        where.append("cs.starts_at < CAST(:dt AS date) + INTERVAL '1 day'"); params["dt"] = date_to
    rows = session.execute(
        text("""
            SELECT cs.id AS session_id, cs.starts_at, cs.ends_at, cs.capacity, cs.status,
                   (SELECT count(*) FROM diary.enrolment e
                      WHERE e.class_session_id = cs.id AND e.status = 'enrolled') AS enrolled,
                   (SELECT count(*) FROM diary.enrolment e
                      WHERE e.class_session_id = cs.id AND e.status = 'waitlisted') AS waitlisted,
                   -- The courts this occurrence holds. The reschedule UI needs them to decide
                   -- HONESTLY whether to offer a single-court picker: a class on four courts must
                   -- not be movable through a one-court dropdown that would silently drop three.
                   (SELECT array_agg(csc.court_resource_id::text ORDER BY r2.rank, r2.name)
                      FROM diary.class_session_court csc
                      JOIN diary.resource r2 ON r2.id = csc.court_resource_id
                     WHERE csc.class_session_id = cs.id) AS court_resource_ids,
                   (SELECT string_agg(r2.name, ', ' ORDER BY r2.rank, r2.name)
                      FROM diary.class_session_court csc
                      JOIN diary.resource r2 ON r2.id = csc.court_resource_id
                     WHERE csc.class_session_id = cs.id) AS court_names
            FROM diary.class_session cs
            WHERE """ + " AND ".join(where) + " ORDER BY cs.starts_at"),
        params,
    ).mappings().all()
    out = []
    for r in rows:
        d = dict(r)
        cap = d.get("capacity") or 0
        d["spots_left"] = max(cap - (d["enrolled"] or 0), 0) if cap else None
        d["session_id"] = str(d["session_id"])
        d["court_resource_ids"] = list(d.get("court_resource_ids") or [])
        for k in ("starts_at", "ends_at"):
            if d.get(k) is not None:
                d[k] = d[k].isoformat()
        out.append(d)
    return out


def session_has_ended(session, *, club_id, session_id) -> bool:
    """True once a class session's end time has passed. The coach routes use it: under the coaches'
    contract a coach may cancel or move a class until it ENDS, never afterwards (cancelling releases
    every seat and refunds the paid ones — on a class that ran, that is giving the money back)."""
    return bool(session.execute(
        text("SELECT 1 FROM diary.class_session WHERE id = :s AND club_id = :c AND ends_at <= now()"),
        {"s": str(session_id), "c": str(club_id)}).first())


def cancel_session(session, *, club_id, session_id):
    """Cancel a class_session: status='cancelled'; drop each enrolled/waitlisted player's debt (void
    the unpaid order + credit back a token) and emit('class_cancelled') PER PLAYER so each is emailed +
    notified (the raw session carries no recipient — a bare emit would notify nobody)."""
    cs = _session_row(session, club_id, session_id, lock=True)
    if not cs:
        return _err("SESSION_NOT_FOUND", 404)
    class_name = session.execute(
        text("SELECT r.name FROM diary.resource r WHERE r.id = :rid"),
        {"rid": cs["resource_id"]},
    ).scalar()
    session.execute(
        text("UPDATE diary.class_session SET status='cancelled', updated_at=now() "
             "WHERE club_id=:c AND id=:id"),
        {"c": club_id, "id": session_id},
    )
    # Free ALL reserved courts (cancel every blocking booking → the slots reopen on the grid). The
    # multi-court source of truth is class_session_court; also cancel the legacy scalar for old rows.
    court_bids = session.execute(
        text("SELECT court_booking_id FROM diary.class_session_court "
             "WHERE class_session_id=:cs AND court_booking_id IS NOT NULL"),
        {"cs": session_id},
    ).scalars().all()
    court_bids = list(court_bids)
    if cs.get("court_booking_id"):
        court_bids.append(cs["court_booking_id"])
    for bid in {str(b) for b in court_bids}:
        session.execute(
            text("UPDATE diary.booking SET status='cancelled', cancelled_at=now(), "
                 "cancellation_reason='class cancelled', updated_at=now() "
                 "WHERE club_id=:c AND id=:id"),
            {"c": club_id, "id": bid},
        )
    starts = cs["starts_at"].isoformat() if hasattr(cs["starts_at"], "isoformat") else cs["starts_at"]

    # Every still-active enrolment: cancel it, void its unpaid order (so it stops showing as 'owed'),
    # credit back a prepaid token, and notify the player. Waitlisted players are told too.
    players = session.execute(
        text("SELECT id, user_id, order_id, status FROM diary.enrolment "
             "WHERE class_session_id=:cs AND status IN ('enrolled','waitlisted')"),
        {"cs": session_id},
    ).mappings().all()
    for p in players:
        session.execute(
            text("UPDATE diary.enrolment SET status='cancelled', updated_at=now() WHERE id=:id"),
            {"id": p["id"]},
        )
        refunded = False
        if p.get("order_id"):
            # THE CLUB CANCELLED — so the money goes back. This only voided, and `void_order`
            # deliberately no-ops on a PAID order ("a paid order must be refunded, not voided"), so
            # every player who had paid online kept their seat cancelled and their money gone, with a
            # "class cancelled" email that never mentioned it. Nobody asked for a refund because
            # nobody was told there was one to ask for.
            #
            # Same rule the lesson path now follows: a cancellation BY THE CLUB refunds itself; only
            # an unpaid order is voided. Guarded per player — one failed refund must not abandon the
            # rest of the class mid-cancel.
            try:
                if _order_is_paid(session, p["order_id"]):
                    from yoco_billing import execute_order_refund, RefundError
                    try:
                        execute_order_refund(session, order_id=p["order_id"])
                        refunded = True
                    except RefundError as e:
                        log.warning("cancelled class %s: refund failed for enrolment %s (%s) — "
                                    "needs a human", session_id, p["id"], e.code)
                else:
                    from billing.statement import void_order
                    void_order(session, club_id=club_id, order_id=p["order_id"],
                               reason="class cancelled")
            except Exception:
                log.debug("class order settle skipped", exc_info=False)
        try:
            from diary.bookings import _credit_token_guarded
            _credit_token_guarded(session, club_id=club_id, booking_id=str(p["id"]),
                                  reason="class cancelled")
        except Exception:
            pass
        try:
            events.emit("class_cancelled", {
                "club_id": str(club_id), "class_session_id": str(session_id),
                "resource_id": str(cs["resource_id"]), "class_name": class_name,
                "user_id": str(p["user_id"]) if p.get("user_id") else None,
                "starts_at": starts,
                # Stated by the producer — emit dispatches on a background thread whose session
                # cannot see the refund written moments ago.
                "refunded": refunded,
            })
        except Exception:
            log.debug("class_cancelled emit skipped")
    return {"ok": True, "session_id": str(session_id), "status_value": "cancelled",
            "notified": len(players)}


class _NoCourt(Exception):
    """Internal: unwind the reschedule savepoint when no court can be secured at the target."""


def reschedule_session(session, *, club_id, session_id, starts_at=None, duration_minutes=None,
                       coach_user_id=None, court_resource_ids=None):
    """MOVE one scheduled class occurrence — time, and optionally its coach and its courts.

    THE MISSING THIRD VERB. A class type could be created, scheduled forward and cancelled, but never
    MOVED: a coach who scheduled a term of Tuesday sessions and then needed one shifted an hour had
    only 'cancel', which refunds and empties the class, and then re-schedule — losing every enrolment
    and every payment. So in practice the session just ran at the wrong time.

    Deliberately the same shape as `diary.bookings.reschedule_booking`, and reusing the SAME guards
    rather than a second set:
      * the coach must be free at the target (`_coach_busy_at`, excluding this session so it can't
        block itself) -> COACH_NOT_AVAILABLE;
      * the courts are RE-RESERVED at the target through `_reserve_courts_for_class`, so the GiST
        exclusion, the busy-court auto-repick and the class's visibility on the court grid all behave
        exactly as they do at schedule time;
      * the OLD court holds are released only AFTER the new ones are secured — never free a court you
        might fail to re-take;
      * a class that HELD courts and can secure none at the target REFUSES (NO_COURT_AVAILABLE) rather
        than moving to a time it cannot physically run at. `schedule_sessions` may drop a court when
        laying out a term; moving a class people have already PAID for may not.

    Enrolments, orders and the waitlist are untouched — the seat follows the session. Every enrolled
    player is emitted `class_rescheduled` so nobody turns up at the old time."""
    cs = _session_row(session, club_id, session_id, lock=True)
    if not cs:
        return _err("SESSION_NOT_FOUND", 404)
    if cs.get("status") == "cancelled":
        return _err("SESSION_CANCELLED", 409)

    old_starts, old_ends = cs["starts_at"], cs["ends_at"]
    old_minutes = int(round((old_ends - old_starts).total_seconds() / 60.0))

    new_starts = _parse_dt(starts_at) if starts_at else old_starts
    if new_starts is None:
        return _err("INVALID_START", 400)
    minutes = int(duration_minutes) if duration_minutes else old_minutes
    if minutes <= 0:
        return _err("INVALID_DURATION", 400)
    new_ends = new_starts + timedelta(minutes=minutes)

    coach = str(coach_user_id) if coach_user_id else (
        str(cs["coach_user_id"]) if cs.get("coach_user_id") else None)

    # Another occurrence of the SAME class type already at the target — scheduling is idempotent on
    # (resource_id, starts_at), so allowing this would collapse two sessions onto one slot.
    if new_starts != old_starts:
        clash = session.execute(
            text("SELECT 1 FROM diary.class_session WHERE club_id=:c AND resource_id=:r "
                 "  AND starts_at=:s AND status <> 'cancelled' AND id <> :id LIMIT 1"),
            {"c": club_id, "r": cs["resource_id"], "s": new_starts, "id": session_id},
        ).first()
        if clash:
            return _err("SESSION_EXISTS", 409)

    if _coach_busy_at(session, club_id=club_id, coach_user_id=coach, starts_at=new_starts,
                      ends_at=new_ends, exclude_session_id=session_id):
        return _err("COACH_NOT_AVAILABLE", 409)

    # The courts to hold at the target: the caller's list, else the ones this session holds today.
    old_courts = session.execute(
        text("SELECT court_resource_id, court_booking_id FROM diary.class_session_court "
             "WHERE class_session_id=:cs"),
        {"cs": session_id},
    ).mappings().all()
    old_bids = [str(r["court_booking_id"]) for r in old_courts if r["court_booking_id"]]
    if cs.get("court_booking_id"):
        old_bids.append(str(cs["court_booking_id"]))
    wanted = ([str(c) for c in court_resource_ids if c] if court_resource_ids is not None
              else [str(r["court_resource_id"]) for r in old_courts if r["court_resource_id"]]
                   or ([str(cs["court_resource_id"])] if cs.get("court_resource_id") else []))
    for c in wanted:
        if not _valid_court(session, club_id=club_id, court_resource_id=c):
            return _err("COURT_NOT_VALID", 400)

    class_name = _class_display_name(session, cs)

    # RELEASE FIRST, but only the rows in the way: the old holds overlap the target whenever the move
    # is small (11:00 -> 11:30 on the same court), and they'd GiST-block their own session's re-hold.
    # Cancelling inside a savepoint means a failed re-take can be rolled back to leave them intact.
    reserved = []
    if wanted:
        try:
            with session.begin_nested():
                for bid in set(old_bids):
                    _cancel_session_court_booking(session, club_id=club_id, booking_id=bid,
                                                  reason="class rescheduled")
                session.execute(
                    text("DELETE FROM diary.class_session_court WHERE class_session_id=:cs"),
                    {"cs": session_id})
                reserved = _reserve_courts_for_class(
                    session, club_id=club_id, court_resource_ids=wanted, coach_user_id=coach,
                    name=class_name, starts_at=new_starts, ends_at=new_ends)
                if not reserved:
                    # Nothing free at the target. RAISE to unwind the savepoint (rather than return
                    # from inside it) so the old holds come back intact and the class is left exactly
                    # as it was — a half-moved class holds no court and cannot run.
                    raise _NoCourt()
                for court_id, bid in reserved:
                    session.execute(
                        text("INSERT INTO diary.class_session_court (club_id, class_session_id, "
                             "court_resource_id, court_booking_id) VALUES (:c, :cs, :r, :b)"),
                        {"c": club_id, "cs": session_id, "r": court_id, "b": bid},
                    )
        except _NoCourt:
            return _err("NO_COURT_AVAILABLE", 409)
    else:
        for bid in set(old_bids):
            _cancel_session_court_booking(session, club_id=club_id, booking_id=bid,
                                          reason="class rescheduled")
        session.execute(text("DELETE FROM diary.class_session_court WHERE class_session_id=:cs"),
                        {"cs": session_id})

    primary = reserved[0] if reserved else None
    session.execute(
        text("UPDATE diary.class_session SET starts_at=:sa, ends_at=:ea, coach_user_id=:coach, "
             "  court_resource_id=:cr, court_booking_id=:cb, updated_at=now() "
             "WHERE club_id=:c AND id=:id"),
        {"sa": new_starts, "ea": new_ends, "coach": coach,
         "cr": primary[0] if primary else None, "cb": primary[1] if primary else None,
         "c": club_id, "id": session_id},
    )

    # Tell everyone holding a seat. The raw session carries no recipient, so — exactly like
    # cancel_session — this fans out PER PLAYER or it notifies nobody.
    players = session.execute(
        text("SELECT user_id FROM diary.enrolment "
             "WHERE class_session_id=:cs AND status IN ('enrolled','waitlisted') "
             "  AND user_id IS NOT NULL"),
        {"cs": session_id},
    ).scalars().all()
    court_name = None
    if primary:
        court_name = session.execute(text("SELECT name FROM diary.resource WHERE id=:r"),
                                     {"r": primary[0]}).scalar()
    for uid in players:
        try:
            events.emit("class_rescheduled", {
                "club_id": str(club_id), "class_session_id": str(session_id),
                "resource_id": str(cs["resource_id"]), "class_name": class_name,
                "user_id": str(uid), "court_name": court_name,
                "old_starts_at": old_starts.isoformat(),
                "starts_at": new_starts.isoformat(), "ends_at": new_ends.isoformat(),
            })
        except Exception:
            log.debug("class_rescheduled emit skipped")
    return {"ok": True, "session_id": str(session_id),
            "starts_at": new_starts.isoformat(), "ends_at": new_ends.isoformat(),
            "coach_user_id": coach,
            "courts": [c for c, _ in reserved], "notified": len(players)}


def reschedule_series(session, *, club_id, session_id, starts_at=None, duration_minutes=None,
                      coach_user_id=None, court_resource_ids=None):
    """MOVE THIS OCCURRENCE AND EVERY FUTURE ONE — the class's regular time, changed once.

    `reschedule_session` moves a single occurrence, which is right for "next Tuesday only" and wrong
    for the thing coaches actually ask for: the class now runs at 17:15, from here on. Without this
    a term of twelve sessions needed twelve moves, and a coach who did three and stopped was left
    with a list reading 17:00, 17:00, 17:15, 17:15, 17:15, 17:00 — which is exactly how it was
    reported ("doesn't update to new time, and some weeks say 17:15"). The capability gap and the
    confusing symptom are the same bug.

    THE SERIES TAKES THE TIME OF DAY, NOT THE DATE. Each future occurrence keeps its own date and
    moves to the new local time — a term does not collapse onto one afternoon. The club's timezone
    decides what "17:15" means, so a series set from a phone in another country still lands on the
    club's clock.

    Every occurrence goes through `reschedule_session`, so nothing here re-implements a guard: the
    coach-free check, the court re-reservation, the same-slot clash, the GiST exclusion and the
    `class_rescheduled` fan-out all apply per session exactly as they do for a single move.

    IT IS DELIBERATELY PARTIAL-TOLERANT AND SAYS SO. One occupied court three weeks out must not
    stop the other nine sessions moving — a series move that is all-or-nothing fails whenever the
    diary is busy, which is always. Each failure is returned with its date and reason so the coach
    can fix those by hand instead of wondering which ones took."""
    cs = _session_row(session, club_id, session_id)
    if not cs:
        return _err("SESSION_NOT_FOUND", 404)
    new_first = _parse_dt(starts_at) if starts_at else cs["starts_at"]
    if new_first is None:
        return _err("INVALID_START", 400)

    tz = _club_tz(session, club_id)
    local = new_first.astimezone(tz)
    # The rest of the series follows THIS occurrence, so it moves first and its result decides
    # whether the run is worth continuing at all.
    first = reschedule_session(session, club_id=club_id, session_id=session_id,
                               starts_at=starts_at, duration_minutes=duration_minutes,
                               coach_user_id=coach_user_id,
                               court_resource_ids=court_resource_ids)
    if not first.get("ok"):
        return first

    later = session.execute(
        text("SELECT id, starts_at FROM diary.class_session "
             "WHERE club_id = :c AND resource_id = :r AND status = 'scheduled' "
             "  AND starts_at > :after AND id <> :id ORDER BY starts_at"),
        {"c": club_id, "r": cs["resource_id"], "after": cs["starts_at"], "id": session_id},
    ).mappings().all()

    moved = 1
    failed = []
    for row in later:
        # Keep the occurrence's own DATE (in club time) and take the new time of day.
        d = row["starts_at"].astimezone(tz)
        target = datetime(d.year, d.month, d.day, local.hour, local.minute, local.second, tzinfo=tz)
        if target == row["starts_at"]:
            continue                                    # already at the new time — nothing to do
        res = reschedule_session(session, club_id=club_id, session_id=str(row["id"]),
                                 starts_at=target.isoformat(),
                                 duration_minutes=duration_minutes,
                                 coach_user_id=coach_user_id,
                                 court_resource_ids=court_resource_ids)
        if res.get("ok"):
            moved += 1
        else:
            # The DATE, in the club's own time, and in words. A UTC ISO string is the right thing
            # to store and the wrong thing to hand somebody who has to go and clear the diary — and
            # a bare count ("1 could not move") is worse still: it turns a fixable clash into a
            # search. Several blocked weeks in a row then read as "the move did nothing from the
            # 8th onwards", which is a different complaint from the truth.
            local_d = row["starts_at"].astimezone(tz)
            failed.append({"session_id": str(row["id"]),
                           "starts_at": row["starts_at"].isoformat(),
                           # Built from the parts, not strftime("%-d %b"): the dash-modifier is
                           # glibc-only and raises on Windows, where the harness also runs.
                           "date": "%d %s" % (local_d.day, local_d.strftime("%b")),
                           "error": res.get("error") or "FAILED"})
    return {"ok": True, "session": first.get("session"), "moved": moved,
            "failed": failed, "failed_count": len(failed)}


def session_owner_coach(session, *, club_id, session_id):
    """coach_user_id (str) of a session's class, or None — for coach ownership gating."""
    cs = _session_row(session, club_id, session_id)
    if not cs:
        return None, None
    return (str(cs["coach_user_id"]) if cs.get("coach_user_id") else None, cs)


def _seat_payment_label(r):
    """Human wording for a roster seat's money state. Single-sourced here so the admin roster, the
    coach roster and any future surface can never disagree about what 'Enrolled' means."""
    st = r.get("order_status")
    mode = (r.get("settlement_mode") or "").strip()
    if mode in ("membership_covered", "free"):
        return "Covered"
    if mode == "token":
        return "Paid by package"
    if st == "paid":
        return "Paid"
    if st == "awaiting_payment":
        return "AWAITING PAYMENT" if not r.get("held_until") else "Awaiting payment (holding)"
    if st == "open":
        return "Owed"
    if st in ("void", "written_off"):
        return "No charge"
    return None


def roster(session, *, club_id, session_id):
    """{session:{...}, enrolled:[{user_id,name,email,phone,status}], waitlisted:[...]} for a class
    session — drives the admin roster page (check-in / no-show)."""
    sess = session.execute(
        text("SELECT cs.starts_at, cs.ends_at, cs.capacity, cs.status, r.name AS class_name, "
             "       COALESCE(cp.display_name, "
             "                NULLIF(TRIM(COALESCE(cu.first_name,'')||' '||COALESCE(cu.surname,'')),'')) AS coach_name "
             "FROM diary.class_session cs LEFT JOIN diary.resource r ON r.id = cs.resource_id "
             "LEFT JOIN iam.user cu ON cu.id = cs.coach_user_id "
             "LEFT JOIN iam.coach_profile cp ON cp.user_id = cs.coach_user_id AND cp.club_id = cs.club_id "
             "WHERE cs.id = :s AND cs.club_id = :c"),
        {"s": session_id, "c": club_id},
    ).mappings().first()
    # Sweep lapsed unpaid holds BEFORE listing, so the roster can't show a seat that has already
    # been given up (every other read path does this; the roster was the one that didn't).
    release_expired_enrolments(session, club_id=club_id, class_session_id=session_id)
    # PAYMENT STATE ON THE ROSTER. The club used to see a bare "Enrolled" chip whether or not the
    # seat was paid, because this query never joined billing."order" — an unpaid online seat looked
    # identical to a settled one, and check-in then stranded the debt. The client's own view has
    # always shown it (list_my_enrolments); only the club was blind.
    rows = session.execute(
        text("""
            SELECT e.user_id, e.status, e.settlement_mode, e.order_id, e.held_until,
                   o.status AS order_status, o.amount_minor,
                   u.first_name, u.surname, u.email, u.phone
            FROM diary.enrolment e
            LEFT JOIN iam.user u ON u.id = e.user_id
            LEFT JOIN billing."order" o ON o.id = e.order_id
            WHERE e.club_id = :c AND e.class_session_id = :s
              AND e.status IN ('enrolled','waitlisted','attended','no_show')
            ORDER BY e.status, e.waitlist_seq
        """),
        {"c": club_id, "s": session_id},
    ).mappings().all()
    enrolled, waitlisted = [], []
    for r in rows:
        name = " ".join(x for x in (r.get("first_name"), r.get("surname")) if x).strip() or None
        entry = {"user_id": str(r["user_id"]) if r.get("user_id") else None,
                 "name": name, "email": r.get("email"), "phone": r.get("phone"),
                 "status": r["status"], "settlement_mode": r.get("settlement_mode"),
                 "order_id": str(r["order_id"]) if r.get("order_id") else None,
                 "order_status": r.get("order_status"),
                 "amount_minor": (int(r["amount_minor"]) if r.get("amount_minor") is not None else None),
                 # The single flag the roster UI needs: this seat has NOT been settled. Covers a live
                 # online hold AND the stranded case (an awaiting_payment order with no hold left).
                 "unpaid": bool(r.get("order_status") == "awaiting_payment"),
                 "payment_label": _seat_payment_label(r)}
        if r["status"] == "waitlisted":
            waitlisted.append(entry)
        else:
            enrolled.append(entry)
    sess_block = None
    if sess:
        sess_block = {
            "class_name": sess["class_name"], "coach_name": sess["coach_name"],
            "starts_at": sess["starts_at"].isoformat() if sess["starts_at"] else None,
            "ends_at": sess["ends_at"].isoformat() if sess["ends_at"] else None,
            "capacity": sess["capacity"], "status": sess["status"],
            "enrolled_count": len(enrolled), "waitlisted_count": len(waitlisted),
        }
    return {"ok": True, "session": sess_block, "enrolled": enrolled, "waitlisted": waitlisted}


def _settle_held_seat_for_attendance(session, *, club_id, session_id, user_id):
    """Turn an unpaid ONLINE seat into a normal OWED debt at check-in. Returns True if it converted.

    'awaiting_payment' is a PENDING-CHECKOUT state, not a debt: it is deliberately excluded from the
    statement, month-end and invoicing so an in-flight Yoco charge is never double-collected. That is
    right while the checkout is live — but once the club checks the player in, the class was
    delivered and the money is genuinely owed. Flipping the order to 'open' moves it onto exactly the
    same collection rails as a pay-at-court seat. Idempotent + guarded."""
    try:
        row = session.execute(
            text("SELECT e.id, e.order_id, o.status AS order_status "
                 "FROM diary.enrolment e "
                 "LEFT JOIN billing.\"order\" o ON o.id = e.order_id "
                 "WHERE e.club_id = :c AND e.class_session_id = :s AND e.user_id = :u"),
            {"c": club_id, "s": session_id, "u": user_id},
        ).mappings().first()
        if not row or row.get("order_status") != "awaiting_payment":
            return False
        session.execute(
            text("UPDATE billing.\"order\" SET status = 'open', settlement_mode = 'at_court', "
                 "updated_at = now() WHERE id = :o AND status = 'awaiting_payment'"),
            {"o": str(row["order_id"])},
        )
        session.execute(
            text("UPDATE diary.enrolment SET held_until = NULL, settlement_mode = 'at_court', "
                 "updated_at = now() WHERE id = :id"),
            {"id": row["id"]},
        )
        log.info("class check-in settled a held unpaid seat: enrolment=%s order=%s",
                 row["id"], row["order_id"])
        return True
    except Exception:
        log.exception("check-in settle skipped (non-fatal)")
        return False


def mark_attendance(session, *, club_id, session_id, user_id, attended):
    """Mark an enrolment attended/no_show. 'attended' True -> status='attended'; False ->
    'no_show'. The enrolment must exist for this (session, user)."""
    cs = _session_row(session, club_id, session_id)
    if not cs:
        return _err("SESSION_NOT_FOUND", 404)
    new_status = "attended" if attended else "no_show"
    # SETTLE BEFORE MARKING. An unpaid ONLINE seat sits on an 'awaiting_payment' order, which is
    # excluded from the statement, "pay all", month-end and invoicing — and the expiry sweep only
    # matches status='enrolled', so once this row becomes 'attended' the debt could never be swept
    # OR collected, and the console offered no button to recover it. Checking someone in is the club
    # asserting the class WAS delivered, so the debt becomes real and owed: convert the held online
    # order to an at-desk 'open' debt and drop the hold, so it lands on their statement like any
    # other owed session. Guarded — a billing hiccup must never block the register.
    _settle_held_seat_for_attendance(session, club_id=club_id, session_id=session_id, user_id=user_id)
    row = session.execute(
        text("UPDATE diary.enrolment SET status=:st, updated_at=now() "
             "WHERE club_id=:c AND class_session_id=:s AND user_id=:u "
             "AND status IN ('enrolled','attended','no_show') RETURNING id"),
        {"st": new_status, "c": club_id, "s": session_id, "u": user_id},
    ).mappings().first()
    if not row:
        return _err("ENROLMENT_NOT_FOUND", 404)
    return {"ok": True, "user_id": str(user_id), "status_value": new_status}


def master_class_events(session, *, club_id, date_from=None, date_to=None):
    """Class sessions shaped as master-diary events (alongside bookings). Non-cancelled by default;
    includes enrolled + capacity so the admin calendar can show fill.

    A class that RESERVES courts emits ONE event PER court, each carrying `court_resource_id`, so the
    grid places the class chip UNDER each court column (the shadow court-hold rows are de-duped out of
    the master BOOKINGS feed — see diary/routes.master_diary — so the class renders exactly once per
    court, never twice). A courtless class emits a single event with court_resource_id=None (it stays
    in the Classes column). The LEFT JOIN to class_session_court fans a multi-court session into N rows;
    a session with no link rows falls back to the legacy scalar court_resource_id."""
    rows = session.execute(
        text("""
            SELECT cs.id, cs.resource_id, r.name AS resource_name, cs.coach_user_id,
                   cs.starts_at, cs.ends_at, cs.status, cs.capacity,
                   cs.court_resource_id AS scalar_court,
                   csc.court_resource_id AS link_court,
                   cu.first_name AS coach_first, cu.surname AS coach_surname, cp.display_name AS coach_display,
                   (SELECT count(*) FROM diary.enrolment e
                      WHERE e.class_session_id = cs.id AND e.status = 'enrolled') AS enrolled
            FROM diary.class_session cs
            LEFT JOIN diary.resource r ON r.id = cs.resource_id
            LEFT JOIN diary.class_session_court csc ON csc.class_session_id = cs.id
            LEFT JOIN iam.user cu ON cu.id = cs.coach_user_id
            LEFT JOIN iam.coach_profile cp ON cp.user_id = cs.coach_user_id AND cp.club_id = cs.club_id
            WHERE cs.club_id = :c AND cs.status IN ('scheduled','completed')
              AND (CAST(:df AS timestamptz) IS NULL OR cs.starts_at >= CAST(:df AS timestamptz))
              AND (CAST(:dt AS timestamptz) IS NULL OR cs.starts_at <= CAST(:dt AS timestamptz))
            ORDER BY cs.starts_at
        """),
        {"c": club_id, "df": date_from, "dt": date_to},
    ).mappings().all()
    out = []
    for r in rows:
        d = dict(r)
        # A link row (multi-court) wins; else the legacy scalar; else courtless (Classes column).
        court = d.pop("link_court", None) or d.pop("scalar_court", None)
        d["court_resource_id"] = str(court) if court else None
        d["booking_type"] = "class"
        d["kind"] = "class"
        d["coach_name"] = (d.pop("coach_display", None)
                           or " ".join(x for x in (d.pop("coach_first", None),
                                                   d.pop("coach_surname", None)) if x).strip() or None)
        for k in ("id", "resource_id", "coach_user_id"):
            if d.get(k) is not None:
                d[k] = str(d[k])
        for k in ("starts_at", "ends_at"):
            if d.get(k) is not None:
                d[k] = d[k].isoformat()
        out.append(d)
    return out

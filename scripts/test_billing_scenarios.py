# scripts/test_billing_scenarios.py — commercial-engine scenario harness.
#
# The money-path companion to test_booking_scenarios.py. Drives the REAL billing engines
# (orders / apply_payment_event / commission / bundles / membership / refunds) against a
# self-contained scratch club inside ONE transaction that is ALWAYS rolled back — so it never
# persists. Asserts the INVARIANTS that matter for a white-label platform: settlement per mode,
# idempotent payment replay, commission accrual + scoping, token unit/minute draw-down +
# credit-back, membership coverage + access windows, and the refund-request lifecycle.
#
#   Run:  python -m scripts.test_billing_scenarios     (needs DATABASE_URL = the sandbox)
#
# NOTE: the live Yoco webhook signature-verify + the actual gateway refund call are network/HTTP
# and are covered by the offline Yoco tests in CLAUDE.md ("Verifying"); here we drive the
# provider-independent core (apply_payment_event) and the desk path, which every gateway funnels
# through.

import sys
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.orm import Session
from zoneinfo import ZoneInfo

from db import get_engine
from diary import bookings as B
from billing import orders as O
from billing import commission as CM
from billing import bundles as BN
from billing import membership as MB
from billing import promotions as PROMO
from billing import refunds as RF
from billing import statement as ST
from billing.events import apply_payment_event
from billing.gateway import NormalizedPaymentEvent
from diary import pricing as PR

JHB = ZoneInfo("Africa/Johannesburg")
_RESULTS = []


def check(name, cond, detail=""):
    _RESULTS.append((name, bool(cond), detail))
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f"  — {detail}" if (detail and not cond) else ""))
    return bool(cond)


class Fx:
    club_id = None
    coach_uid = None
    coach_res = None
    courts = []
    member = None
    lesson_product = None
    court_product = None
    membership_price = None
    target = None


def _mk_user(s, email, first):
    return s.execute(text('INSERT INTO iam."user" (email, first_name) VALUES (:e, :f) RETURNING id'),
                     {"e": email, "f": first}).scalar_one()


def _price(s, club_id, product_id, amount, *, dur=None, unit="per_booking", term=None,
           label=None, access_days=None, start_min=None, end_min=None):
    return s.execute(
        text("INSERT INTO billing.price (club_id, product_id, audience, amount_minor, currency_code, "
             "unit, duration_minutes, term_months, label, access_days, access_start_min, "
             "access_end_min, active, status) "
             "VALUES (:c,:p,'any',:a,'ZAR',:u,:d,:t,:l,:ad,:sm,:em,true,'active') RETURNING id"),
        {"c": club_id, "p": product_id, "a": amount, "u": unit, "d": dur, "t": term, "l": label,
         "ad": access_days, "sm": start_min, "em": end_min},
    ).scalar_one()


def setup(s):
    fx = Fx()
    fx.club_id = s.execute(
        text("INSERT INTO club.club (slug, name) VALUES (:s,'Scratch Billing') RETURNING id"),
        {"s": "scratchbill-" + datetime.now(timezone.utc).strftime("%H%M%S%f")},
    ).scalar_one()
    s.execute(
        text("INSERT INTO club.policy (club_id, booking_window_days, min_booking_minutes, "
             "cancellation_cutoff_hours, allow_pay_at_court, allow_monthly_account, "
             "allow_online_payment) VALUES (:c, 60, 60, 0, true, true, true)"),
        {"c": fx.club_id})
    fx.member = _mk_user(s, "m@bill.test", "Mem")
    s.execute(text("INSERT INTO iam.membership (club_id, user_id, role, member_status) "
                   "VALUES (:c,:u,'member','active')"), {"c": fx.club_id, "u": fx.member})
    fx.coach_uid = _mk_user(s, "c@bill.test", "Coachy")
    s.execute(text("INSERT INTO iam.coach_profile (club_id, user_id, display_name, is_bookable) "
                   "VALUES (:c,:u,'Coachy',true)"), {"c": fx.club_id, "u": fx.coach_uid})
    fx.coach_res = s.execute(
        text("INSERT INTO diary.resource (club_id, kind, name, coach_user_id) "
             "VALUES (:c,'coach','Coachy',:u) RETURNING id"),
        {"c": fx.club_id, "u": fx.coach_uid}).scalar_one()
    for i in (1, 2):
        fx.courts.append(s.execute(
            text("INSERT INTO diary.resource (club_id, kind, name, surface, rank) "
                 "VALUES (:c,'court',:n,'hard',:r) RETURNING id"),
            {"c": fx.club_id, "n": f"Court {i}", "r": i}).scalar_one())
    fx.target = (datetime.now(JHB) + timedelta(days=3)).date()
    for rid in [fx.coach_res] + fx.courts:
        s.execute(text("INSERT INTO diary.availability_rule (club_id, resource_id, weekday, "
                       "start_time, end_time, slot_minutes) VALUES (:c,:r,:wd,'08:00','18:00',30)"),
                  {"c": fx.club_id, "r": rid, "wd": fx.target.weekday()})

    # Billing catalogue.
    fx.court_product = s.execute(
        text("INSERT INTO billing.product (club_id, kind, name) VALUES (:c,'court_booking','Court Hire') "
             "RETURNING id"), {"c": fx.club_id}).scalar_one()
    for dur, amt in [(30, 9000), (60, 15000), (90, 21000), (120, 28000)]:
        _price(s, fx.club_id, fx.court_product, amt, dur=dur)
    fx.lesson_product = s.execute(
        text("INSERT INTO billing.product (club_id, kind, name) VALUES (:c,'lesson','Private Lesson') "
             "RETURNING id"), {"c": fx.club_id}).scalar_one()
    _price(s, fx.club_id, fx.lesson_product, 40000, dur=60)
    mem_product = s.execute(
        text("INSERT INTO billing.product (club_id, kind, name) VALUES (:c,'membership','Membership') "
             "RETURNING id"), {"c": fx.club_id}).scalar_one()
    fx.membership_price = _price(s, fx.club_id, mem_product, 22000, unit="per_month", term=1,
                                 label="Monthly")
    return fx


def at(fx, h, m=0):
    return datetime(fx.target.year, fx.target.month, fx.target.day, h, m, tzinfo=JHB)


def _open_all_courts(s, fx):
    """Open every court of the scratch club 00:00-23:59, every day. The fixture publishes 08:00-18:00
    on the test day only, and a member may only book a court inside its published hours
    (diary.bookings._self_booked_court_refusal) — a scenario about MONEY that books at 07:00 or 22:00
    calls this first. Rolled back with the scenario."""
    for rid in s.execute(text("SELECT id FROM diary.resource WHERE club_id = :c AND kind = 'court'"),
                         {"c": fx.club_id}).scalars().all():
        for wd in range(7):
            s.execute(text("INSERT INTO diary.availability_rule (club_id, resource_id, weekday, "
                           "start_time, end_time, slot_minutes) VALUES (:c, :r, :w, '00:00', '23:59', 30)"),
                      {"c": fx.club_id, "r": rid, "w": wd})


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat()


def _order(s, oid):
    return O.get_order(s, order_id=oid)


def _payments(s, oid):
    return s.execute(text("SELECT direction, status, amount_minor FROM billing.payment "
                          "WHERE order_id=:o"), {"o": str(oid)}).mappings().all()


# ---------------------------------------------------------------------------
# scenarios
# ---------------------------------------------------------------------------

def sc_settlement_at_court(s, fx):
    print("\n# Settlement: at-court → order 'open' → desk payment → 'paid' (idempotent)")
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="court", resource_id=fx.courts[0],
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)),
                         settlement_mode="at_court")
    oid = r["booking"]["order_id"]
    o = _order(s, oid)
    check("court order created 'open'", o and o["status"] == "open", str(o))
    check("court order priced at R150 (60 min)", o and o["amount_minor"] == 15000,
          str(o and o["amount_minor"]))
    O.record_desk_payment(s, club_id=fx.club_id, order_id=oid, amount_minor=15000,
                          provider="cash", provider_payment_id="RCPT-1", user_id=fx.member)
    check("order 'paid' after desk payment", _order(s, oid)["status"] == "paid")
    check("exactly one payment recorded", len(_payments(s, oid)) == 1)
    # Replay the SAME desk receipt → idempotent (no second payment).
    O.record_desk_payment(s, club_id=fx.club_id, order_id=oid, amount_minor=15000,
                          provider="cash", provider_payment_id="RCPT-1", user_id=fx.member)
    check("replayed desk payment is idempotent (still one)", len(_payments(s, oid)) == 1)


def sc_settlement_online(s, fx):
    print("\n# Settlement: online → booking 'held' → charge_succeeded → 'paid' + 'confirmed' (idempotent)")
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="court", resource_id=fx.courts[0],
                         starts_at=iso(at(fx, 11)), ends_at=iso(at(fx, 12)),
                         settlement_mode="online")
    bid = r["booking"]["id"]; oid = r["booking"]["order_id"]
    check("online booking starts 'held'", r["booking"]["status"] == "held", str(r["booking"]))
    check("online order 'awaiting_payment'", _order(s, oid)["status"] == "awaiting_payment")
    ev = NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=oid,
                                provider_payment_id="p_online_1", amount_minor=15000,
                                currency="ZAR", status="succeeded", direction="charge",
                                club_id=str(fx.club_id), user_id=str(fx.member), raw={"t": 1})
    res = apply_payment_event(ev, session=s)
    check("charge applied", res.get("ok") and not res.get("ignored"), str(res))
    check("order 'paid' after charge", _order(s, oid)["status"] == "paid")
    bk = B.get_booking(s, club_id=fx.club_id, booking_id=bid)
    check("held booking 'confirmed' after charge", bk["status"] == "confirmed", bk["status"])
    # Replay the identical event → ignored (event_hash dedupe); still one payment.
    res2 = apply_payment_event(ev, session=s)
    check("replayed charge ignored (idempotent)", res2.get("ignored") is True, str(res2))
    check("still exactly one charge payment", len(_payments(s, oid)) == 1)


def sc_settlement_monthly(s, fx):
    print("\n# Settlement: monthly_account → the order itself is the debt (unified statement)")
    before = ST.statement(s, club_id=fx.club_id, user_id=fx.member)["total_owed_minor"]
    B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                     booking_type="court", resource_id=fx.courts[0],
                     starts_at=iso(at(fx, 13)), ends_at=iso(at(fx, 14)),
                     settlement_mode="monthly_account")
    after = ST.statement(s, club_id=fx.club_id, user_id=fx.member)["total_owed_minor"]
    check("monthly_account booking is owed on the unified statement (R150)",
          after - before == 15000, f"delta={after-before}")


def sc_commission(s, fx):
    print("\n# Commission: 30% club rule → split owner/coach on collection; scoping; idempotent replay")
    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, "
                   "effective_from, active) VALUES (:c,'club',30,:ef,true)"),
              {"c": fx.club_id, "ef": datetime.now(timezone.utc) - timedelta(days=1)})
    check("club rule resolves to 30%",
          CM.resolve_commission_pct(s, club_id=fx.club_id) == 30)
    # A more specific coach+product rule (40%) must win over the club default.
    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, product_id, coach_user_id, "
                   "commission_pct, effective_from, active) VALUES (:c,'coach_product',:p,:u,40,:ef,true)"),
              {"c": fx.club_id, "p": fx.lesson_product, "u": fx.coach_uid,
               "ef": datetime.now(timezone.utc) - timedelta(days=1)})
    check("coach+product rule (40%) beats club (30%)",
          CM.resolve_commission_pct(s, club_id=fx.club_id, product_id=fx.lesson_product,
                                    coach_user_id=fx.coach_uid) == 40)
    # Book a lesson online (R400), pay → commission accrues. The coach+product 40% rule applies.
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res,
                         coach_user_id=fx.coach_uid, starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)),
                         settlement_mode="online")
    oid = r["booking"]["order_id"]
    check("lesson order priced at R400", _order(s, oid)["amount_minor"] == 40000,
          str(_order(s, oid)["amount_minor"]))
    ev = NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=oid,
                                provider_payment_id="p_lesson_1", amount_minor=40000,
                                currency="ZAR", status="succeeded", direction="charge",
                                club_id=str(fx.club_id), user_id=str(fx.member), raw={"t": 2})
    apply_payment_event(ev, session=s)
    # H2 regression: the auto-held court MUST confirm together with its online-paid lesson (it shares
    # the order but has NO order_line; the old confirm joined only order_line -> court left 'held' ->
    # lazy-expiry later cancelled it = a paid lesson with no court).
    court_status = s.execute(text(
        "SELECT status FROM diary.booking WHERE club_id=:c AND order_id=:o "
        "AND booking_type='court' AND notes='(court held for lesson)'"),
        {"c": fx.club_id, "o": oid}).scalar()
    check("H2: auto-held court confirms with the online-paid lesson", court_status == "confirmed",
          f"court_status={court_status}")
    bal = CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    check("coach earns R240 (60% of R400 @ 40% club cut)", bal == 24000, f"coach_balance={bal}")
    # Replay → no second split.
    apply_payment_event(ev, session=s)
    bal2 = CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    check("commission split is idempotent on replay", bal2 == 24000, f"coach_balance={bal2}")


def sc_tokens(s, fx):
    print("\n# Tokens/bundles: buy pack → activate → unit/minute draw-down → credit-back; NO_TOKEN")
    plan = BN.create_plan(s, club_id=fx.club_id, service_kind="lesson", sessions_count=10,
                          price_minor=300000, duration_minutes=60, coach_user_id=fx.coach_uid,
                          label="10 lessons")
    order = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member,
                                   bundle_plan_id=plan["id"])
    oid = order["order_id"]
    ev = NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=oid,
                                provider_payment_id="p_pack_1", amount_minor=300000,
                                currency="ZAR", status="succeeded", direction="charge",
                                club_id=str(fx.club_id), user_id=str(fx.member), raw={"t": 3})
    apply_payment_event(ev, session=s)
    BN.activate_wallet_for_order(s, order_id=oid)
    w = s.execute(text("SELECT status, minutes_total, minutes_remaining, tokens_remaining "
                       "FROM billing.token_wallet WHERE order_id=:o"), {"o": str(oid)}).mappings().first()
    check("wallet active with 600 minutes (10×60)",
          w and w["status"] == "active" and w["minutes_remaining"] == 600, str(dict(w) if w else None))
    # Book a 90-min lesson on the pack → draws 90 minutes (= 1.5 sessions off a 60-unit).
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10, 30)),
                         settlement_mode="token")
    check("token lesson booked", r.get("ok"), str(r))
    w2 = s.execute(text("SELECT minutes_remaining, tokens_remaining FROM billing.token_wallet "
                        "WHERE order_id=:o"), {"o": str(oid)}).mappings().first()
    check("90 min drawn → 510 remaining", w2["minutes_remaining"] == 510, str(dict(w2)))
    check("tokens shown as CEIL(510/60)=9", w2["tokens_remaining"] == 9, str(dict(w2)))
    # Cancel → credit back the exact 90 minutes.
    B.cancel_booking(s, club_id=fx.club_id, booking_id=r["booking"]["id"],
                     actor_user_id=fx.member, role="member")
    w3 = s.execute(text("SELECT minutes_remaining FROM billing.token_wallet WHERE order_id=:o"),
                   {"o": str(oid)}).mappings().first()
    check("cancel credits the 90 min back → 600", w3["minutes_remaining"] == 600, str(dict(w3)))
    # No COURT wallet → a court token booking cleanly rejects with NO_TOKEN.
    rc = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="court", resource_id=fx.courts[0],
                          starts_at=iso(at(fx, 14)), ends_at=iso(at(fx, 15)),
                          settlement_mode="token")
    check("court token with no wallet → NO_TOKEN", rc.get("error") == "NO_TOKEN", str(rc))


def sc_pack_autodraw_guardrail(s, fx):
    print("\n# GUARDRAIL: a paid pack is DRAWN even when an OWED method is chosen (no double-charge)")
    # The Ryan bug: a self-booking member with a paid lesson pack picked/sent an owed method
    # (monthly_account/at_court) → the pack was bypassed → a full-price owed order (double-charge).
    # The server now auto-routes a matching pack to a token draw. Set it up and prove it.
    plan = BN.create_plan(s, club_id=fx.club_id, service_kind="lesson", sessions_count=10,
                          price_minor=340000, duration_minutes=60, coach_user_id=fx.coach_uid,
                          label="10 lessons w/ Allon")
    order = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member, bundle_plan_id=plan["id"])
    oid = order["order_id"]
    ev = NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=oid,
                                provider_payment_id="p_pack_guard", amount_minor=340000,
                                currency="ZAR", status="succeeded", direction="charge",
                                club_id=str(fx.club_id), user_id=str(fx.member), raw={"t": 9})
    apply_payment_event(ev, session=s)
    BN.activate_wallet_for_order(s, order_id=oid)
    w0 = s.execute(text("SELECT minutes_remaining FROM billing.token_wallet WHERE order_id=:o"),
                   {"o": str(oid)}).mappings().first()
    check("pack active with 600 min", w0 and w0["minutes_remaining"] == 600, str(dict(w0) if w0 else None))

    def _book(hour, mode):
        return B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                                booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                                starts_at=iso(at(fx, hour)), ends_at=iso(at(fx, hour + 1)),
                                settlement_mode=mode)

    # 1) A member picks MONTHLY ACCOUNT but holds a matching pack → the pack is drawn (R0 token).
    r1 = _book(9, "monthly_account")
    check("owed-mode lesson booked", r1.get("ok"), str(r1))
    o1 = _order(s, r1["booking"]["order_id"])
    check("→ auto-drew the pack: order settlement='token'", o1 and o1["settlement_mode"] == "token", str(o1 and o1["settlement_mode"]))
    check("→ order is R0 paid (NOT a duplicate owed order)", o1 and o1["status"] == "paid" and o1["amount_minor"] == 0, str(o1))
    w1 = s.execute(text("SELECT minutes_remaining FROM billing.token_wallet WHERE order_id=:o"),
                   {"o": str(oid)}).mappings().first()
    check("→ pack drawn 60 min → 540 remaining", w1["minutes_remaining"] == 540, str(dict(w1)))

    # 2) Same with AT_COURT → also drawn.
    r2 = _book(11, "at_court")
    o2 = _order(s, r2["booking"]["order_id"])
    check("at-court + pack also draws token (R0)", o2 and o2["settlement_mode"] == "token" and o2["amount_minor"] == 0, str(o2))

    # 3) NO double-count: the member owes NOTHING (only the paid pack exists; lessons are R0).
    stmt = ST.statement(s, club_id=fx.club_id, user_id=fx.member)
    check("member owes R0 (no duplicate owed lesson orders)", int(stmt.get("total_owed_minor") or 0) == 0,
          "owed=" + str(stmt.get("total_owed_minor")))

    # 4) Guardrail only fires on a MATCH: drain the pack, then an owed-mode lesson stays owed (PAYG).
    s.execute(text("UPDATE billing.token_wallet SET minutes_remaining=0, status='exhausted' WHERE order_id=:o"),
              {"o": str(oid)})
    r4 = _book(13, "monthly_account")
    o4 = _order(s, r4["booking"]["order_id"])
    check("exhausted pack → owed-mode stays owed (monthly_account)", o4 and o4["settlement_mode"] == "monthly_account" and o4["status"] == "open", str(o4))


def sc_reconcile_activates_pack(s, fx):
    print("\n# RECONCILE PARITY: activate_purchase grants a pending pack + is idempotent (the no-email bug)")
    # The reconcile (missed-webhook) path used to mark an online pack PAID without activating the wallet
    # or emitting the email. The shared activate_purchase helper now closes that gap.
    from yoco_billing.activation import activate_purchase
    plan = BN.create_plan(s, club_id=fx.club_id, service_kind="lesson", sessions_count=5,
                          price_minor=170000, duration_minutes=60, coach_user_id=fx.coach_uid, label="5 pk")
    order = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member, bundle_plan_id=plan["id"])
    oid = order["order_id"]
    # Simulate reconcile recovering the payment (marks order paid) WITHOUT the old inline activation.
    ev = NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=oid,
                                provider_payment_id="p_reco_1", amount_minor=170000, currency="ZAR",
                                status="succeeded", direction="charge", club_id=str(fx.club_id),
                                user_id=str(fx.member), raw={"source": "reconcile"})
    apply_payment_event(ev, session=s)
    w_pending = s.execute(text("SELECT status FROM billing.token_wallet WHERE order_id=:o"),
                          {"o": str(oid)}).mappings().first()
    check("wallet is PENDING before activation (the gap)", w_pending and w_pending["status"] == "pending", str(dict(w_pending) if w_pending else None))
    # The parity fix: reconcile now calls activate_purchase → the pack activates.
    res = activate_purchase(s, order_id=str(oid), club_id=str(fx.club_id))
    check("activate_purchase granted the pack", res.get("bundle") and res["bundle"].get("status") == "granted", str(res.get("bundle")))
    w_active = s.execute(text("SELECT status, minutes_remaining FROM billing.token_wallet WHERE order_id=:o"),
                         {"o": str(oid)}).mappings().first()
    check("wallet now ACTIVE + granted (usable)", w_active and w_active["status"] == "active" and w_active["minutes_remaining"] == 300, str(dict(w_active)))
    # Idempotent: a webhook landing AFTER reconcile calls it again → no second grant.
    res2 = activate_purchase(s, order_id=str(oid), club_id=str(fx.club_id))
    check("second activation is idempotent (already active, not re-granted)", res2.get("bundle") and res2["bundle"].get("status") != "granted", str(res2.get("bundle")))
    w_final = s.execute(text("SELECT minutes_remaining FROM billing.token_wallet WHERE order_id=:o"),
                        {"o": str(oid)}).mappings().first()
    check("balance unchanged after idempotent re-activate (still 300)", w_final["minutes_remaining"] == 300, str(dict(w_final)))


def sc_reconcile_guard_activates_pack(s, fx):
    print("\n# GUARD: reconcile (missed-webhook recovery) MUST activate the pack, not just mark it paid")
    # End-to-end behavioural guard: drive the REAL reconcile_order (with a stubbed Yoco get_checkout)
    # and assert the recovered pack ends up ACTIVE. If anyone removes the activate_purchase call from
    # reconcile again, the wallet stays 'pending' → THIS fails, so the reconcile-parity gap can't
    # silently reopen. (The static call is the mechanism; this proves the OUTCOME.)
    from yoco_billing import client as yoco_client
    from yoco_billing import reconcile as RC
    plan = BN.create_plan(s, club_id=fx.club_id, service_kind="lesson", sessions_count=5,
                          price_minor=170000, duration_minutes=60, coach_user_id=fx.coach_uid, label="5pk-guard")
    order = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member, bundle_plan_id=plan["id"],
                                   settlement_mode="online")
    oid = order["order_id"]
    check("online pack starts awaiting_payment", _order(s, oid)["status"] == "awaiting_payment", str(_order(s, oid)))
    wp = s.execute(text("SELECT status FROM billing.token_wallet WHERE order_id=:o"), {"o": str(oid)}).scalar()
    check("its wallet starts PENDING", wp == "pending", str(wp))
    # reconcile finds the checkout via a payment_attempt row (as the real checkout-create writes).
    s.execute(text("INSERT INTO billing.payment_attempt (club_id, order_id, provider, intent_id, status) "
                   "VALUES (:c,:o,'yoco','ch_guard_1','created')"), {"c": fx.club_id, "o": oid})
    # Stub Yoco's GET checkout → a COMPLETED checkout with a paymentId (no network).
    _orig = yoco_client.get_checkout
    yoco_client.get_checkout = lambda checkout_id, **_kw: {
        "status": "completed", "paymentId": "p_guard_reco_1",
        "amount": 170000, "currency": "ZAR", "metadata": {"club_id": str(fx.club_id)}}
    try:
        res = RC.reconcile_order(s, order_id=str(oid))
    finally:
        yoco_client.get_checkout = _orig
    check("reconcile recovered the payment (order paid)",
          res.get("changed") and _order(s, oid)["status"] == "paid", str(res))
    w = s.execute(text("SELECT status, minutes_remaining FROM billing.token_wallet WHERE order_id=:o"),
                  {"o": str(oid)}).mappings().first()
    check("GUARD: reconciled pack wallet is ACTIVE + granted (reconcile called activate_purchase)",
          w and w["status"] == "active" and w["minutes_remaining"] == 300, str(dict(w) if w else None))


def sc_purchase_transaction_record(s, fx):
    print("\n# A PURCHASE (pack/membership) is a first-class TRANSACTION RECORD (order_story) + void unwinds it")
    # A pack purchase has the SAME transaction-record shape a booking does (money card + audit log +
    # actions) — so it opens the event story, not a dead-end receipt.
    plan = BN.create_plan(s, club_id=fx.club_id, service_kind="lesson", sessions_count=10,
                          price_minor=340000, duration_minutes=60, coach_user_id=fx.coach_uid, label="10 Lessons")
    po = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member, bundle_plan_id=plan["id"],
                                settlement_mode="monthly_account")
    rec = B.order_story(s, club_id=fx.club_id, order_id=po["order_id"], scope="owner")
    check("pack purchase HAS a transaction record", rec is not None)
    check("record: kind=pack, owed, void offered, has an audit log",
          rec and rec["booking_type"] == "pack" and rec["charge"]["state"] == "owed"
          and rec["can"].get("void") and len(rec["log"]) >= 1,
          str(rec and (rec["booking_type"], rec["charge"]["state"], rec["can"].get("void"), len(rec["log"]))))
    # Client scope: STRICTLY the caller's own order + NO destructive actions (no billing leak to others).
    check("client scope: another user's order → None (no leak)",
          B.order_story(s, club_id=fx.club_id, order_id=po["order_id"], scope="client", user_id=str(fx.coach_uid)) is None)
    cown = B.order_story(s, club_id=fx.club_id, order_id=po["order_id"], scope="client", user_id=str(fx.member))
    check("client scope: own order, only pay/receipt/request_refund",
          cown and not cown["can"].get("void") and set(cown["can"].keys()) <= {"pay", "receipt", "request_refund"},
          str(cown and cown["can"]))
    # Void the owed PACK order → void_order expires its wallet (the record's cancel cleanup).
    ST.void_order(s, club_id=fx.club_id, order_id=po["order_id"], write_off=False)
    w = s.execute(text("SELECT status FROM billing.token_wallet WHERE order_id=:o"), {"o": po["order_id"]}).scalar()
    check("void pack order → its wallet is expired (no dangling grant)", w == "expired", str(w))
    rec2 = B.order_story(s, club_id=fx.club_id, order_id=po["order_id"], scope="owner")
    check("after void: record state void, void no longer offered", rec2 and rec2["charge"]["state"] == "void" and not rec2["can"].get("void"))

    # Void an unpaid MEMBERSHIP order → its subscription is cancelled (cancel the unpaid membership).
    prod = s.execute(text("INSERT INTO billing.product (club_id,kind,name) VALUES (:c,'membership','M2') RETURNING id"), {"c": fx.club_id}).scalar_one()
    pr = s.execute(text("INSERT INTO billing.price (club_id,product_id,audience,amount_minor,currency_code,unit,term_months,label,active,status) VALUES (:c,:p,'any',22000,'ZAR','per_month',1,'Fam',true,'active') RETURNING id"), {"c": fx.club_id, "p": prod}).scalar_one()
    mo = MB.create_membership_order(s, club_id=fx.club_id, user_id=fx.member, price_id=str(pr), settlement_mode="monthly_account")
    check("membership purchase record kind=membership", B.order_story(s, club_id=fx.club_id, order_id=mo["order_id"], scope="owner")["booking_type"] == "membership")
    ST.void_order(s, club_id=fx.club_id, order_id=mo["order_id"], write_off=False)
    sub = s.execute(text("SELECT status FROM billing.membership_subscription WHERE order_id=:o"), {"o": mo["order_id"]}).scalar()
    check("void membership order → subscription cancelled", sub == "cancelled", str(sub))


def sc_online_class_confirms_on_payment(s, fx):
    from diary import classes as CL
    print("\n# Online class: seat HELD on enrol, CONFIRMED (hold cleared) only on PAYMENT (no premature confirm)")
    prod = s.execute(text("INSERT INTO billing.product (club_id,kind,name,coach_user_id) VALUES (:c,'class','OnlineClass',:u) RETURNING id"),
                     {"c": fx.club_id, "u": fx.coach_uid}).scalar_one()
    pid = _price(s, fx.club_id, prod, 12000, unit="per_session")
    res = s.execute(text("INSERT INTO diary.resource (club_id,kind,name,coach_user_id,capacity) VALUES (:c,'class','OnlineClass',:u,10) RETURNING id"),
                    {"c": fx.club_id, "u": fx.coach_uid}).scalar_one()
    cs = s.execute(text("INSERT INTO diary.class_session (club_id,resource_id,coach_user_id,starts_at,ends_at,capacity,price_id,status) "
                        "VALUES (:c,:r,:u,:sa,:ea,10,:p,'scheduled') RETURNING id"),
                   {"c": fx.club_id, "r": res, "u": fx.coach_uid, "sa": at(fx, 16), "ea": at(fx, 17), "p": pid}).scalar_one()
    r = CL.enrol(s, club_id=fx.club_id, class_session_id=str(cs), user_id=fx.member, settlement_mode="online")
    check("online class enrol ok", r.get("ok"), str(r))
    eid = r["enrolment"]["id"]; oid = r.get("order_id")
    check("class order is awaiting_payment", oid and _order(s, oid)["status"] == "awaiting_payment", str(_order(s, oid) if oid else None))
    check("seat HELD pending payment (held_until set → no premature confirm)",
          s.execute(text("SELECT held_until FROM diary.enrolment WHERE id=:e"), {"e": eid}).scalar() is not None)
    apply_payment_event(NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=oid,
                                               provider_payment_id="p_oc1", amount_minor=12000, currency="ZAR",
                                               status="succeeded", direction="charge", club_id=str(fx.club_id),
                                               user_id=str(fx.member), raw={}), session=s)
    check("order paid", _order(s, oid)["status"] == "paid")
    check("ON PAYMENT: hold CLEARED (confirm_paid_enrolments ran → the confirmation fires here, not at enrol)",
          s.execute(text("SELECT held_until FROM diary.enrolment WHERE id=:e"), {"e": eid}).scalar() is None)


def sc_membership(s, fx):
    print("\n# Membership: active sub covers courts (R0); access window enforced; trial idempotent")
    # An active (manual) membership with no access window → covers any time.
    s.execute(text("INSERT INTO billing.membership_subscription (club_id, user_id, status, provider, "
                   "current_period_end) VALUES (:c,:u,'active','manual', CURRENT_DATE + 30)"),
              {"c": fx.club_id, "u": fx.member})
    check("has_active_membership true", PR.has_active_membership(s, club_id=fx.club_id, user_id=fx.member))
    check("membership covers a court (no window)",
          PR.membership_covers(s, club_id=fx.club_id, user_id=fx.member, starts_at=at(fx, 9)))
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="court", resource_id=fx.courts[0],
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)),
                         settlement_mode="membership_covered")
    o = _order(s, r["booking"]["order_id"])
    check("covered court order is R0 + paid", o["amount_minor"] == 0 and o["status"] == "paid", str(o))

    # A second member on a WINDOWED tier (weekdays 06:00–17:00) — covered inside, PAYG outside.
    m2 = _mk_user(s, "m2@bill.test", "Mem2")
    s.execute(text("INSERT INTO iam.membership (club_id, user_id, role, member_status) "
                   "VALUES (:c,:u,'member','active')"), {"c": fx.club_id, "u": m2})
    win_price = _price(s, fx.club_id, s.execute(
        text("SELECT id FROM billing.product WHERE club_id=:c AND kind='membership' LIMIT 1"),
        {"c": fx.club_id}).scalar(), 18000, unit="per_month", term=1, label="Student",
        access_days="1,2,3,4,5", start_min=360, end_min=1020)
    s.execute(text("INSERT INTO billing.membership_subscription (club_id, user_id, price_id, status, "
                   "provider, current_period_end) VALUES (:c,:u,:p,'active','manual', CURRENT_DATE + 30)"),
              {"c": fx.club_id, "u": m2, "p": win_price})
    # target day is a weekday (we pick +3d; ensure a weekday slot). 10:00 inside, 18:00 outside.
    inside = PR.membership_covers(s, club_id=fx.club_id, user_id=m2, starts_at=at(fx, 10))
    outside = PR.membership_covers(s, club_id=fx.club_id, user_id=m2, starts_at=at(fx, 18))
    is_weekday = fx.target.weekday() < 5
    check("windowed tier covers 10:00 inside hours (weekday)", inside or not is_weekday,
          f"inside={inside} weekday={is_weekday}")
    check("windowed tier does NOT cover 18:00 (after 17:00)", not outside, f"outside={outside}")

    # grant_signup_trial is one-shot / idempotent.
    m3 = _mk_user(s, "m3@bill.test", "Mem3")
    g1 = MB.grant_signup_trial(s, club_id=fx.club_id, user_id=m3, days=7)
    g2 = MB.grant_signup_trial(s, club_id=fx.club_id, user_id=m3, days=7)
    n = s.execute(text("SELECT count(*) FROM billing.membership_subscription "
                       "WHERE club_id=:c AND user_id=:u AND provider='trial'"),
                  {"c": fx.club_id, "u": m3}).scalar()
    check("signup trial granted once, not double", n == 1, f"trial rows={n} g1={g1} g2={g2}")


def sc_membership_purchase(s, fx):
    print("\n# Membership purchase: payment modes (per-service) + online vs offline settlement")
    # Per-service payment preference round-trips on the membership product (the default).
    MB.set_membership_payment_modes(s, club_id=fx.club_id, modes=["at_court"])
    check("membership pay modes set to [at_court]",
          MB.membership_payment_modes(s, club_id=fx.club_id) == ["at_court"])
    MB.set_membership_payment_modes(s, club_id=fx.club_id, modes=None)
    check("membership pay modes cleared → inherit (None)",
          MB.membership_payment_modes(s, club_id=fx.club_id) is None)

    # PER-TIER override: a single membership tier carries its OWN payment options, layered over the
    # product default → global. The fixture price gets [at_court] only; clearing inherits again.
    s.execute(text("UPDATE billing.price SET payment_modes = 'at_court' WHERE id = :p"),
              {"p": fx.membership_price})
    check("per-tier price pref resolves to [at_court]",
          MB.membership_modes_pref(s, club_id=fx.club_id, price_id=fx.membership_price) == ["at_court"])
    # product default takes over once the tier inherits
    MB.set_membership_payment_modes(s, club_id=fx.club_id, modes=["online", "at_court"])
    s.execute(text("UPDATE billing.price SET payment_modes = NULL WHERE id = :p"),
              {"p": fx.membership_price})
    check("cleared tier falls back to product default",
          MB.membership_modes_pref(s, club_id=fx.club_id, price_id=fx.membership_price) == ["online", "at_court"])
    MB.set_membership_payment_modes(s, club_id=fx.club_id, modes=None)  # reset for the rest of the scenario

    # ONLINE purchase → awaiting_payment order, NOT active until the webhook (needs_checkout).
    bu = _mk_user(s, "buy_online@bill.test", "BuyOnline")
    s.execute(text("INSERT INTO iam.membership (club_id, user_id, role, member_status) "
                   "VALUES (:c,:u,'member','active')"), {"c": fx.club_id, "u": bu})
    onl = MB.create_membership_order(s, club_id=fx.club_id, user_id=bu,
                                     price_id=fx.membership_price, settlement_mode="online")
    check("online order needs_checkout, not yet active",
          onl["needs_checkout"] and not onl["activated"], str(onl))
    check("online order is awaiting_payment", _order(s, onl["order_id"])["status"] == "awaiting_payment")
    check("online buyer NOT a member until paid",
          not PR.has_active_membership(s, club_id=fx.club_id, user_id=bu))

    # OFFLINE (at the desk) → 'open' order + membership ACTIVE immediately (no checkout).
    bu2 = _mk_user(s, "buy_desk@bill.test", "BuyDesk")
    s.execute(text("INSERT INTO iam.membership (club_id, user_id, role, member_status) "
                   "VALUES (:c,:u,'member','active')"), {"c": fx.club_id, "u": bu2})
    off = MB.create_membership_order(s, club_id=fx.club_id, user_id=bu2,
                                     price_id=fx.membership_price, settlement_mode="at_court")
    check("offline order: no checkout, activated immediately",
          (not off["needs_checkout"]) and off["activated"], str(off))
    check("offline order is 'open' (owed at desk)", _order(s, off["order_id"])["status"] == "open")
    check("offline buyer IS a member straight away",
          PR.has_active_membership(s, club_id=fx.club_id, user_id=bu2))

    # Status surfaces the actual plan name; self-cancel reverts to PAYG.
    stat = MB.membership_status(s, club_id=fx.club_id, user_id=bu2)
    check("status carries a plan name + subscription id",
          bool(stat.get("plan_name")) and bool(stat.get("subscription_id")), str(stat.get("plan_name")))
    canc = MB.cancel_membership(s, club_id=fx.club_id, user_id=bu2)
    check("self-cancel ends the membership (1 row)", canc["cancelled"] == 1, str(canc))
    check("cancelled buyer is no longer a member",
          not PR.has_active_membership(s, club_id=fx.club_id, user_id=bu2))


def sc_refund_request(s, fx):
    print("\n# Refund request lifecycle: create → list → decline (terminal) → withdraw")
    # A paid order to refund.
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="court", resource_id=fx.courts[0],
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)), settlement_mode="at_court")
    oid = r["booking"]["order_id"]
    O.record_desk_payment(s, club_id=fx.club_id, order_id=oid, amount_minor=15000,
                          provider="cash", provider_payment_id="RCPT-RF", user_id=fx.member)
    req, err = RF.create_refund_request(s, club_id=fx.club_id, user_id=fx.member, order_id=oid,
                                        reason="rain")
    check("refund request created", err is None and req, str(err))
    # Duplicate open request is refused.
    _, err2 = RF.create_refund_request(s, club_id=fx.club_id, user_id=fx.member, order_id=oid)
    check("duplicate open request refused", err2 == "DUPLICATE", str(err2))
    lst = RF.list_refund_requests_admin(s, club_id=fx.club_id, status="pending")
    check("admin sees the pending request", len(lst) == 1, f"count={len(lst)}")
    dec, derr = RF.decline_refund_request(s, club_id=fx.club_id, request_id=req["id"],
                                          decided_by=fx.member, note="no")
    check("decline → 'declined'", derr is None and dec["status"] == "declined", str(derr))
    _, derr2 = RF.decline_refund_request(s, club_id=fx.club_id, request_id=req["id"],
                                         decided_by=fx.member)
    check("re-deciding a closed request → NOT_PENDING", derr2 == "NOT_PENDING", str(derr2))


def sc_refund_clawback(s, fx):
    print("\n# Refund clawback: a refunded lesson reverses the coach's commission PROPORTIONALLY")
    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, "
                   "effective_from, active) VALUES (:c,'club',30,:ef,true)"),
              {"c": fx.club_id, "ef": datetime.now(timezone.utc) - timedelta(days=1)})
    # Lesson online R400, paid → coach earns R280 (70% of R400 @ 30% club cut).
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 15)), ends_at=iso(at(fx, 16)), settlement_mode="online")
    oid = r["booking"]["order_id"]
    ev = NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=oid,
                                provider_payment_id="p_claw_1", amount_minor=40000, currency="ZAR",
                                status="succeeded", direction="charge", club_id=str(fx.club_id),
                                user_id=str(fx.member), raw={"t": 20})
    apply_payment_event(ev, session=s)
    check("coach earns R280 on the paid lesson",
          CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) == 28000,
          str(CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)))
    # FULL refund (Yoco sends NO amount) → full clawback → coach back to R0, club eats only its own cut.
    rev = NormalizedPaymentEvent(provider="yoco", kind="refunded", order_ref=oid,
                                 provider_payment_id="rf_claw_1", amount_minor=0, currency="ZAR",
                                 status="refunded", direction="refund", club_id=str(fx.club_id),
                                 user_id=str(fx.member), raw={"t": 21})
    res = apply_payment_event(rev, session=s)
    check("full refund claws back the coach's commission (→ R0)",
          CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) == 0,
          f"bal={CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)} "
          f"claw={res.get('commission_clawback')}")
    check("order marked refunded", _order(s, oid)["status"] == "refunded")
    apply_payment_event(rev, session=s)   # replay
    check("refund replay is idempotent (still R0, no double clawback)",
          CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) == 0)

    # PARTIAL refund on a second lesson: half back → half the commission clawed (R140 of R280).
    r2 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                          starts_at=iso(at(fx, 17)), ends_at=iso(at(fx, 18)), settlement_mode="online")
    oid2 = r2["booking"]["order_id"]
    apply_payment_event(NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=oid2,
                        provider_payment_id="p_claw_2", amount_minor=40000, currency="ZAR",
                        status="succeeded", direction="charge", club_id=str(fx.club_id),
                        user_id=str(fx.member), raw={"t": 22}), session=s)
    bal_before = CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    apply_payment_event(NormalizedPaymentEvent(provider="yoco", kind="refunded", order_ref=oid2,
                        provider_payment_id="rf_claw_2", amount_minor=20000, currency="ZAR",
                        status="refunded", direction="refund", club_id=str(fx.club_id),
                        user_id=str(fx.member), raw={"t": 23}), session=s)
    bal_after = CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    check("half refund claws back half the commission (R140 of R280)",
          bal_before - bal_after == 14000, f"before={bal_before} after={bal_after}")


def sc_membership_cancel_voids_order(s, fx):
    print("\n# Cancel an UNPAID plan → its owed order is voided (drops off the statement); PAID untouched")
    from billing import statement as ST
    bu = _mk_user(s, "cancel_void@bill.test", "CancelVoid")
    s.execute(text("INSERT INTO iam.membership (club_id, user_id, role, member_status) "
                   "VALUES (:c,:u,'member','active')"), {"c": fx.club_id, "u": bu})
    off = MB.create_membership_order(s, club_id=fx.club_id, user_id=bu,
                                     price_id=fx.membership_price, settlement_mode="at_court")
    oid = off["order_id"]
    check("offline plan is an owed 'open' order", _order(s, oid)["status"] == "open")
    check("statement shows the owed plan before cancel",
          ST.statement(s, club_id=fx.club_id, user_id=bu)["count"] >= 1)
    canc = MB.cancel_membership(s, club_id=fx.club_id, user_id=bu)
    check("cancel voided exactly one unpaid order", canc.get("voided_orders") == 1, str(canc))
    check("cancelled plan's order is now 'void'", _order(s, oid)["status"] == "void")
    check("statement is clear after cancel (unpaid plan gone)",
          ST.statement(s, club_id=fx.club_id, user_id=bu)["count"] == 0)

    # A PAID plan is NOT voided on cancel (a refund is a separate flow).
    bu2 = _mk_user(s, "cancel_paid@bill.test", "CancelPaid")
    s.execute(text("INSERT INTO iam.membership (club_id, user_id, role, member_status) "
                   "VALUES (:c,:u,'member','active')"), {"c": fx.club_id, "u": bu2})
    off2 = MB.create_membership_order(s, club_id=fx.club_id, user_id=bu2,
                                      price_id=fx.membership_price, settlement_mode="at_court")
    oid2 = off2["order_id"]
    O.record_desk_payment(s, club_id=fx.club_id, order_id=oid2,
                          amount_minor=_order(s, oid2)["amount_minor"], provider="cash",
                          provider_payment_id="RCPT-PAIDPLAN", user_id=bu2)
    check("paid plan order is 'paid'", _order(s, oid2)["status"] == "paid")
    canc2 = MB.cancel_membership(s, club_id=fx.club_id, user_id=bu2)
    check("cancel does NOT void a paid plan", canc2.get("voided_orders") == 0, str(canc2))
    check("paid plan order stays 'paid' after cancel", _order(s, oid2)["status"] == "paid")


def sc_client_month_end(s, fx):
    print("\n# Coach month-end: single-client invoice (paid + owed) + issue + 360 money merge")
    from coach import repositories as CR
    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, "
                   "effective_from, active) VALUES (:c,'club',30,:ef,true)"),
              {"c": fx.club_id, "ef": datetime.now(timezone.utc) - timedelta(days=1)})
    ym = s.execute(text("SELECT to_char(now(),'YYYY-MM')")).scalar()
    # A PAID online lesson → the client is a real coaching relationship + a 'paid' invoice line.
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)), settlement_mode="online")
    apply_payment_event(NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded",
                        order_ref=r["booking"]["order_id"], provider_payment_id="p_inv_1",
                        amount_minor=40000, currency="ZAR", status="succeeded", direction="charge",
                        club_id=str(fx.club_id), user_id=str(fx.member), raw={"t": 40}), session=s)
    # An OWED off-platform lesson on the tab from LAST month (invoiced, so overdue) and one from
    # THIS month (not invoiced until the 1st).
    s.execute(text("INSERT INTO billing.coach_arrears (club_id, coach_user_id, client_user_id, "
                   "gross_minor, currency, status, created_at) "
                   "VALUES (:c,:coach,:u,40000,'ZAR','owed', date_trunc('month', now()) - interval '5 days')"),
              {"c": fx.club_id, "coach": fx.coach_uid, "u": fx.member})
    s.execute(text("INSERT INTO billing.coach_arrears (club_id, coach_user_id, client_user_id, "
                   "gross_minor, currency, status) VALUES (:c,:coach,:u,25000,'ZAR','owed')"),
              {"c": fx.club_id, "coach": fx.coach_uid, "u": fx.member})

    inv = CM.client_invoice_data(s, club_id=fx.club_id, coach_user_id=fx.coach_uid,
                                 client_user_id=fx.member, month=ym)
    check("invoice shows a PAID line + both OWED lines",
          inv["totals"]["paid_minor"] > 0 and inv["totals"]["owed_minor"] == 65000, str(inv["totals"]))
    res = CM.issue_client_invoice(s, club_id=fx.club_id, coach_user_id=fx.coach_uid,
                                  client_user_id=fx.member, month=ym)
    check("a payment reminder chases only EARLIER months' debt, not this month's (not yet invoiced)",
          res["owed_minor"] == 40000 and res["notified"], str(res))

    # The coach's per-client month view is now a view off the ONE composer (scope='coach', month=ym):
    # coaching totals + arrears + the per-service breakdown (month → client → service → transaction).
    from client360 import get_client_360
    c = get_client_360(s, club_id=fx.club_id, user_id=fx.member, scope="coach",
                       coach_user_id=fx.coach_uid, month=ym)
    tot = (c or {}).get("coaching", {}).get("totals", {})
    check("coach 360 merges month money (paid + owed)",
          bool(c) and tot.get("owed_minor") == 65000 and tot.get("paid_minor") > 0, str(tot))
    check("coach 360 lists this client's owed arrears line",
          any(a.get("status") == "owed" for a in c.get("coaching", {}).get("arrears_items", [])),
          str(len(c.get("coaching", {}).get("arrears_items", []))))
    check("coach 360 carries a per-service breakdown (month→client→service tier)",
          isinstance(c.get("service_breakdown", {}).get("services"), list),
          str(c.get("service_breakdown")))
    # A coach can only invoice THEIR OWN client — an unrelated user yields an empty invoice.
    other = _mk_user(s, "stranger@bill.test", "Stranger")
    empty = CM.client_invoice_data(s, club_id=fx.club_id, coach_user_id=fx.coach_uid,
                                   client_user_id=other, month=ym)
    check("no coaching relationship → empty invoice",
          empty["totals"]["paid_minor"] == 0 and empty["totals"]["owed_minor"] == 0, str(empty["totals"]))


def _line_of(s, oid):
    return s.execute(text("SELECT id FROM billing.order_line WHERE order_id=:o ORDER BY created_at LIMIT 1"),
                     {"o": str(oid)}).scalar()


def _seed_owed_arrears(s, fx, order_line_id, gross=40000):
    s.execute(text("INSERT INTO billing.coach_arrears (club_id, coach_user_id, client_user_id, "
                   "order_line_id, gross_minor, currency, status) "
                   "VALUES (:c,:coach,:u,:ol,:g,'ZAR','owed')"),
              {"c": fx.club_id, "coach": fx.coach_uid, "u": fx.member, "ol": order_line_id, "g": gross})


def _arrears_status(s, order_line_id):
    return s.execute(text("SELECT status FROM billing.coach_arrears WHERE order_line_id=:ol"),
                     {"ol": order_line_id}).scalar()


def sc_lockstep_desk_pay(s, fx):
    print("\n# Lockstep: desk-paying an at-court lesson clears arrears + no double-commission")
    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, "
                   "effective_from, active) VALUES (:c,'club',30,:ef,true)"),
              {"c": fx.club_id, "ef": datetime.now(timezone.utc) - timedelta(days=1)})
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)), settlement_mode="at_court")
    oid = r["booking"]["order_id"]; ol = _line_of(s, oid)
    _seed_owed_arrears(s, fx, ol)                                # an owed lesson on the coach tab
    O.record_desk_payment(s, club_id=fx.club_id, order_id=oid, amount_minor=40000, provider="cash",
                          provider_payment_id="RCPT-DESK", user_id=fx.member)
    check("desk pay cleared the coach's owed tab (lockstep)", _arrears_status(s, ol) == "collected",
          str(_arrears_status(s, ol)))
    # CASH on a coaching order = the COACH took it (the club only receives Yoco/EFT), so the ledger
    # books the club's commission as owed BY him: -30% of R400. The lockstep point of this scenario
    # is unchanged — the commission accrues exactly ONCE, whichever way it points.
    bal = CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    check("coach commission accrued exactly once on desk pay", bal == -12000, f"bal={bal}")
    # Simulate drift (arrears back to 'owed') then a stray 'mark collected' → guard = no double.
    s.execute(text("UPDATE billing.coach_arrears SET status='owed' WHERE order_line_id=:ol"), {"ol": ol})
    aid = s.execute(text("SELECT id FROM billing.coach_arrears WHERE order_line_id=:ol"), {"ol": ol}).scalar()
    res = CM.mark_arrears_collected(s, club_id=fx.club_id, arrears_id=aid)
    check("re-collect on an already-paid order is a no-op (guard)",
          res.get("status") == "reconciled" and res.get("splits") == 0, str(res))
    check("coach commission NOT doubled after stray re-collect",
          CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) == -12000, "doubled!")


def sc_void_clears_arrears(s, fx):
    print("\n# Void/write-off an order also drops it off the coach tab (no commission on a forgiven lesson)")
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 11)), ends_at=iso(at(fx, 12)), settlement_mode="at_court")
    oid = r["booking"]["order_id"]; ol = _line_of(s, oid)
    _seed_owed_arrears(s, fx, ol)
    ST.void_order(s, club_id=fx.club_id, order_id=oid, write_off=True, reason="goodwill")
    check("write-off dropped the lesson off the coach tab", _arrears_status(s, ol) == "written_off",
          str(_arrears_status(s, ol)))
    aid = s.execute(text("SELECT id FROM billing.coach_arrears WHERE order_line_id=:ol"), {"ol": ol}).scalar()
    res = CM.mark_arrears_collected(s, club_id=fx.club_id, arrears_id=aid)
    check("can't collect commission on a written-off lesson",
          res.get("splits") == 0 and CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) == 0,
          str(res))


def sc_settlement_refund_clawback(s, fx):
    print("\n# Refund of a 'pay all' settlement order claws back the child lesson's commission")
    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, "
                   "effective_from, active) VALUES (:c,'club',30,:ef,true)"),
              {"c": fx.club_id, "ef": datetime.now(timezone.utc) - timedelta(days=1)})
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)), settlement_mode="at_court")
    settle = ST.create_settlement_order(s, club_id=fx.club_id, user_id=fx.member)
    check("settlement order covers the owed lesson", settle and settle["amount_minor"] == 40000, str(settle))
    sid = settle["order_id"]
    apply_payment_event(NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=sid,
                        provider_payment_id="p_settle_cb", amount_minor=40000, currency="ZAR",
                        status="succeeded", direction="charge", club_id=str(fx.club_id),
                        user_id=str(fx.member), raw={"t": 50}), session=s)
    check("coach earned R280 via the settlement", CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) == 28000,
          str(CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)))
    apply_payment_event(NormalizedPaymentEvent(provider="yoco", kind="refunded", order_ref=sid,
                        provider_payment_id="rf_settle_cb", amount_minor=0, currency="ZAR",
                        status="refunded", direction="refund", club_id=str(fx.club_id),
                        user_id=str(fx.member), raw={"t": 51}), session=s)
    check("refunding the settlement claws back the child lesson's commission (→ R0)",
          CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) == 0,
          str(CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)))


def sc_abandoned_reclaim_on_read(s, fx):
    print("\n# Abandoned 'pay all' checkout re-surfaces the debt on READ (not just on retry)")
    for hh in (9, 11):
        B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="court", resource_id=fx.courts[0],
                         starts_at=iso(at(fx, hh)), ends_at=iso(at(fx, hh + 1)), settlement_mode="at_court")
    settle = ST.create_settlement_order(s, club_id=fx.club_id, user_id=fx.member)
    sid = settle["order_id"]
    check("while settling (in-flight), statement shows nothing owed",
          ST.statement(s, club_id=fx.club_id, user_id=fx.member)["count"] == 0)
    # Client abandons; the checkout ages past the in-flight grace window.
    s.execute(text("UPDATE billing.\"order\" SET created_at = created_at - interval '40 minutes' WHERE id=:o"),
              {"o": sid})
    st = ST.statement(s, club_id=fx.club_id, user_id=fx.member)
    check("an abandoned checkout re-surfaces the debt on read", st["count"] == 2 and st["total_owed_minor"] == 30000,
          str(st.get("count")) + "/" + str(st.get("total_owed_minor")))


def sc_client_by_service(s, fx):
    print("\n# Coach client record: sessions grouped BY SERVICE, drillable to the event")
    for hh in (9, 11):
        B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, hh)), ends_at=iso(at(fx, hh + 1)), settlement_mode="at_court")
    bd = CM.client_service_breakdown(s, club_id=fx.club_id, coach_user_id=fx.coach_uid,
                                     client_user_id=fx.member, month=None)
    check("by-service groups the 2 lessons into one service",
          len(bd["services"]) == 1 and bd["services"][0]["count"] == 2, str(bd.get("services")))
    check("service billed = both lessons (gross)", bd["billed_minor"] == bd["services"][0]["billed_minor"] and bd["billed_minor"] > 0, str(bd["billed_minor"]))
    check("each session carries booking_id for the event drill",
          all(it.get("booking_id") for it in bd["services"][0]["items"]), str(bd["services"][0]["items"]))
    # Write one lesson off + discount the other → the breakdown reflects the REAL state (not just 'owed').
    CM.accrue_arrears_for_club(s, club_id=fx.club_id)
    aids = s.execute(text("SELECT id, gross_minor FROM billing.coach_arrears WHERE club_id=:c AND coach_user_id=:co "
                          "AND client_user_id=:cl ORDER BY created_at"),
                     {"c": fx.club_id, "co": str(fx.coach_uid), "cl": str(fx.member)}).mappings().all()
    check("both lessons accrued an arrears line", len(aids) == 2, str(len(aids)))
    orig = int(aids[0]["gross_minor"] or 0)
    CM.adjust_arrears(s, club_id=fx.club_id, arrears_id=aids[0]["id"], status="written_off", reason="waived")
    CM.adjust_arrears(s, club_id=fx.club_id, arrears_id=aids[1]["id"], gross_minor=orig - 5000)  # discount R50
    bd2 = CM.client_service_breakdown(s, club_id=fx.club_id, coach_user_id=fx.coach_uid,
                                      client_user_id=fx.member, month=None)
    sts = sorted(it["status"] for it in bd2["services"][0]["items"])
    check("statuses now reflect written_off + discounted", sts == ["discounted", "written_off"], str(sts))
    disc = [it for it in bd2["services"][0]["items"] if it["status"] == "discounted"][0]
    check("discounted session shows reduced effective + original billed",
          disc["amount_minor"] == orig - 5000 and disc["billed_minor"] == orig, str(disc))
    check("total billed unchanged by write-off/discount (still gross)", bd2["billed_minor"] == bd["billed_minor"], str(bd2["billed_minor"]))


def sc_dispute_routing(s, fx):
    print("\n# Dispute routing: a coaching refund → the coach decides; a court refund → the club")
    # A paid LESSON (coaching service) → routes to the coach.
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)), settlement_mode="at_court")
    loid = r["booking"]["order_id"]
    O.record_desk_payment(s, club_id=fx.club_id, order_id=loid,
                          amount_minor=_order(s, loid)["amount_minor"], provider="cash",
                          provider_payment_id="RCPT-LSN", user_id=fx.member)
    lreq, lerr = RF.create_refund_request(s, club_id=fx.club_id, user_id=fx.member, order_id=loid,
                                          reason="coach late")
    check("coaching dispute routes to the coach",
          lerr is None and lreq["routed_to"] == "coach" and lreq["coach_user_id"] == str(fx.coach_uid),
          str(lreq))

    # A paid COURT (non-coaching) → routes to the club (no coach).
    rc = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="court", resource_id=fx.courts[0],
                          starts_at=iso(at(fx, 11)), ends_at=iso(at(fx, 12)), settlement_mode="at_court")
    coid = rc["booking"]["order_id"]
    O.record_desk_payment(s, club_id=fx.club_id, order_id=coid,
                          amount_minor=_order(s, coid)["amount_minor"], provider="cash",
                          provider_payment_id="RCPT-CRT", user_id=fx.member)
    creq, cerr = RF.create_refund_request(s, club_id=fx.club_id, user_id=fx.member, order_id=coid)
    check("court dispute routes to the club",
          cerr is None and creq["routed_to"] == "club" and creq["coach_user_id"] is None, str(creq))

    # The coach sees only THEIR dispute; the club oversees BOTH.
    coach_q = RF.list_refund_requests_coach(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    check("coach queue = only their coaching dispute",
          len(coach_q) == 1 and coach_q[0]["id"] == lreq["id"], f"n={len(coach_q)}")
    admin_q = RF.list_refund_requests_admin(s, club_id=fx.club_id, status="pending")
    check("club queue oversees both disputes", len(admin_q) == 2, f"n={len(admin_q)}")

    # A DIFFERENT coach cannot decide this coach's dispute.
    other = _mk_user(s, "othercoach2@bill.test", "OtherCoach2")
    _, ferr = RF.decline_refund_request(s, club_id=fx.club_id, request_id=lreq["id"],
                                        decided_by=other, require_coach_user_id=other)
    check("another coach is forbidden from deciding it", ferr == "FORBIDDEN", str(ferr))

    # The owning coach declines their own dispute (no money moves).
    dec, derr = RF.decline_refund_request(s, club_id=fx.club_id, request_id=lreq["id"],
                                          decided_by=fx.coach_uid, require_coach_user_id=fx.coach_uid,
                                          note="offered a make-up lesson")
    check("the owning coach can decline their dispute",
          derr is None and dec["status"] == "declined", str(derr))
    # The club can still decide the court dispute (oversight path, no coach guard).
    cdec, cderr = RF.decline_refund_request(s, club_id=fx.club_id, request_id=creq["id"],
                                            decided_by=fx.member, note="not eligible")
    check("the club decides the non-coaching dispute", cderr is None and cdec["status"] == "declined",
          str(cderr))


def sc_booking_story(s, fx):
    print("\n# Booking story: one payload assembles court + charge + players + eligibility")
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="court", resource_id=fx.courts[0],
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)), settlement_mode="at_court")
    bid = r["booking"]["id"]
    story = B.booking_story(s, club_id=fx.club_id, user_id=fx.member, booking_id=bid)
    check("story assembles court name + owed charge + pay action",
          story and story["court_name"] and story["charge"]["status"] == "owed"
          and story["can"]["pay"] and story["can"]["receipt"] is False, str(story and story.get("charge")))
    check("story lists the player(s)", story and len(story["players"]) >= 1, str(story and story.get("players")))
    # Scoped: a different user cannot read someone else's booking story.
    other = _mk_user(s, "peeker@bill.test", "Peeker")
    check("another user can't read the booking story",
          B.booking_story(s, club_id=fx.club_id, user_id=other, booking_id=bid) is None)


def sc_cancel_voids_order(s, fx):
    print("\n# Cancelling a booking voids its unpaid order (no phantom 'owed' after cancel)")
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="court", resource_id=fx.courts[0],
                         starts_at=iso(at(fx, 15)), ends_at=iso(at(fx, 16)), settlement_mode="at_court")
    bid = r["booking"]["id"]; oid = r["booking"]["order_id"]
    check("court is owed on the statement before cancel", _order(s, oid)["status"] == "open")
    st0 = ST.statement(s, club_id=fx.club_id, user_id=fx.member)
    check("statement lists the owed court", any(i["order_id"] == str(oid) for i in st0["items"]), str(st0["count"]))
    B.cancel_booking(s, club_id=fx.club_id, booking_id=bid, actor_user_id=fx.member, role="member")
    check("cancelled booking's order is now void", _order(s, oid)["status"] == "void")
    st1 = ST.statement(s, club_id=fx.club_id, user_id=fx.member)
    check("cancelled booking no longer owed", not any(i["order_id"] == str(oid) for i in st1["items"]),
          f"still owed count={st1['count']}")


def sc_phantom_cleanup(s, fx):
    print("\n# Self-heal: a cancelled-booking order stuck 'open' is voided on statement read")
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="court", resource_id=fx.courts[0],
                         starts_at=iso(at(fx, 17)), ends_at=iso(at(fx, 18)), settlement_mode="at_court")
    bid = r["booking"]["id"]; oid = r["booking"]["order_id"]
    # Simulate a PRE-FIX phantom: cancel the booking directly, leaving the order 'open'.
    s.execute(text("UPDATE diary.booking SET status='cancelled' WHERE id=:b"), {"b": bid})
    check("phantom order is 'open' before heal", _order(s, oid)["status"] == "open")
    st = ST.statement(s, club_id=fx.club_id, user_id=fx.member)     # read → self-heal
    check("phantom order voided on statement read", _order(s, oid)["status"] == "void")
    check("phantom no longer owed", not any(i["order_id"] == str(oid) for i in st["items"]))
    # A non-booking owed order (membership bought offline) is NEVER touched.
    bu = _mk_user(s, "phantomsafe@bill.test", "PhantomSafe")
    s.execute(text("INSERT INTO iam.membership (club_id, user_id, role, member_status) "
                   "VALUES (:c,:u,'member','active')"), {"c": fx.club_id, "u": bu})
    mo = MB.create_membership_order(s, club_id=fx.club_id, user_id=bu,
                                    price_id=fx.membership_price, settlement_mode="at_court")
    ST.statement(s, club_id=fx.club_id, user_id=bu)                 # read → heal runs
    check("owed membership order is left intact (not a phantom)",
          _order(s, mo["order_id"])["status"] == "open", str(_order(s, mo["order_id"])["status"]))


def sc_coach_event_story(s, fx):
    print("\n# Coach event story: a lesson the coach runs → client + charge + coach actions")
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)), settlement_mode="at_court")
    bid = r["booking"]["id"]
    story = B.coach_booking_story(s, club_id=fx.club_id, coach_user_id=fx.coach_uid, booking_id=bid)
    check("coach story carries the client + owed charge + coach actions",
          story and story["client"]["name"] and story["charge"]["status"] == "owed"
          and story["can"]["cancel"] and story["can"]["reschedule"], str(story and story.get("charge")))
    check("coach story exposes client contact (email)",
          story and ("email" in story["client"]), str(story and story.get("client")))
    other = _mk_user(s, "othercoach3@bill.test", "OtherCoach3")
    check("another coach can't read this coach's event story",
          B.coach_booking_story(s, club_id=fx.club_id, coach_user_id=other, booking_id=bid) is None)


def sc_transaction_log(s, fx):
    print("\n# Transaction log: one chronological feed, role-scoped (client / coach / owner)")
    from billing import activity as ACT
    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, "
                   "effective_from, active) VALUES (:c,'club',30,:ef,true)"),
              {"c": fx.club_id, "ef": datetime.now(timezone.utc) - timedelta(days=1)})
    # Pay a lesson online, then refund it → the feed should carry payment, commission, refund, clawback.
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 15)), ends_at=iso(at(fx, 16)), settlement_mode="online")
    oid = r["booking"]["order_id"]
    apply_payment_event(NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=oid,
                        provider_payment_id="p_log_1", amount_minor=40000, currency="ZAR",
                        status="succeeded", direction="charge", club_id=str(fx.club_id),
                        user_id=str(fx.member), raw={"t": 30}), session=s)
    apply_payment_event(NormalizedPaymentEvent(provider="yoco", kind="refunded", order_ref=oid,
                        provider_payment_id="rf_log_1", amount_minor=0, currency="ZAR",
                        status="refunded", direction="refund", club_id=str(fx.club_id),
                        user_id=str(fx.member), raw={"t": 31}), session=s)

    owner = ACT.transaction_log(s, club_id=fx.club_id, scope="owner")
    kinds = {e["kind"] for e in owner}
    check("owner feed has the payment", "payment" in kinds, str(sorted(kinds)))
    check("owner feed has the refund", "refund" in kinds, str(sorted(kinds)))
    check("owner feed has commission earned", "commission_earned" in kinds, str(sorted(kinds)))
    check("owner feed has the refund clawback", "refund_clawback" in kinds, str(sorted(kinds)))
    check("owner feed is newest-first",
          all((owner[i]["at"] or "") >= (owner[i + 1]["at"] or "") for i in range(len(owner) - 1)))

    client = ACT.transaction_log(s, club_id=fx.club_id, scope="client", user_id=fx.member)
    ckinds = {e["kind"] for e in client}
    check("client sees their payment + refund", {"payment", "refund"} <= ckinds, str(sorted(ckinds)))
    check("client does NOT see commission internals",
          "commission_earned" not in ckinds and "refund_clawback" not in ckinds, str(sorted(ckinds)))

    coach = ACT.transaction_log(s, club_id=fx.club_id, scope="coach", user_id=fx.coach_uid)
    kkinds = {e["kind"] for e in coach}
    check("coach sees commission earned + clawback",
          {"commission_earned", "refund_clawback"} <= kkinds, str(sorted(kkinds)))
    # A coach must never see another coach's money: scope by coach_user_id.
    other = _mk_user(s, "othercoach@bill.test", "OtherCoach")
    empty = ACT.transaction_log(s, club_id=fx.club_id, scope="coach", user_id=other)
    check("a different coach sees none of this coach's commission",
          not any(e["kind"] in ("commission_earned", "refund_clawback") for e in empty), str(len(empty)))


def sc_payment_preference(s, fx):
    print("\n# Per-service payment preference: a service offering only 'at_court' refuses online")
    s.execute(text("UPDATE billing.product SET payment_modes='at_court' WHERE id=:p"), {"p": fx.court_product})
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="court", resource_id=fx.courts[0],
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)), settlement_mode="online")
    check("online refused when service is at-court-only", r.get("error") == "SETTLEMENT_NOT_ALLOWED", str(r))
    r2 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="court", resource_id=fx.courts[1],
                          starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)), settlement_mode="at_court")
    check("at-court accepted (the allowed method)", r2.get("ok"), str(r2))
    s.execute(text("UPDATE billing.product SET payment_modes=NULL WHERE id=:p"), {"p": fx.court_product})
    r3 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="court", resource_id=fx.courts[0],
                          starts_at=iso(at(fx, 11)), ends_at=iso(at(fx, 12)), settlement_mode="online")
    check("online allowed again with no restriction", r3.get("ok"), str(r3))


def sc_person_360(s, fx):
    """admin.get_person — the unified person 360 (ADMIN-REDESIGN Step 2). A member with an owed
    (monthly) order surfaces with a statement + that booking on the record; a coach surfaces with
    a settlement block; a non-member of the club resolves to None."""
    from admin import repositories as AR
    # Member: a monthly-account (owed) court booking → statement + bookings.
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="court", resource_id=fx.courts[0],
                         starts_at=iso(at(fx, 8)), ends_at=iso(at(fx, 9)),
                         settlement_mode="monthly_account")
    check("person: setup booking created", r.get("ok"), str(r))
    person = AR.get_person(s, club_id=fx.club_id, user_id=fx.member)
    check("person: member resolves with role",
          person is not None and "member" in (person.get("roles") or []),
          str(person and person.get("roles")))
    check("person: owed reflects the monthly order", person and person.get("owed_minor", 0) > 0,
          str(person and person.get("owed_minor")))
    check("person: statement items present",
          person and len((person.get("statement") or {}).get("items") or []) >= 1, "")
    check("person: booking on the record", person and person.get("bookings_count", 0) >= 1,
          str(person and person.get("bookings_count")))
    # Coach: give them the coach membership (invite normally does) then resolve → settlement block.
    s.execute(text("INSERT INTO iam.membership (club_id, user_id, role, member_status) "
                   "VALUES (:c,:u,'coach','active') "
                   "ON CONFLICT (club_id, user_id, role) DO NOTHING"),
              {"c": fx.club_id, "u": fx.coach_uid})
    coach = AR.get_person(s, club_id=fx.club_id, user_id=fx.coach_uid)
    check("person: coach resolves as coach",
          coach is not None and coach.get("is_coach") is True, str(coach and coach.get("roles")))
    check("person: coach has a settlement block",
          coach is not None and isinstance(coach.get("settlement"), dict), "")
    # A user with no membership in this club → None (can't probe arbitrary users).
    stranger = _mk_user(s, "stranger360@bill.test", "Stranger")
    check("person: non-member → None",
          AR.get_person(s, club_id=fx.club_id, user_id=stranger) is None, "")


def sc_admin_event_story(s, fx):
    """admin_booking_story (the ONE god-view drill target) + admin_reassign_coach (ADMIN-REDESIGN
    Step 3): a lesson resolves with client + coach + charge + full action eligibility; a future,
    unpaid lesson reassigns to another bookable coach; reassigning to the same coach is rejected."""
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="club_admin",
                         booking_type="lesson", resource_id=fx.coach_res,
                         starts_at=iso(at(fx, 10)), ends_at=iso(at(fx, 11)),
                         coach_user_id=fx.coach_uid, settlement_mode="at_court",
                         booked_for_user_id=fx.member)
    check("event: lesson created on-behalf", r.get("ok"), str(r))
    bid = r["booking"]["id"]
    story = B.admin_booking_story(s, club_id=fx.club_id, booking_id=bid)
    check("event: story resolves", story is not None, "")
    check("event: client + coach both present",
          story and (story.get("client") or {}).get("user_id") and (story.get("coach") or {}).get("user_id"),
          str(story and (story.get("client"), story.get("coach"))))
    check("event: charge block present", story and isinstance(story.get("charge"), dict), "")
    check("event: reassign offered on a future unpaid lesson",
          story and (story.get("can") or {}).get("reassign_coach") is True, str(story and story.get("can")))
    # Second bookable coach + resource + hours.
    coach2 = _mk_user(s, "coach2-evt@bill.test", "Coachy2")
    s.execute(text("INSERT INTO iam.membership (club_id, user_id, role, member_status) "
                   "VALUES (:c,:u,'coach','active') ON CONFLICT (club_id,user_id,role) DO NOTHING"),
              {"c": fx.club_id, "u": coach2})
    s.execute(text("INSERT INTO iam.coach_profile (club_id, user_id, display_name, is_bookable) "
                   "VALUES (:c,:u,'Coachy2',true)"), {"c": fx.club_id, "u": coach2})
    res2 = s.execute(text("INSERT INTO diary.resource (club_id, kind, name, coach_user_id) "
                          "VALUES (:c,'coach','Coachy2',:u) RETURNING id"),
                     {"c": fx.club_id, "u": coach2}).scalar_one()
    s.execute(text("INSERT INTO diary.availability_rule (club_id, resource_id, weekday, start_time, "
                   "end_time, slot_minutes) VALUES (:c,:r,:wd,'08:00','18:00',30)"),
              {"c": fx.club_id, "r": res2, "wd": fx.target.weekday()})
    res = B.admin_reassign_coach(s, club_id=fx.club_id, booking_id=bid, new_coach_user_id=coach2)
    check("event: reassign ok", res.get("ok"), str(res))
    story2 = B.admin_booking_story(s, club_id=fx.club_id, booking_id=bid)
    check("event: coach changed after reassign",
          story2 and str((story2.get("coach") or {}).get("user_id")) == str(coach2),
          str(story2 and story2.get("coach")))
    again = B.admin_reassign_coach(s, club_id=fx.club_id, booking_id=bid, new_coach_user_id=coach2)
    check("event: reassign to the same coach rejected",
          not again.get("ok") and again.get("error") == "SAME_COACH", str(again))
    # A non-existent booking → None.
    check("event: unknown booking → None",
          B.admin_booking_story(s, club_id=fx.club_id,
                                booking_id="00000000-0000-0000-0000-000000000000") is None, "")


def sc_court_utilisation(s, fx):
    """insights.court_utilisation (Phase 2 P1 read-layer): a well-formed heatmap payload; a past
    court booking lifts booked_hours + adds a cell. Guarded — empty club → zeros, never raises."""
    from insights import repositories as INS
    empty = INS.court_utilisation(s, club_id=fx.club_id, days=7)
    check("util: payload shape",
          isinstance(empty.get("cells"), list) and "overall_pct" in empty and "booked_hours" in empty,
          str(empty)[:120])
    # A past completed court booking (inserted directly — create_booking refuses past slots).
    s.execute(text("INSERT INTO diary.booking (club_id, booking_type, resource_id, starts_at, ends_at, "
                   "status, booked_by_user_id, settlement_mode) "
                   "VALUES (:c,'court',:r, now() - interval '2 days', "
                   "        now() - interval '2 days' + interval '1 hour', 'completed', :u, 'at_court')"),
              {"c": fx.club_id, "r": fx.courts[0], "u": fx.member})
    u = INS.court_utilisation(s, club_id=fx.club_id, days=7)
    check("util: booked hours reflected", (u.get("booked_hours") or 0) > 0, str(u.get("booked_hours")))
    check("util: a heatmap cell exists", len(u.get("cells") or []) >= 1, str(len(u.get("cells") or [])))


def sc_sales_by_day(s, fx):
    """insights.sales_by_day (Money → daily takings): a desk-settled court sale shows in the current
    month grouped by day, with client + service type + amount + a booking_id detail link."""
    from insights import repositories as INS
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="court", resource_id=fx.courts[0],
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)), settlement_mode="at_court")
    oid = r["booking"]["order_id"]
    O.record_desk_payment(s, club_id=fx.club_id, order_id=oid, amount_minor=15000,
                          provider="cash", user_id=fx.member)
    data = INS.sales_by_day(s, club_id=fx.club_id, month=None)  # current month (payment is now())
    check("sales: total reflects the sale", (data.get("total_minor") or 0) >= 15000, str(data.get("total_minor")))
    check("sales: at least one day bucket", len(data.get("days") or []) >= 1, str(len(data.get("days") or [])))
    sale = None
    for d in (data.get("days") or []):
        for x in (d.get("sales") or []):
            sale = x
    check("sales: row has client + service type + amount",
          sale is not None and sale.get("client_name") and sale.get("service_type") and (sale.get("amount_minor") or 0) > 0,
          str(sale))
    check("sales: court sale carries a booking_id (event-story link)",
          sale is not None and sale.get("booking_id"), str(sale and sale.get("booking_id")))


def sc_coach_scoped_pricing(s, fx):
    """H1 regression: a lesson is priced on the SELECTED coach's OWN rate card, never the cheapest
    coach's. Two coaches at different rates; booking with each must charge that coach's own price."""
    print("\n# Coach rate cards: a lesson is priced on the SELECTED coach's own rate (not the cheapest)")
    # Coach A (fx.coach_uid) gets an OWN lesson product at R400/60; a 2nd coach B at a CHEAPER R300/60.
    prodA = s.execute(text("INSERT INTO billing.product (club_id, kind, name, coach_user_id) "
                           "VALUES (:c,'lesson','A Lesson',:u) RETURNING id"),
                      {"c": fx.club_id, "u": fx.coach_uid}).scalar_one()
    _price(s, fx.club_id, prodA, 40000, dur=60)
    coachB = _mk_user(s, "coachb@bill.test", "CoachB")
    s.execute(text("INSERT INTO iam.coach_profile (club_id, user_id, display_name, is_bookable) "
                   "VALUES (:c,:u,'CoachB',true)"), {"c": fx.club_id, "u": coachB})
    resB = s.execute(text("INSERT INTO diary.resource (club_id, kind, name, coach_user_id) "
                          "VALUES (:c,'coach','CoachB',:u) RETURNING id"),
                     {"c": fx.club_id, "u": coachB}).scalar_one()
    s.execute(text("INSERT INTO diary.availability_rule (club_id, resource_id, weekday, "
                   "start_time, end_time, slot_minutes) VALUES (:c,:r,:wd,'08:00','18:00',30)"),
              {"c": fx.club_id, "r": resB, "wd": fx.target.weekday()})
    prodB = s.execute(text("INSERT INTO billing.product (club_id, kind, name, coach_user_id) "
                           "VALUES (:c,'lesson','B Lesson',:u) RETURNING id"),
                      {"c": fx.club_id, "u": coachB}).scalar_one()
    _price(s, fx.club_id, prodB, 30000, dur=60)   # cheaper — the OLD unscoped code picked this for ANY coach
    rA = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                          starts_at=iso(at(fx, 8)), ends_at=iso(at(fx, 9)), settlement_mode="at_court")
    check("coach A lesson priced at A's R400 (NOT the cheaper coach's R300)",
          _order(s, rA["booking"]["order_id"])["amount_minor"] == 40000,
          str(_order(s, rA["booking"]["order_id"])["amount_minor"]))
    rB = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="lesson", resource_id=resB, coach_user_id=coachB,
                          starts_at=iso(at(fx, 10)), ends_at=iso(at(fx, 11)), settlement_mode="at_court")
    check("coach B lesson priced at B's own R300",
          _order(s, rB["booking"]["order_id"])["amount_minor"] == 30000,
          str(_order(s, rB["booking"]["order_id"])["amount_minor"]))
    # A club-shared product with a phantom 45-min + a ZERO-rated 60 must NOT leak into a coach who has
    # their OWN rate card (the reported "45 appears / 60 comes through free" bug).
    shared = s.execute(text("INSERT INTO billing.product (club_id, kind, name) "
                            "VALUES (:c,'lesson','Shared Lesson') RETURNING id"),
                       {"c": fx.club_id}).scalar_one()
    _price(s, fx.club_id, shared, 55000, dur=45)   # phantom 45-min
    _price(s, fx.club_id, shared, 0, dur=60)         # zero-rated 60 (the leak source)
    dmins = [d["duration_minutes"] for d in PR.durations_for(s, club_id=fx.club_id, kind="lesson", coach_user_id=fx.coach_uid)]
    check("coach A durations show ONLY their own (no leaked shared 45-min)", 45 not in dmins, str(dmins))
    prA60 = PR.price_for(s, club_id=fx.club_id, kind="lesson", duration_minutes=60, coach_user_id=fx.coach_uid)
    check("coach A 60-min is A's own R400, NOT the shared R0", prA60 and prA60["amount_minor"] == 40000,
          str(prA60 and prA60.get("amount_minor")))


def sc_settlement_guards(s, fx):
    """H3/H4: crafted settlement modes can't mint a free/R0 booking. 'free' is refused for a member;
    'membership_covered' on a gated (review_bookings) lesson is coerced to at_court and CHARGED on
    accept, never an R0 'paid' lesson."""
    print("\n# Settlement guards: crafted 'free' refused; membership_covered lesson can't be R0")
    rfree = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                             booking_type="court", resource_id=fx.courts[0],
                             starts_at=iso(at(fx, 8)), ends_at=iso(at(fx, 9)), settlement_mode="free")
    check("H3: member 'free' court booking refused (SETTLEMENT_NOT_ALLOWED)",
          (not rfree.get("ok")) and rfree.get("error") == "SETTLEMENT_NOT_ALLOWED", str(rfree))
    # Gated coach + a crafted membership_covered lesson.
    s.execute(text("UPDATE iam.coach_profile SET review_bookings=true WHERE club_id=:c AND user_id=:u"),
              {"c": fx.club_id, "u": fx.coach_uid})
    rgate = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                             booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                             starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)),
                             settlement_mode="membership_covered")
    # ONE FLOW: a reviewing coach no longer gates anything, so the lesson is created confirmed and
    # priced there and then. H4's invariant is unchanged and still the point — a crafted
    # membership_covered LESSON must never become an R0 'paid' lesson (a membership covers COURTS).
    check("H4: the lesson is created confirmed (a reviewing coach no longer gates)",
          rgate.get("ok") and rgate["booking"]["status"] == "confirmed",
          str(rgate.get("booking", {}).get("status")))
    bid = rgate["booking"]["id"]
    stored = s.execute(text("SELECT settlement_mode FROM diary.booking WHERE id=:b"), {"b": bid}).scalar()
    check("H4: crafted membership_covered coerced to at_court", stored == "at_court", str(stored))
    oid = B._booking_dict(s, bid)["order_id"]
    check("H4: accepted lesson is CHARGED (R400), not R0",
          _order(s, oid) and _order(s, oid)["amount_minor"] == 40000,
          str(_order(s, oid) and _order(s, oid)["amount_minor"]))


def sc_online_only(s, fx):
    """M1: an ONLINE-ONLY coach can't be booked owed by a client. A crafted at_court is refused, and
    an online booking goes straight to HELD with an order awaiting_payment — the client prepays and
    the coach is never left owed.

    Since 2026-07-29 an online lesson is NOT gated even when the coach reviews bookings: paying IS
    the acceptance (sc_paying_is_the_acceptance). The review setting still gates OWED requests, which
    is the case it was actually for."""
    print("\n# Online-only coach: client must prepay, never owed; at_court refused")
    s.execute(text("UPDATE billing.product SET payment_modes='online' WHERE id=:p"),
              {"p": fx.lesson_product})
    s.execute(text("UPDATE iam.coach_profile SET review_bookings=true WHERE club_id=:c AND user_id=:u"),
              {"c": fx.club_id, "u": fx.coach_uid})
    rbad = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                            booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                            starts_at=iso(at(fx, 8)), ends_at=iso(at(fx, 9)), settlement_mode="at_court")
    check("M1: at_court refused for an online-only coach (gated path)",
          (not rbad.get("ok")) and rbad.get("error") == "SETTLEMENT_NOT_ALLOWED", str(rbad))
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)), settlement_mode="online")
    stored = r.get("ok") and s.execute(text("SELECT settlement_mode FROM diary.booking WHERE id=:b"),
                                       {"b": r["booking"]["id"]}).scalar()
    check("M1: online request preserved (not coerced to at_court)", stored == "online", str(stored))
    bid = r["booking"]["id"]
    # An ONLINE lesson is no longer gated at all — paying IS the acceptance (see
    # sc_paying_is_the_acceptance). So it goes straight to HELD with an order awaiting payment,
    # rather than sitting 'requested' until a coach accepts it into that same state. M1's intent is
    # unchanged and still asserted: the client must PREPAY, and the coach is never left owed.
    check("M1: the online lesson is HELD awaiting prepayment (no coach step)",
          r["booking"]["status"] == "held", str(r["booking"]["status"]))
    oid = B._booking_dict(s, bid)["order_id"]
    check("M1: order is awaiting_payment (client must pay), not open/owed",
          _order(s, oid) and _order(s, oid)["status"] == "awaiting_payment",
          str(_order(s, oid) and _order(s, oid)["status"]))
    check("M1: and a court is held with it (never a courtless lesson)",
          bool(s.execute(text("SELECT 1 FROM diary.booking WHERE order_id=:o AND booking_type='court'"),
                         {"o": oid}).first()))


def sc_offplatform_reconcile(s, fx):
    """H5: a lesson the coach collects OFF-platform (arrears_commission) must show in the coach's OWN
    statement 'paid' — not vanish while the owner/client still see it. Book at-court (owed), accrue,
    mark collected off-platform, and assert the coach statement flips owed -> paid."""
    print("\n# Off-platform collection reconciles: coach statement includes arrears_commission (H5)")
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 8)), ends_at=iso(at(fx, 9)), settlement_mode="at_court")
    bid = r["booking"]["id"]
    CM.accrue_arrears_for_club(s, club_id=fx.club_id)
    st0 = CM.coach_statement(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    check("off-platform: owed R400 before collection",
          st0["totals"]["owed_minor"] == 40000 and st0["totals"]["paid_minor"] == 0, str(st0["totals"]))
    arr = s.execute(text("SELECT id FROM billing.coach_arrears WHERE booking_id=:b AND status='owed'"),
                    {"b": bid}).scalar()
    CM.mark_arrears_collected(s, club_id=fx.club_id, arrears_id=arr, coach_user_id=fx.coach_uid)
    st1 = CM.coach_statement(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    check("H5: off-platform-collected lesson shows in the coach's PAID (didn't vanish)",
          st1["totals"]["paid_minor"] > 0, str(st1["totals"]))
    check("H5: no longer owed after off-platform collection",
          st1["totals"]["owed_minor"] == 0, str(st1["totals"]))


def sc_onbehalf_token(s, fx):
    """On-behalf auto-draw: when a coach books their client and the client has a prepaid pack WITH
    that coach, it DRAWS the client's pack (R0 token order) — never a new owed charge/financial entry.
    (Robert's pack with Allon is drawn when Allon books Robert.)"""
    print("\n# On-behalf token: coach books their client on the client's OWN pack (draw, not a new charge)")
    plan = BN.create_plan(s, club_id=fx.club_id, service_kind="lesson", sessions_count=10,
                          price_minor=300000, duration_minutes=60, coach_user_id=fx.coach_uid, label="10 lessons")
    order = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member, bundle_plan_id=plan["id"])
    oid = order["order_id"]
    apply_payment_event(NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=oid,
        provider_payment_id="p_pack_ob", amount_minor=300000, currency="ZAR", status="succeeded",
        direction="charge", club_id=str(fx.club_id), user_id=str(fx.member), raw={"t": 9}), session=s)
    BN.activate_wallet_for_order(s, order_id=oid)
    before = s.execute(text("SELECT minutes_remaining FROM billing.token_wallet WHERE order_id=:o"), {"o": str(oid)}).scalar()
    # The COACH books the CLIENT on-behalf (settlement_mode=token, booked_for=client) → draws THEIR pack.
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.coach_uid, role="coach",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)),
                         settlement_mode="token", booked_for_user_id=fx.member)
    check("on-behalf token lesson booked", r.get("ok"), str(r))
    after = s.execute(text("SELECT minutes_remaining FROM billing.token_wallet WHERE order_id=:o"), {"o": str(oid)}).scalar()
    check("client's own pack drawn 60 min (not a new charge)", (before - after) == 60, f"{before}->{after}")
    bord = _order(s, r["booking"]["order_id"])
    check("on-behalf token booking is R0/paid — NO new owed financial entry",
          bord and bord["amount_minor"] == 0 and bord["status"] == "paid", str(bord))
    # The coach's 'clients with packages' view lists the client + remaining balance.
    from coach import repositories as CR
    holders = CR.coach_package_holders(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    check("coach 'clients with packages' lists the pack holder",
          any(str(h.get("client_user_id")) == str(fx.member) for h in holders), str(holders))


def sc_service_selection(s, fx):
    """A coach with MULTIPLE lesson services (Private / Semi-private) prices the CHOSEN one — not a
    merge of both. services_for lists each product separately; booking with product_id charges it."""
    print("\n# Service selection: a coach's multiple lesson services price independently (product_id)")
    priv = s.execute(text("INSERT INTO billing.product (club_id, kind, name, coach_user_id) "
                          "VALUES (:c,'lesson','Private',:u) RETURNING id"),
                     {"c": fx.club_id, "u": fx.coach_uid}).scalar_one()
    _price(s, fx.club_id, priv, 40000, dur=60)
    semi = s.execute(text("INSERT INTO billing.product (club_id, kind, name, coach_user_id) "
                          "VALUES (:c,'lesson','Semi-private',:u) RETURNING id"),
                     {"c": fx.club_id, "u": fx.coach_uid}).scalar_one()
    _price(s, fx.club_id, semi, 25000, dur=60)
    names = sorted([sv["name"] for sv in PR.services_for(s, club_id=fx.club_id, kind="lesson", coach_user_id=fx.coach_uid)])
    check("services_for lists BOTH of the coach's services", names == ["Private", "Semi-private"], str(names))
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 8)), ends_at=iso(at(fx, 9)),
                         settlement_mode="at_court", product_id=semi)
    check("booking the Semi-private service charges ITS R250 (not the merge/other service)",
          _order(s, r["booking"]["order_id"])["amount_minor"] == 25000,
          str(_order(s, r["booking"]["order_id"])["amount_minor"]))
    r2 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                          starts_at=iso(at(fx, 10)), ends_at=iso(at(fx, 11)),
                          settlement_mode="at_court", product_id=priv)
    check("booking the Private service charges ITS R400",
          _order(s, r2["booking"]["order_id"])["amount_minor"] == 40000,
          str(_order(s, r2["booking"]["order_id"])["amount_minor"]))


def sc_per_service_packs(s, fx):
    """PER-SERVICE packs (money-correctness): a pack tied to a SPECIFIC service (product_id) draws
    ONLY for THAT service — never any service of the same kind+coach. Proves: create_plan derives
    kind+coach FROM the product; a Private-lesson pack draws for Private but is REJECTED for
    Semi-private; a Clay-court pack draws for Clay not Hardcourt; get_service shows only THIS
    service's packs; and a LEGACY unscoped pack (no product_id) still draws by kind+coach."""
    from services import repositories as SR
    print("\n# Per-service packs: a pack draws ONLY for its own service (product_id); legacy = kind+coach")

    # --- Two LESSON services for ONE coach (Private / Semi-private) ---
    priv = s.execute(text("INSERT INTO billing.product (club_id, kind, name, coach_user_id) "
                          "VALUES (:c,'lesson','PS Private',:u) RETURNING id"),
                     {"c": fx.club_id, "u": fx.coach_uid}).scalar_one()
    _price(s, fx.club_id, priv, 40000, dur=60)
    semi = s.execute(text("INSERT INTO billing.product (club_id, kind, name, coach_user_id) "
                          "VALUES (:c,'lesson','PS Semi',:u) RETURNING id"),
                     {"c": fx.club_id, "u": fx.coach_uid}).scalar_one()
    _price(s, fx.club_id, semi, 25000, dur=60)

    # create_plan(product_id) derives kind+coach FROM the product (the product is authoritative).
    plan = BN.create_plan(s, club_id=fx.club_id, product_id=str(priv), sessions_count=10,
                          price_minor=300000, duration_minutes=60, label="10 Private")
    check("create_plan(product_id) derives kind=lesson + the product's coach + stores product_id",
          plan["service_kind"] == "lesson" and str(plan["coach_user_id"]) == str(fx.coach_uid)
          and str(plan["product_id"]) == str(priv), str(plan))
    order = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member,
                                   bundle_plan_id=plan["id"], settlement_mode="at_court")
    w = s.execute(text("SELECT product_id, status FROM billing.token_wallet WHERE order_id=:o"),
                  {"o": order["order_id"]}).mappings().first()
    check("wallet inherits the plan's product_id + is active (offline grant)",
          w and str(w["product_id"]) == str(priv) and w["status"] == "active",
          str(dict(w) if w else None))

    # Book the SEMI service on the Private pack → REJECTED, nothing drawn.
    before = s.execute(text("SELECT minutes_remaining FROM billing.token_wallet WHERE order_id=:o"),
                       {"o": order["order_id"]}).scalar()
    rsemi = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                             booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                             starts_at=iso(at(fx, 8)), ends_at=iso(at(fx, 9)),
                             settlement_mode="token", product_id=str(semi))
    check("Private pack REJECTED for a Semi-private lesson (NO_TOKEN)",
          rsemi.get("error") == "NO_TOKEN", str(rsemi))
    mid = s.execute(text("SELECT minutes_remaining FROM billing.token_wallet WHERE order_id=:o"),
                    {"o": order["order_id"]}).scalar()
    check("Semi lesson did NOT draw the Private pack (balance unchanged)", mid == before, f"{before}->{mid}")

    # Book the PRIVATE service on the Private pack → draws 60 min.
    rpriv = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                             booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                             starts_at=iso(at(fx, 10)), ends_at=iso(at(fx, 11)),
                             settlement_mode="token", product_id=str(priv))
    check("Private pack draws for a Private lesson", rpriv.get("ok"), str(rpriv))
    after = s.execute(text("SELECT minutes_remaining FROM billing.token_wallet WHERE order_id=:o"),
                      {"o": order["order_id"]}).scalar()
    check("Private lesson drew 60 min off the Private pack", (before - after) == 60, f"{before}->{after}")

    # get_service(Private) shows ONLY the Private pack (a Semi pack is scoped to its own service).
    semi_plan = BN.create_plan(s, club_id=fx.club_id, product_id=str(semi), sessions_count=5,
                               price_minor=100000, duration_minutes=60, label="5 Semi")
    svc = SR.get_service(s, club_id=fx.club_id, product_id=str(priv))
    pkg_ids = {pk["id"] for pk in svc["packages"]}
    check("get_service(Private) lists the Private pack", plan["id"] in pkg_ids, str(pkg_ids))
    check("get_service(Private) does NOT list the Semi pack", semi_plan["id"] not in pkg_ids, str(pkg_ids))

    # --- Two COURT services (Hardcourt / Clay); a Clay pack draws for Clay, NOT Hardcourt ---
    hard_prod = s.execute(text("INSERT INTO billing.product (club_id, kind, name) "
                               "VALUES (:c,'court_booking','PS Hardcourt') RETURNING id"),
                          {"c": fx.club_id}).scalar_one()
    _price(s, fx.club_id, hard_prod, 15000, dur=60)
    clay_prod = s.execute(text("INSERT INTO billing.product (club_id, kind, name) "
                               "VALUES (:c,'court_booking','PS Clay') RETURNING id"),
                          {"c": fx.club_id}).scalar_one()
    _price(s, fx.club_id, clay_prod, 18000, dur=60)

    def mk_court(name, prod):
        rid = s.execute(text("INSERT INTO diary.resource (club_id, kind, name, surface, product_id) "
                             "VALUES (:c,'court',:n,'hard',:p) RETURNING id"),
                        {"c": fx.club_id, "n": name, "p": str(prod)}).scalar_one()
        s.execute(text("INSERT INTO diary.availability_rule (club_id, resource_id, weekday, "
                       "start_time, end_time, slot_minutes) VALUES (:c,:r,:wd,'08:00','18:00',30)"),
                  {"c": fx.club_id, "r": rid, "wd": fx.target.weekday()})
        return rid
    hard_court = mk_court("PS Hard 1", hard_prod)
    clay_court = mk_court("PS Clay 1", clay_prod)

    cplan = BN.create_plan(s, club_id=fx.club_id, product_id=str(clay_prod), sessions_count=5,
                           price_minor=80000, duration_minutes=60, label="5 Clay")
    check("court pack derives kind=court + coach NULL (coachless)",
          cplan["service_kind"] == "court" and cplan["coach_user_id"] is None, str(cplan))
    corder = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member,
                                    bundle_plan_id=cplan["id"], settlement_mode="at_court")
    cbefore = s.execute(text("SELECT minutes_remaining FROM billing.token_wallet WHERE order_id=:o"),
                        {"o": corder["order_id"]}).scalar()
    rhard = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                             booking_type="court", resource_id=hard_court,
                             starts_at=iso(at(fx, 8)), ends_at=iso(at(fx, 9)), settlement_mode="token")
    check("Clay pack REJECTED for a Hardcourt booking (NO_TOKEN)", rhard.get("error") == "NO_TOKEN", str(rhard))
    rclay = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                             booking_type="court", resource_id=clay_court,
                             starts_at=iso(at(fx, 12)), ends_at=iso(at(fx, 13)), settlement_mode="token")
    check("Clay pack draws for a Clay booking", rclay.get("ok"), str(rclay))
    cafter = s.execute(text("SELECT minutes_remaining FROM billing.token_wallet WHERE order_id=:o"),
                       {"o": corder["order_id"]}).scalar()
    check("Clay booking drew 60 min off the Clay pack", (cbefore - cafter) == 60, f"{cbefore}->{cafter}")

    # --- BACKWARD-COMPAT: a LEGACY unscoped pack (product_id NULL) still draws by kind+coach ---
    legacy = BN.create_plan(s, club_id=fx.club_id, service_kind="lesson", sessions_count=10,
                            price_minor=300000, duration_minutes=60, coach_user_id=fx.coach_uid,
                            label="Legacy lessons")
    check("a legacy pack (kind+coach, no product) has product_id NULL", legacy["product_id"] is None, str(legacy))
    lorder = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member,
                                    bundle_plan_id=legacy["id"], settlement_mode="at_court")
    lbefore = s.execute(text("SELECT minutes_remaining FROM billing.token_wallet WHERE order_id=:o"),
                        {"o": lorder["order_id"]}).scalar()
    # The Private-scoped pack won't match fx.lesson_product; the legacy unscoped pack draws by kind+coach.
    rleg = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                            booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                            starts_at=iso(at(fx, 14)), ends_at=iso(at(fx, 15)),
                            settlement_mode="token", product_id=str(fx.lesson_product))
    check("legacy unscoped pack still draws by kind+coach (backward-compatible)", rleg.get("ok"), str(rleg))
    lafter = s.execute(text("SELECT minutes_remaining FROM billing.token_wallet WHERE order_id=:o"),
                       {"o": lorder["order_id"]}).scalar()
    check("legacy pack drew 60 min", (lbefore - lafter) == 60, f"{lbefore}->{lafter}")


def sc_cancel_fee_and_paid_resize(s, fx):
    """M6: a late cancel raises a REAL fee order (not just an email). M7: a PAID booking can't be
    stretched into a longer/pricier slot (cancel & rebook)."""
    print("\n# Late-cancel fee billed (M6) + paid booking can't be extended (M7)")
    s.execute(text("UPDATE club.policy SET no_show_fee_minor=5000, cancellation_cutoff_hours=100 WHERE club_id=:c"),
              {"c": fx.club_id})
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="court", resource_id=fx.courts[0],
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)), settlement_mode="at_court")
    cres = B.cancel_booking(s, club_id=fx.club_id, booking_id=r["booking"]["id"], actor_user_id=fx.member, role="member")
    check("cancel inside cutoff flags a R50 fee", cres.get("fee_applied") and cres.get("fee_minor") == 5000, str(cres))
    fee = s.execute(text("SELECT o.amount_minor FROM billing.\"order\" o JOIN billing.order_line ol ON ol.order_id=o.id "
                         "WHERE o.club_id=:c AND o.user_id=:u AND ol.description='Late cancellation fee'"),
                    {"c": fx.club_id, "u": fx.member}).scalar()
    check("M6: a R50 late-cancel fee ORDER is raised (billed, not just emailed)", fee == 5000, str(fee))
    # M7: pay a 60-min court online, then (as admin, bypassing cutoff) try to extend to 90 min → refused.
    r2 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="court", resource_id=fx.courts[1],
                          starts_at=iso(at(fx, 12)), ends_at=iso(at(fx, 13)), settlement_mode="online")
    oid = r2["booking"]["order_id"]
    apply_payment_event(NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=oid,
        provider_payment_id="p_m7", amount_minor=15000, currency="ZAR", status="succeeded", direction="charge",
        club_id=str(fx.club_id), user_id=str(fx.member), raw={"t": 11}), session=s)
    rr = B.reschedule_booking(s, club_id=fx.club_id, booking_id=r2["booking"]["id"],
                              new_starts_at=iso(at(fx, 14)), new_ends_at=iso(at(fx, 15, 30)),
                              actor_user_id=fx.member, role="club_admin")
    check("M7: a PAID booking can't be extended to a longer slot", (not rr.get("ok")) and rr.get("error") == "PAID_CANNOT_EXTEND", str(rr))


def sc_class_scoped_pricing(s, fx):
    """Classes are coach/product-scoped like lessons: enrolling in coach A's class charges THAT
    class's own rate (via the session's price_id), never the cheapest class across coaches (Allon's
    client must not get Tshepo's lower rate)."""
    from diary import classes as CL
    print("\n# Class rate card: enrol charges THIS class's own rate (not the cheapest class)")

    def mk_class(coach, amt, name):
        prod = s.execute(text("INSERT INTO billing.product (club_id, kind, name, coach_user_id) "
                              "VALUES (:c,'class',:n,:u) RETURNING id"),
                         {"c": fx.club_id, "n": name, "u": coach}).scalar_one()
        pid = _price(s, fx.club_id, prod, amt, unit="per_session")
        res = s.execute(text("INSERT INTO diary.resource (club_id, kind, name, coach_user_id, capacity) "
                             "VALUES (:c,'class',:n,:u,10) RETURNING id"),
                        {"c": fx.club_id, "n": name, "u": coach}).scalar_one()
        return s.execute(text("INSERT INTO diary.class_session (club_id, resource_id, coach_user_id, "
                              "starts_at, ends_at, capacity, price_id, status) "
                              "VALUES (:c,:r,:u,:sa,:ea,10,:p,'scheduled') RETURNING id"),
                         {"c": fx.club_id, "r": res, "u": coach, "sa": at(fx, 8), "ea": at(fx, 9), "p": pid}).scalar_one()

    coachB = _mk_user(s, "classcoachb@bill.test", "TshepoB")
    csA = mk_class(fx.coach_uid, 12000, "Cardio A")   # coach A @ R120
    mk_class(coachB, 8000, "Cardio B")                # a cheaper class @ R80 (the OLD merge would pick this)
    r = CL.enrol(s, club_id=fx.club_id, class_session_id=str(csA), user_id=fx.member, settlement_mode="at_court")
    check("enrol in coach A's class booked", r.get("ok"), str(r))
    oid = r["enrolment"]["order_id"]
    check("class charges THIS class's own R120 (not the cheaper R80)",
          _order(s, oid)["amount_minor"] == 12000, str(_order(s, oid)["amount_minor"]))


def sc_class_pack_coach(s, fx):
    """OWNER RULE: a lesson AND class pack ALWAYS belongs to the coach who sold it (they get paid).
    Proves: create_plan REQUIRES a coach for lesson & class; a class pack carries that coach on the
    plan + wallet; the SALE credits the selling coach with class_commission on collection; and the
    draw is COACH-SCOPED — coach X's pack draws for X's class, but is rejected for coach Y's class."""
    from diary import classes as CL
    print("\n# Class pack belongs to its coach: create needs a coach, sale pays the coach, draw is coach-scoped")

    # (1) create_plan tightening — a lesson OR class pack WITHOUT a coach is refused.
    def _raises_coach_required(kind):
        try:
            BN.create_plan(s, club_id=fx.club_id, service_kind=kind, sessions_count=10,
                           price_minor=100000, duration_minutes=60)  # no coach
            return False
        except ValueError as e:
            return str(e) == "COACH_REQUIRED"
    check("class pack without a coach → COACH_REQUIRED", _raises_coach_required("class"))
    check("lesson pack without a coach → COACH_REQUIRED (new tightening)", _raises_coach_required("lesson"))

    # A coach's CLASS product + a club commission rule so the sale % resolves to class_commission.
    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, effective_from, active) "
                   "VALUES (:c,'club',30,:ef,true)"),
              {"c": fx.club_id, "ef": datetime.now(timezone.utc) - timedelta(days=1)})
    class_prod = s.execute(text("INSERT INTO billing.product (club_id, kind, name, coach_user_id) "
                                "VALUES (:c,'class','Cardio Pack',:u) RETURNING id"),
                           {"c": fx.club_id, "u": fx.coach_uid}).scalar_one()
    _price(s, fx.club_id, class_prod, 12000, unit="per_session")

    # (2) create_plan WITH a coach succeeds; the plan + wallet carry that coach.
    plan = BN.create_plan(s, club_id=fx.club_id, service_kind="class", sessions_count=10,
                          price_minor=100000, duration_minutes=60, coach_user_id=fx.coach_uid,
                          label="10 classes")
    check("class pack created with a coach carries the coach",
          str(plan["coach_user_id"]) == str(fx.coach_uid), str(plan.get("coach_user_id")))
    order = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member, bundle_plan_id=plan["id"])
    oid = order["order_id"]
    w_coach = s.execute(text("SELECT coach_user_id FROM billing.token_wallet WHERE order_id=:o"),
                        {"o": str(oid)}).scalar()
    check("class pack wallet carries the coach", str(w_coach) == str(fx.coach_uid), str(w_coach))

    # (3) SALE pays the coach: collecting the pack credits the SELLING coach with class_commission.
    bal0 = CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    apply_payment_event(NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=oid,
        provider_payment_id="p_classpack", amount_minor=100000, currency="ZAR", status="succeeded",
        direction="charge", club_id=str(fx.club_id), user_id=str(fx.member), raw={"t": 21}), session=s)
    BN.activate_wallet_for_order(s, order_id=oid)
    bal1 = CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    check("class pack sale credits the selling coach (70% of R1000 = R700)",
          (bal1 - bal0) == 70000, f"{bal0}->{bal1}")
    cls_split = s.execute(
        text("SELECT COALESCE(SUM(amount_minor),0) FROM billing.commission_split "
             "WHERE club_id=:c AND coach_user_id=:u AND party_type='coach' AND basis='class_commission'"),
        {"c": fx.club_id, "u": fx.coach_uid}).scalar()
    check("a class_commission coach split was written (>0)", int(cls_split or 0) > 0, str(cls_split))

    # (4) coach-scoped draw: X's pack draws for X's class, but is REJECTED for coach Y's class.
    def mk_session(coach, amt, name):
        prod = s.execute(text("INSERT INTO billing.product (club_id, kind, name, coach_user_id) "
                              "VALUES (:c,'class',:n,:u) RETURNING id"),
                         {"c": fx.club_id, "n": name, "u": coach}).scalar_one()
        pid = _price(s, fx.club_id, prod, amt, unit="per_session")
        res = s.execute(text("INSERT INTO diary.resource (club_id, kind, name, coach_user_id, capacity) "
                             "VALUES (:c,'class',:n,:u,10) RETURNING id"),
                        {"c": fx.club_id, "n": name, "u": coach}).scalar_one()
        return s.execute(text("INSERT INTO diary.class_session (club_id, resource_id, coach_user_id, "
                              "starts_at, ends_at, capacity, price_id, status) "
                              "VALUES (:c,:r,:u,:sa,:ea,10,:p,'scheduled') RETURNING id"),
                         {"c": fx.club_id, "r": res, "u": coach, "sa": at(fx, 8), "ea": at(fx, 9),
                          "p": pid}).scalar_one()

    coachY = _mk_user(s, "classpackcoachy@bill.test", "CoachY")
    s.execute(text("INSERT INTO iam.coach_profile (club_id, user_id, display_name, is_bookable) "
                   "VALUES (:c,:u,'CoachY',true)"), {"c": fx.club_id, "u": coachY})
    csX = mk_session(fx.coach_uid, 12000, "Cardio X")   # coach X's class (pack owner)
    csY = mk_session(coachY, 8000, "Cardio Y")          # coach Y's class (must NOT draw X's pack)

    before = s.execute(text("SELECT minutes_remaining FROM billing.token_wallet WHERE order_id=:o"),
                       {"o": str(oid)}).scalar()
    ry = CL.enrol(s, club_id=fx.club_id, class_session_id=str(csY), user_id=fx.member,
                  settlement_mode="token")
    check("X's class pack is REJECTED for coach Y's class (NO_TOKEN)", ry.get("error") == "NO_TOKEN", str(ry))
    midw = s.execute(text("SELECT minutes_remaining FROM billing.token_wallet WHERE order_id=:o"),
                     {"o": str(oid)}).scalar()
    check("coach Y's class did NOT draw X's pack (balance unchanged)", midw == before, f"{before}->{midw}")
    rx = CL.enrol(s, club_id=fx.club_id, class_session_id=str(csX), user_id=fx.member,
                  settlement_mode="token")
    check("X's class pack draws for X's own class", rx.get("ok"), str(rx))
    afterw = s.execute(text("SELECT minutes_remaining FROM billing.token_wallet WHERE order_id=:o"),
                       {"o": str(oid)}).scalar()
    check("X's class drew one unit (60 min) off X's pack", (before - afterw) == 60, f"{before}->{afterw}")


def sc_class_commission_parity(s, fx):
    """OWNER RULE (2026-07): a class enrolment pays the coach who runs it EXACTLY like a lesson.
    Proves the whole coaching-money loop for classes: an OWED (at_court) class accrues a coach_arrears
    row and collecting it accrues arrears_commission; a PAID (desk) class credits class_commission; the
    coach's statement (owed + paid) + client by-service breakdown reflect the class like a lesson; the
    accrual is idempotent; and a class can't be created without a coach."""
    from diary import classes as CL
    print("\n# Class = first-class coaching money: owed accrues, paid credits, statement/breakdown reflect it")

    # A club 30% rule so class commission resolves to 70% coach net (12000 → 8400).
    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, "
                   "effective_from, active) VALUES (:c,'club',30,:ef,true)"),
              {"c": fx.club_id, "ef": datetime.now(timezone.utc) - timedelta(days=1)})

    def mk_class_session(name, hh, amt=12000, coach=None):
        coach = coach or fx.coach_uid
        prod = s.execute(text("INSERT INTO billing.product (club_id, kind, name, coach_user_id) "
                              "VALUES (:c,'class',:n,:u) RETURNING id"),
                         {"c": fx.club_id, "n": name, "u": coach}).scalar_one()
        pid = _price(s, fx.club_id, prod, amt, unit="per_session")
        res = s.execute(text("INSERT INTO diary.resource (club_id, kind, name, coach_user_id, capacity) "
                             "VALUES (:c,'class',:n,:u,10) RETURNING id"),
                        {"c": fx.club_id, "n": name, "u": coach}).scalar_one()
        return s.execute(text("INSERT INTO diary.class_session (club_id, resource_id, coach_user_id, "
                              "starts_at, ends_at, capacity, price_id, status) "
                              "VALUES (:c,:r,:u,:sa,:ea,10,:p,'scheduled') RETURNING id"),
                         {"c": fx.club_id, "r": res, "u": coach, "sa": at(fx, hh), "ea": at(fx, hh + 1),
                          "p": pid}).scalar_one()

    def _arrears_count(coach_only=True):
        return s.execute(text("SELECT count(*) FROM billing.coach_arrears WHERE club_id=:c "
                              "AND coach_user_id=:u AND enrolment_id IS NOT NULL"),
                         {"c": fx.club_id, "u": str(fx.coach_uid)}).scalar()

    # (0) create_class_type WITHOUT a coach → COACH_REQUIRED.
    coach_required = False
    try:
        CL.create_class_type(s, club_id=fx.club_id, name="Coachless", capacity=8,
                             price_amount_minor=10000, duration_minutes=60)  # no coach
    except ValueError as e:
        coach_required = (str(e) == "COACH_REQUIRED")
    check("create_class_type without a coach → COACH_REQUIRED", coach_required)

    bal0 = CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)

    # (1) OWED class enrolment (at_court) → accrues a coach_arrears row for the class's coach.
    csOwed = mk_class_session("Cardio Owed", 8)
    ro = CL.enrol(s, club_id=fx.club_id, class_session_id=str(csOwed), user_id=fx.member,
                  settlement_mode="at_court")
    check("owed class enrolment booked (order created)", ro.get("ok") and ro["enrolment"].get("order_id"), str(ro))
    n1 = CM.accrue_arrears_for_club(s, club_id=fx.club_id)
    owed_row = s.execute(text("SELECT coach_user_id, client_user_id, gross_minor, status, booking_id "
                              "FROM billing.coach_arrears WHERE club_id=:c AND enrolment_id=:e"),
                         {"c": fx.club_id, "e": str(ro["enrolment"]["id"])}).mappings().first()
    check("OWED class accrued a coach_arrears row for the class's coach (owed, R120, no booking)",
          owed_row and str(owed_row["coach_user_id"]) == str(fx.coach_uid)
          and str(owed_row["client_user_id"]) == str(fx.member)
          and owed_row["gross_minor"] == 12000 and owed_row["status"] == "owed"
          and owed_row["booking_id"] is None, str(dict(owed_row) if owed_row else None))

    # (1a) The class arrears line resolves a DATE via enrolment→class_session (no blank date on the
    # coach/client statements — a class has no booking to read starts_at from).
    dated = s.execute(text(
        "SELECT COALESCE(b.starts_at, cs.starts_at) AS d FROM billing.coach_arrears a "
        "LEFT JOIN diary.booking b ON b.id=a.booking_id "
        "LEFT JOIN diary.enrolment e ON e.id=a.enrolment_id "
        "LEFT JOIN diary.class_session cs ON cs.id=e.class_session_id "
        "WHERE a.club_id=:c AND a.enrolment_id=:e"),
        {"c": fx.club_id, "e": str(ro["enrolment"]["id"])}).scalar()
    check("class arrears line resolves a date (no blank date on statements)", dated is not None, str(dated))

    # (1b) IDEMPOTENT: a second accrual adds no new class arrears row.
    cnt_after1 = _arrears_count()
    CM.accrue_arrears_for_club(s, club_id=fx.club_id)
    cnt_after2 = _arrears_count()
    check("re-running accrual does NOT double-count the class", cnt_after1 == cnt_after2,
          f"{cnt_after1}->{cnt_after2}")

    # (2) Collecting the OWED class OFF-PLATFORM. Arrears is off-platform by definition — the coach
    # chased the money into their OWN account — so the club is now owed its commission: the ledger
    # moves by −owner_cut (R36 of R120 at 30%), NOT +coach_net.
    #
    # This assertion used to expect +R84 (the coach's net), which is the entry for money the CLUB
    # took. Posting it here credited a coach who was actually holding the club's cash: wrong by the
    # full R120, in the wrong direction, on every off-platform lesson — and it surfaced as "Coach
    # payouts due" telling the owner to pay someone who owed them. See _write_split_pair's
    # cash_held_by.
    aid = s.execute(text("SELECT id FROM billing.coach_arrears WHERE club_id=:c AND enrolment_id=:e"),
                    {"c": fx.club_id, "e": str(ro["enrolment"]["id"])}).scalar()
    res_col = CM.mark_arrears_collected(s, club_id=fx.club_id, arrears_id=aid)
    bal_after_collect = CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    check("collecting off-platform makes the COACH owe the club its cut (−R36, not +R84)",
          res_col.get("status") == "collected" and (bal_after_collect - bal0) == -3600,
          f"{bal0}->{bal_after_collect} res={res_col}")
    check("…and it reports which way the money went", res_col.get("cash_held_by") == "coach",
          str(res_col.get("cash_held_by")))

    # (3) PAID (desk) class enrolment → class_commission credits the coach (another +R84).
    csPaid = mk_class_session("Cardio Paid", 10)
    rp = CL.enrol(s, club_id=fx.club_id, class_session_id=str(csPaid), user_id=fx.member,
                  settlement_mode="at_court")
    poid = rp["enrolment"]["order_id"]
    O.record_desk_payment(s, club_id=fx.club_id, order_id=poid, amount_minor=12000, provider="cash",
                          provider_payment_id="RCPT-CLASS", user_id=fx.member)
    cls_split = s.execute(
        text("SELECT COALESCE(SUM(amount_minor),0) FROM billing.commission_split WHERE club_id=:c "
             "AND coach_user_id=:u AND party_type='coach' AND basis='class_commission'"),
        {"c": fx.club_id, "u": str(fx.coach_uid)}).scalar()
    check("PAID class wrote a class_commission coach split (>0)", int(cls_split or 0) == 8400, str(cls_split))
    check("PAID class never lands on the owed tab (no succeeded charge → excluded)",
          s.execute(text("SELECT count(*) FROM billing.coach_arrears WHERE club_id=:c AND enrolment_id=:e"),
                    {"c": fx.club_id, "e": str(rp["enrolment"]["id"])}).scalar() == 0)

    # (4) A STILL-OWED class (not collected) so the statement shows owed too.
    csStillOwed = mk_class_session("Cardio Still", 12)
    rs = CL.enrol(s, club_id=fx.club_id, class_session_id=str(csStillOwed), user_id=fx.member,
                  settlement_mode="at_court")

    # (5) Coach statement reflects classes (owed + paid) on the member's row — like a lesson.
    stmt = CM.coach_statement(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    mrow = next((c for c in stmt["clients"] if str(c.get("client_user_id")) == str(fx.member)), None)
    check("coach statement shows the class client with paid (collected + desk) coaching net > 0",
          mrow and mrow["paid_minor"] == 16800, str(mrow))
    check("coach statement shows the class client's still-owed class (R120)",
          mrow and mrow["owed_minor"] == 12000, str(mrow))

    # (6) Client by-service breakdown includes the class as its own service group (owner rule).
    bd = CM.client_service_breakdown(s, club_id=fx.club_id, coach_user_id=fx.coach_uid,
                                     client_user_id=fx.member, month=None)
    class_items = [it for svc in bd["services"] for it in svc["items"] if it.get("enrolment_id")]
    check("by-service breakdown surfaces class enrolments (with enrolment_id for the drill)",
          len(class_items) == 3, f"n={len(class_items)}")
    check("a collected class shows paid, a still-owed class shows owed in the breakdown",
          any(it["status"] == "paid" for it in class_items)
          and any(it["status"] == "owed" for it in class_items),
          str(sorted(it["status"] for it in class_items)))


def sc_lesson_reschedule_court_reassign(s, fx):
    """L2: rescheduling a lesson onto a time where ITS court is busy reassigns a FREE court instead
    of failing with SLOT_TAKEN (the lesson's court was auto-assigned)."""
    print("\n# Lesson reschedule auto-reassigns a court when the original is busy (L2)")
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 8)), ends_at=iso(at(fx, 9)), settlement_mode="at_court")
    oid = r["booking"]["order_id"]
    court_taken = s.execute(text("SELECT resource_id FROM diary.booking WHERE order_id=:o AND booking_type='court'"),
                            {"o": oid}).scalar()
    other = [c for c in fx.courts if str(c) != str(court_taken)][0]
    # Occupy the lesson's court at 10–11 so moving the lesson there would clash on the SAME court.
    s.execute(text("INSERT INTO diary.booking (club_id, booking_type, resource_id, starts_at, ends_at, "
                   "status, booked_by_user_id, settlement_mode) "
                   "VALUES (:c,'court',:r,:sa,:ea,'confirmed',:u,'at_court')"),
              {"c": fx.club_id, "r": court_taken, "sa": at(fx, 10), "ea": at(fx, 11), "u": fx.member})
    rr = B.reschedule_booking(s, club_id=fx.club_id, booking_id=r["booking"]["id"],
                              new_starts_at=iso(at(fx, 10)), new_ends_at=iso(at(fx, 11)),
                              actor_user_id=fx.member, role="club_admin")
    check("L2: lesson reschedule onto a busy-court time SUCCEEDS (reassigns)", rr.get("ok"), str(rr))
    new_court = s.execute(text("SELECT resource_id FROM diary.booking WHERE order_id=:o AND booking_type='court'"),
                          {"o": oid}).scalar()
    check("L2: the lesson's court was reassigned to the free court (not the busy one)",
          str(new_court) == str(other), f"{court_taken}->{new_court}")


def sc_covered_reschedule_guard(s, fx):
    """M5: a membership-COVERED court can't be rescheduled into a time the membership doesn't cover
    (off-peak → peak) — refused, so it can't silently stay free."""
    print("\n# Covered court can't be moved to an uncovered (peak) time (M5)")
    mem_product = s.execute(text("SELECT id FROM billing.product WHERE club_id=:c AND kind='membership' LIMIT 1"),
                            {"c": fx.club_id}).scalar()
    # Covers EVERY day 06:00–17:00 (hours-only), so the test is day-independent: 10:00 covered, 18:00 not.
    win_price = _price(s, fx.club_id, mem_product, 18000, unit="per_month", term=1, label="Student",
                       access_days="1,2,3,4,5,6,7", start_min=360, end_min=1020)
    s.execute(text("INSERT INTO billing.membership_subscription (club_id, user_id, price_id, status, "
                   "provider, current_period_end) VALUES (:c,:u,:p,'active','manual', CURRENT_DATE + 30)"),
              {"c": fx.club_id, "u": fx.member, "p": win_price})
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="court", resource_id=fx.courts[0],
                         starts_at=iso(at(fx, 10)), ends_at=iso(at(fx, 11)), settlement_mode="membership_covered")
    check("covered court booked R0 (in-window)", _order(s, r["booking"]["order_id"])["amount_minor"] == 0, str(r))
    rr = B.reschedule_booking(s, club_id=fx.club_id, booking_id=r["booking"]["id"],
                              new_starts_at=iso(at(fx, 18)), new_ends_at=iso(at(fx, 19)),
                              actor_user_id=fx.member, role="club_admin")
    check("M5: covered court refused a move to a peak (uncovered) time",
          (not rr.get("ok")) and rr.get("error") == "NOT_COVERED_AT_NEW_TIME", str(rr))


def sc_pack_credits_coach(s, fx):
    """Owner decision: a coach lesson PACK credits the coach at PURCHASE (upfront). create_bundle_order
    hangs the pack order line on the coach's own lesson product, so the charge_succeeded commission
    fan-out attributes the collected purchase to the coach."""
    print("\n# Pack credits the coach at purchase (upfront)")
    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, effective_from, active) "
                   "VALUES (:c,'club',30,:ef,true)"), {"c": fx.club_id, "ef": datetime.now(timezone.utc) - timedelta(days=1)})
    prod = s.execute(text("INSERT INTO billing.product (club_id, kind, name, coach_user_id) "
                          "VALUES (:c,'lesson','Private',:u) RETURNING id"), {"c": fx.club_id, "u": fx.coach_uid}).scalar_one()
    _price(s, fx.club_id, prod, 40000, dur=60)
    plan = BN.create_plan(s, club_id=fx.club_id, service_kind="lesson", sessions_count=10,
                          price_minor=300000, duration_minutes=60, coach_user_id=fx.coach_uid, label="10 lessons")
    order = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member, bundle_plan_id=plan["id"])
    bal0 = CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    apply_payment_event(NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=order["order_id"],
        provider_payment_id="p_packcredit", amount_minor=300000, currency="ZAR", status="succeeded",
        direction="charge", club_id=str(fx.club_id), user_id=str(fx.member), raw={"t": 12}), session=s)
    bal1 = CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    check("token→coach: coach credited at pack purchase (70% of R3000 = R2100)", (bal1 - bal0) == 210000, f"{bal0}->{bal1}")


def sc_wallet_adjust(s, fx):
    print("\n# Admin wallet ops: manual adjust (+/-, clamp) + expire; audited, repeatable")
    plan = BN.create_plan(s, club_id=fx.club_id, service_kind="lesson", sessions_count=10,
                          price_minor=300000, duration_minutes=60, coach_user_id=fx.coach_uid,
                          label="10 lessons")
    order = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member,
                                   bundle_plan_id=plan["id"])
    oid = order["order_id"]
    ev = NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=oid,
                                provider_payment_id="p_adj_1", amount_minor=300000,
                                currency="ZAR", status="succeeded", direction="charge",
                                club_id=str(fx.club_id), user_id=str(fx.member), raw={"t": 9})
    apply_payment_event(ev, session=s)
    BN.activate_wallet_for_order(s, order_id=oid)
    wid = s.execute(text("SELECT id FROM billing.token_wallet WHERE order_id=:o"),
                    {"o": str(oid)}).scalar()

    # +2 sessions worth of minutes (120) → 600 becomes 720; total rises to the top-up.
    r1 = BN.adjust_wallet(s, club_id=fx.club_id, wallet_id=wid, delta_minutes=120,
                          reason="goodwill top-up", actor_user_id=fx.member)
    check("adjust +120 → 720 remaining", r1["minutes_remaining"] == 720, str(r1))
    check("adjust +120 raises total to 720", r1["minutes_total"] == 720, str(r1))

    # -1000 minutes → clamps at 0, status exhausted.
    r2 = BN.adjust_wallet(s, club_id=fx.club_id, wallet_id=wid, delta_minutes=-1000,
                          reason="correction", actor_user_id=fx.member)
    check("adjust -1000 clamps at 0", r2["minutes_remaining"] == 0, str(r2))
    check("zeroed wallet is exhausted", r2["status"] == "exhausted", str(r2))

    # Repeated adjusts are allowed (no unique-index collision on kind='adjust').
    r3 = BN.adjust_wallet(s, club_id=fx.club_id, wallet_id=wid, delta_minutes=60,
                          reason="re-add one", actor_user_id=fx.member)
    check("adjust reactivates 0→active", r3["status"] == "active" and r3["minutes_remaining"] == 60,
          str(r3))
    n_adj = s.execute(text("SELECT count(*) FROM billing.token_ledger "
                           "WHERE wallet_id=:w AND kind='adjust'"), {"w": str(wid)}).scalar()
    check("three 'adjust' ledger rows recorded", n_adj == 3, f"got {n_adj}")

    # delta 0 rejected.
    try:
        BN.adjust_wallet(s, club_id=fx.club_id, wallet_id=wid, delta_minutes=0,
                         reason="noop", actor_user_id=fx.member)
        check("delta 0 rejected", False, "no error raised")
    except ValueError as e:
        check("delta 0 → NO_CHANGE", str(e) == "NO_CHANGE", str(e))

    # Expire → status expired, balance zeroed, audit row present.
    re = BN.expire_wallet(s, club_id=fx.club_id, wallet_id=wid, reason="lapsed",
                          actor_user_id=fx.member)
    check("expire → status expired + 0 remaining",
          re["status"] == "expired" and re["minutes_remaining"] == 0, str(re))
    w = s.execute(text("SELECT status, minutes_remaining FROM billing.token_wallet WHERE id=:w"),
                  {"w": str(wid)}).mappings().first()
    check("wallet row expired (soft, not deleted)",
          w and w["status"] == "expired" and w["minutes_remaining"] == 0, str(dict(w) if w else None))
    n_exp = s.execute(text("SELECT count(*) FROM billing.token_ledger "
                           "WHERE wallet_id=:w AND kind='expire' AND actor_user_id IS NOT NULL"),
                      {"w": str(wid)}).scalar()
    check("audited 'expire' row with actor", n_exp == 1, f"got {n_exp}")

    # Wrong wallet → WALLET_NOT_FOUND.
    try:
        BN.adjust_wallet(s, club_id=fx.club_id,
                         wallet_id="00000000-0000-0000-0000-000000000000",
                         delta_minutes=10, reason="x", actor_user_id=fx.member)
        check("unknown wallet rejected", False, "no error raised")
    except ValueError as e:
        check("unknown wallet → WALLET_NOT_FOUND", str(e) == "WALLET_NOT_FOUND", str(e))


def sc_order_discount(s, fx):
    print("\n# Discount: reduce an open lesson order → order + coach_arrears drop in lockstep; PAID rejects")
    # Book an at_court lesson (R400) → an OPEN order; accrue the coach's owed arrears line.
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res,
                         coach_user_id=fx.coach_uid, starts_at=iso(at(fx, 11)), ends_at=iso(at(fx, 12)),
                         settlement_mode="at_court")
    oid = r["booking"]["order_id"]
    bid = r["booking"]["id"]
    check("lesson order opens at R400", _order(s, oid)["amount_minor"] == 40000,
          str(_order(s, oid)["amount_minor"]))
    CM.accrue_arrears_for_club(s, club_id=fx.club_id)
    ar0 = s.execute(text("SELECT gross_minor, status FROM billing.coach_arrears "
                         "WHERE club_id=:c AND booking_id=:b"), {"c": fx.club_id, "b": bid}).mappings().first()
    check("coach_arrears owed at R400", ar0 and ar0["status"] == "owed" and ar0["gross_minor"] == 40000,
          str(dict(ar0) if ar0 else None))

    # Discount R100 off the order.
    res = ST.discount_order(s, club_id=fx.club_id, order_id=oid, discount_minor=10000,
                            reason="loyalty", actor_user_id=fx.member)
    check("discount returns old=400/new=300/disc=100",
          res.get("old_total_minor") == 40000 and res.get("new_total_minor") == 30000
          and res.get("discount_minor") == 10000, str(res))
    check("order total dropped by exactly R100 → R300", _order(s, oid)["amount_minor"] == 30000,
          str(_order(s, oid)["amount_minor"]))
    ol = s.execute(text("SELECT amount_minor, original_amount_minor FROM billing.order_line "
                        "WHERE order_id=:o AND booking_id=:b"), {"o": str(oid), "b": bid}).mappings().first()
    check("line amount=300, original preserved=400 (was→now)",
          ol["amount_minor"] == 30000 and ol["original_amount_minor"] == 40000, str(dict(ol)))
    ar1 = s.execute(text("SELECT gross_minor, status FROM billing.coach_arrears "
                         "WHERE club_id=:c AND booking_id=:b"), {"c": fx.club_id, "b": bid}).mappings().first()
    check("coach_arrears in LOCKSTEP → R300 owed", ar1["gross_minor"] == 30000 and ar1["status"] == "owed",
          str(dict(ar1)))

    # Pay the discounted order at the desk → 'paid'; a further discount must reject with NOT_OPEN.
    O.record_desk_payment(s, club_id=fx.club_id, order_id=oid, amount_minor=30000,
                          provider="cash", provider_payment_id="RCPT-DISC", user_id=fx.member)
    check("order is now paid", _order(s, oid)["status"] == "paid", _order(s, oid)["status"])
    res2 = ST.discount_order(s, club_id=fx.club_id, order_id=oid, discount_minor=5000, reason="late")
    check("a PAID order rejects discount (NOT_OPEN)",
          res2.get("ok") is False and res2.get("error") == "NOT_OPEN", str(res2))


def sc_trial_guard(s, fx):
    print("\n# 7-day trial: ONLY a brand-new email (not imported/returning); named '7 Day Trial Period'")
    from iam import repositories as IAM
    # (1) An existing user (email already in history — like a Wix import with no clerk login yet)
    #     linking a Clerk login MUST link to the SAME row and report _created=False → NOT trial-eligible.
    email = s.execute(text('SELECT email FROM iam."user" WHERE id=:i'), {"i": str(fx.member)}).scalar()
    linked = IAM.upsert_user_by_clerk_id(s, clerk_user_id="clerk_wix_1", email=email)
    check("existing email links to the SAME user (no duplicate human)",
          str(linked["id"]) == str(fx.member), str(linked.get("id")))
    check("email in history → _created False (never trialed — the Wix-import guard)",
          linked.get("_created") is False, str(linked.get("_created")))
    # (2) A brand-new email → a fresh row, _created True → trial-eligible.
    fresh = IAM.upsert_user_by_clerk_id(s, clerk_user_id="clerk_new_1", email="brand.new@nobody.test")
    check("brand-new email → _created True (trial-eligible)", fresh.get("_created") is True, str(fresh.get("_created")))
    # (3) The granted trial is named '7 Day Trial Period', active, 7 days, court-covering.
    MB.grant_signup_trial(s, club_id=fx.club_id, user_id=fresh["id"], days=7)
    stt = MB.membership_status(s, club_id=fx.club_id, user_id=fresh["id"])
    check("trial active + named '7 Day Trial Period'",
          stt["is_trial"] and stt["plan_name"] == "7 Day Trial Period", str(stt.get("plan_name")))
    check("trial runs 7 days", stt["trial_days_left"] == 7, str(stt.get("trial_days_left")))
    check("trial makes an active membership (courts free via the engine)",
          PR.has_active_membership(s, club_id=fx.club_id, user_id=fresh["id"]) is True, "not active")
    # (4) Idempotent: an already-subscribed user is never re-trialed.
    again = MB.grant_signup_trial(s, club_id=fx.club_id, user_id=fresh["id"], days=7)
    check("never double-grants a trial", again.get("granted") is False, str(again))


def sc_desk_amount_guard(s, fx):
    """A2: a desk payment must equal the order's outstanding balance — a short amount can't mark a
    bill fully 'paid'. The acting cashier is stamped on billing.payment.recorded_by_user_id."""
    print("\n# A desk payment must match the order balance (no silent under-collection) + cash audit")
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)), settlement_mode="at_court")
    oid = r["booking"]["order_id"]
    gross = int(_order(s, oid)["amount_minor"])
    short = O.record_desk_payment(s, club_id=fx.club_id, order_id=oid, amount_minor=gross - 5000,
                                  provider="cash", user_id=fx.member, recorded_by=fx.coach_uid)
    check("a short desk amount is refused (AMOUNT_MISMATCH)", short.get("error") == "AMOUNT_MISMATCH",
          str(short))
    check("the order is still owed after a refused short payment", _order(s, oid)["status"] == "open")
    O.record_desk_payment(s, club_id=fx.club_id, order_id=oid, amount_minor=gross,
                          provider="cash", user_id=fx.member, recorded_by=fx.coach_uid)
    check("the exact desk amount settles the order", _order(s, oid)["status"] == "paid")
    rb = s.execute(text("SELECT recorded_by_user_id FROM billing.payment "
                        "WHERE order_id=:o AND direction='charge'"), {"o": oid}).scalar()
    check("the cashier is stamped on the payment (cash audit)", str(rb) == str(fx.coach_uid), str(rb))


def sc_partial_refund_state(s, fx):
    """A6: a PARTIAL refund keeps the order 'paid' (the net kept is real) — only a full refund flips
    it to 'refunded'. The order must never overstate the reversal."""
    print("\n# A partial refund keeps the order 'paid' (part_refunded), not fully 'refunded'")
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 11)), ends_at=iso(at(fx, 12)), settlement_mode="online")
    oid = r["booking"]["order_id"]
    gross = int(_order(s, oid)["amount_minor"])
    apply_payment_event(NormalizedPaymentEvent(
        provider="yoco", kind="charge_succeeded", order_ref=oid, provider_payment_id="p_pr_1",
        amount_minor=gross, currency="ZAR", status="succeeded", direction="charge",
        club_id=str(fx.club_id), user_id=str(fx.member)), session=s)
    check("order paid before any refund", _order(s, oid)["status"] == "paid")
    apply_payment_event(NormalizedPaymentEvent(
        provider="yoco", kind="refunded", order_ref=oid, provider_payment_id="rf_pr_1",
        amount_minor=gross // 2, currency="ZAR", status="refunded", direction="refund",
        club_id=str(fx.club_id), user_id=str(fx.member)), session=s)
    check("a PARTIAL refund leaves the order 'paid' (not fully 'refunded')",
          _order(s, oid)["status"] == "paid", _order(s, oid)["status"])
    apply_payment_event(NormalizedPaymentEvent(
        provider="yoco", kind="refunded", order_ref=oid, provider_payment_id="rf_pr_2",
        amount_minor=gross - gross // 2, currency="ZAR", status="refunded", direction="refund",
        club_id=str(fx.club_id), user_id=str(fx.member)), session=s)
    check("refunding the remainder flips the order to 'refunded'",
          _order(s, oid)["status"] == "refunded", _order(s, oid)["status"])


def sc_coach_payout(s, fx):
    """C1: recording a club<->coach settlement nets the running coach_ledger balance (append-only,
    idempotent on ref_id=payout.id). The other half of the loop — the cockpit reports the balance,
    a payout pays it down."""
    print("\n# Coach payout: record a settlement → nets the coach_ledger balance (both directions)")
    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, "
                   "effective_from, active) VALUES (:c,'club',30,:ef,true)"),
              {"c": fx.club_id, "ef": datetime.now(timezone.utc) - timedelta(days=1)})
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)), settlement_mode="online")
    apply_payment_event(NormalizedPaymentEvent(
        provider="yoco", kind="charge_succeeded", order_ref=r["booking"]["order_id"],
        provider_payment_id="p_payout_1", amount_minor=40000, currency="ZAR", status="succeeded",
        direction="charge", club_id=str(fx.club_id), user_id=str(fx.member)), session=s)
    check("club owes the coach R280 after a paid lesson",
          CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) == 28000)
    res = CM.record_coach_payout(s, club_id=fx.club_id, coach_user_id=fx.coach_uid,
                                 amount_minor=28000, direction="club_to_coach", method="eft",
                                 reference="EFT-001", created_by=fx.coach_uid)
    check("payout recorded + ledger delta is -R280 (club paid coach)",
          res["ok"] and res["ledger_delta"] == -28000, str(res))
    check("balance nets to zero after the payout", res["balance_minor"] == 0, str(res["balance_minor"]))
    CM._post_payout_ledger(s, club_id=fx.club_id, coach_user_id=fx.coach_uid,
                           payout_id=res["payout_id"], delta=-28000, note="dup")
    check("the payout ledger entry is idempotent (still R0)",
          CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) == 0)
    payouts = CM.list_coach_payouts(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    check("the settlement is listed for the coach",
          len(payouts) == 1 and payouts[0]["direction"] == "club_to_coach", str(len(payouts)))
    # A DRAFT records intent without moving the balance until it's flipped to paid.
    d = CM.record_coach_payout(s, club_id=fx.club_id, coach_user_id=fx.coach_uid, amount_minor=5000,
                               direction="coach_to_club", status="draft", created_by=fx.coach_uid)
    check("a draft payout doesn't move the balance",
          CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) == 0)
    CM.set_payout_status(s, club_id=fx.club_id, payout_id=d["payout_id"], status="paid")
    check("flipping the draft to paid posts a +R50 settlement (coach paid club)",
          CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) == 5000)
    # AN OFFSET GOES THE WAY ITS SIGN SAYS, whatever the ledger balance is. It used to guess from that
    # balance, and with the ledger negative "clear R1,548" doubled the debt (2026-12-24).
    def off(amt, **kw):
        return CM.record_coach_payout(s, club_id=fx.club_id, coach_user_id=fx.coach_uid,
                                      amount_minor=amt, direction="offset", method="offset", **kw)
    o1 = off(-8000)
    check("a minus offset lowers what the club owes", o1["ledger_delta"] == -8000
          and o1["balance_minor"] == -3000, str(o1))
    o2 = off(-1000)
    check("...and still lowers it when the ledger balance is already negative",
          o2["ledger_delta"] == -1000 and o2["balance_minor"] == -4000, str(o2))
    o3 = off(6000)
    check("a plus offset raises it", o3["ledger_delta"] == 6000 and o3["balance_minor"] == 2000, str(o3))
    od = off(-2000, status="draft")
    CM.set_payout_status(s, club_id=fx.club_id, payout_id=od["payout_id"], status="paid")
    check("a drafted minus offset keeps its sign when paid",
          CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) == 0)
    check("a zero offset is refused", off(0).get("error") == "AMOUNT_REQUIRED")


def sc_month_end_sweep(s, fx):
    """C3: the month-end sweep notifies every client with an open statement balance exactly once per
    period (idempotent), accruing coach arrears + rent first. Soft snapshot + notify — no month lock."""
    print("\n# Month-end sweep: notify open balances once per period (idempotent)")
    ym = s.execute(text("SELECT to_char(now(),'YYYY-MM')")).scalar()
    # An OWED at-court lesson → the client has an open statement balance.
    B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                     booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                     starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)), settlement_mode="at_court")
    r1 = CM.run_month_end(s, club_id=fx.club_id, period_label=ym)
    check("sweep notifies the client who owes", r1["notified"] >= 1 and r1["clients_owing"] >= 1, str(r1))
    r2 = CM.run_month_end(s, club_id=fx.club_id, period_label=ym)
    check("a re-run notifies NO ONE again (idempotent per period)",
          r2["notified"] == 0 and r2["already"] >= 1, str(r2))


def sc_payment_cannot_reopen_a_closed_debt(s, fx):
    """A successful charge must not silently overturn a debt somebody already closed. _mark_order was
    an unconditional UPDATE, and Yoco retries for 72h while reconcile sweeps 100 days back — so a
    LATE or REPLAYED charge_succeeded landing on a refunded / written-off / admin-voided order flipped
    it straight back to 'paid'. The refunded case re-books returned cash as collected revenue.

    The one void a late payment MAY reverse is a lapsed HOLD — that recovery is the whole reason
    reconcile exists, so it is asserted here too."""
    print("\n# A late/replayed charge can't resurrect a closed debt (but hold-expiry still recovers)")
    _open_all_courts(s, fx)

    def _charge(oid, ref, amount=15000):
        ev = NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=oid,
                                    provider_payment_id=ref, amount_minor=amount,
                                    currency="ZAR", status="succeeded", direction="charge",
                                    club_id=str(fx.club_id), user_id=str(fx.member), raw={"r": ref})
        return apply_payment_event(ev, session=s)

    def _owed_order(hour):
        r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                             booking_type="court", resource_id=fx.courts[0],
                             starts_at=iso(at(fx, hour)), ends_at=iso(at(fx, hour + 1)),
                             settlement_mode="at_court")
        return r["booking"]["order_id"]

    # (1) REFUNDED -> a replayed charge must NOT re-mark it paid (the money went back).
    oid = _owed_order(19)
    _charge(oid, "p_guard_1")
    check("baseline: an open order still settles normally", _order(s, oid)["status"] == "paid")
    ST.void_order(s, club_id=fx.club_id, order_id=oid)   # not the refund path, but a closed state
    s.execute(text('UPDATE billing."order" SET status = \'refunded\' WHERE id = :o'), {"o": oid})
    res = _charge(oid, "p_guard_1_late")
    check("a late charge does NOT flip a REFUNDED order back to paid",
          _order(s, oid)["status"] == "refunded", _order(s, oid)["status"])
    check("…and it is flagged for a human", res.get("needs_attention") == "payment_on_closed_order",
          str(res))
    check("…while the payment itself is still RECORDED (cash stays visible)",
          len([p for p in _payments(s, oid) if p["direction"] == "charge"]) == 2)

    # (2) WRITTEN OFF -> the club forgave it; a webhook must not silently reverse that.
    oid2 = _owed_order(20)
    ST.void_order(s, club_id=fx.club_id, order_id=oid2, write_off=True)
    check("order is written off", _order(s, oid2)["status"] == "written_off")
    _charge(oid2, "p_guard_2")
    check("a late charge does NOT collect a WRITTEN-OFF debt",
          _order(s, oid2)["status"] == "written_off", _order(s, oid2)["status"])

    # (3) ADMIN-VOIDED -> a cancelled sale stays cancelled. No hold_expired booking behind it.
    oid3 = _owed_order(21)
    ST.void_order(s, club_id=fx.club_id, order_id=oid3, reason="admin cancelled the sale")
    _charge(oid3, "p_guard_3")
    check("a late charge does NOT resurrect an ADMIN-VOIDED sale",
          _order(s, oid3)["status"] == "void", _order(s, oid3)["status"])

    # (4) THE DOOR THAT MUST STAY OPEN. An order voided purely because its online hold lapsed is
    # exactly the recovery reconcile exists for — the member paid late and the webhook was missed.
    r4 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="court", resource_id=fx.courts[0],
                          starts_at=iso(at(fx, 22)), ends_at=iso(at(fx, 23)),
                          settlement_mode="online")
    oid4 = r4["booking"]["order_id"]
    s.execute(text("UPDATE diary.booking SET status = 'cancelled', "
                   "cancellation_reason = 'hold_expired' WHERE id = :b"),
              {"b": r4["booking"]["id"]})
    s.execute(text('UPDATE billing."order" SET status = \'void\' WHERE id = :o'), {"o": oid4})
    res4 = _charge(oid4, "p_guard_4")
    check("a hold-expiry void IS still recoverable by a late payment",
          _order(s, oid4)["status"] == "paid", _order(s, oid4)["status"])
    check("…and is NOT flagged as needing attention", res4.get("needs_attention") is None, str(res4))


def sc_refund_request_visibility(s, fx):
    """Two ways the refund queue lied about what was waiting.

    (1) Refunding from the TRANSACTION RECORD - in practice the main way money goes back, because it
    takes the proven full-refund path - knew nothing about the member's request, so the ask stayed
    'pending' forever: still counted on the home card, still "awaiting your decision" for money
    already paid out, inviting a second approval.

    (2) The queue hid every request whose order was refunded/void/written_off as "moot - the money is
    done". VOID DOES NOT MEAN THE MONEY CAME BACK: _mark_order_paid now deliberately leaves a
    succeeded charge sitting on a void order (payment_on_closed_order), which is precisely a refund
    somebody must action - and it was invisible."""
    print("")
    print("# Refund queue tells the truth: resolved when refunded, visible while cash is held")
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="court", resource_id=fx.courts[0],
                         starts_at=iso(at(fx, 16)), ends_at=iso(at(fx, 17)), settlement_mode="at_court")
    oid = r["booking"]["order_id"]
    O.record_desk_payment(s, club_id=fx.club_id, order_id=oid, amount_minor=15000,
                          provider="cash", provider_payment_id="RCPT-VIS-1", user_id=fx.member)
    req, err = RF.create_refund_request(s, club_id=fx.club_id, user_id=fx.member, order_id=oid,
                                        reason="court flooded")
    check("request created on the paid order", err is None and req, str(err))

    def _pending(rid):
        return [x for x in RF.list_refund_requests_admin(s, club_id=fx.club_id, status="pending")
                if str(x["id"]) == str(rid)]
    check("it is waiting in the queue", len(_pending(req["id"])) == 1)

    # (1) The admin refunds from the transaction record instead of the queue.
    n = RF.resolve_pending_requests_for_order(s, order_id=oid, decided_by=fx.member)
    check("a direct refund RESOLVES the pending request", n == 1, str(n))
    check("...so it stops nagging on the home card", not _pending(req["id"]))
    check("...and resolving again is a no-op (idempotent)",
          RF.resolve_pending_requests_for_order(s, order_id=oid) == 0)

    # (2) A VOID order that still holds a succeeded charge - the state _mark_order_paid leaves when
    # a late payment lands on a closed debt. The money is with the club, so a request MUST show.
    r2 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="court", resource_id=fx.courts[0],
                          starts_at=iso(at(fx, 17)), ends_at=iso(at(fx, 18)), settlement_mode="at_court")
    oid2 = r2["booking"]["order_id"]
    O.record_desk_payment(s, club_id=fx.club_id, order_id=oid2, amount_minor=15000,
                          provider="cash", provider_payment_id="RCPT-VIS-2", user_id=fx.member)
    req2, _ = RF.create_refund_request(s, club_id=fx.club_id, user_id=fx.member, order_id=oid2)
    SET_STATUS = text('UPDATE billing."order" SET status = :st WHERE id = :o')
    s.execute(SET_STATUS, {"st": "void", "o": oid2})
    check("a VOID order still holding cash KEEPS its request visible", len(_pending(req2["id"])) == 1,
          "the admin would see 'nothing waiting' on a live refund")

    # A written-off debt took no money, so a request against it genuinely is moot.
    s.execute(SET_STATUS, {"st": "written_off", "o": oid2})
    check("a WRITTEN-OFF order's request is correctly hidden (no money was kept)",
          not _pending(req2["id"]))


def sc_invoice_lines_are_itemised(s, fx):
    """A statement invoice must read like a bill, not a debug dump. The order_line description of a
    booking is only the bare `booking_type` ('court'/'lesson'/'class'); on the customer's PDF that
    printed as "court  R180" with no date, service or coach. issue_invoice now enriches those lines:
      lesson → date + duration + service + COACH
      court  → date + duration + service + COURT (never a coach)
      class  → date + service
    Fees / packs / memberships keep their own description untouched."""
    print("\n# Invoice lines are itemised: date + service + coach (lesson) / court (court hire)")
    from billing import invoicing as INV

    # A named lesson service for this coach, and a named court service.
    lprod = s.execute(text("INSERT INTO billing.product (club_id,kind,name,coach_user_id,active) "
                           "VALUES (:c,'lesson','Private',:u,true) RETURNING id"),
                      {"c": fx.club_id, "u": fx.coach_uid}).scalar()
    _price(s, fx.club_id, lprod, 40000, dur=60)
    cprod = s.execute(text("INSERT INTO billing.product (club_id,kind,name,active) "
                           "VALUES (:c,'court_booking','Hardcourt Hire',true) RETURNING id"),
                      {"c": fx.club_id}).scalar()
    _price(s, fx.club_id, cprod, 15000, dur=60)
    s.execute(text("UPDATE diary.resource SET product_id = :p WHERE id = :r"),
              {"p": cprod, "r": fx.courts[1]})

    rl = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                          product_id=str(lprod), starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)),
                          settlement_mode="at_court")
    rc = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="court", resource_id=fx.courts[1], product_id=str(cprod),
                          starts_at=iso(at(fx, 11)), ends_at=iso(at(fx, 12)), settlement_mode="at_court")
    check("lesson + court both booked owed", rl.get("ok") and rc.get("ok"), f"{rl}|{rc}")

    res = INV.issue_statement_invoice(s, club_id=fx.club_id, user_id=fx.member)
    check("statement invoice issued", res.get("ok"), str(res))
    lines = [dict(r) for r in s.execute(
        text("SELECT description, amount_minor FROM billing.invoice_line WHERE invoice_id = :i"),
        {"i": res["invoice_id"]}).mappings().all()]
    descs = [l["description"] for l in lines]

    lesson_line = next((d for d in descs if "Private" in d), None)
    court_line = next((d for d in descs if "Hardcourt Hire" in d), None)
    check("a bare 'lesson'/'court' description no longer appears", not any(d in ("lesson", "court") for d in descs), str(descs))
    check("lesson line names the SERVICE and the COACH",
          lesson_line and "Coachy" in lesson_line and "60 min" in lesson_line, str(lesson_line))
    check("court line names the COURT, not a coach",
          court_line and "Court 2" in court_line and "Coachy" not in court_line, str(court_line))
    check("both lines carry a date", all(any(m in d for m in
          ("Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"))
          for d in (lesson_line, court_line)), str(descs))

    # An owed order with NO order_line rows (a data gap) must still be invoiced — its debt is
    # synthesised into a line from the order total, never silently dropped from the invoice.
    u2 = _mk_user(s, "lineless@bill.test", "Lineless")
    s.execute(text("INSERT INTO iam.membership (club_id, user_id, role, member_status) "
                   "VALUES (:c,:u,'member','active')"), {"c": fx.club_id, "u": u2})
    lineless = s.execute(text("INSERT INTO billing.\"order\" (club_id, user_id, status, amount_minor, "
                              "currency_code, settlement_mode) VALUES (:c,:u,'open',12000,'ZAR','at_court') "
                              "RETURNING id"), {"c": fx.club_id, "u": u2}).scalar()
    r2 = INV.issue_invoice(s, club_id=fx.club_id, user_id=u2, order_ids=[str(lineless)])
    check("a line-less owed order still invoices (no NO_LINES failure)", r2.get("ok"), str(r2))
    check("…and the invoice total ties out to the order (not under-billed)",
          r2.get("total_minor") == 12000, str(r2))

    # When the whole balance is ALREADY invoiced, month-end re-sends THAT invoice (PDF), not a bare
    # reminder. issue_statement_invoice returns not-ok, but the existing invoice is found.
    again = INV.issue_statement_invoice(s, club_id=fx.club_id, user_id=fx.member)
    check("re-issuing finds nothing NEW (already invoiced)", not again.get("ok"), str(again))
    existing = INV.latest_active_invoice_with_open_debt(s, club_id=fx.club_id, user_id=fx.member)
    check("…but the client's existing active invoice is still found (so month-end re-sends the PDF)",
          str(existing) == str(res["invoice_id"]), f"{existing} vs {res['invoice_id']}")


def sc_month_end_resumable(s, fx):
    """The month-end sweep must be RESUMABLE, because the cron route now drives it client-by-client
    in its OWN transaction and stops under a time box (gunicorn reaps the worker at 120s). That only
    works if the unit of work is safe to stop between: every completed client must be COMMITTED,
    CLAIMED, and skipped by the next pass. Guards the three pieces the route depends on."""
    print("\n# Month-end resumability: targets → per-client unit → a second pass skips the done")
    ym = s.execute(text("SELECT to_char(now(),'YYYY-MM')")).scalar()
    B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                     booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                     starts_at=iso(at(fx, 14)), ends_at=iso(at(fx, 15)), settlement_mode="at_court")

    # Accrual is phase 1 and runs on EVERY pass of a resumed sweep — it must tolerate repeating.
    CM.month_end_accrue(s, club_id=fx.club_id, period=ym)
    CM.month_end_accrue(s, club_id=fx.club_id, period=ym)

    targets = CM.month_end_targets(s, club_id=fx.club_id)
    mine = [t for t in targets if str(t["user_id"]) == str(fx.member)]
    check("targets lists the client who owes", len(mine) == 1, str(targets))
    check("every target actually owes money (nobody is emailed a zero balance)",
          all(int(t["owed"]) > 0 for t in targets), str(targets))

    inv_before = s.execute(text("SELECT count(*) FROM billing.invoice WHERE club_id = :c AND user_id = :u"),
                           {"c": fx.club_id, "u": fx.member}).scalar()
    out1 = CM.month_end_client(s, club_id=fx.club_id, period=ym, user_id=fx.member,
                              owed=mine[0]["owed"], cur=mine[0]["cur"])
    check("first pass NOTIFIES the client", out1 == "notified", out1)
    inv_after = s.execute(text("SELECT count(*) FROM billing.invoice WHERE club_id = :c AND user_id = :u"),
                          {"c": fx.club_id, "u": fx.member}).scalar()
    check("…and issues them a numbered statement invoice", inv_after == inv_before + 1,
          f"{inv_before} -> {inv_after}")

    # THE RESUMABILITY GUARD. A time-boxed sweep re-reads targets on the next pass, so the same
    # client comes back around. If this ever returned 'notified' again, a slow month would invoice
    # and email the same person once per pass.
    out2 = CM.month_end_client(s, club_id=fx.club_id, period=ym, user_id=fx.member,
                              owed=mine[0]["owed"], cur=mine[0]["cur"])
    check("a SECOND pass skips them (claimed in month_end_notice)", out2 == "already", out2)
    inv_end = s.execute(text("SELECT count(*) FROM billing.invoice WHERE club_id = :c AND user_id = :u"),
                        {"c": fx.club_id, "u": fx.member}).scalar()
    check("…and issues NO second invoice", inv_end == inv_after, f"{inv_after} -> {inv_end}")


def sc_pack_service_isolation(s, fx):
    """A LEGACY unscoped pack (product_id NULL) cross-shows under every same-kind service of a coach;
    the service editor can ASSIGN it to ONE service, after which it stops polluting the others — and
    assign never re-homes a pack that already belongs elsewhere. (Allon's Private vs Semi-private bug.)"""
    print("\n# Pack isolation: a legacy pack cross-shows, then 'assign to this service' scopes it")
    from services import repositories as SR
    priv = s.execute(text("INSERT INTO billing.product (club_id, kind, name, coach_user_id, active) "
                          "VALUES (:c,'lesson','Private',:u,true) RETURNING id"), {"c": fx.club_id, "u": fx.coach_uid}).scalar()
    semi = s.execute(text("INSERT INTO billing.product (club_id, kind, name, coach_user_id, active) "
                          "VALUES (:c,'lesson','Semi-private',:u,true) RETURNING id"), {"c": fx.club_id, "u": fx.coach_uid}).scalar()
    legacy = BN.create_plan(s, club_id=fx.club_id, service_kind="lesson", coach_user_id=str(fx.coach_uid),
                            sessions_count=10, price_minor=300000, label="10 legacy")
    def has_pack(pid):
        return [p for p in SR.get_service(s, club_id=fx.club_id, product_id=pid)["packages"] if p["id"] == legacy["id"]]
    check("legacy pack cross-shows under BOTH services", bool(has_pack(priv)) and bool(has_pack(semi)))
    check("flagged assigned=False (not owned by either)", has_pack(priv)[0]["assigned"] is False)
    BN.assign_plan_product(s, club_id=fx.club_id, plan_id=legacy["id"], product_id=priv)
    check("after assign: on PRIVATE (assigned=True)", bool(has_pack(priv)) and has_pack(priv)[0]["assigned"] is True)
    check("after assign: GONE from SEMI-PRIVATE", not has_pack(semi))
    BN.assign_plan_product(s, club_id=fx.club_id, plan_id=legacy["id"], product_id=semi)
    check("assign never steals an already-scoped pack (still only PRIVATE)", bool(has_pack(priv)) and not has_pack(semi))
    # The buy-WIZARD's data source (list_plans) must scope to coach + service too — the "Save on your
    # lessons" modal was showing EVERY coach's/service's lesson packs (duplicates). After the assign the
    # pack shows when scoped to PRIVATE, is hidden for SEMI-PRIVATE, and never appears for another coach.
    def wiz(pid, coach=fx.coach_uid):
        return [p for p in BN.list_plans(s, club_id=fx.club_id, service_kind="lesson",
                                         coach_user_id=str(coach), product_id=str(pid))
                if p["id"] == legacy["id"]]
    check("buy-wizard scoped to PRIVATE shows the pack", bool(wiz(priv)))
    check("buy-wizard scoped to SEMI-PRIVATE hides it", not wiz(semi))
    other = s.execute(text("INSERT INTO iam.\"user\" (email, first_name) VALUES "
                           "('othercoach@bill.test','Other') RETURNING id")).scalar()
    check("buy-wizard for ANOTHER coach never sees this coach's pack", not wiz(priv, coach=other))


def sc_activity_summary(s, fx):
    """The client month-at-a-glance: sessions PLAYED (lessons/court/classes) + billed / paid /
    outstanding — counts everything that happened (unlike the owed-only billing_summary), so a
    settled month still tells its story. Surfaced on Client 360 as the clean headline."""
    print("\n# Client activity summary: sessions played + billed/paid/outstanding this month")
    from billing import me as ME
    # The month of the SESSIONS, not of today. activity_summary buckets by the booking's start
    # (COALESCE(b.starts_at, o.created_at)), and the fixture's test day is 3 days out — so asking for
    # today's month silently measured an empty August/July on the last three days of any month and
    # reported it as a regression. Date-dependent assertions must derive their date from the fixture.
    # A PAID online lesson (played + paid) and an OWED at-court court booking (played + outstanding).
    r1 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                          starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)), settlement_mode="online")
    apply_payment_event(NormalizedPaymentEvent(
        provider="yoco", kind="charge_succeeded", order_ref=r1["booking"]["order_id"],
        provider_payment_id="p_as_1", amount_minor=40000, currency="ZAR", status="succeeded",
        direction="charge", club_id=str(fx.club_id), user_id=str(fx.member)), session=s)
    r2 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="court", resource_id=fx.courts[0],
                          starts_at=iso(at(fx, 11)), ends_at=iso(at(fx, 12)), settlement_mode="at_court")
    # PLAYED MEANS PLAYED, so both have to be moved into the PAST to count. The fixture's test day is
    # 3 days OUT, which is precisely how this scenario used to pass while the bug was live: it was
    # asserting that two FUTURE bookings counted as sessions already played. On 2026-08-12 the real
    # client home said "1 session · 1h 30m on court" for a game that was not until the 15th.
    s.execute(text("UPDATE diary.booking SET starts_at = now() - interval '4 hours', "
                   "       ends_at = now() - interval '3 hours' WHERE id = :b"),
              {"b": r1["booking"]["id"]})
    s.execute(text("UPDATE diary.booking SET starts_at = now() - interval '3 hours', "
                   "       ends_at = now() - interval '2 hours' WHERE id = :b"),
              {"b": r2["booking"]["id"]})
    # Derive the month from the row itself so a run in the first hours of a month can't drift.
    ym = s.execute(text("SELECT to_char(starts_at,'YYYY-MM') FROM diary.booking WHERE id = :b"),
                   {"b": r1["booking"]["id"]}).scalar()
    a = ME.activity_summary(s, club_id=fx.club_id, user_id=fx.member, month=ym)
    check("counts 1 lesson + 1 court played", a["counts"]["lesson"] == 1 and a["counts"]["court"] == 1,
          str(a["counts"]))
    check("billed = lesson + court gross", a["billed_minor"] == 40000 + a["outstanding_minor"], str(a))
    check("paid reflects the settled lesson (R400)", a["paid_minor"] == 40000, str(a["paid_minor"]))
    check("outstanding reflects the owed court", a["outstanding_minor"] > 0, str(a["outstanding_minor"]))
    check("total minutes tallied (lesson 60 + court 60)", a["minutes"] == 120, str(a["minutes"]))
    check("by_service breaks spend into lesson + court",
          {x["key"] for x in a["by_service"]} == {"lesson", "court"}, str(a["by_service"]))
    check("by_week buckets the sessions for the chart",
          bool(a["by_week"]) and sum(w["lesson"] + w["court"] + w["class"] for w in a["by_week"]) == 2,
          str(a["by_week"]))

    # THE TRAP: a booking still to come, in the SAME month, must not be reported as played. The month
    # filter alone cannot express this — a future booking is still in this month — so a confirmed
    # court on the 15th showed up on the 12th as time already spent on court.
    B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                     booking_type="court", resource_id=fx.courts[1],
                     starts_at=iso(at(fx, 14)), ends_at=iso(at(fx, 16)), settlement_mode="at_court")
    b = ME.activity_summary(s, club_id=fx.club_id, user_id=fx.member, month=ym)
    check("a CONFIRMED booking still in the future is NOT a session played",
          b["counts"]["court"] == a["counts"]["court"], str(b["counts"]))
    check("…and its minutes are not counted as time on court either",
          b["minutes"] == a["minutes"], f'{b["minutes"]} vs {a["minutes"]}')
    check("…while it IS still billed, so the money half is unaffected",
          b["billed_minor"] >= a["billed_minor"], f'{b["billed_minor"]} vs {a["billed_minor"]}')


def sc_admin_invoice(s, fx):
    print("\n# Admin invoice: service × qty + custom fee − rand discount → ONE owed order on the statement")
    from admin import repositories as AR
    pid = s.execute(
        text("SELECT id FROM billing.price WHERE club_id=:c AND product_id=:p "
             "AND term_months IS NULL AND active=true LIMIT 1"),
        {"c": fx.club_id, "p": fx.lesson_product}).scalar()   # R400/60 lesson
    lines = [{"price_id": str(pid), "description": "Private lesson", "qty": 3},
             {"description": "Restring", "amount_minor": 15000, "qty": 1}]
    inv = AR.create_invoice(s, club_id=fx.club_id, user_id=fx.member, lines=lines,
                            discount_minor=5000, reason="test", actor_user_id=fx.coach_uid)
    check("invoice created", bool(inv and inv.get("order_id")), str(inv))
    # 40000×3 + 15000 − 5000 = 130000
    check("invoice total = service×qty + fee − discount", inv and inv["amount_minor"] == 130000, str(inv))
    row = s.execute(
        text('SELECT status, settlement_mode, user_id FROM billing."order" WHERE id=:o'),
        {"o": inv["order_id"]}).mappings().first()
    check("invoice order is OWED (open · monthly_account)",
          row and row["status"] == "open" and row["settlement_mode"] == "monthly_account", str(dict(row) if row else None))
    check("invoice billed to the client", row and str(row["user_id"]) == str(fx.member), str(row["user_id"] if row else None))
    owed = ST.unpaid_orders(s, club_id=fx.club_id, user_id=fx.member)
    hit = [x for x in owed if str(x.get("order_id") or x.get("id")) == inv["order_id"]]
    check("invoice appears on the client's unified statement", bool(hit), f"owed orders={len(owed)}")
    # tamper-proof: a service line IGNORES a bogus body amount and re-derives from the price row.
    inv2 = AR.create_invoice(s, club_id=fx.club_id, user_id=fx.member,
                             lines=[{"price_id": str(pid), "amount_minor": 999999, "qty": 1}],
                             actor_user_id=fx.coach_uid)
    check("service line re-derives its price (ignores body amount)", inv2 and inv2["amount_minor"] == 40000, str(inv2))
    # a wholly-zero invoice is rejected (no valid lines).
    inv3 = AR.create_invoice(s, club_id=fx.club_id, user_id=fx.member,
                             lines=[{"description": "nil", "amount_minor": 0}], actor_user_id=fx.coach_uid)
    check("all-zero invoice returns None", inv3 is None, str(inv3))


def sc_pack_respects_service_payment_mode(s, fx):
    """A pack INHERITS its service's payment rule. A CARD-ONLY court service (payment_modes='online')
    must NOT sell an owed at-court pack — that is exactly the leak that let a member take a clay 10-pack
    unpaid (owed order + wallet granted immediately). _bundle_allowed_modes now intersects with the
    pack's service: card-only → only 'online' (no at-court fallback); an unrestricted pack is unchanged."""
    print("\n# Pack respects its SERVICE payment rule — a card-only clay pack can't be bought pay-at-court")
    cardonly = s.execute(
        text("INSERT INTO billing.product (club_id, kind, name, payment_modes) "
             "VALUES (:c,'court_booking','Clay Hire','online') RETURNING id"), {"c": fx.club_id}).scalar_one()
    _price(s, fx.club_id, cardonly, 15000, dur=60)
    clay = BN.create_plan(s, club_id=fx.club_id, sessions_count=10, price_minor=120000,
                          duration_minutes=60, product_id=cardonly, label="Clay 10")
    clay_plan = BN.get_plan(s, club_id=fx.club_id, plan_id=clay["id"])
    # online ON → the card-only clay pack offers ONLY card (no at-court fallback that grants it unpaid).
    allowed = BN.allowed_purchase_modes(s, club_id=fx.club_id, plan=clay_plan, online_ok=True)
    check("card-only clay pack: pay-at-court is NOT offered", "at_court" not in allowed, f"allowed={allowed}")
    check("card-only clay pack: only card (online) is offered", allowed == ["online"], f"allowed={allowed}")
    # online OFF → there is NO valid way to pay a card-only pack → EMPTY (route refuses, never grants unpaid).
    none_ok = BN.allowed_purchase_modes(s, club_id=fx.club_id, plan=clay_plan, online_ok=False)
    check("card-only clay pack with card off: NOTHING is offered (purchase refused, not granted unpaid)",
          none_ok == [], f"allowed={none_ok}")
    # An UNRESTRICTED pack (service has no payment_modes) still allows pay-at-court — unchanged.
    openp = BN.create_plan(s, club_id=fx.club_id, sessions_count=10, price_minor=120000,
                           duration_minutes=60, product_id=fx.court_product, label="Open 10")
    open_plan = BN.get_plan(s, club_id=fx.club_id, plan_id=openp["id"])
    allowed2 = BN.allowed_purchase_modes(s, club_id=fx.club_id, plan=open_plan, online_ok=True)
    check("unrestricted pack still allows pay-at-court", "at_court" in allowed2, f"allowed={allowed2}")


# ---------------------------------------------------------------------------
# Promotions engine (billing/promotions.py — docs/specs/PROMOTIONS-ENGINE.md)
# ---------------------------------------------------------------------------

def _promo(s, fx, **fields):
    """Create a promotion in the scratch club → its id. Raises loudly (a broken fixture is not a
    silent PASS)."""
    fields.setdefault("name", fields.get("code") or "Promo")
    r = PROMO.create(s, club_id=fx.club_id, created_by=fx.member, **fields)
    if not r.get("ok"):
        raise AssertionError(f"promo create failed: {r}")
    return r["id"]


def _redemptions(s, oid):
    return s.execute(text("SELECT status, discount_minor FROM billing.promotion_redemption "
                          "WHERE order_id = :o"), {"o": str(oid)}).mappings().all()


def _wallet_of(s, oid):
    return s.execute(text("SELECT status, tokens_total, minutes_total, minutes_remaining "
                          "FROM billing.token_wallet WHERE order_id = :o"),
                     {"o": str(oid)}).mappings().first()


def _period_months_out(s, oid, months):
    """True if the subscription linked to `oid` ends exactly `months` from today (the grant maths is
    always CURRENT_DATE-based, so this is exact, not approximate)."""
    return s.execute(text(
        "SELECT current_period_end = (CURRENT_DATE + make_interval(months => :m))::date "
        "FROM billing.membership_subscription WHERE order_id = :o"),
        {"m": int(months), "o": str(oid)}).scalar()


class _EmitRecorder:
    """Capture marketing_crm.tracking.emit calls for the duration of a `with` block.

    main() stubs that emit to a no-op (the CRM feed writes in its OWN tx and can't see our
    uncommitted scratch club), so a scenario that needs to ASSERT on emits swaps in a recorder and
    restores the stub afterwards. Late binding is what makes this work — the producer resolves
    `emit` off the module at call time, never at import."""

    def __init__(self):
        self.calls = []

    def __enter__(self):
        import marketing_crm.tracking as mt
        self._mt = mt
        self._prev = getattr(mt, "emit", None)
        mt.emit = lambda event, payload=None, **kw: self.calls.append(
            (event, dict(payload or {}, **kw)))
        return self

    def __exit__(self, *exc):
        self._mt.emit = self._prev
        return False

    def of(self, event):
        return [p for (e, p) in self.calls if e == event]


def sc_service_editor_child_ownership(s, fx):
    """The services lane authorised the PRODUCT in the URL but took the SECOND id on trust, and both
    patch_price and set_plan_status scope by (club_id, id) only. So a coach who owns one lesson
    service could PATCH /api/services/<their product>/variations/<the CLUB's court price_id> and make
    court hire R0 club-wide, DELETE it and make courts unbookable, or reprice/retire/adopt any pack in
    the club. Court price_ids are handed to any authenticated user by GET /api/diary/durations."""
    print("\n# Service editor: a child price/pack must belong to the service in the URL")
    from services import routes as SR

    class _P:                       # a coach principal, as the route sees it
        club_id = None
        user_id = None
        role = "coach"
    p = _P(); p.club_id = fx.club_id; p.user_id = fx.coach_uid

    # The coach's OWN lesson service…
    mine = s.execute(text("INSERT INTO billing.product (club_id, kind, name, coach_user_id) "
                          "VALUES (:c,'lesson','Coach Own',:u) RETURNING id"),
                     {"c": fx.club_id, "u": fx.coach_uid}).scalar()
    mine_price = _price(s, fx.club_id, mine, 40000, dur=60)
    # …and the CLUB's court service, which they must never be able to touch.
    theirs = s.execute(text("INSERT INTO billing.product (club_id, kind, name) "
                            "VALUES (:c,'court_booking','Club Courts') RETURNING id"),
                       {"c": fx.club_id}).scalar()
    club_price = _price(s, fx.club_id, theirs, 15000, dur=60)

    check("their OWN price passes the ownership check",
          SR._own_price(s, p, str(mine), str(mine_price)) is True)
    check("the CLUB'S COURT price is refused under their service",
          SR._own_price(s, p, str(mine), str(club_price)) is False,
          "a coach could zero-rate court hire club-wide")

    # Packs: their own is fine; another coach's is not.
    from billing import bundles as BN
    my_plan = BN.create_plan(s, club_id=fx.club_id, product_id=str(mine), service_kind="lesson",
                             sessions_count=5, price_minor=100000, duration_minutes=60,
                             coach_user_id=fx.coach_uid, label="Mine")
    other_uid = _mk_user(s, "svc_other_coach@bill.test", "Other")
    s.execute(text("INSERT INTO iam.coach_profile (club_id, user_id, display_name, is_bookable) "
                   "VALUES (:c,:u,'Other',true)"), {"c": fx.club_id, "u": other_uid})
    other_prod = s.execute(text("INSERT INTO billing.product (club_id, kind, name, coach_user_id) "
                                "VALUES (:c,'lesson','Other Coach Svc',:u) RETURNING id"),
                           {"c": fx.club_id, "u": other_uid}).scalar()
    other_plan = BN.create_plan(s, club_id=fx.club_id, product_id=str(other_prod),
                                service_kind="lesson", sessions_count=5, price_minor=100000,
                                duration_minutes=60, coach_user_id=other_uid, label="Theirs")

    svc = {"id": str(mine), "service_kind": "lesson", "coach_user_id": str(fx.coach_uid)}
    check("their OWN pack passes", SR._own_plan(s, p, svc, str(my_plan["id"])) is True)
    check("ANOTHER coach's pack is refused",
          SR._own_plan(s, p, svc, str(other_plan["id"])) is False,
          "a coach could reprice or retire another coach's pack")

    # A LEGACY unscoped pack (product_id NULL, same kind + coach) must still be manageable — that is
    # exactly what the editor cross-shows and what `adopt` exists to re-home.
    legacy = BN.create_plan(s, club_id=fx.club_id, service_kind="lesson", sessions_count=5,
                            price_minor=100000, duration_minutes=60, coach_user_id=fx.coach_uid,
                            label="Legacy")
    check("a LEGACY unscoped pack of theirs is still manageable (adopt must keep working)",
          SR._own_plan(s, p, svc, str(legacy["id"])) is True, "the assign flow would break")


def sc_removed_variation_stays_removed(s, fx):
    """The owner kept deleting three blank-duration price rows and they kept coming back. "Remove"
    doesn't DELETE a variation — it PATCHes status='retired' (which sets active=false) — but the
    service editor's detail read returned EVERY price row for the product, so a removed one
    reappeared on the next open. The packages read directly below it already had this guard, with a
    comment describing this exact failure; the variations read never got it."""
    print("\n# A REMOVED price variation stays removed (and a deactivated one never resurfaces)")
    from services import repositories as SVC
    from admin import repositories as ADM

    prod = s.execute(text("INSERT INTO billing.product (club_id, kind, name) "
                          "VALUES (:c,'court_booking','Editor Court') RETURNING id"),
                     {"c": fx.club_id}).scalar()
    keep = _price(s, fx.club_id, prod, 15000, dur=60)
    drop = _price(s, fx.club_id, prod, 21000, dur=90)
    # The shape that actually bit: a legacy NULL-duration row the boot seed deactivates WITHOUT
    # touching status — so a status-only filter would still have shown it.
    seedy = _price(s, fx.club_id, prod, 0, dur=None)
    s.execute(text("UPDATE billing.price SET active = false WHERE id = :p"), {"p": seedy})

    before = SVC.get_service(s, club_id=fx.club_id, product_id=prod)
    ids = {v["price_id"] for v in (before or {}).get("variations", [])}
    check("the editor shows the live variations", str(keep) in ids and str(drop) in ids, str(ids))
    check("a seed-deactivated (blank-duration) row is NOT shown", str(seedy) not in ids, str(ids))

    # Remove one, exactly as the editor's Remove button does.
    ADM.patch_price(s, club_id=fx.club_id, price_id=str(drop), status="retired")
    after = SVC.get_service(s, club_id=fx.club_id, product_id=prod)
    ids2 = {v["price_id"] for v in (after or {}).get("variations", [])}
    check("the removed variation does NOT come back on the next open", str(drop) not in ids2, str(ids2))
    check("...and the one we kept is still there", str(keep) in ids2, str(ids2))

    # And the deactivated rows can never be CHARGED — price_for requires active=true, so the R0 row
    # could not have billed a free court even while it was visible.
    from diary.pricing import price_for
    px = price_for(s, club_id=fx.club_id, audience="any", product_id=str(prod), duration_minutes=60)
    check("pricing resolves the LIVE 60-min rate, never the deactivated R0 row",
          px and int(px.get("amount_minor") or 0) == 15000, str(px))


def sc_confirmation_email_block(s, fx):
    """The confirmation email's rich block must name WHO booked it and the client's EXACT plan
    ("Adult Anytime Play"), not just "member". This block is assembled by raw SQL and is only ever
    exercised in prod, so a column typo blanks it silently (CLAUDE.md's standing warning about
    booking_detail) — assert on the real loader, not the template."""
    print("\n# Confirmation email: 'Booked by' + the client's EXACT membership tier")
    from marketing_crm.email import booking_detail as BD

    # A member on a NAMED tier, booking their own court.
    tier_user = _mk_user(s, "tier@bill.test", "Tiera")
    s.execute(text("INSERT INTO iam.membership (club_id, user_id, role, member_status) "
                   "VALUES (:c,:u,'member','active')"), {"c": fx.club_id, "u": tier_user})
    named = _price(s, fx.club_id, s.execute(
        text("SELECT product_id FROM billing.price WHERE id=:p"), {"p": fx.membership_price}).scalar(),
        30000, unit="per_month", term=1, label="Adult Anytime Play")
    MB.create_membership_order(s, club_id=fx.club_id, user_id=tier_user,
                               price_id=named, settlement_mode="at_court")
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=tier_user, role="member",
                         booking_type="court", resource_id=fx.courts[0],
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)),
                         settlement_mode="at_court")
    d = BD.load(s, fx.club_id, {"booking_id": r["booking"]["id"]})
    check("the block loads for a booking", bool(d), str(d))
    check("it names the EXACT tier, not a generic 'member'",
          d and d.get("membership") == "Adult Anytime Play", str(d and d.get("membership")))
    check("a self-book still names 'Booked by' (the client themselves)",
          d and d.get("booked_by") == "Tiera", str(d and d.get("booked_by")))
    html = BD.html_block(d)
    check("the rendered HTML carries both rows",
          "Membership" in html and "Adult Anytime Play" in html and "Booked by" in html, html[:160])
    check("the plain-text mirror carries them too",
          "Membership: Adult Anytime Play" in BD.text_block(d), BD.text_block(d)[:160])

    # ON-BEHALF: 'Booked by' must name the STAFF actor, not the client.
    r2 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.coach_uid, role="coach",
                          booking_type="court", resource_id=fx.courts[1],
                          starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)),
                          settlement_mode="at_court", booked_for_user_id=tier_user)
    d2 = BD.load(s, fx.club_id, {"booking_id": r2["booking"]["id"]})
    check("an on-behalf booking names the ACTOR as 'Booked by'",
          d2 and d2.get("booked_by") == "Coachy", str(d2 and d2.get("booked_by")))
    check("...while the client rows still describe the CLIENT",
          d2 and (d2.get("client") or {}).get("name") == "Tiera",
          str(d2 and (d2.get("client") or {}).get("name")))

    # A PAYG client (no membership) simply omits the row — never a blank or misleading label.
    payg = _mk_user(s, "payg@bill.test", "Payg")
    s.execute(text("INSERT INTO iam.membership (club_id, user_id, role, member_status) "
                   "VALUES (:c,:u,'member','active')"), {"c": fx.club_id, "u": payg})
    r3 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=payg, role="member",
                          booking_type="court", resource_id=fx.courts[0],
                          starts_at=iso(at(fx, 14)), ends_at=iso(at(fx, 15)),
                          settlement_mode="at_court")
    d3 = BD.load(s, fx.club_id, {"booking_id": r3["booking"]["id"]})
    check("a PAYG client has no membership label", d3 and d3.get("membership") is None,
          str(d3 and d3.get("membership")))
    check("...and the Membership row is omitted entirely (not rendered blank)",
          "Membership" not in BD.html_block(d3))


def sc_email_payment_status_not_racy(s, fx):
    """THE REPORTED SYMPTOM: confirmation emails saying "Payment status: Cancelled" for payments that
    genuinely went through Yoco.

    emit() dispatches on a background thread with its OWN session, so the email's payment-status read
    runs in a transaction that cannot see the `paid` the caller just wrote — it reads the PRE-payment
    order status and labels the confirmation from that. Every online confirmation has therefore been
    mislabelled ("Awaiting online payment" on a paid booking); once expiry began VOIDING abandoned
    orders the same race started rendering "Cancelled", and every order recovered by a reconcile
    sweep emails the payer that their payment was cancelled. The producer knows the outcome, so it
    now states it and the email stops re-deriving it."""
    print("\n# Confirmation email: the payment status comes from the PRODUCER, not a racing read")
    from marketing_crm.email import booking_detail as BD

    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="court", resource_id=fx.courts[0],
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)),
                         settlement_mode="online")
    oid = r["booking"]["order_id"]

    # (1) THE RACE, reproduced: the order still reads awaiting_payment (what the email thread sees
    #     before the caller commits). Without the producer's truth the label is wrong.
    racy = BD.load(s, fx.club_id, {"order_id": oid})
    check("without the override a PAID payment mislabels as unpaid",
          racy and racy.get("pay_status") == "Awaiting online payment",
          str(racy and racy.get("pay_status")))

    # (2) WITH the producer's truth — what apply_payment_event now sends — it reads correctly.
    fixed = BD.load(s, fx.club_id, {"order_id": oid, "payment_state": "paid"})
    check("with payment_state='paid' the email says Paid online",
          fixed and fixed.get("pay_status") == "Paid online", str(fixed and fixed.get("pay_status")))

    # (3) THE EXACT REPORTED SYMPTOM: the order was VOIDED by hold expiry, then the payment landed
    #     (or a reconcile sweep recovered it). The racing read says "Cancelled"; the fix must not.
    s.execute(text('UPDATE billing."order" SET status = \'void\' WHERE id = :o'), {"o": oid})
    voided_racy = BD.load(s, fx.club_id, {"order_id": oid})
    check("a voided order is what produced the reported 'Cancelled'",
          voided_racy and voided_racy.get("pay_status") == "Cancelled",
          str(voided_racy and voided_racy.get("pay_status")))
    voided_fixed = BD.load(s, fx.club_id, {"order_id": oid, "payment_state": "paid"})
    check("...and the producer's truth overrides it — the payer is told they PAID",
          voided_fixed and voided_fixed.get("pay_status") == "Paid online",
          str(voided_fixed and voided_fixed.get("pay_status")))

    # (4) The override must not paper over a genuinely unpaid booking — an at-court booking with no
    #     payment_state still reads as owed, so this can't become a blanket "everything is paid".
    r2 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="court", resource_id=fx.courts[1],
                          starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)),
                          settlement_mode="at_court")
    owed = BD.load(s, fx.club_id, {"booking_id": r2["booking"]["id"]})
    check("an owed booking with no override still reads Pay at court",
          owed and owed.get("pay_status") == "Pay at court", str(owed and owed.get("pay_status")))


def sc_membership_started_emit(s, fx):
    """`membership_started` must fire on a REAL membership activation — online AND offline — exactly
    once, carrying the email the Klaviyo forward keys on. It must NOT fire on a replayed activation,
    and NOT on the signup free-week (a trial is not a conversion; emitting there would clear
    on_trial the moment it's set and destroy the trial cohort).

    REGRESSION GUARD: this event was previously emitted ONLY from apply_payment_event's
    `subscription_active` branch, which nothing produces — so it never fired on the live platform and
    the on_trial=false conversion flip was silently dead. See docs/specs/KLAVIYO-MASTER-PLAN.md §7f."""
    print("\n# membership_started: fires once per REAL activation (online+offline), never on replay/trial")

    def _member(email, name):
        u = _mk_user(s, email, name)
        s.execute(text("INSERT INTO iam.membership (club_id, user_id, role, member_status) "
                       "VALUES (:c,:u,'member','active')"), {"c": fx.club_id, "u": u})
        return u

    # --- OFFLINE (desk buy): activated at purchase → must emit there.
    u1 = _member("ms_offline@bill.test", "MsOffline")
    with _EmitRecorder() as rec:
        off = MB.create_membership_order(s, club_id=fx.club_id, user_id=u1,
                                         price_id=fx.membership_price, settlement_mode="at_court")
        started = rec.of("membership_started")
    check("offline desk buy emits membership_started exactly once", len(started) == 1,
          f"got {len(started)}: {rec.calls}")
    if started:
        ev = started[0]
        check("payload carries the EMAIL the Klaviyo forward keys on (the on_trial flip needs it)",
              ev.get("email") == "ms_offline@bill.test", str(ev.get("email")))
        check("payload carries club + user + term", str(ev.get("club_id")) == str(fx.club_id)
              and str(ev.get("user_id")) == str(u1) and int(ev.get("term_months") or 0) >= 1, str(ev))
        check("payload is NOT flagged as a trial", (ev.get("provider") or "") != "trial", str(ev.get("provider")))

    # --- ONLINE: nothing at checkout; the emit lands at activation, once, and NOT again on replay.
    u2 = _member("ms_online@bill.test", "MsOnline")
    with _EmitRecorder() as rec:
        onl = MB.create_membership_order(s, club_id=fx.club_id, user_id=u2,
                                         price_id=fx.membership_price, settlement_mode="online")
        check("online checkout alone emits NOTHING (not yet paid)",
              len(rec.of("membership_started")) == 0, str(rec.calls))
        oid = onl["order_id"]
        apply_payment_event(NormalizedPaymentEvent(
            provider="yoco", kind="charge_succeeded", order_ref=oid, provider_payment_id="p_ms_1",
            amount_minor=22000, currency="ZAR", status="succeeded", direction="charge",
            club_id=str(fx.club_id), user_id=str(u2), raw={"t": 51}), session=s)
        MB.activate_membership_for_order(s, order_id=oid)
        after_first = len(rec.of("membership_started"))
        # A replayed webhook/reconcile activation must be a no-op — no second conversion.
        replay = MB.activate_membership_for_order(s, order_id=oid)
        after_replay = len(rec.of("membership_started"))
    check("online activation emits membership_started exactly once", after_first == 1, f"got {after_first}")
    check("replayed activation is already_active", replay.get("status") == "already_active", str(replay))
    check("REPLAY GUARD: no second membership_started on replay", after_replay == 1, f"got {after_replay}")

    # --- The signup FREE WEEK must never count as a conversion.
    u3 = _member("ms_trial@bill.test", "MsTrial")
    with _EmitRecorder() as rec:
        tr = MB.grant_signup_trial(s, club_id=fx.club_id, user_id=u3, days=7)
        trial_emits = len(rec.of("membership_started"))
    check("trial was granted (fixture sanity)", tr.get("granted") is True, str(tr))
    check("the 7-day trial does NOT emit membership_started (a free week is not a conversion)",
          trial_emits == 0, f"got {trial_emits}")

    # --- And a real paid plan bought BY a trialist DOES convert them (the trial is superseded).
    with _EmitRecorder() as rec:
        MB.create_membership_order(s, club_id=fx.club_id, user_id=u3,
                                   price_id=fx.membership_price, settlement_mode="at_court")
        conv = rec.of("membership_started")
    check("a trialist upgrading to a PAID plan emits the conversion", len(conv) == 1,
          f"got {len(conv)}: {rec.calls}")
    if conv:
        check("the conversion carries the trialist's email", conv[0].get("email") == "ms_trial@bill.test",
              str(conv[0].get("email")))

    # --- ADMIN MANUAL GRANT also counts (KLAVIYO-MASTER-PLAN §7g option (a)) — this club grants most
    #     memberships by hand, and the flag's job is "don't market 'convert!' at a member".
    from admin import repositories as ADM
    u4 = _member("ms_admin@bill.test", "MsAdmin")
    with _EmitRecorder() as rec:
        g1 = ADM.grant_membership(s, club_id=fx.club_id, user_id=u4, months=3)
        granted = rec.of("membership_started")
    check("admin grant reports 'granted'", g1.get("status") == "granted", str(g1))
    check("an ADMIN MANUAL GRANT emits membership_started", len(granted) == 1,
          f"got {len(granted)}: {rec.calls}")
    if granted:
        ev = granted[0]
        check("admin grant is tagged source=admin_grant, provider=manual",
              ev.get("source") == "admin_grant" and ev.get("provider") == "manual", str(ev))
        check("a FRESH admin grant is NOT a renewal", ev.get("is_renewal") is False, str(ev.get("is_renewal")))
        check("admin grant carries the member's email", ev.get("email") == "ms_admin@bill.test",
              str(ev.get("email")))

    # Re-granting EXTENDS the existing membership → still emits (keeps on_trial correct), but tagged
    # is_renewal so conversion-rate measurement can filter it out instead of double-counting.
    with _EmitRecorder() as rec:
        g2 = ADM.grant_membership(s, club_id=fx.club_id, user_id=u4, months=3)
        extended = rec.of("membership_started")
    check("re-granting reports 'extended'", g2.get("status") == "extended", str(g2))
    check("an extension still emits (so on_trial can't go stale)", len(extended) == 1,
          f"got {len(extended)}")
    if extended:
        check("an extension IS flagged is_renewal (don't count it as a conversion)",
              extended[0].get("is_renewal") is True, str(extended[0].get("is_renewal")))

    # A TRIALIST given an admin grant must still emit. grant_membership's extend branch matches ANY
    # active subscription — including the trial row, whose provider stays 'trial' — so reading the
    # provider back off the row would hit the emitter's trial-skip and silently drop exactly the
    # person we most need flipped off the trial cohort.
    u5 = _member("ms_trial_admin@bill.test", "MsTrialAdmin")
    MB.grant_signup_trial(s, club_id=fx.club_id, user_id=u5, days=7)
    with _EmitRecorder() as rec:
        ADM.grant_membership(s, club_id=fx.club_id, user_id=u5, months=1)
        trial_admin = rec.of("membership_started")
    check("an admin grant to a TRIALIST still emits (trial-skip must not swallow it)",
          len(trial_admin) == 1, f"got {len(trial_admin)}: {rec.calls}")
    if trial_admin:
        check("...and reports provider=manual, not the trial row's provider",
              trial_admin[0].get("provider") == "manual", str(trial_admin[0].get("provider")))


def sc_promo_discount(s, fx):
    """THE promotions invariant: redeeming a code DISCOUNTS the one order through discount_order —
    it never invents a second debt store. The money must land exactly where an admin discount lands,
    coach arrears included."""
    print("\n# Promo: percent_off discounts the ONE order (no 2nd debt) + coach lockstep + reverse frees the slot")
    _promo(s, fx, code="SAVE20", name="20% off", kind="percent_off", percent_bps=2000)

    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res,
                         coach_user_id=fx.coach_uid, starts_at=iso(at(fx, 11)),
                         ends_at=iso(at(fx, 12)), settlement_mode="at_court")
    oid = r["booking"]["order_id"]
    bid = r["booking"]["id"]
    CM.accrue_arrears_for_club(s, club_id=fx.club_id)

    # validate() is a PURE PREVIEW — the checkout calls it on every keystroke, so it must not write.
    prev = PROMO.validate(s, club_id=fx.club_id, code="SAVE20", applies_to="lesson",
                          amount_minor=40000, user_id=fx.member)
    check("validate previews R80 off R400 (20%)",
          prev.get("ok") and prev["discount_minor"] == 8000, str(prev))
    check("validate wrote NOTHING (no redemption, order untouched)",
          len(_redemptions(s, oid)) == 0 and _order(s, oid)["amount_minor"] == 40000)

    res = PROMO.apply_to_order(s, club_id=fx.club_id, code="SAVE20", order_id=oid, user_id=fx.member)
    check("apply → R80 off, new total R320",
          res.get("ok") and res["discount_minor"] == 8000 and res["new_total_minor"] == 32000, str(res))
    check("the ONE order dropped to R320", _order(s, oid)["amount_minor"] == 32000,
          str(_order(s, oid)["amount_minor"]))
    ol = s.execute(text("SELECT amount_minor, original_amount_minor FROM billing.order_line "
                        "WHERE order_id=:o AND booking_id=:b"),
                   {"o": str(oid), "b": bid}).mappings().first()
    check("line carries was→now (400 preserved, 320 charged)",
          ol["amount_minor"] == 32000 and ol["original_amount_minor"] == 40000, str(dict(ol)))
    # The invariant, asserted directly: one debt = one order, before AND after a promo.
    n_orders = s.execute(text('SELECT count(*) FROM billing."order" o JOIN billing.order_line l '
                              "ON l.order_id = o.id WHERE l.booking_id = :b"), {"b": bid}).scalar()
    check("promo created NO second debt row (still exactly ONE order for the booking)",
          n_orders == 1, f"got {n_orders}")
    ar = s.execute(text("SELECT gross_minor, status FROM billing.coach_arrears "
                        "WHERE club_id=:c AND booking_id=:b"),
                   {"c": fx.club_id, "b": bid}).mappings().first()
    check("coach_arrears follows in LOCKSTEP → R320 owed",
          ar and ar["gross_minor"] == 32000 and ar["status"] == "owed", str(dict(ar) if ar else None))
    red = _redemptions(s, oid)
    check("exactly one 'applied' redemption logged at R80",
          len(red) == 1 and red[0]["status"] == "applied" and red[0]["discount_minor"] == 8000, str(red))

    # Re-applying the same code to the same order must never discount twice. The per-customer cap is
    # what refuses it here (it is checked before the stacking guard).
    again = PROMO.apply_to_order(s, club_id=fx.club_id, code="SAVE20", order_id=oid, user_id=fx.member)
    check("re-applying the same code is refused (per-customer cap fires first)",
          again.get("ok") is False and again.get("error") == "ALREADY_USED", str(again))
    check("order still R320 after the refused re-apply", _order(s, oid)["amount_minor"] == 32000)
    # ...and with the cap raised, the ONE-PROMO-PER-ORDER guard is what catches the self-stack.
    _promo(s, fx, code="TWICE", name="10% (cap 2)", kind="percent_off", percent_bps=1000,
           per_customer_cap=2)
    r4 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="court", resource_id=fx.courts[1], starts_at=iso(at(fx, 9)),
                          ends_at=iso(at(fx, 10)), settlement_mode="at_court")
    oid4 = r4["booking"]["order_id"]
    check("cap-2 code applies once", PROMO.apply_to_order(
        s, club_id=fx.club_id, code="TWICE", order_id=oid4, user_id=fx.member).get("ok") is True)
    self_stack = PROMO.apply_to_order(s, club_id=fx.club_id, code="TWICE", order_id=oid4,
                                      user_id=fx.member)
    check("the same order refuses a second promo → NOT_STACKABLE",
          self_stack.get("error") == "NOT_STACKABLE", str(self_stack))
    check("no double discount on that order (R150 − 10% = R135)",
          _order(s, oid4)["amount_minor"] == 13500, str(_order(s, oid4)["amount_minor"]))

    # amount_off clamps at the order total — a promo can never drive a debt negative.
    _promo(s, fx, code="BIG", name="R1000 off", kind="amount_off", value_minor=100000)
    r2 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="court", resource_id=fx.courts[0], starts_at=iso(at(fx, 9)),
                          ends_at=iso(at(fx, 10)), settlement_mode="at_court")
    oid2 = r2["booking"]["order_id"]
    res2 = PROMO.apply_to_order(s, club_id=fx.club_id, code="BIG", order_id=oid2, user_id=fx.member)
    check("amount_off clamps to the order total (R150 off R150, never negative)",
          res2.get("ok") and res2["discount_minor"] == 15000 and res2["new_total_minor"] == 0, str(res2))

    # A refund/void reverses the redemption, which frees the customer's usage slot.
    n_rev = PROMO.reverse_for_order(s, oid)
    check("reverse marks the redemption 'reversed'",
          n_rev == 1 and _redemptions(s, oid)[0]["status"] == "reversed", str(_redemptions(s, oid)))
    r3 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="lesson", resource_id=fx.coach_res,
                          coach_user_id=fx.coach_uid, starts_at=iso(at(fx, 13)),
                          ends_at=iso(at(fx, 14)), settlement_mode="at_court")
    res3 = PROMO.apply_to_order(s, club_id=fx.club_id, code="SAVE20",
                                order_id=r3["booking"]["order_id"], user_id=fx.member)
    check("after a reversal the same customer may redeem again", res3.get("ok") is True, str(res3))


def sc_promo_eligibility(s, fx):
    """Every refusal path. A promo code is money, so each guard is asserted by its ERROR CODE — a
    refusal that silently becomes a discount is the failure mode that matters."""
    print("\n# Promo eligibility: window / scope / min-spend / caps / first-time / stacking / paid-order")
    other = _mk_user(s, "promo_other@bill.test", "Other")
    s.execute(text("INSERT INTO iam.membership (club_id, user_id, role, member_status) "
                   "VALUES (:c,:u,'member','active')"), {"c": fx.club_id, "u": other})

    def _court(hour, uid=None):
        r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=(uid or fx.member),
                             role="member", booking_type="court", resource_id=fx.courts[0],
                             starts_at=iso(at(fx, hour)), ends_at=iso(at(fx, hour + 1)),
                             settlement_mode="at_court")
        return r["booking"]["order_id"]

    def _err(code, oid, uid=None):
        return PROMO.apply_to_order(s, club_id=fx.club_id, code=code, order_id=oid,
                                    user_id=(uid or fx.member)).get("error")

    o1 = _court(9)   # a refused apply writes nothing, so one order serves every refusal below
    check("unknown code → PROMO_NOT_FOUND", _err("NOSUCHCODE", o1) == "PROMO_NOT_FOUND")

    _promo(s, fx, code="PAUSED1", kind="percent_off", percent_bps=1000, status="paused")
    check("paused promotion → INACTIVE", _err("PAUSED1", o1) == "INACTIVE")

    now = datetime.now(timezone.utc)
    _promo(s, fx, code="ENDED1", kind="percent_off", percent_bps=1000, ends_at=now - timedelta(days=1))
    check("window already closed → EXPIRED", _err("ENDED1", o1) == "EXPIRED")
    _promo(s, fx, code="SOON1", kind="percent_off", percent_bps=1000, starts_at=now + timedelta(days=1))
    check("window not open yet → EXPIRED", _err("SOON1", o1) == "EXPIRED")

    _promo(s, fx, code="MEMONLY", kind="percent_off", percent_bps=1000, applies_to="membership")
    check("membership-scoped code on a COURT order → NOT_ELIGIBLE_SCOPE",
          _err("MEMONLY", o1) == "NOT_ELIGIBLE_SCOPE")

    _promo(s, fx, code="MIN500", kind="percent_off", percent_bps=1000, min_spend_minor=50000)
    check("R150 order under a R500 floor → MIN_SPEND", _err("MIN500", o1) == "MIN_SPEND")

    # Per-customer cap (default 1): the SAME customer cannot redeem a shared code twice.
    _promo(s, fx, code="ONCE", kind="percent_off", percent_bps=1000)
    first = PROMO.apply_to_order(s, club_id=fx.club_id, code="ONCE", order_id=o1, user_id=fx.member)
    check("first redemption of a shared code succeeds", first.get("ok") is True, str(first))
    o2 = _court(10)
    check("same customer, second order → ALREADY_USED", _err("ONCE", o2) == "ALREADY_USED")

    # Global cap: one redemption total, whoever gets there first.
    _promo(s, fx, code="ONLYONE", kind="percent_off", percent_bps=1000, max_redemptions=1)
    claimed = PROMO.apply_to_order(s, club_id=fx.club_id, code="ONLYONE", order_id=o2, user_id=fx.member)
    check("the single global redemption is claimed", claimed.get("ok") is True, str(claimed))
    o3 = _court(11, uid=other)
    check("a DIFFERENT customer is then refused → LIMIT_REACHED",
          _err("ONLYONE", o3, uid=other) == "LIMIT_REACHED")

    # Stacking: an order already carrying an admin discount refuses a non-stackable code.
    o4 = _court(12)
    ST.discount_order(s, club_id=fx.club_id, order_id=o4, discount_minor=1000, reason="admin goodwill")
    _promo(s, fx, code="NOSTACK", kind="percent_off", percent_bps=1000)
    check("non-stackable code on an already-discounted order → NOT_STACKABLE",
          _err("NOSTACK", o4) == "NOT_STACKABLE")
    _promo(s, fx, code="STACKOK", kind="percent_off", percent_bps=1000, stackable=True)
    stacked = PROMO.apply_to_order(s, club_id=fx.club_id, code="STACKOK", order_id=o4, user_id=fx.member)
    check("an explicitly STACKABLE code is allowed on top", stacked.get("ok") is True, str(stacked))

    # first_time_only, scoped to courts: a prior PAID court order disqualifies.
    _promo(s, fx, code="FIRSTONLY", kind="percent_off", percent_bps=1000, applies_to="court",
           first_time_only=True)
    o5 = _court(13)
    O.record_desk_payment(s, club_id=fx.club_id, order_id=o5, amount_minor=15000,
                          provider="cash", provider_payment_id="RCPT-PROMO", user_id=fx.member)
    check("the paid order settled", _order(s, o5)["status"] == "paid")
    o6 = _court(14)
    check("a returning customer fails first_time_only → NOT_FIRST_TIME",
          _err("FIRSTONLY", o6) == "NOT_FIRST_TIME")

    # A settled debt can no longer take a code (checked before eligibility — nothing to discount).
    _promo(s, fx, code="LATE", kind="percent_off", percent_bps=1000)
    check("a PAID order refuses any code → NOT_OPEN", _err("LATE", o5) == "NOT_OPEN")


def sc_promo_unique_codes(s, fx):
    """Unique per-recipient codes (the Klaviyo campaign path): each is single-use and governed by its
    OWN cap, not the shared per-customer cap — plus revocation and recipient binding."""
    print("\n# Promo unique codes: single-use, own cap (not the shared one), revocable, recipient-bound")
    other = _mk_user(s, "promo_uc_other@bill.test", "UCOther")
    s.execute(text("INSERT INTO iam.membership (club_id, user_id, role, member_status) "
                   "VALUES (:c,:u,'member','active')"), {"c": fx.club_id, "u": other})

    def _court(hour, uid=None):
        r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=(uid or fx.member),
                             role="member", booking_type="court", resource_id=fx.courts[0],
                             starts_at=iso(at(fx, hour)), ends_at=iso(at(fx, hour + 1)),
                             settlement_mode="at_court")
        return r["booking"]["order_id"]

    # NOTE: no shared `code` — this promo is reachable ONLY through its minted codes.
    pid = _promo(s, fx, name="Win-back 10%", kind="percent_off", percent_bps=1000)
    gen = PROMO.generate_codes(s, club_id=fx.club_id, promo_id=pid, count=3, prefix="WB")
    codes = gen.get("codes") or []
    check("minted 3 distinct codes", gen.get("ok") and len(codes) == 3 and len(set(codes)) == 3, str(gen))
    check("codes are prefixed and avoid ambiguous 0/O/1/I",
          all(c.startswith("WB-") for c in codes)
          and not any(ch in c.split("-", 1)[1] for c in codes for ch in "01OI"), str(codes))

    o1 = _court(9)
    r1 = PROMO.apply_to_order(s, club_id=fx.club_id, code=codes[0], order_id=o1, user_id=fx.member)
    check("a minted code redeems (R15 off R150)",
          r1.get("ok") and r1["discount_minor"] == 1500, str(r1))
    used = s.execute(text("SELECT used_count FROM billing.promotion_code WHERE code = :c"),
                     {"c": codes[0]}).scalar()
    check("used_count incremented once", used == 1, f"got {used}")

    o2 = _court(10)
    r2 = PROMO.apply_to_order(s, club_id=fx.club_id, code=codes[0], order_id=o2, user_id=fx.member)
    check("re-using a spent code → CODE_USED", r2.get("error") == "CODE_USED", str(r2))
    # A unique code carries its OWN single-use cap, so the shared per_customer_cap must NOT block a
    # second code from the same batch for the same member.
    r3 = PROMO.apply_to_order(s, club_id=fx.club_id, code=codes[1], order_id=o2, user_id=fx.member)
    check("a SECOND minted code still works for the same member (own cap, not the shared one)",
          r3.get("ok") is True, str(r3))

    PROMO.revoke_code(s, club_id=fx.club_id, code=codes[2])
    o3 = _court(11)
    r4 = PROMO.apply_to_order(s, club_id=fx.club_id, code=codes[2], order_id=o3, user_id=fx.member)
    check("a revoked code → CODE_REVOKED", r4.get("error") == "CODE_REVOKED", str(r4))

    # Bound to a named recipient (how a Klaviyo send addresses one member).
    bound = (PROMO.generate_codes(s, club_id=fx.club_id, promo_id=pid, count=1, prefix="WB")
             .get("codes") or [None])[0]
    s.execute(text("UPDATE billing.promotion_code SET user_id = :u WHERE club_id = :c AND code = :code"),
              {"u": str(fx.member), "c": fx.club_id, "code": bound})
    o4 = _court(12, uid=other)
    r5 = PROMO.apply_to_order(s, club_id=fx.club_id, code=bound, order_id=o4, user_id=other)
    check("someone else's bound code → CODE_NOT_YOURS", r5.get("error") == "CODE_NOT_YOURS", str(r5))
    o5 = _court(13)
    r6 = PROMO.apply_to_order(s, club_id=fx.club_id, code=bound, order_id=o5, user_id=fx.member)
    check("the named recipient can redeem their own bound code", r6.get("ok") is True, str(r6))


def sc_promo_bonus_grants(s, fx):
    """Phase 2 — a BONUS is not a discount: the price is untouched and the free months/sessions are
    granted exactly ONCE, on whichever path applies (online = at activation, offline = at redemption).
    The replay assertions are the point: the docs claim 'never double-granted'."""
    print("\n# Promo bonuses: membership 3+1 and pack 'buy 10 get 12' — granted once, replay-safe")

    def _member(email, name):
        u = _mk_user(s, email, name)
        s.execute(text("INSERT INTO iam.membership (club_id, user_id, role, member_status) "
                       "VALUES (:c,:u,'member','active')"), {"c": fx.club_id, "u": u})
        return u

    # --- bonus_period, OFFLINE: the desk buy activates the sub, so the bonus extends it right away.
    _promo(s, fx, code="PLUS1", name="3 months + 1 free", kind="bonus_period", bonus_qty=2,
           applies_to="membership")
    u1 = _member("promo_mem_off@bill.test", "MemOff")
    off = MB.create_membership_order(s, club_id=fx.club_id, user_id=u1,
                                     price_id=fx.membership_price, settlement_mode="at_court")
    oid1 = off["order_id"]
    check("offline membership is active for its 1-month term before the promo",
          _period_months_out(s, oid1, 1) is True)
    res1 = PROMO.apply_to_order(s, club_id=fx.club_id, code="PLUS1", order_id=oid1, user_id=u1)
    check("bonus reports MONTHS, not rands",
          res1.get("ok") and res1.get("is_bonus") is True and res1.get("bonus_qty") == 2
          and res1.get("bonus_unit") == "month", str(res1))
    check("a BONUS never changes the price (order still R220, R0 discounted)",
          _order(s, oid1)["amount_minor"] == 22000 and res1["discount_minor"] == 0,
          str(_order(s, oid1)["amount_minor"]))
    check("offline: the 2 free months land immediately (1 + 2 = 3)",
          _period_months_out(s, oid1, 3) is True)
    red = _redemptions(s, oid1)
    check("a zero-rand redemption is still ledgered (caps + reporting)",
          len(red) == 1 and red[0]["discount_minor"] == 0, str(red))

    # --- bonus_period, ONLINE: the sub is pending at checkout, so the bonus must land at activation.
    u2 = _member("promo_mem_onl@bill.test", "MemOnl")
    onl = MB.create_membership_order(s, club_id=fx.club_id, user_id=u2,
                                     price_id=fx.membership_price, settlement_mode="online")
    oid2 = onl["order_id"]
    res2 = PROMO.apply_to_order(s, club_id=fx.club_id, code="PLUS1", order_id=oid2, user_id=u2)
    check("the code applies to an awaiting-payment membership order", res2.get("ok") is True, str(res2))
    check("online: NOTHING granted before payment",
          not PR.has_active_membership(s, club_id=fx.club_id, user_id=u2))
    apply_payment_event(NormalizedPaymentEvent(
        provider="yoco", kind="charge_succeeded", order_ref=oid2, provider_payment_id="p_promo_mem",
        amount_minor=22000, currency="ZAR", status="succeeded", direction="charge",
        club_id=str(fx.club_id), user_id=str(u2), raw={"t": 41}), session=s)
    MB.activate_membership_for_order(s, order_id=oid2)
    check("online: activation grants term + bonus in ONE shot (1 + 2 = 3 months)",
          _period_months_out(s, oid2, 3) is True)
    replay = MB.activate_membership_for_order(s, order_id=oid2)
    check("a replayed activation is a no-op (already_active)",
          replay.get("status") == "already_active", str(replay))
    check("REPLAY GUARD: the bonus was not granted twice (still 3 months, not 5)",
          _period_months_out(s, oid2, 3) is True)

    # --- bonus_units, OFFLINE: the wallet is granted at purchase, so the bonus tops it up now.
    _promo(s, fx, code="TEN12", name="Buy 10 get 12", kind="bonus_units", bonus_qty=2,
           applies_to="pack")
    plan = BN.create_plan(s, club_id=fx.club_id, service_kind="lesson", sessions_count=10,
                          price_minor=300000, duration_minutes=60, coach_user_id=fx.coach_uid,
                          label="10 lessons")
    ord_off = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member,
                                     bundle_plan_id=plan["id"], settlement_mode="at_court")
    oid3 = ord_off["order_id"]
    w0 = _wallet_of(s, oid3)
    check("offline pack is usable immediately at 600 min (10 x 60)",
          w0 and w0["status"] == "active" and w0["minutes_total"] == 600, str(dict(w0) if w0 else None))
    res3 = PROMO.apply_to_order(s, club_id=fx.club_id, code="TEN12", order_id=oid3, user_id=fx.member)
    check("bonus reports SESSIONS, not rands",
          res3.get("ok") and res3.get("is_bonus") is True and res3.get("bonus_qty") == 2
          and res3.get("bonus_unit") == "session", str(res3))
    w1 = _wallet_of(s, oid3)
    check("offline: 2 free sessions added to the live wallet (600 → 720 min)",
          w1["minutes_total"] == 720 and w1["minutes_remaining"] == 720, str(dict(w1)))
    check("a BONUS never changes the pack price (still R3000)",
          _order(s, oid3)["amount_minor"] == 300000 and res3["discount_minor"] == 0)

    # --- bonus_units, ONLINE: the wallet is pending at checkout, so the bonus lands at the grant.
    u3 = _member("promo_pack_onl@bill.test", "PackOnl")
    ord_onl = BN.create_bundle_order(s, club_id=fx.club_id, user_id=u3,
                                     bundle_plan_id=plan["id"], settlement_mode="online")
    oid4 = ord_onl["order_id"]
    res4 = PROMO.apply_to_order(s, club_id=fx.club_id, code="TEN12", order_id=oid4, user_id=u3)
    check("the code applies to an awaiting-payment pack order", res4.get("ok") is True, str(res4))
    wp = _wallet_of(s, oid4)
    check("online: the wallet is still pending, nothing granted",
          wp and wp["status"] == "pending", str(dict(wp) if wp else None))
    apply_payment_event(NormalizedPaymentEvent(
        provider="yoco", kind="charge_succeeded", order_ref=oid4, provider_payment_id="p_promo_pack",
        amount_minor=300000, currency="ZAR", status="succeeded", direction="charge",
        club_id=str(fx.club_id), user_id=str(u3), raw={"t": 42}), session=s)
    g1 = BN.activate_wallet_for_order(s, order_id=oid4)
    check("online: the grant is plan + bonus (10 + 2 = 12 sessions)",
          g1.get("tokens_total") == 12, str(g1))
    w2 = _wallet_of(s, oid4)
    check("online: wallet holds 720 min (12 x 60)", w2["minutes_total"] == 720, str(dict(w2)))
    g2 = BN.activate_wallet_for_order(s, order_id=oid4)
    check("a replayed grant is a no-op (already_active)", g2.get("status") == "already_active", str(g2))
    w3 = _wallet_of(s, oid4)
    check("REPLAY GUARD: the bonus was not re-added (still 720 min, not 840)",
          w3["minutes_total"] == 720 and w3["minutes_remaining"] == 720, str(dict(w3)))


def sc_refund_finds_the_checkout_that_holds_the_money(s, fx):
    """POST /checkout mints a FRESH Yoco checkout every time it is called — there is no reuse guard —
    so a member who taps Pay, abandons, comes back and pays leaves TWO `ch_` ids on one order, and
    only the second carries money.

    Both the refund path and the missed-webhook sweep picked `ORDER BY created_at ASC LIMIT 1`: the
    OLDEST, i.e. the abandoned one. Refunding a checkout Yoco never collected against fails — and
    Yoco reports it as INSUFFICIENT FUNDS, which reads exactly like the club's own Yoco balance being
    empty, so it looks like a banking problem rather than a wrong id. The same ordering also made
    recovery give up on any order with a retry: reconcile asked about the abandoned checkout, was
    correctly told it was never paid, and left real money unrecovered."""
    print("\n# Refund/recovery must target the checkout that HOLDS THE MONEY (not the first attempt)")
    from yoco_billing import client as yoco_client
    from yoco_billing import reconcile as RC
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 15)), ends_at=iso(at(fx, 16)), settlement_mode="online")
    oid = r["booking"]["order_id"]
    # Two attempts: the member abandoned the first, came back MINUTES LATER and paid on the second.
    # created_at is set explicitly — now() is the TRANSACTION timestamp, so rows written together in
    # one transaction are indistinguishable by time, which real attempts (separate requests) never are.
    for cid, mins in (("ch_abandoned_first", 30), ("ch_paid_second", 5)):
        s.execute(text("INSERT INTO billing.payment_attempt (club_id, order_id, provider, intent_id, "
                       "status, created_at) "
                       "VALUES (:c,:o,'yoco',:i,'created', now() - make_interval(mins => :m))"),
                  {"c": fx.club_id, "o": oid, "i": cid, "m": mins})
    probed = []
    _orig = yoco_client.get_checkout

    def _stub(checkout_id, **_kw):
        probed.append(checkout_id)
        if checkout_id == "ch_paid_second":
            return {"status": "completed", "paymentId": "p_real_money", "amount": 40000,
                    "currency": "ZAR", "metadata": {"club_id": str(fx.club_id)}}
        # The abandoned one: created, never collected against.
        return {"status": "created", "paymentId": None, "amount": 40000, "currency": "ZAR"}

    yoco_client.get_checkout = _stub
    try:
        picked = RC.paid_checkout_id_for_order(s, str(oid))
        check("picks the checkout Yoco says was PAID, not the first attempt",
              picked == "ch_paid_second", f"picked={picked}")
        check("…and it asked Yoco newest-first (so the common case costs one call)",
              probed and probed[0] == "ch_paid_second", str(probed))
        # Recovery must now work on exactly this order — it used to give up.
        res = RC.reconcile_order(s, order_id=str(oid))
        check("missed-webhook recovery now succeeds on a retried checkout",
              res.get("changed") and _order(s, oid)["status"] == "paid", str(res))
    finally:
        yoco_client.get_checkout = _orig

    # A single-attempt order must NOT cost an API call at all (the overwhelmingly common case).
    r2 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                          starts_at=iso(at(fx, 16)), ends_at=iso(at(fx, 17)), settlement_mode="online")
    oid2 = r2["booking"]["order_id"]
    s.execute(text("INSERT INTO billing.payment_attempt (club_id, order_id, provider, intent_id, "
                   "status) VALUES (:c,:o,'yoco','ch_only_one','created')"),
              {"c": fx.club_id, "o": oid2})
    calls = []
    yoco_client.get_checkout = lambda checkout_id, **_kw: calls.append(checkout_id) or {}
    try:
        only = RC.paid_checkout_id_for_order(s, str(oid2))
    finally:
        yoco_client.get_checkout = _orig
    check("a single-checkout order resolves with NO Yoco call", only == "ch_only_one" and not calls,
          f"only={only} calls={calls}")

    # Yoco unreachable + several attempts → fall back to the NEWEST, never the oldest.
    yoco_client.get_checkout = lambda checkout_id, **_kw: (_ for _ in ()).throw(RuntimeError("yoco down"))
    try:
        fallback = RC.paid_checkout_id_for_order(s, str(oid))
    finally:
        yoco_client.get_checkout = _orig
    check("unverifiable → falls back to the NEWEST attempt (the old code took the oldest)",
          fallback == "ch_paid_second", f"fallback={fallback}")


def sc_refund_refuses_an_order_never_paid_by_card(s, fx):
    """A `payment_attempt` row is written the moment a member taps "Pay online" — BEFORE any money
    moves — so it proves an INTENT, not a payment. An order whose member started an online checkout,
    abandoned it and then settled at the desk still carries that `ch_` id while the money arrived
    somewhere else.

    execute_order_refund only ever looked for that intent, so it cheerfully asked Yoco to refund a
    checkout Yoco had never collected against — and Yoco answers INSUFFICIENT FUNDS, about the
    CHECKOUT's balance, not the merchant's. With takings sitting in the Yoco account that reads as a
    banking problem, so it gets chased in the wrong place entirely, while the real answer is that
    this sale was never a card sale."""
    print("\n# A refund must REFUSE an order that was never paid by card (the 'insufficient funds' trap)")
    from yoco_billing import execute_order_refund, RefundError
    # Register the gateway UP FRONT: without it every path short-circuits on availability and the
    # checks below pass or fail for the wrong reason entirely.
    from yoco_billing import adapter as _adapter_early  # noqa: F401
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 9)), ends_at=iso(at(fx, 10)), settlement_mode="online")
    oid = r["booking"]["order_id"]
    # The member opened a Yoco checkout — the intent row exists…
    s.execute(text("INSERT INTO billing.payment_attempt (club_id, order_id, provider, intent_id, "
                   "status) VALUES (:c,:o,'yoco','ch_abandoned_intent','created')"),
              {"c": fx.club_id, "o": oid})
    # …then abandoned it and paid CASH at the desk instead.
    amt = s.execute(text('SELECT amount_minor FROM billing."order" WHERE id=:o'), {"o": oid}).scalar()
    O.record_desk_payment(s, club_id=fx.club_id, order_id=oid, amount_minor=amt, provider="cash")
    check("the order is paid (by cash)", _order(s, oid)["status"] == "paid", str(_order(s, oid)))

    err = None
    try:
        execute_order_refund(s, order_id=str(oid))
    except RefundError as e:
        err = e
    check("a Yoco refund on it is REFUSED, not sent to the gateway",
          err is not None and err.code == "not_paid_by_card", str(err and err.code))
    check("…and the message names how it WAS paid, so it can be actioned",
          err is not None and "cash" in (err.message or ""), str(err and err.message))

    # AMBIGUOUS ≠ REFUSED. An order with NO recorded payments at all is not evidence the money isn't
    # at Yoco — the charge may sit on a 'Pay all' wrapper, or a webhook may never have been recorded.
    # Refusing there would block a legitimate refund on a gap in OUR records, so it must reach the
    # gateway and let Yoco answer. (This also pins the 0>=0 trap: an empty charge total must not read
    # as "already refunded in full".)
    r3 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                          starts_at=iso(at(fx, 14)), ends_at=iso(at(fx, 15)), settlement_mode="online")
    oid3 = r3["booking"]["order_id"]
    s.execute(text('UPDATE billing."order" SET status=\'paid\' WHERE id=:o'), {"o": oid3})
    s.execute(text("INSERT INTO billing.payment_attempt (club_id, order_id, provider, intent_id, "
                   "status) VALUES (:c,:o,'yoco','ch_no_payment_rows','created')"),
              {"c": fx.club_id, "o": oid3})
    from yoco_billing import client as _ycl
    _keep = _ycl.refund_checkout
    got = []
    _ycl.refund_checkout = lambda **kw: got.append(kw.get("checkout_id")) or {}
    try:
        try:
            execute_order_refund(s, order_id=str(oid3))
        except RefundError:
            pass                       # post-gateway bookkeeping may object; the CALL is the assertion
    finally:
        _ycl.refund_checkout = _keep
    check("an order with NO recorded payments still REACHES Yoco (ambiguous ≠ refused)",
          got == ["ch_no_payment_rows"], str(got))

    # An order with a real Yoco charge is of course still refundable — the guard is about evidence of
    # payment, not about blocking refunds. (Stub the gateway; we're asserting the guard, not the HTTP.)
    r2 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                          starts_at=iso(at(fx, 10)), ends_at=iso(at(fx, 11)), settlement_mode="online")
    oid2 = r2["booking"]["order_id"]
    s.execute(text("INSERT INTO billing.payment_attempt (club_id, order_id, provider, intent_id, "
                   "status) VALUES (:c,:o,'yoco','ch_real','created')"), {"c": fx.club_id, "o": oid2})
    s.execute(text("INSERT INTO billing.payment (club_id, order_id, provider, provider_payment_id, "
                   "amount_minor, currency_code, direction, status) "
                   "VALUES (:c,:o,'yoco','p_real',:a,'ZAR','charge','succeeded')"),
              {"c": fx.club_id, "o": oid2,
               "a": s.execute(text('SELECT amount_minor FROM billing."order" WHERE id=:o'),
                              {"o": oid2}).scalar()})
    # Registering the adapter (import side-effect) so the POSITIVE half actually runs — without it
    # get_gateway returns None, the refund short-circuits on availability and this check silently
    # skips, which would leave the guard unproven in the direction that matters most.
    from yoco_billing import adapter as _adapter  # noqa: F401  (registers the "yoco" gateway)
    from billing import gateway as GW
    gw = GW.get_gateway("yoco")
    check("the yoco gateway is registered for this check", gw is not None)
    reached = []
    if gw is not None:
        _orig = gw.refund
        gw.refund = lambda payment, amount_minor=None: (
            reached.append(payment.get("checkout_id")) or type("R", (), {"provider_refund_id": "rf_1",
                                                                        "amount_minor": 0})())
        try:
            try:
                execute_order_refund(s, order_id=str(oid2))
            except RefundError:
                pass          # the post-gateway bookkeeping may still object; the gateway CALL is the assertion
        finally:
            gw.refund = _orig
        check("a genuinely card-paid order DOES reach the gateway", reached == ["ch_real"], str(reached))


def sc_refund_retry_is_not_poisoned_by_the_idempotency_key(s, fx):
    """A FAILED refund must stay retryable, and a SUCCEEDED one must not be repeatable.

    The adapter keyed refunds `refund:{checkout}:{int(amount_minor or 0)}`. A full refund passes
    amount_minor=None, so that collapsed to `...:0` — ONE FIXED KEY per checkout, for all time. Yoco
    honours Idempotency-Key by replaying the response first stored against it, so once any attempt
    had failed every retry replayed that failure forever, while the Yoco dashboard refunded the same
    payment without complaint. It presented as an unchanging "insufficient funds" against an account
    with plenty in it.

    The key's real job is collapsing an accidental double-submit; protecting the money is OUR job and
    belongs in our ledger."""
    print("\n# A failed refund stays retryable; a completed one can't be repeated")
    from yoco_billing import execute_order_refund, RefundError
    from yoco_billing import adapter as _adapter  # noqa: F401  (registers the gateway)
    from billing import gateway as GW

    def _paid_online_order(hour):
        r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                             booking_type="lesson", resource_id=fx.coach_res,
                             coach_user_id=fx.coach_uid, starts_at=iso(at(fx, hour)),
                             ends_at=iso(at(fx, hour + 1)), settlement_mode="online")
        oid = r["booking"]["order_id"]
        amt = s.execute(text('SELECT amount_minor FROM billing."order" WHERE id=:o'),
                        {"o": oid}).scalar()
        s.execute(text("INSERT INTO billing.payment_attempt (club_id, order_id, provider, intent_id, "
                       "status) VALUES (:c,:o,'yoco',:i,'created')"),
                  {"c": fx.club_id, "o": oid, "i": f"ch_key_{hour}"})
        s.execute(text("INSERT INTO billing.payment (club_id, order_id, provider, provider_payment_id, "
                       "amount_minor, currency_code, direction, status) "
                       "VALUES (:c,:o,'yoco',:p,:a,'ZAR','charge','succeeded')"),
                  {"c": fx.club_id, "o": oid, "p": f"p_key_{hour}", "a": amt})
        return oid, int(amt)

    gw = GW.get_gateway("yoco")
    check("gateway registered", gw is not None)
    if gw is None:
        return

    # (1) TWO attempts on the same checkout must not reuse the same idempotency key.
    oid, amt = _paid_online_order(9)
    keys = []
    _orig_client_refund = None
    from yoco_billing import client as ycl
    _orig_client_refund = ycl.refund_checkout

    def _capture(checkout_id, amount_minor=None, idempotency_key=None, **_kw):
        keys.append(idempotency_key)
        raise ycl.YocoError(400, "insufficient funds")     # the failure that used to get cached

    ycl.refund_checkout = _capture
    try:
        for _ in range(2):
            try:
                execute_order_refund(s, order_id=str(oid))
            except RefundError:
                pass
    finally:
        ycl.refund_checkout = _orig_client_refund
    check("a failed refund was actually attempted twice", len(keys) == 2, str(keys))
    # The key is deliberately STABLE within a minute (that is the accidental-double-submit guard) and
    # CHANGES across minutes (that is what makes a deliberate retry possible). Asserting "the two keys
    # differ" would therefore be wrong — two attempts a millisecond apart SHOULD share one. Assert the
    # shape instead: it must carry a time component and must never be the old fixed `...:0`.
    import re as _re
    shape = _re.compile(r"^refund:ch_[^:]+:full:\d{12}$")
    check("…the key carries a time component (so a later retry is a NEW key)",
          all(shape.match(str(k) or "") for k in keys), str(keys))
    check("…and a full refund is no longer encoded as ':0' (the old fixed key)",
          all(not str(k).endswith(":0") for k in keys), str(keys))
    # Prove the across-minute behaviour directly rather than hoping the clock ticks mid-test.
    from yoco_billing.adapter import YocoGateway as _YG
    import datetime as _dt
    _real = _dt.datetime
    minute_keys = []
    ycl.refund_checkout = lambda **kw: minute_keys.append(kw.get("idempotency_key")) or {}
    try:
        for offset in (0, 60):
            class _Clock(_real):
                @classmethod
                def now(cls, tz=None):
                    return _real.now(tz) + _dt.timedelta(seconds=offset)
            import yoco_billing.adapter as _ad
            _ad.datetime = _Clock
            try:
                _YG().refund(payment={"checkout_id": "ch_key_9"}, amount_minor=None)
            finally:
                _ad.datetime = _real
    finally:
        ycl.refund_checkout = _orig_client_refund
    check("a minute later the SAME refund gets a DIFFERENT key (retry unblocked)",
          len(minute_keys) == 2 and minute_keys[0] != minute_keys[1], str(minute_keys))

    # (2) Once the money HAS gone back, a further refund is refused by OUR ledger, not the gateway.
    oid2, amt2 = _paid_online_order(11)
    s.execute(text("INSERT INTO billing.payment (club_id, order_id, provider, provider_payment_id, "
                   "amount_minor, currency_code, direction, status) "
                   "VALUES (:c,:o,'yoco','rf_done',:a,'ZAR','refund','succeeded')"),
              {"c": fx.club_id, "o": oid2, "a": amt2})
    reached = []
    ycl.refund_checkout = lambda **kw: reached.append(kw) or {}
    err = None
    try:
        execute_order_refund(s, order_id=str(oid2))
    except RefundError as e:
        err = e
    finally:
        ycl.refund_checkout = _orig_client_refund
    check("an already-refunded order is REFUSED", err is not None and err.code == "already_refunded",
          str(err and err.code))
    check("…without ever calling the gateway", reached == [], str(reached))

    # (3) A partial refund larger than what's left is refused too.
    oid3, amt3 = _paid_online_order(13)
    s.execute(text("INSERT INTO billing.payment (club_id, order_id, provider, provider_payment_id, "
                   "amount_minor, currency_code, direction, status) "
                   "VALUES (:c,:o,'yoco','rf_part',:a,'ZAR','refund','succeeded')"),
              {"c": fx.club_id, "o": oid3, "a": amt3 - 5000})
    err3 = None
    ycl.refund_checkout = lambda **kw: reached.append(kw) or {}
    try:
        execute_order_refund(s, order_id=str(oid3), amount_minor=9000)   # only R50 remains
    except RefundError as e:
        err3 = e
    finally:
        ycl.refund_checkout = _orig_client_refund
    check("refunding more than remains is refused", err3 is not None
          and err3.code == "refund_exceeds_payment", str(err3 and err3.code))


def sc_partial_refund_reaches_yoco_as_a_partial(s, fx):
    """A PART refund must actually be partial all the way down, and a FULL one must still send no
    amount.

    Yoco, the client, the route and approve_refund_request all supported a partial the whole way —
    but neither UI path ever sent an amount, so it was unreachable in practice. The rule the money
    depends on: an explicit figure EQUAL to the total is the form Yoco has refused before, so full
    must stay amount-less and only a genuine partial carries a number."""
    print("\n# A partial refund is partial end-to-end; a full one still sends NO amount")
    from yoco_billing import execute_order_refund, RefundError
    from yoco_billing import adapter as _ad  # noqa: F401  (registers the gateway)
    from yoco_billing import client as ycl
    from billing import refunds as RFD

    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 8)), ends_at=iso(at(fx, 9)), settlement_mode="online")
    oid = r["booking"]["order_id"]
    total = int(s.execute(text('SELECT amount_minor FROM billing."order" WHERE id=:o'),
                          {"o": oid}).scalar())
    s.execute(text('UPDATE billing."order" SET status=\'paid\' WHERE id=:o'), {"o": oid})
    s.execute(text("INSERT INTO billing.payment_attempt (club_id, order_id, provider, intent_id, "
                   "status) VALUES (:c,:o,'yoco','ch_partial','created')"), {"c": fx.club_id, "o": oid})
    s.execute(text("INSERT INTO billing.payment (club_id, order_id, provider, provider_payment_id, "
                   "amount_minor, currency_code, direction, status) "
                   "VALUES (:c,:o,'yoco','p_partial',:a,'ZAR','charge','succeeded')"),
              {"c": fx.club_id, "o": oid, "a": total})

    sent = []
    _keep = ycl.refund_checkout
    ycl.refund_checkout = lambda **kw: sent.append(kw.get("amount_minor")) or {"id": "rf_x"}
    half = total // 2
    try:
        try:
            execute_order_refund(s, order_id=str(oid), amount_minor=half)
        except RefundError:
            pass
        check("a PARTIAL carries the explicit amount to Yoco", sent == [half], str(sent))
        # …and a FULL refund still sends nothing, which is the form Yoco accepts reliably.
        sent.clear()
        r2 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                              booking_type="lesson", resource_id=fx.coach_res,
                              coach_user_id=fx.coach_uid, starts_at=iso(at(fx, 12)),
                              ends_at=iso(at(fx, 13)), settlement_mode="online")
        oid2 = r2["booking"]["order_id"]
        s.execute(text('UPDATE billing."order" SET status=\'paid\' WHERE id=:o'), {"o": oid2})
        s.execute(text("INSERT INTO billing.payment_attempt (club_id, order_id, provider, intent_id, "
                       "status) VALUES (:c,:o,'yoco','ch_full','created')"), {"c": fx.club_id, "o": oid2})
        s.execute(text("INSERT INTO billing.payment (club_id, order_id, provider, provider_payment_id, "
                       "amount_minor, currency_code, direction, status) "
                       "VALUES (:c,:o,'yoco','p_full',:a,'ZAR','charge','succeeded')"),
                  {"c": fx.club_id, "o": oid2, "a": total})
        try:
            execute_order_refund(s, order_id=str(oid2))
        except RefundError:
            pass
        check("a FULL refund sends NO amount (never an explicit total)", sent == [None], str(sent))
    finally:
        ycl.refund_checkout = _keep

    # The APPROVE path resolves the same way: a request for the full amount becomes amount-less.
    rq, err = RFD.create_refund_request(s, club_id=fx.club_id, user_id=fx.member, order_id=str(oid2),
                                        amount_minor=None, reason="all of it")
    check("a full-amount request was created", err is None and rq is not None, str(err))
    if rq:
        check("…clamped to the order total (so approve resolves it to a full refund)",
              int(rq["amount_minor"]) == total, str(rq["amount_minor"]))


def sc_signup_trial_is_a_tier_level_flag(s, fx):
    """The signup trial is a property of a TIER, and a tier is several PRICES (one per term).

    Exclusivity used to clear every other PRICE, so saving a 3-term tier — which the editor does by
    PATCHing each term in turn — had each save clear the siblings the previous ones had just set.
    Only the LAST term kept the flag. The trial still worked (grant_signup_trial finds any flagged
    row), but the editor reads the FIRST term, so re-opening showed "Signup trial" OFF: the owner
    ticks it, saves, and it looks unset again, forever.

    Both halves matter — siblings must be KEPT, and another tier must still be able to take over."""
    print("\n# The signup trial is a TIER-level flag (all its terms keep it; another tier steals it)")
    from admin import repositories as AR
    from billing.membership import grant_signup_trial

    def _terms(tier):
        return [r for r in s.execute(
            text("SELECT p.id, p.term_months, p.is_trial, p.membership_tier FROM billing.price p "
                 "JOIN billing.product pr ON pr.id = p.product_id "
                 "WHERE pr.club_id = :c AND pr.kind = 'membership' AND p.membership_tier = :t "
                 "ORDER BY p.term_months"), {"c": fx.club_id, "t": tier}).mappings().all()]

    adult = [AR.create_membership_plan(s, club_id=fx.club_id, tier="Adult", term_months=mo,
                                       amount_minor=amt, label=None, is_trial=False)["price_id"]
             for mo, amt in ((1, 18000), (3, 50000), (12, 180000))]
    # The editor saves a tier by PATCHing EVERY term — that is what used to undo itself.
    for pid in adult:
        AR.patch_membership_plan(s, club_id=fx.club_id, price_id=pid, set_trial=True,
                                 is_trial=True, trial_days=7)
    rows = _terms("Adult")
    check("every term of the trial tier keeps the flag",
          len(rows) == 3 and all(r["is_trial"] for r in rows),
          str([(r["term_months"], r["is_trial"]) for r in rows]))
    check("…so the editor (which reads the FIRST term) shows the toggle ON",
          rows[0]["is_trial"] is True)

    # A brand-new member gets THAT tier's trial, at ITS configured length.
    newu = _mk_user(s, f"tiertrial+{str(fx.club_id)[:8]}@scratch.test", "New")
    g = grant_signup_trial(s, club_id=fx.club_id, user_id=newu, days=99)
    sub = s.execute(text("SELECT price_id, (current_period_end - CURRENT_DATE) AS d "
                         "FROM billing.membership_subscription WHERE club_id=:c AND user_id=:u"),
                    {"c": fx.club_id, "u": newu}).mappings().first()
    check("the trial LINKS the configured tier", g.get("granted") and sub["price_id"] is not None)
    check("…for the tier's 7 days, not the caller's 99", int(sub["d"]) == 7, str(sub["d"]))

    # Flagging ANOTHER tier must still take it over completely — exclusivity is the whole point.
    student = AR.create_membership_plan(s, club_id=fx.club_id, tier="Student", term_months=1,
                                        amount_minor=9000, label=None, is_trial=True,
                                        trial_days=14)["price_id"]
    check("the new tier is the trial",
          s.execute(text("SELECT is_trial FROM billing.price WHERE id=:p"), {"p": student}).scalar() is True)
    check("…and EVERY term of the old tier lost it (only one trial tier)",
          not any(r["is_trial"] for r in _terms("Adult")),
          str([(r["term_months"], r["is_trial"]) for r in _terms("Adult")]))


def sc_plan_reports_the_cap_the_server_will_enforce(s, fx):
    """SHOWN MUST EQUAL CHARGED. The booking UI hides over-cap durations using
    `/api/me/plan.max_covered_minutes`, and the server decides whether to charge using
    `entitlement.active_caps` — which resolves a NULL tier cap to the CLUB DEFAULT.

    membership_status returned the tier's RAW column, so a club-level 90-minute cap was invisible to
    the UI: it kept offering a 2-hour court, told the member "Covered by your membership", and the
    server then correctly charged them for it. The owner sees a cap that "isn't working"; the member
    sees a surprise bill. The two must report the same number."""
    print("\n# The plan reports the cap the SERVER will actually enforce (club default included)")
    from billing.membership import membership_status, membership_product_id
    from diary import entitlement as E
    # Club default 90; the member's tier sets NO cap of its own (the normal case).
    s.execute(text("UPDATE club.policy SET default_max_covered_minutes = 90, "
                   "default_max_covered_per_day = 1 WHERE club_id = :c"), {"c": fx.club_id})
    mp = membership_product_id(s, club_id=fx.club_id, create_if_missing=True)
    pr = s.execute(text("INSERT INTO billing.price (club_id, product_id, audience, amount_minor, "
                        "currency_code, unit, term_months, membership_tier, active) "
                        "VALUES (:c,:p,'member',18000,'ZAR','per_month',1,'Adult',true) RETURNING id"),
                   {"c": fx.club_id, "p": mp}).scalar()
    s.execute(text("INSERT INTO billing.membership_subscription (club_id, user_id, price_id, status, "
                   "provider, current_period_end) "
                   "VALUES (:c,:u,:pr,'active','manual',CURRENT_DATE + 30)"),
              {"c": fx.club_id, "u": fx.member, "pr": pr})
    raw = s.execute(text("SELECT max_covered_minutes FROM billing.price WHERE id = :p"),
                    {"p": pr}).scalar()
    check("the tier itself sets no cap (so the club default must apply)", raw is None, str(raw))
    plan = membership_status(s, club_id=fx.club_id, user_id=fx.member)
    enforced = E.active_caps(s, club_id=fx.club_id, user_id=fx.member)["max_covered_minutes"]
    check("the server will enforce 90", enforced == 90, str(enforced))
    check("…and the PLAN reports 90 too (not the tier's NULL)",
          plan["max_covered_minutes"] == 90, str(plan["max_covered_minutes"]))
    check("shown == charged — the UI and the engine agree",
          plan["max_covered_minutes"] == enforced,
          f"plan={plan['max_covered_minutes']} engine={enforced}")
    # A tier that DOES set its own cap still overrides the club default.
    s.execute(text("UPDATE billing.price SET max_covered_minutes = 120 WHERE id = :p"), {"p": pr})
    plan2 = membership_status(s, club_id=fx.club_id, user_id=fx.member)
    check("a tier's OWN cap still wins over the club default",
          plan2["max_covered_minutes"] == 120, str(plan2["max_covered_minutes"]))
    check("…and the engine agrees with it",
          E.active_caps(s, club_id=fx.club_id, user_id=fx.member)["max_covered_minutes"] == 120)


def sc_ledger_direction_follows_who_holds_the_cash(s, fx):
    """THE ledger invariant: which way a collection moves the club↔coach balance depends entirely on
    who ended up holding the money — and it used to ignore that completely.

    billing.coach_ledger is signed: + = the club owes the coach, − = the coach owes the club (the rent
    entry is deliberately negative). A `commission_earning` of +coach_net is correct ONLY when the club
    took the gross and is holding it. But `mark_arrears_collected` — off-platform by definition, the
    coach chased the EFT into their own account — posted the SAME +coach_net. The coach already had
    the full gross, so the club was owed its commission and the ledger said the opposite: wrong by the
    whole gross, every time, and it surfaced as "Coach payouts due" telling the owner to pay a coach
    who was in fact holding the club's money.

    Same lesson, same price, same commission — only the collector differs, and the balances must be
    mirror images."""
    print("\n# Ledger direction follows WHO HOLDS THE CASH (club collected vs coach collected)")
    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, "
                   "active) VALUES (:c,'club',20,true) ON CONFLICT DO NOTHING"),
              {"c": fx.club_id})

    def _fresh_lesson(hour):
        r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                             booking_type="lesson", resource_id=fx.coach_res,
                             coach_user_id=fx.coach_uid, starts_at=iso(at(fx, hour)),
                             ends_at=iso(at(fx, hour + 1)), settlement_mode="at_court")
        return r["booking"]["order_id"], _line_of(s, r["booking"]["order_id"])

    # ---- (A) the CLUB collects it — the club holds the gross, so it owes the coach.
    # EFT, not cash: the club can only actually RECEIVE Yoco and EFT. Cash recorded against a
    # coaching order is money the COACH took from the client (the club has no facility for
    # collecting on his behalf), so it is the (B) case, not this one — see
    # sc_only_yoco_and_eft_reach_the_club.
    base = CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    oid_a, ol_a = _fresh_lesson(9)
    gross = s.execute(text('SELECT amount_minor FROM billing."order" WHERE id=:o'),
                      {"o": oid_a}).scalar()
    O.record_desk_payment(s, club_id=fx.club_id, order_id=oid_a, amount_minor=gross,
                          provider="eft", provider_payment_id="EFT-LEDGER-A")
    club_delta = CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) - base
    check("club collected (EFT) → the club OWES the coach their net (+80% of R400)",
          club_delta == 32000, f"delta={club_delta}")

    # ---- (B) the COACH collects it off-platform — the coach holds the gross, so they owe the cut.
    base_b = CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    oid_b, ol_b = _fresh_lesson(13)
    _seed_owed_arrears(s, fx, ol_b, gross=gross)
    aid = s.execute(text("SELECT id FROM billing.coach_arrears WHERE order_line_id=:ol"),
                    {"ol": ol_b}).scalar()
    res = CM.mark_arrears_collected(s, club_id=fx.club_id, arrears_id=aid)
    coach_delta = CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) - base_b
    check("coach collected → the COACH OWES the club its commission (−20% of R400)",
          coach_delta == -8000, f"delta={coach_delta} res={res}")
    check("…the two directions are NOT the same entry", club_delta != coach_delta)
    check("…and the coach-collected entry is typed 'commission_due'",
          s.execute(text("SELECT entry_type FROM billing.coach_ledger WHERE club_id=:c "
                         "AND coach_user_id=:u ORDER BY id DESC LIMIT 1"),
                    {"c": fx.club_id, "u": fx.coach_uid}).scalar() == "commission_due")

    # The SPLIT is identical either way — the sale was divided the same, whoever held the cash. Only
    # the running balance differs, so commission REPORTING (the Money P&L) is untouched by this.
    splits = s.execute(text("SELECT COUNT(*) FROM billing.commission_split WHERE club_id=:c "
                            "AND order_line_id IN (:a,:b) AND party_type='owner'"),
                       {"c": fx.club_id, "a": ol_a, "b": ol_b}).scalar()
    check("both collections still record the SAME owner split (reporting unchanged)", splits == 2,
          str(splits))
    owner_cuts = s.execute(text("SELECT DISTINCT amount_minor FROM billing.commission_split "
                                "WHERE club_id=:c AND order_line_id IN (:a,:b) AND party_type='owner'"),
                           {"c": fx.club_id, "a": ol_a, "b": ol_b}).scalars().all()
    check("…for the same amount (R80 each)", owner_cuts == [8000], str(owner_cuts))

    # Replay guard: marking it collected again must not move the balance a second time.
    bal_now = CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
    CM.mark_arrears_collected(s, club_id=fx.club_id, arrears_id=aid)
    check("a replayed 'mark collected' does NOT double the debt",
          CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) == bal_now,
          "balance moved twice")


def sc_the_coach_statement_email_is_the_coachs_own_month(s, fx):
    """A COACH IS NEVER COPIED ON A CLIENT'S INVOICE - THEY GET THEIR OWN MONTH.

    The ask was "copy the coach on the monthly invoices so they can see who is billed and at what
    amount". A month-end invoice is ONE consolidated document per CLIENT covering court hire,
    membership, packs and lessons from SEVERAL coaches, so there is no single "the coach" to copy
    and whoever was copied would read another coach's rates and that client's whole financial
    position. This pins the shape that replaced it, and the three properties that make it safe:

      1. the block a coach receives is built from THEIR coach_user_id only, so another coach's
         client cannot appear on it however the month is swept;
      2. a coach with nothing in the month is NOT emailed - a monthly "you earned R0.00" is not a
         statement, it is a reason to stop opening them;
      3. it is idempotent per (club, coach, period), because the sweep is RESUMABLE and comes back
         for a second pass - the run that finally completes the club must not re-send to everyone
         the earlier passes already reached.

    The money is not re-derived here: the block delegates wholly to `coach_statement`, so the email
    and the coach's Money screen cannot drift apart. What is asserted is the ISOLATION and the
    sending rules, which is where a leak or a duplicate would actually come from."""
    print("\n# The coach statement email: their own month, once, and only if there is one")
    from billing.commission import month_end_coach_statements
    from marketing_crm.email import coach_statement_detail as CSD

    ym = datetime.now(timezone.utc).strftime("%Y-%m")
    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, "
                   "effective_from, active) VALUES (:c,'club',20,:ef,true)"),
              {"c": fx.club_id, "ef": datetime.now(timezone.utc) - timedelta(days=1)})

    # One paid lesson for THIS coach, so there is a month to report.
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res,
                         coach_user_id=fx.coach_uid, starts_at=iso(at(fx, 9)),
                         ends_at=iso(at(fx, 10)), settlement_mode="at_court")
    oid = r["booking"]["order_id"]
    O.record_desk_payment(s, club_id=fx.club_id, order_id=oid,
                          amount_minor=int(s.execute(text('SELECT amount_minor FROM billing."order" '
                                                          'WHERE id=:o'), {"o": oid}).scalar()),
                          provider="eft", provider_payment_id="EFT-COACH-1", user_id=fx.member)

    doc = CSD.load(s, fx.club_id, {"coach_user_id": str(fx.coach_uid), "month": ym})
    check("the coach has a month to report", CSD.has_content(doc), str(doc))
    check("it names the coach's own client", any(c["client_name"] for c in doc["clients"]), str(doc))
    # ISOLATION: every client row on this block must be a client THIS coach actually coached.
    own = {str(x) for x in s.execute(
        text("SELECT DISTINCT COALESCE(b.booked_by_user_id, o2.user_id) "
             "FROM billing.commission_split cs "
             "LEFT JOIN diary.booking b ON b.id = cs.booking_id "
             "LEFT JOIN billing.order_line ol ON ol.id = cs.order_line_id "
             'LEFT JOIN billing."order" o2 ON o2.id = ol.order_id '
             "WHERE cs.club_id=:c AND cs.coach_user_id=:u AND cs.party_type='coach'"),
        {"c": fx.club_id, "u": str(fx.coach_uid)}).scalars().all() if x}
    on_block = {c["client_user_id"] for c in doc["clients"] if c["client_user_id"]}
    check("no client appears who this coach did not coach", on_block <= own,
          "block=%s own=%s" % (on_block, own))

    # A coach with NOTHING gets no email at all.
    empty = CSD.load(s, fx.club_id, {"coach_user_id": str(fx.member), "month": ym})
    check("a coach with no month is not emailed", not CSD.has_content(empty), str(empty))

    # IDEMPOTENCY: the resumable sweep runs this again, and it must send nobody twice.
    first = month_end_coach_statements(s, club_id=fx.club_id, period=ym)
    check("the first pass sends the coach their statement", first >= 1, str(first))
    again = month_end_coach_statements(s, club_id=fx.club_id, period=ym)
    check("a second pass sends nothing - the sweep is resumable", again == 0, str(again))

    # The coach notice must NOT collide with the same person's CLIENT notice for the month.
    rows = s.execute(text("SELECT period_label FROM billing.month_end_notice "
                          "WHERE club_id=:c AND user_id=:u"),
                     {"c": fx.club_id, "u": str(fx.coach_uid)}).scalars().all()
    check("the coach notice is namespaced, so a client notice cannot suppress it",
          any(str(x).endswith("#coach") for x in rows), str(rows))


def sc_coach_settlement_statement(s, fx):
    """THE COACH'S STATEMENT MATH, and that it reconciles to the ledger.

        total collected (club-held + coach-held) x commission = owed to the club
        - what the club already holds
        = NET   (+ club pays the coach / - the coach pays the club)

    Two things are pinned here. First the ARITHMETIC, in both directions: a month where the CLUB
    collected leaves the club owing the coach; a month where the COACH collected leaves the coach
    owing the club its commission - and the sign has to flip on its own, with no separate branch.

    Second, and the reason this deserves a scenario: the net derived from `commission_split` must
    EQUAL what `coach_ledger` accumulated. They are two views of one event written by one function,
    so a disagreement means something posted one without the other - exactly the class of bug that
    had the ledger reading backwards for every off-platform collection. The statement carries
    `reconciles` so a drift appears ON THE DOCUMENT rather than being averaged into a number nobody
    can check."""
    print("\n# Coach settlement statement: the math, both directions, and it ties to the ledger")
    from billing.commission import coach_settlement, coach_sessions_by_day

    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, "
                   "effective_from, active) VALUES (:c,'club',20,:ef,true)"),
              {"c": fx.club_id, "ef": datetime.now(timezone.utc) - timedelta(days=1)})

    def lesson(hour, amount, *, mode="at_court"):
        r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                             booking_type="lesson", resource_id=fx.coach_res,
                             coach_user_id=fx.coach_uid, starts_at=iso(at(fx, hour)),
                             ends_at=iso(at(fx, hour + 1)), settlement_mode=mode)
        oid = r["booking"]["order_id"]
        # The fixture prices lessons at one rate; re-state the line so each leg is a distinct figure.
        s.execute(text("UPDATE billing.order_line SET amount_minor=:a WHERE order_id=:o"),
                  {"a": amount, "o": oid})
        s.execute(text('UPDATE billing."order" SET amount_minor=:a WHERE id=:o'),
                  {"a": amount, "o": oid})
        return oid

    def settle():
        return coach_settlement(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)["settlement"]

    # ---- (1) CLUB-COLLECTED: desk/online payment. Club holds R400, its cut R80 -> owes R320. ----
    o1 = lesson(9, 40000)
    O.record_desk_payment(s, club_id=fx.club_id, order_id=o1, amount_minor=40000, provider="eft",
                          provider_payment_id="EFT-1", user_id=fx.member)
    st = settle()
    check("club-held collection is R400", st["club_held_minor"] == 40000, str(st))
    check("nothing is with the coach yet", st["coach_held_minor"] == 0, str(st))
    check("commission owed to the club is R80 (20%)", st["commission_minor"] == 8000, str(st))
    check("NET = +R320 - the club is holding the coach's share",
          st["net_minor"] == 32000, str(st["net_minor"]))
    check("...and it ties to the coach ledger exactly", st["reconciles"] is True,
          f"splits={st['net_minor']} ledger={st['ledger_commission_minor']}")

    # ---- (2) COACH-COLLECTED off-platform: he takes R500 courtside; club is owed its R100. ----
    o2 = lesson(11, 50000)
    ol2 = _line_of(s, o2)
    _seed_owed_arrears(s, fx, ol2, gross=50000)
    aid2 = s.execute(text("SELECT id FROM billing.coach_arrears WHERE order_line_id=:ol"),
                     {"ol": ol2}).scalar()
    CM.mark_arrears_collected(s, club_id=fx.club_id, arrears_id=aid2)
    st2 = settle()
    check("the coach is now holding R500", st2["coach_held_minor"] == 50000, str(st2))
    check("total collected is R900 across both", st2["total_collected_minor"] == 90000, str(st2))
    check("commission on ALL of it is R180", st2["commission_minor"] == 18000, str(st2))
    check("NET = R400 - R180 = +R220 (club still owes the coach, but less)",
          st2["net_minor"] == 22000, str(st2["net_minor"]))
    check("...still tying to the ledger", st2["reconciles"] is True,
          f"splits={st2['net_minor']} ledger={st2['ledger_commission_minor']}")

    # ---- (3) THE SIGN FLIPS on its own once the coach holds enough ----
    o3 = lesson(13, 200000)
    ol3 = _line_of(s, o3)
    _seed_owed_arrears(s, fx, ol3, gross=200000)
    aid3 = s.execute(text("SELECT id FROM billing.coach_arrears WHERE order_line_id=:ol"),
                     {"ol": ol3}).scalar()
    CM.mark_arrears_collected(s, club_id=fx.club_id, arrears_id=aid3)
    st3 = settle()
    check("the coach now holds R2500", st3["coach_held_minor"] == 250000, str(st3))
    check("total collected is R2900", st3["total_collected_minor"] == 290000, str(st3))
    check("NET goes NEGATIVE - the COACH now owes the club", st3["net_minor"] < 0,
          str(st3["net_minor"]))
    check("...by exactly R400 - 20% of R2900 = -R180", st3["net_minor"] == 40000 - 58000,
          str(st3["net_minor"]))
    check("...and the ledger agrees on the way down too", st3["reconciles"] is True,
          f"splits={st3['net_minor']} ledger={st3['ledger_commission_minor']}")
    check("the ledger BALANCE is that same figure",
          CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) == st3["net_minor"],
          str(CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)))

    # ---- (4) THE WORK LOG: sessions by client, by day, each saying where its money is ----
    # The work log is bounded on the SESSION's own date and the fixture books 3 days out, so ask for
    # the FIXTURE's month — `now()` would return nothing for the last 3 days of every month and read
    # as a regression. (Same trap as sc_activity_summary; see CLAUDE.md.)
    ym = fx.target.strftime("%Y-%m")
    log = coach_sessions_by_day(s, club_id=fx.club_id, coach_user_id=fx.coach_uid, month=ym)
    tot = log["totals"]
    check("all three sessions are on the work log", tot["sessions"] >= 3, str(tot))
    custody = {r["custody"] for c in log["clients"] for r in c["rows"]}
    check("the log distinguishes club-held from coach-held money",
          "to_club" in custody and "with_coach" in custody, str(custody))
    check("every row carries the DAY it was taught",
          all(r["date"] for c in log["clients"] for r in c["rows"]), "a row has no date")
    check("...and its client", all(c["client_name"] for c in log["clients"]))

    # ---- (5) An UNPAID lesson is OUTSTANDING - with neither party yet ----
    lesson(15, 30000)
    log2 = coach_sessions_by_day(s, club_id=fx.club_id, coach_user_id=fx.coach_uid, month=ym)
    check("the unpaid lesson shows as OUTSTANDING (never silently 'earned')",
          log2["totals"]["outstanding_minor"] == 30000, str(log2["totals"]))
    st5 = settle()
    check("...and it does NOT move the settlement - commission is on funds RECEIVED",
          st5["net_minor"] == st3["net_minor"], str(st5["net_minor"]))


def sc_only_yoco_and_eft_reach_the_club(s, fx):
    """THE CLUB CAN ONLY RECEIVE TWO WAYS: a Yoco charge, or an EFT into its account.

    Anything else recorded against a COACHING order is cash the coach took from the client himself -
    the club has no facility for collecting on a coach's behalf (owner rule, 2026-07-29). This is not
    a labelling question: it decides the DIRECTION of the coach_ledger entry, so getting it wrong is
    wrong by the whole gross, exactly as the off-platform inversion was.

    `record_split_for_order` used to hard-code `cash_held_by='club'` for EVERY payment path, so a
    lesson settled in cash at the court booked the coach's net as owed TO him - when he was standing
    there holding the money. Four collections, same lesson price, same commission; only the provider
    differs, and the ledger has to move the opposite way for two of them."""
    print("\n# Only Yoco and EFT reach the club - everything else is money the COACH holds")
    from billing.commission import cash_custody_for

    check("yoco is club-held", cash_custody_for("yoco") == "club")
    check("eft is club-held", cash_custody_for("eft") == "club")
    check("cash is COACH-held", cash_custody_for("cash") == "coach")
    check("card at the desk is COACH-held", cash_custody_for("card_at_desk") == "coach")
    check("no provider at all is COACH-held (an arrears collection writes no payment row)",
          cash_custody_for(None) == "coach")

    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, "
                   "effective_from, active) VALUES (:c,'club',20,:ef,true)"),
              {"c": fx.club_id, "ef": datetime.now(timezone.utc) - timedelta(days=1)})

    def lesson_paid(hour, provider):
        r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                             booking_type="lesson", resource_id=fx.coach_res,
                             coach_user_id=fx.coach_uid, starts_at=iso(at(fx, hour)),
                             ends_at=iso(at(fx, hour + 1)), settlement_mode="at_court")
        oid = r["booking"]["order_id"]
        gross = s.execute(text('SELECT amount_minor FROM billing."order" WHERE id=:o'),
                          {"o": oid}).scalar()
        before = CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)
        if provider == "yoco":
            # Yoco is NOT a manual provider — record_desk_payment coerces anything outside
            # MANUAL_PROVIDERS to 'cash', which is correct (you cannot take a Yoco payment at the
            # desk; it arrives by webhook). So drive the real gateway path for this leg.
            apply_payment_event(NormalizedPaymentEvent(
                provider="yoco", kind="charge_succeeded", order_ref=str(oid),
                provider_payment_id=f"p_custody_{hour}", amount_minor=gross, currency="ZAR",
                status="succeeded", direction="charge", club_id=str(fx.club_id),
                user_id=str(fx.member)), session=s)
        else:
            O.record_desk_payment(s, club_id=fx.club_id, order_id=oid, amount_minor=gross,
                                  provider=provider, provider_payment_id=f"RCPT-{provider}-{hour}",
                                  user_id=fx.member)
        return CM.coach_balance(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) - before, gross

    # R400 lesson, 20% commission -> coach net R320, club cut R80.
    d_eft, gross = lesson_paid(9, "eft")
    check("EFT -> the club holds it, so it OWES the coach +R320", d_eft == 32000, f"delta={d_eft}")
    d_yoco, _ = lesson_paid(11, "yoco")
    check("Yoco -> same direction, +R320", d_yoco == 32000, f"delta={d_yoco}")
    d_cash, _ = lesson_paid(13, "cash")
    check("CASH -> the COACH holds it, so he owes the club its cut: -R80",
          d_cash == -8000, f"delta={d_cash}")
    d_card, _ = lesson_paid(15, "card_at_desk")
    check("card at the court -> also the coach's: -R80", d_card == -8000, f"delta={d_card}")
    check("...and the two directions are genuinely opposite, not the same entry twice",
          d_eft > 0 > d_cash and abs(d_eft) != abs(d_cash))

    # The STATEMENT must tell the same story as the ledger, or the document lies about the money.
    from billing.commission import coach_settlement
    st = coach_settlement(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)["settlement"]
    check("the statement counts the Yoco + EFT lessons as paid to the club",
          st["club_held_minor"] == gross * 2, str(st["club_held_minor"]))
    check("...and the cash + card ones as collected by the coach",
          st["coach_held_minor"] == gross * 2, str(st["coach_held_minor"]))
    check("...with commission charged on ALL FOUR, however they were collected",
          st["commission_minor"] == int(gross * 4 * 0.20), str(st["commission_minor"]))
    check("...and the statement still ties to the ledger", st["reconciles"] is True,
          f"splits={st['net_minor']} ledger={st['ledger_commission_minor']}")


def sc_settlement_says_what_the_money_was(s, fx):
    """"Paid to the club R17,000" against R6,000 of remembered lessons reads as a threefold error.

    It is not one. A lesson/class PACK is deliberately hung on the coach's own lesson price so its
    commission attributes to him (`create_bundle_order`), which means `basis='lesson_commission'` and
    the FULL pack price lands in the collected figure at the moment of SALE — not spread across the
    sessions later drawn from it. Class SEATS are in there too. Both are correct; both are invisible
    if the statement only prints a total, and a money document that cannot be reconciled against what
    the reader remembers will simply be disbelieved.

    So the settlement carries a BY-KIND breakdown, and `basis` alone cannot produce it: a pack and a
    lesson write the same basis. A pack is identified the way `_earnings_cte` identifies one — the
    order granted a `token_wallet`."""
    print("\n# The settlement says WHAT the collected money was (lesson vs class vs pack)")
    from billing.commission import coach_settlement

    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, "
                   "effective_from, active) VALUES (:c,'club',20,:ef,true)"),
              {"c": fx.club_id, "ef": datetime.now(timezone.utc) - timedelta(days=1)})

    # ---- a plain lesson, paid by EFT ----
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res,
                         coach_user_id=fx.coach_uid, starts_at=iso(at(fx, 9)),
                         ends_at=iso(at(fx, 10)), settlement_mode="at_court")
    oid = r["booking"]["order_id"]
    lesson_gross = s.execute(text('SELECT amount_minor FROM billing."order" WHERE id=:o'),
                             {"o": oid}).scalar()
    O.record_desk_payment(s, club_id=fx.club_id, order_id=oid, amount_minor=lesson_gross,
                          provider="eft", provider_payment_id="EFT-KIND-1", user_id=fx.member)

    # ---- a 10-session PACK on the same coach's lesson service, paid by EFT ----
    prod = s.execute(text("SELECT product_id FROM billing.price WHERE id = ("
                          " SELECT price_id FROM billing.order_line WHERE order_id=:o LIMIT 1)"),
                     {"o": oid}).scalar()
    plan = s.execute(
        text("INSERT INTO billing.bundle_plan (club_id, service_kind, label, sessions_count, "
             "duration_minutes, price_minor, currency_code, coach_user_id, product_id, "
             "status, active) VALUES (:c,'lesson','10 lessons',10,60,:amt,'ZAR',:u,:p,'active',true) "
             "RETURNING id"),
        {"c": fx.club_id, "amt": 300000, "u": fx.coach_uid, "p": prod}).scalar()
    pack = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member,
                                  bundle_plan_id=str(plan), settlement_mode="at_court")
    pack_oid = pack.get("order_id") or (pack.get("order") or {}).get("id")
    check("the pack order was raised", pack_oid is not None, str(pack))
    O.record_desk_payment(s, club_id=fx.club_id, order_id=pack_oid, amount_minor=300000,
                          provider="eft", provider_payment_id="EFT-KIND-2", user_id=fx.member)

    st = coach_settlement(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)["settlement"]
    bk = st.get("by_kind") or {}
    check("the collected total is the lesson PLUS the whole pack",
          st["club_held_minor"] == lesson_gross + 300000, str(st["club_held_minor"]))
    check("the breakdown separates the pack from the lesson",
          set(bk.keys()) == {"lesson", "pack"}, str(list(bk.keys())))
    check("...the lesson line is just the lesson",
          bk.get("lesson", {}).get("club_minor") == lesson_gross, str(bk.get("lesson")))
    check("...and the pack line is the FULL pack price (sale-based, not per session)",
          bk.get("pack", {}).get("club_minor") == 300000, str(bk.get("pack")))
    check("the breakdown adds back up to the collected total",
          sum(v["club_minor"] + v["coach_minor"] for v in bk.values())
          == st["total_collected_minor"], f"{bk} vs {st['total_collected_minor']}")
    check("...and the statement still ties to the ledger", st["reconciles"] is True,
          f"splits={st['net_minor']} ledger={st['ledger_commission_minor']}")


def sc_statement_survives_a_refund(s, fx):
    """A REFUND in the month must not make the statement cry wolf, and must not break its own maths.

    Found by reading a real coach's live statement: it showed a red "commission entries don't match
    the settlement" banner, and its "what that was" breakdown added up to R180 MORE than the total it
    sat under. The MONEY was right both times; two readers were wrong.

      (a) A refund clawback IS a commission reversal, but it has to be written to `coach_ledger` as an
          `adjustment` \u2014 `commission_earning` carries a UNIQUE index on ref_id and the clawback
          references the same split. The reconciliation counted it as a manual adjustment, so it fell
          out of the commission side and `reconciles` failed by EXACTLY the clawback, every time a
          coach had a refund. A false alarm on a money document is worse than no alarm: it teaches
          the reader to ignore the one that matters. `ref_type='split'` distinguishes it.
      (b) `by_kind` filtered clawbacks out entirely, so the breakdown showed the pre-refund gross
          while the headline showed the post-refund total, and the two silently disagreed."""
    print("\n# A refund in the month: the banner stays quiet and the breakdown still adds up")
    from billing.commission import coach_settlement

    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, "
                   "effective_from, active) VALUES (:c,'club',30,:ef,true)"),
              {"c": fx.club_id, "ef": datetime.now(timezone.utc) - timedelta(days=1)})

    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res,
                         coach_user_id=fx.coach_uid, starts_at=iso(at(fx, 9)),
                         ends_at=iso(at(fx, 10)), settlement_mode="online")
    oid = r["booking"]["order_id"]
    gross = s.execute(text('SELECT amount_minor FROM billing."order" WHERE id=:o'),
                      {"o": oid}).scalar()
    apply_payment_event(NormalizedPaymentEvent(
        provider="yoco", kind="charge_succeeded", order_ref=str(oid),
        provider_payment_id="p_refund_stmt", amount_minor=gross, currency="ZAR",
        status="succeeded", direction="charge", club_id=str(fx.club_id),
        user_id=str(fx.member)), session=s)

    before = coach_settlement(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)["settlement"]
    check("collected, and the statement ties", before["reconciles"] is True, str(before))
    check("...the breakdown equals the total",
          sum(v["club_minor"] + v["coach_minor"] for v in (before["by_kind"] or {}).values())
          == before["total_collected_minor"], str(before["by_kind"]))

    # A PARTIAL refund of a quarter of it — the clawback reverses a quarter of the commission.
    part = gross // 4
    apply_payment_event(NormalizedPaymentEvent(
        provider="yoco", kind="refunded", order_ref=str(oid),
        provider_payment_id="p_refund_stmt_r1", amount_minor=part, currency="ZAR",
        status="succeeded", direction="refund", club_id=str(fx.club_id),
        user_id=str(fx.member)), session=s)

    after = coach_settlement(s, club_id=fx.club_id, coach_user_id=fx.coach_uid)["settlement"]
    check("the refund came off what the club is holding",
          after["club_held_minor"] == gross - part, str(after["club_held_minor"]))
    check("...and off the commission proportionally",
          after["commission_minor"] < before["commission_minor"], str(after["commission_minor"]))
    check("THE BANNER STAYS QUIET \u2014 a refund is not a discrepancy",
          after["reconciles"] is True,
          f"splits={after['net_minor']} ledger={after['ledger_commission_minor']}")
    check("...and the breakdown STILL equals the total (it nets the refund out)",
          sum(v["club_minor"] + v["coach_minor"] for v in (after["by_kind"] or {}).values())
          == after["total_collected_minor"], str(after["by_kind"]))
    check("...without counting the reversal as another session",
          (after["by_kind"] or {}).get("lesson", {}).get("n")
          == (before["by_kind"] or {}).get("lesson", {}).get("n"), str(after["by_kind"]))


def sc_club_earnings_agrees_with_the_coach_statement(s, fx):
    """CLUB EARNINGS AND THE COACH STATEMENT MUST TELL THE SAME STORY ABOUT THE SAME MONEY.

    Found on production: Club earnings showed one coach R20,200 "in" under a headline reading
    "Collected so far - banked". R15,950 of it was never banked - he had marked those lessons
    collected himself, so the cash was in his pocket and what the club actually had was R4,250. The
    coach statement had it right; Club earnings had no concept of custody at all and called every
    settled order "collected".

    The owner's rule: only Yoco and EFT (less reversals) is money the club has received. Anything
    else is still owed - by the client if nobody collected it, by the COACH if he did.

    Both pages now read the ONE rule (`cash_custody_for` / the same provider test), so:
      * banked + coach-held == the old "collected" total, so nothing double-counts and the Money
        band and Home still reconcile;
      * the split matches what the coach's own statement reports for the same coach and month."""
    print("\n# Club earnings and the coach statement agree on WHERE the money is")
    from admin.repositories import revenue_club_overview, revenue_coach_pnl
    from billing.commission import coach_settlement

    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, "
                   "effective_from, active) VALUES (:c,'club',30,:ef,true)"),
              {"c": fx.club_id, "ef": datetime.now(timezone.utc) - timedelta(days=1)})

    def lesson(hour):
        r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                             booking_type="lesson", resource_id=fx.coach_res,
                             coach_user_id=fx.coach_uid, starts_at=iso(at(fx, hour)),
                             ends_at=iso(at(fx, hour + 1)), settlement_mode="at_court")
        return r["booking"]["order_id"]

    # (1) the club banks one by EFT ...
    o_bank = lesson(9)
    gross = s.execute(text('SELECT amount_minor FROM billing."order" WHERE id=:o'),
                      {"o": o_bank}).scalar()
    O.record_desk_payment(s, club_id=fx.club_id, order_id=o_bank, amount_minor=gross,
                          provider="eft", provider_payment_id="EFT-RECON", user_id=fx.member)
    # (2) ... the COACH collects another himself (off-platform) ...
    o_coach = lesson(11)
    ol = _line_of(s, o_coach)
    _seed_owed_arrears(s, fx, ol, gross=gross)
    aid = s.execute(text("SELECT id FROM billing.coach_arrears WHERE order_line_id=:ol"),
                    {"ol": ol}).scalar()
    CM.mark_arrears_collected(s, club_id=fx.club_id, arrears_id=aid)
    # (3) ... one he took as CASH at the court (a payment row EXISTS, but not a bank one - this is
    #         the leg that actually tests the PROVIDER rule; the arrears path above writes no payment
    #         row at all, so it would classify as coach-held even if the rule were wrong) ...
    o_cash = lesson(15)
    O.record_desk_payment(s, club_id=fx.club_id, order_id=o_cash, amount_minor=gross,
                          provider="cash", provider_payment_id="CASH-RECON", user_id=fx.member)
    # (4) ... and one nobody has collected.
    lesson(13)

    ym = s.execute(text("SELECT to_char(now(),'YYYY-MM')")).scalar()
    pnl = revenue_coach_pnl(s, club_id=fx.club_id, coach_user_id=fx.coach_uid, month=ym)

    check("all THREE settled lessons still count as RECEIVED (nothing vanished)",
          pnl["received_minor"] == gross * 3, str(pnl["received_minor"]))
    check("...but only the EFT one is IN THE BANK",
          pnl["banked_minor"] == gross, str(pnl["banked_minor"]))
    check("...and the coach is holding the other TWO (his arrears collection AND the cash)",
          pnl["coach_held_minor"] == gross * 2, str(pnl["coach_held_minor"]))
    check("banked + held == received (so the Money band + Home still reconcile)",
          pnl["banked_minor"] + pnl["coach_held_minor"] == pnl["received_minor"],
          f"{pnl['banked_minor']}+{pnl['coach_held_minor']} vs {pnl['received_minor']}")
    check("the uncollected one is still OWED by the client",
          pnl["owed_minor"] == gross, str(pnl["owed_minor"]))

    # THE RECONCILIATION: the coach's own statement must report the same custody split.
    st = coach_settlement(s, club_id=fx.club_id, coach_user_id=fx.coach_uid, month=ym)["settlement"]
    check("the coach STATEMENT agrees on what reached the club",
          st["club_held_minor"] == pnl["banked_minor"],
          f"statement={st['club_held_minor']} earnings={pnl['banked_minor']}")
    check("...and on what the coach is holding",
          st["coach_held_minor"] == pnl["coach_held_minor"],
          f"statement={st['coach_held_minor']} earnings={pnl['coach_held_minor']}")

    # And the club roll-up carries it too, so the landing page can't contradict the drill.
    ov = revenue_club_overview(s, club_id=fx.club_id, month=ym)["club"]
    check("the club roll-up reports coach-held money",
          ov["coach_held_minor"] == gross * 2, str(ov["coach_held_minor"]))
    check("...and banked + held still equals everything settled",
          ov["banked_minor"] + ov["coach_held_minor"] == ov["settled_total_minor"],
          f"{ov['banked_minor']}+{ov['coach_held_minor']} vs {ov['settled_total_minor']}")


def sc_an_invoice_covers_its_own_month(s, fx):
    """A month-end invoice bills the month it is FOR, and a later lesson can never change it.

    month_end_targets and open_order_ids filtered on status='open' with NO date bound, so the sweep
    billed "everything owed at the instant it ran". Two consequences, both reported by the owner:
    a lesson played AFTER the sweep was missing from the document while the client's live balance
    already counted it (the invoice "not balancing"), and an unpaid June debt rode onto the July
    invoice — so no month was ever closed and "what is still outstanding for July" had no answer.

    The month is the one the SERVICE WAS DELIVERED in, matching activity_summary. Earlier debt is
    NOT re-billed; it shows as brought-forward."""
    print("\n# An invoice covers its own month — a later lesson can't change a closed one")
    import datetime as _dt
    from billing import invoicing as INV2
    tz_now = s.execute(text("SELECT now() AT TIME ZONE 'Africa/Johannesburg'")).scalar()
    this_m = tz_now.strftime("%Y-%m")
    prev = (tz_now.replace(day=1) - _dt.timedelta(days=1))
    prev_m = prev.strftime("%Y-%m")

    def owed(desc, when, amount=20000):
        """An owed charge DELIVERED on `when` (service_date — the ad-hoc catch-up path)."""
        oid = s.execute(text('INSERT INTO billing."order" (club_id,user_id,amount_minor,'
                             "currency_code,settlement_mode,status,service_date) "
                             "VALUES (:c,:u,:a,'ZAR','monthly_account','open',CAST(:d AS date)) "
                             "RETURNING id"),
                        {"c": fx.club_id, "u": fx.member, "a": amount, "d": when}).scalar_one()
        s.execute(text("INSERT INTO billing.order_line (order_id,club_id,description,qty,"
                       "amount_minor) VALUES (:o,:c,:d,1,:a)"),
                  {"o": str(oid), "c": fx.club_id, "d": desc, "a": amount})
        return str(oid)

    last_month = owed("Lesson (last month)", prev.strftime("%Y-%m-15"), 40000)
    # Last month was closed by its OWN month-end invoice (the real sequence) — so it is billed there
    # and only CARRIED here. (An earlier charge on NO invoice is a late addition: see the end.)
    INV2.issue_statement_invoice(s, club_id=fx.club_id, user_id=fx.member,
                                 period_label=prev_m, scope_to_period=True)
    early = owed("Lesson (1st)", tz_now.strftime("%Y-%m-01"), 30000)

    ids = INV2.open_order_ids(s, club_id=fx.club_id, user_id=fx.member, period_label=this_m)
    check("period scope excludes last month's debt", early in ids and last_month not in ids)
    check("...and unscoped still returns everything (intra-month action unchanged)",
          set(INV2.open_order_ids(s, club_id=fx.club_id, user_id=fx.member)) >= {early, last_month})

    res = INV2.issue_statement_invoice(s, club_id=fx.club_id, user_id=fx.member,
                                       period_label=this_m, scope_to_period=True)
    check("invoice issued for the period", res.get("ok"), str(res))
    check("its total is THIS month only", res["total_minor"] == 30000, str(res.get("total_minor")))
    check("last month shows as brought forward, not re-billed",
          res.get("brought_forward_minor") == 40000, str(res.get("brought_forward_minor")))
    lines = s.execute(text("SELECT count(*) FROM billing.invoice_line WHERE invoice_id=:i"),
                      {"i": res["invoice_id"]}).scalar()
    check("one line per order, none for the brought-forward", lines == 1, f"{lines} lines")

    # THE ORIGINAL BUG: a lesson played after the sweep must not alter the issued document.
    late = owed("Lesson (after the sweep)", tz_now.strftime("%Y-%m-28"), 25000)
    frozen = s.execute(text("SELECT total_minor FROM billing.invoice WHERE id=:i"),
                       {"i": res["invoice_id"]}).scalar()
    check("a later lesson does NOT change the issued invoice", frozen == 30000, str(frozen))
    check("...and it is still owed on the live statement",
          late in INV2.open_order_ids(s, club_id=fx.club_id, user_id=fx.member))

    # A R0 covered/free order is not a debt and must never reach an invoice as a R0 line.
    zero = owed("Membership-covered court", tz_now.strftime("%Y-%m-05"), 0)
    check("a R0 order is not billable",
          zero not in INV2.open_order_ids(s, club_id=fx.club_id, user_id=fx.member))

    # The sweep's own worklist must agree with the scoping.
    tg = {str(t["user_id"]): t for t in CM.month_end_targets(s, club_id=fx.club_id, period=prev_m)}
    check("month_end_targets(prev) sees ONLY last month's debt",
          str(fx.member) in tg and tg[str(fx.member)]["owed"] == 40000,
          str(tg.get(str(fx.member))))

    # LATE ADDITION (2026-12-11): a charge for last month raised AFTER last month was invoiced (a
    # lesson logged after the fact) was on no invoice, ever — this month's skipped it as "not this
    # month". It now joins the next month-end invoice as a line, and is not also carried forward.
    forgot = owed("Lesson logged late", prev.strftime("%Y-%m-20"), 15000)
    check("a late-added charge for an invoiced month is billed on the next month-end invoice",
          forgot in INV2.open_order_ids(s, club_id=fx.club_id, user_id=fx.member, period_label=this_m))
    check("...and is NOT also counted as brought forward",
          INV2.brought_forward_minor(s, club_id=fx.club_id, user_id=fx.member,
                                     period_label=this_m) == 40000)


def sc_a_month_swept_early_can_still_be_closed(s, fx):
    """A period already swept can be RE-SWEPT to bill what arrived afterwards.

    July 2026 is the live case: the sweep ran on the 25th, and 55 orders delivered on the 26th-31st
    were never invoiced by anything. month_end_notice says "this client was notified for 2026-07",
    so an ordinary re-run returns 'already' and that debt is billed by nothing, ever. reissue=True
    ignores the claim; issue_invoice still skips any order on an ACTIVE invoice, so the second pass
    covers only what is still uninvoiced — a supplementary invoice, not a duplicate."""
    print("\n# A month swept BEFORE it ended can still be closed (reissue)")
    import datetime as _dt
    tz_now = s.execute(text("SELECT now() AT TIME ZONE 'Africa/Johannesburg'")).scalar()
    prev = (tz_now.replace(day=1) - _dt.timedelta(days=1))
    period = prev.strftime("%Y-%m")

    def owed(desc, day, amount):
        oid = s.execute(text('INSERT INTO billing."order" (club_id,user_id,amount_minor,'
                             "currency_code,settlement_mode,status,service_date) "
                             "VALUES (:c,:u,:a,'ZAR','monthly_account','open',CAST(:d AS date)) "
                             "RETURNING id"),
                        {"c": fx.club_id, "u": fx.member, "a": amount,
                         "d": prev.strftime(f"%Y-%m-{day}")}).scalar_one()
        s.execute(text("INSERT INTO billing.order_line (order_id,club_id,description,qty,"
                       "amount_minor) VALUES (:o,:c,:d,1,:a)"),
                  {"o": str(oid), "c": fx.club_id, "d": desc, "a": amount})
        return str(oid)

    owed("Lesson (before the sweep)", "10", 50000)
    r1 = CM.month_end_client(s, club_id=fx.club_id, period=period, user_id=fx.member,
                             owed=50000, cur="ZAR")
    check("first sweep invoices the client", r1 == "notified", r1)
    inv1 = s.execute(text("SELECT count(*) FROM billing.invoice WHERE club_id=:c AND user_id=:u"),
                     {"c": fx.club_id, "u": fx.member}).scalar()

    # Lessons played AFTER that sweep, still inside the same month.
    owed("Lesson (after the sweep)", "27", 30000)
    r2 = CM.month_end_client(s, club_id=fx.club_id, period=period, user_id=fx.member,
                             owed=30000, cur="ZAR")
    check("an ordinary re-run refuses (the notice claim)", r2 == "already", r2)
    inv2 = s.execute(text("SELECT count(*) FROM billing.invoice WHERE club_id=:c AND user_id=:u"),
                     {"c": fx.club_id, "u": fx.member}).scalar()
    check("...and issues nothing", inv2 == inv1, f"{inv1} -> {inv2}")

    r3 = CM.month_end_client(s, club_id=fx.club_id, period=period, user_id=fx.member,
                             owed=30000, cur="ZAR", reissue=True)
    check("reissue bills the late arrivals", r3 == "notified", r3)
    # ORDER BY the GAPLESS NUMBER, not created_at: both invoices are issued inside one transaction,
    # so now() is identical for each and created_at cannot order them (the same trap that made the
    # refund path pick the wrong checkout). invoice_number is allocated sequentially at issue.
    rows = s.execute(text("SELECT total_minor FROM billing.invoice WHERE club_id=:c AND user_id=:u "
                          "ORDER BY invoice_number"), {"c": fx.club_id, "u": fx.member}).scalars().all()
    check("a SECOND invoice exists", len(rows) == inv1 + 1, str(rows))
    check("...covering ONLY the uninvoiced R300, never the R500 again",
          rows[-1] == 30000, str(rows[-1]))

    # And it stays idempotent: a reissue with nothing new bills nothing AND says nothing. Re-sending
    # a document the client already holds is noise — closing July would otherwise email ~21 people an
    # invoice they already have.
    with _EmitRecorder() as rec:
        again = CM.month_end_client(s, club_id=fx.club_id, period=period, user_id=fx.member,
                                    owed=0, cur="ZAR", reissue=True)
        quiet = rec.calls
    rows2 = s.execute(text("SELECT count(*) FROM billing.invoice WHERE club_id=:c AND user_id=:u"),
                      {"c": fx.club_id, "u": fx.member}).scalar()
    check("a reissue with nothing new issues nothing", rows2 == len(rows), f"{len(rows)} -> {rows2}")
    check("...and emails nobody", again == "already" and not quiet, f"{again} / {quiet}")

    # The default period is the month JUST ENDED — the sweep now runs on the 1st, not the 25th.
    check("month_end_period defaults to the month just ended",
          CM.month_end_period(s) == period, CM.month_end_period(s))


def sc_view_as_a_member_is_read_only(s, fx):
    """An owner can open a member's OWN screens — and can never act as them.

    The People record shows an ADMIN's rendering of a member's money, which is a different question
    from "what does my member actually see?" — the one worth asking after changing a member-facing
    page. So /app.html?as=<id> makes every /api/me/* READ resolve to that member.

    THE DANGER IS WRITES, and it is closed structurally rather than by convention: me.routes
    ._principal refuses any non-GET carrying ?as_user BEFORE it swaps the principal, so viewing can
    never book, pay, cancel or edit on someone's behalf. Scope is the caller's own club, and the
    target is re-read and club-checked — the id is never trusted from the query string."""
    print("\n# View-as is admin-only, own-club-only, and can never write")
    from iam.permissions import can as _can
    from auth.principal import Principal

    owner = Principal(user_id=str(fx.member), club_id=str(fx.club_id), role="club_admin",
                      method="jwt")
    coach = Principal(user_id=str(fx.coach_uid), club_id=str(fx.club_id), role="coach",
                      method="jwt")
    member = Principal(user_id=str(fx.member), club_id=str(fx.club_id), role="member",
                       method="jwt")
    check("an OWNER may view as a member",
          _can(owner, "impersonate", {"club_id": str(fx.club_id)}) is True)
    check("a COACH may not", not _can(coach, "impersonate", {"club_id": str(fx.club_id)}))
    check("a MEMBER may not", not _can(member, "impersonate", {"club_id": str(fx.club_id)}))

    # The read-only guarantee is enforced in me.routes._principal, which needs a request context —
    # so assert the RULE it encodes here, and that the source actually contains it. A permission
    # that is only read-only by convention is one write away from acting as somebody else.
    import inspect
    from me import routes as me_routes
    src = inspect.getsource(me_routes._principal)
    check("the gate refuses any non-GET carrying as_user",
          'request.method != "GET"' in src and "view_as_is_read_only" in src, "guard missing")
    check("...and re-reads the target scoped to the caller's club",
          "iam.membership" in src and "m.club_id" in src, "club scoping missing")
    check("...and checks the impersonate permission before swapping",
          src.index('can(p, "impersonate"') < src.index("dataclasses.replace"), "order wrong")


def sc_the_client_account_reads_month_by_month(s, fx):
    """A member's account is one row per MONTH — billed, paid, still due, and payable on its own.

    It used to be a flat invoice list beside a single running balance: mid-August a member saw
    July's unpaid R5,000 and August's part-month as ONE figure on the statement and as separate
    documents on another screen, and the only settle action paid the lot. A member wanting to clear
    July would have been charged for August too.

    Same DELIVERY-month basis as the invoice and the coach settlement, so a charge cannot sit on a
    different row from the invoice that bills it. The CURRENT month has no invoice yet and is still
    payable — paying early just leaves less for the month-end sweep."""
    print("\n# The client account reads month by month, and each month pays on its own")
    from billing import me as ME2, invoicing as INV6

    import datetime as _dt
    tz_now = s.execute(text("SELECT now() AT TIME ZONE 'Africa/Johannesburg'")).scalar()
    this_m = tz_now.strftime("%Y-%m")
    prev = (tz_now.replace(day=1) - _dt.timedelta(days=1))
    prev_m = prev.strftime("%Y-%m")

    def charge(day, amount):
        oid = s.execute(text('INSERT INTO billing."order" (club_id,user_id,amount_minor,'
                             "currency_code,settlement_mode,status,service_date) "
                             "VALUES (:c,:u,:a,'ZAR','monthly_account','open',CAST(:d AS date)) "
                             "RETURNING id"),
                        {"c": fx.club_id, "u": fx.member, "a": amount, "d": day}).scalar_one()
        s.execute(text("INSERT INTO billing.order_line (order_id,club_id,description,qty,"
                       "amount_minor) VALUES (:o,:c,'Lesson',1,:a)"),
                  {"o": str(oid), "c": fx.club_id, "a": amount})
        return str(oid)

    last1 = charge(prev.strftime("%Y-%m-10"), 300000)
    charge(prev.strftime("%Y-%m-20"), 200000)
    charge(tz_now.strftime("%Y-%m-03"), 120000)

    d = ME2.statement_by_month(s, club_id=fx.club_id, user_id=fx.member)
    by = {m["period"]: m for m in d["months"]}
    check("last month is its own row", by.get(prev_m, {}).get("billed_minor") == 500000,
          str(by.get(prev_m)))
    check("this month is its own row", by.get(this_m, {}).get("billed_minor") == 120000,
          str(by.get(this_m)))
    check("the current month says it is NOT YET INVOICED, not 'missing'",
          by[this_m]["status_label"] == "Not yet invoiced", by[this_m]["status_label"])
    # The un-invoiced month has no document to open, so the row has to say what it is MADE of. The
    # invariant is that the breakdown ACCOUNTS FOR THE WHOLE MONTH — a category view that quietly
    # drops a charge is worse than none, because it reads as complete. (Which label a charge lands
    # under is spend_by_category's rule, shared with this via _CAT_LABEL; a bare order with no
    # booking or price legitimately resolves to "Other", as here.)
    check("...and shows what it is made of, accounting for every rand",
          sum(c["amount_minor"] for c in by[this_m]["by_category"]) == by[this_m]["billed_minor"],
          str(by[this_m]["by_category"]))
    check("...and is still payable on its own",
          len(by[this_m]["open_order_ids"]) == 1, str(by[this_m]["open_order_ids"]))

    # Paying LAST month must not touch THIS month — the whole point.
    from billing import orders as O3
    for oid in by[prev_m]["open_order_ids"]:
        O3.record_desk_payment(s, club_id=fx.club_id, order_id=oid,
                               amount_minor=_order(s, oid)["amount_minor"], provider="eft",
                               user_id=fx.member)
    d2 = ME2.statement_by_month(s, club_id=fx.club_id, user_id=fx.member)
    by2 = {m["period"]: m for m in d2["months"]}
    check("last month settles to zero", by2[prev_m]["outstanding_minor"] == 0, str(by2[prev_m]))
    check("...and reads Paid", by2[prev_m]["status_label"] == "Paid", by2[prev_m]["status_label"])
    check("...while THIS month is untouched", by2[this_m]["outstanding_minor"] == 120000,
          str(by2[this_m]))

    # An invoice issued for a month attaches to THAT month's row, though it is raised on the 1st of
    # the next one.
    res = INV6.issue_statement_invoice(s, club_id=fx.club_id, user_id=fx.member,
                                       period_label=this_m, scope_to_period=True)
    d3 = ME2.statement_by_month(s, club_id=fx.club_id, user_id=fx.member)
    by3 = {m["period"]: m for m in d3["months"]}
    check("the invoice attaches to the month it BILLS, not the day it was issued",
          res.get("ok") and by3[this_m]["invoice"] is not None, str(by3[this_m]))

    # PART-PAYING the current month is fine — it just leaves less for the month-end sweep.
    check("a part payment leaves less for the month-end invoice",
          INV6.open_order_ids(s, club_id=fx.club_id, user_id=fx.member,
                              period_label=prev_m) == [],
          "last month has nothing left to invoice once paid")


def sc_a_desk_payment_recorded_in_error_can_be_undone(s, fx):
    """A charge ticked 'paid' by mistake can be UNDONE — and that is not a refund.

    A refund means money went BACK to the client. This means it never arrived and somebody marked
    the charge paid. Recording one as the other puts a refund the club never issued into its books.
    There was no way to do it at all: void_order no-ops on a paid order, and the refund path moves
    real money.

    The commission is the half that gets forgotten — the coach is credited the moment a payment is
    recorded, so leaving that in place pays him on a collection that never happened."""
    print("\n# A desk payment recorded in error can be undone (and the commission comes back)")
    _open_all_courts(s, fx)
    from billing import orders as O2

    # A real commission rate, or there is no split to claw back and the assertion would pass
    # vacuously — 0 -> 0 is not proof that anything was reversed.
    s.execute(text("INSERT INTO billing.commission_rule (club_id,scope,coach_user_id,commission_pct,"
                   "active,effective_from) VALUES (:c,'coach',:u,30,true,CURRENT_DATE - 30)"),
              {"c": fx.club_id, "u": fx.coach_uid})

    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="lesson", resource_id=fx.coach_res,
                         coach_user_id=fx.coach_uid,
                         starts_at=iso(at(fx, 7)), ends_at=iso(at(fx, 8)),
                         settlement_mode="at_court")
    oid = r["booking"]["order_id"]
    def ledger():
        return s.execute(text("SELECT COALESCE(SUM(amount_minor),0) FROM billing.coach_ledger "
                              "WHERE club_id=:c AND coach_user_id=:u"),
                         {"c": fx.club_id, "u": fx.coach_uid}).scalar()

    at_start = ledger()
    O2.record_desk_payment(s, club_id=fx.club_id, order_id=oid,
                           amount_minor=_order(s, oid)["amount_minor"], provider="cash",
                           user_id=fx.member)
    check("the order is paid", _order(s, oid)["status"] == "paid")
    before = ledger()

    res = O2.reverse_desk_payment(s, club_id=fx.club_id, order_id=oid, reason="ticked by mistake")
    check("the reversal succeeds", res.get("ok") is True, str(res))
    check("the order is OWED again", _order(s, oid)["status"] == "open",
          _order(s, oid)["status"])
    check("the payment row is kept, marked reversed (the audit trail is the point)",
          s.execute(text("SELECT status FROM billing.payment WHERE order_id=:o"),
                    {"o": oid}).scalar() == "reversed")
    check("NO refund row was invented", not s.execute(
        text("SELECT 1 FROM billing.payment WHERE order_id=:o AND direction='refund'"),
        {"o": oid}).first())
    after = ledger()
    check("there WAS commission to reverse (not a vacuous pass)", before != at_start,
          f"{at_start} -> {before}")
    # Direction-agnostic and stronger than "it moved": a CASH collection is coach-held, so its
    # ledger entry is NEGATIVE (-owner_cut) and reversing it moves the balance UP. What must be
    # true either way is that the coach is back exactly where he stood before the mistake.
    check("the coach's ledger is back exactly where it started", after == at_start,
          f"start={at_start} paid={before} reversed={after}")
    # And the settlement must stop counting it as collected — the split is kept for audit, so this
    # is the assertion that proves the reversal actually reaches the money screens.
    from billing import commission as CMr
    stl = CMr.coach_settlement(s, club_id=fx.club_id, coach_user_id=str(fx.coach_uid))["settlement"]
    check("...and the settlement no longer counts it as collected",
          stl["total_collected_minor"] == 0, str(stl["total_collected_minor"]))

    # THE BUTTON MUST ONLY APPEAR WHEN IT WORKS. An action you can press and be refused teaches
    # people the screen is unreliable, so order_story gates it on the same conditions the engine
    # enforces.
    r_paid = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                              booking_type="lesson", resource_id=fx.coach_res,
                              coach_user_id=fx.coach_uid,
                              starts_at=iso(at(fx, 20)), ends_at=iso(at(fx, 21)),
                              settlement_mode="at_court")
    oid_p = r_paid["booking"]["order_id"]
    check("an UNPAID charge offers no Un-receipt",
          not B.order_story(s, club_id=fx.club_id, order_id=oid_p, scope="owner")["can"]
          .get("unreceipt"))
    O2.record_desk_payment(s, club_id=fx.club_id, order_id=oid_p,
                           amount_minor=_order(s, oid_p)["amount_minor"], provider="cash",
                           user_id=fx.member)
    check("a DESK-paid charge offers Un-receipt",
          B.order_story(s, club_id=fx.club_id, order_id=oid_p, scope="owner")["can"]
          .get("unreceipt") is True)

    # A GATEWAY payment is refused by name — real money moved, so it is a refund, not a reversal.
    r2 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="lesson", resource_id=fx.coach_res,
                          coach_user_id=fx.coach_uid,
                          starts_at=iso(at(fx, 15)), ends_at=iso(at(fx, 16)),
                          settlement_mode="at_court")
    oid2 = r2["booking"]["order_id"]
    apply_payment_event(
        NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=oid2,
                               provider_payment_id="p_reverse_guard",
                               amount_minor=_order(s, oid2)["amount_minor"], currency="ZAR",
                               status="succeeded", direction="charge", club_id=str(fx.club_id),
                               user_id=str(fx.member), raw={"t": 1}), session=s)
    bad = O2.reverse_desk_payment(s, club_id=fx.club_id, order_id=oid2)
    check("a CARD payment is refused — that is a refund, not a reversal",
          bad.get("error") == "GATEWAY_PAYMENT_MUST_BE_REFUNDED", str(bad))
    check("...and the button is not offered on it either",
          not B.order_story(s, club_id=fx.club_id, order_id=oid2, scope="owner")["can"]
          .get("unreceipt"))
    check("...and the order stays paid", _order(s, oid2)["status"] == "paid")

    # An unpaid order has nothing to reverse.
    r3 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="court", resource_id=fx.courts[0],
                          starts_at=iso(at(fx, 18)), ends_at=iso(at(fx, 19)),
                          settlement_mode="at_court")
    none = O2.reverse_desk_payment(s, club_id=fx.club_id, order_id=r3["booking"]["order_id"])
    check("an UNPAID order is refused", none.get("error") == "ORDER_NOT_PAID", str(none))


def sc_the_coach_card_follows_the_owners_formula(s, fx):
    """THE OWNER'S FORMULA, on the Club earnings coach card:
        carried over + billed and received in the bank - commission - fines = PAY TO COACH
        invoices outstanding - future commission, added to that = TOTAL AMOUNT PAYABLE
    Three things this pins. Commission on cash the coach took at the court is split out, or a 30%
    line prints a figure well above 30% of the bank line. The outstanding side covers EARLIER months,
    because the balance does: an invoice unpaid from two months ago must not leave the total. And
    an unpaid PACK counts, though the work log cannot see it (its sessions show no charge).
    Every month here is explicit, so this holds in the last days of a month too."""
    print("\n# The coach card follows the owner's formula, and the coach list shows the same figure")
    from admin import repositories as ARf
    from billing import commission as CMf
    import datetime as _dt

    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, "
                   "effective_from, active) VALUES (:c,'club',30,:ef,true)"),
              {"c": fx.club_id, "ef": datetime.now(timezone.utc) - timedelta(days=1)})
    tz_now = s.execute(text("SELECT now() AT TIME ZONE 'Africa/Johannesburg'")).scalar()
    prev = tz_now.replace(day=1) - _dt.timedelta(days=1)
    older = prev.replace(day=1) - _dt.timedelta(days=1)
    this_m, prev_m, older_m = (d.strftime("%Y-%m") for d in (tz_now, prev, older))

    def lesson(month_end, hour, amount):
        day = datetime(month_end.year, month_end.month, 15, hour, 0, tzinfo=JHB)
        r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.coach_uid, role="club_admin",
                             booking_type="lesson", resource_id=fx.coach_res,
                             coach_user_id=fx.coach_uid, starts_at=iso(day),
                             ends_at=iso(day + timedelta(hours=1)), settlement_mode="monthly_account",
                             booked_for_user_id=fx.member, allow_past=True)
        oid = r["booking"]["order_id"]
        s.execute(text("UPDATE billing.order_line SET amount_minor=:a WHERE order_id=:o"),
                  {"a": amount, "o": oid})
        s.execute(text('UPDATE billing."order" SET amount_minor=:a WHERE id=:o'),
                  {"a": amount, "o": oid})
        return oid

    def settle(m):
        return CMf.coach_settlement(s, club_id=fx.club_id, coach_user_id=fx.coach_uid,
                                    month=m)["settlement"]

    # R1,000 reached the bank; R500 the coach took at the court; a R500 fine; R400 still unpaid.
    banked = lesson(prev, 9, 100000)
    O.record_desk_payment(s, club_id=fx.club_id, order_id=banked, amount_minor=100000, provider="eft",
                          provider_payment_id="EFT-FORMULA", user_id=fx.member)
    cash_line = _line_of(s, lesson(prev, 11, 50000))
    _seed_owed_arrears(s, fx, cash_line, gross=50000)
    aid = s.execute(text("SELECT id FROM billing.coach_arrears WHERE order_line_id=:ol"),
                    {"ol": cash_line}).scalar()
    CMf.mark_arrears_collected(s, club_id=fx.club_id, arrears_id=aid)
    s.execute(text("INSERT INTO billing.coach_ledger (club_id,coach_user_id,entry_type,amount_minor,"
                   "currency,ref_type,ref_id,occurred_at) VALUES (:c,:u,'adjustment',-50000,'ZAR',"
                   "'timesheet','formula-fine',:at)"),
              {"c": fx.club_id, "u": fx.coach_uid,
               "at": datetime(prev.year, prev.month, 15, 12, 0, tzinfo=JHB)})
    lesson(prev, 13, 40000)
    # Still owed from the month before, and a pack sold on account.
    lesson(older, 9, 20000)
    pack = s.execute(text('INSERT INTO billing."order" (club_id,user_id,amount_minor,currency_code,'
                          "settlement_mode,status,service_date) VALUES (:c,:u,60000,'ZAR',"
                          "'monthly_account','open',CAST(:d AS date)) RETURNING id"),
                     {"c": fx.club_id, "u": fx.member, "d": prev.strftime("%Y-%m-15")}).scalar_one()
    s.execute(text("INSERT INTO billing.token_wallet (club_id,user_id,order_id,service_kind,"
                   "coach_user_id,status) VALUES (:c,:u,:o,'lesson',:coach,'active')"),
              {"c": fx.club_id, "u": fx.member, "o": str(pack), "coach": fx.coach_uid})

    # A repair of the ledger's own entries: the splits never held the mistake, so neither may move the pay figure.
    for ref_type, amount in (("correction", -77700), ("reversal", 11100)):
        s.execute(text("INSERT INTO billing.coach_ledger (club_id,coach_user_id,entry_type,amount_minor,"
                       "currency,ref_type,ref_id,occurred_at) VALUES (:c,:u,'adjustment',:a,'ZAR',"
                       ":rt,:ref,:at)"),
                  {"c": fx.club_id, "u": fx.coach_uid, "a": amount, "rt": ref_type,
                   "ref": "formula-" + ref_type,
                   "at": datetime(prev.year, prev.month, 15, 12, 0, tzinfo=JHB)})

    full = CMf.coach_settlement(s, club_id=fx.club_id, coach_user_id=fx.coach_uid, month=prev_m)
    st = full["settlement"]
    check("a ledger correction or reversal is not a fine: only the R500 shows",
          full["ledger"]["adjustments_minor"] == -50000, str(full["ledger"]["adjustments_minor"]))
    check("...and neither reaches the balance carried into the next month",
          settle(this_m)["opening_minor"] == st["closing_minor"], str(settle(this_m)["opening_minor"]))
    check("the bank line is only the money that reached the bank", st["club_held_minor"] == 100000,
          str(st["club_held_minor"]))
    check("the commission line is exactly 30% of the bank line", st["commission_bank_minor"] == 30000,
          str(st.get("commission_bank_minor")))
    check("...and the commission on court cash stands on its own line",
          st["commission_coach_held_minor"] == 15000, str(st.get("commission_coach_held_minor")))
    check("...and the two lines are the whole commission, none lost or counted twice",
          st["commission_bank_minor"] + st["commission_coach_held_minor"] == st["commission_minor"],
          str(st["commission_minor"]))
    check("nothing carried over into the month", st["opening_minor"] == 0, str(st["opening_minor"]))
    check("PAY TO COACH = R0 + R1,000 - R300 - R150 - R500 fine = R50",
          st["closing_minor"] == 5000, str(st["closing_minor"]))
    check("invoices outstanding cover this month, EARLIER months and the unpaid pack (R1,200)",
          st["outstanding_total_minor"] == 120000, str(st.get("outstanding_total_minor")))
    check("...less future commission at 30%", st["outstanding_total_commission_minor"] == 36000,
          str(st.get("outstanding_total_commission_minor")))
    check("TOTAL AMOUNT PAYABLE = R50 + R1,200 - R360 = R890",
          st["total_payable_minor"] == 89000, str(st.get("total_payable_minor")))

    early = settle(older_m)
    check("an earlier month's outstanding does not reach forward into later invoices",
          early["outstanding_total_minor"] == 20000, str(early.get("outstanding_total_minor")))

    CMf.record_coach_payout(s, club_id=fx.club_id, coach_user_id=str(fx.coach_uid), amount_minor=5000,
                            direction="club_to_coach", method="eft", reference="formula",
                            period_label=prev_m)
    paid = settle(prev_m)
    check("paying the coach clears PAY TO COACH", paid["closing_minor"] == 0, str(paid["closing_minor"]))
    check("...and takes it off the total, so it cannot be paid twice",
          paid["total_payable_minor"] == 84000, str(paid["total_payable_minor"]))

    # A coach who invoices his own clients: the unpaid R1,200 is paid to him, so only the R360 is to come.
    ARf.upsert_agreement(s, club_id=fx.club_id, coach_user_id=str(fx.coach_uid), invoices_own_clients=True)
    check("a coach's own invoices never join the total: R0 - R360 = R360 owed by him",
          settle(prev_m)["total_payable_minor"] == -36000, str(settle(prev_m)["total_payable_minor"]))
    ARf.upsert_agreement(s, club_id=fx.club_id, coach_user_id=str(fx.coach_uid), invoices_own_clients=False)
    check("...and unticking it puts the invoices back", settle(prev_m)["total_payable_minor"] == 84000,
          str(settle(prev_m)["total_payable_minor"]))
    ARf.upsert_agreement(s, club_id=fx.club_id, coach_user_id=str(fx.coach_uid), billing_model="rent")
    check("a rent coach bills his own clients, so the same holds for him",
          settle(prev_m)["total_payable_minor"] == -36000, str(settle(prev_m)["total_payable_minor"]))
    ARf.upsert_agreement(s, club_id=fx.club_id, coach_user_id=str(fx.coach_uid), billing_model="commission")

    rows = []
    for m in (prev_m, this_m):
        rows += [(m, c) for c in ARf.revenue_club_overview(s, club_id=fx.club_id, month=m)["coaches"]
                 if c["coach_user_id"] == str(fx.coach_uid)]
    check("the coach list carries the settlement", bool(rows) and all(c["settlement"] for _, c in rows),
          str(rows)[:300])
    check("...and its pay figure IS the figure on the card it opens",
          all(c["settlement"]["closing_minor"] == settle(m)["closing_minor"] for m, c in rows), str(len(rows)))


def sc_over_the_hours_bar_the_commission_drops(s, fx):
    """THE COACHES' VOLUME DEAL (owner, 2026-11): bill MORE than 80 hours to client accounts in a
    month and the commission for that month drops 5 points, 30% -> 25%. The splits stay at the full
    rate (the payment that wrote each one came long before the month's hours were known), so the
    settlement applies the discount on top, and it must flow through everything the card shows: the
    commission, the pay figure, the next month's carried-over, and the ledger tie-out. A session only
    counts if a client account was charged for it, and counts ONCE for its length."""
    print("\n# Over the hours bar, the commission drops 30% -> 25%")
    from billing import commission as CMv
    import datetime as _dt

    s.execute(text("INSERT INTO billing.commission_rule (club_id, scope, commission_pct, "
                   "effective_from, active) VALUES (:c,'club',30,:ef,true)"),
              {"c": fx.club_id, "ef": datetime.now(timezone.utc) - timedelta(days=90)})
    tz_now = s.execute(text("SELECT now() AT TIME ZONE 'Africa/Johannesburg'")).scalar()
    prev = tz_now.replace(day=1) - _dt.timedelta(days=1)
    prev_m, this_m = prev.strftime("%Y-%m"), tz_now.strftime("%Y-%m")

    def lesson(hour, amount):
        day = datetime(prev.year, prev.month, 15, hour, 0, tzinfo=JHB)
        r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.coach_uid, role="club_admin",
                             booking_type="lesson", resource_id=fx.coach_res,
                             coach_user_id=fx.coach_uid, starts_at=iso(day),
                             ends_at=iso(day + timedelta(hours=1)), settlement_mode="monthly_account",
                             booked_for_user_id=fx.member, allow_past=True)
        oid = r["booking"]["order_id"]
        s.execute(text("UPDATE billing.order_line SET amount_minor=:a WHERE order_id=:o"), {"a": amount, "o": oid})
        s.execute(text('UPDATE billing."order" SET amount_minor=:a WHERE id=:o'), {"a": amount, "o": oid})
        return oid

    paid = lesson(9, 100000)
    O.record_desk_payment(s, club_id=fx.club_id, order_id=paid, amount_minor=100000, provider="eft",
                          provider_payment_id="EFT-VOLUME", user_id=fx.member)
    voided = lesson(11, 40000)
    s.execute(text('UPDATE billing."order" SET status=\'void\' WHERE id=:o'), {"o": voided})

    def terms(hours):
        s.execute(text("UPDATE club.policy SET coach_volume_hours=:h, coach_volume_discount_pct=5 "
                       "WHERE club_id=:c"), {"h": hours, "c": fx.club_id})

    def settle(m):
        return CMv.coach_settlement(s, club_id=fx.club_id, coach_user_id=fx.coach_uid,
                                    month=m)["settlement"]

    terms(None)
    base = settle(prev_m)
    check("hours billed counts the charged lesson and not the voided one: 1 h",
          base["volume"]["hours_billed"] == 1.0, str(base["volume"]))
    check("no deal configured -> full 30% commission (R300 on R1,000)",
          base["commission_minor"] == 30000 and not base["volume"]["qualifies"], str(base["commission_minor"]))
    open_base = settle(this_m)["opening_minor"]

    terms(1)
    check("exactly AT the bar is not over it -> still 30%", settle(prev_m)["commission_minor"] == 30000,
          str(settle(prev_m)["commission_minor"]))

    terms(0.5)
    st = settle(prev_m)
    check("over the bar -> commission is 25%: R250", st["commission_minor"] == 25000, str(st["commission_minor"]))
    check("...the card's rate reads 25%", st["effective_pct"] == 25.0, str(st["effective_pct"]))
    check("...the discount is stated: R50", st["volume"]["qualifies"] and st["volume"]["discount_minor"] == 5000,
          str(st["volume"]))
    check("...and the coach is paid R50 more", st["net_minor"] == base["net_minor"] + 5000,
          f"{st['net_minor']} vs {base['net_minor']}")
    check("...the ledger (posted at 30%) still ties out", st["reconciles"] is True,
          f"tied={st.get('ledger_for_month_minor')} net={st['net_minor']}")
    check("...and next month carries the extra R50 over",
          settle(this_m)["opening_minor"] == open_base + 5000,
          f"{settle(this_m)['opening_minor']} vs {open_base}")
    terms(None)

    # A NO-SHOW IS STILL OWED. The card's "Invoices outstanding" is built from the work log, which
    # once skipped no-shows while the client list kept them: R540 of Allon's unpaid no-show seats
    # sat on the clients' accounts but not on his card (2026-11-15).
    owed_lesson = lesson(13, 30000)
    before = settle(prev_m)["outstanding_total_minor"]
    s.execute(text("UPDATE diary.booking SET status='no_show' WHERE id IN "
                   "(SELECT booking_id FROM billing.order_line WHERE order_id=:o)"), {"o": owed_lesson})
    after = settle(prev_m)["outstanding_total_minor"]
    check("an unpaid NO-SHOW stays in the card's invoices outstanding",
          after == before and before >= 30000, f"{after} vs {before}")
    # ...and next month's card says where its total comes from: last month's unpaid sessions are
    # listed as EARLIER debt, and the parts add back up to the total.
    nxt = settle(this_m)
    b = nxt.get("outstanding_breakdown") or {}
    check("the outstanding total splits into invoiced + not invoiced yet + packs, and adds up",
          b.get("invoiced_minor", 0) + b.get("not_invoiced_minor", 0) + b.get("packs_minor", 0)
          == nxt["outstanding_total_minor"] and nxt["outstanding_total_minor"] >= 30000,
          str(b))
    # Once last month is invoiced, its unpaid sessions are listed under the INVOICE they sit on.
    from billing import invoicing as INVv
    INVv.issue_invoice(s, club_id=fx.club_id, user_id=fx.member, order_ids=[owed_lesson])
    b2 = settle(this_m).get("outstanding_breakdown") or {}
    check("...and an invoiced debt is listed under its invoice number",
          any(e.get("number") and e["amount_minor"] >= 30000 for e in b2.get("invoices") or [])
          and b2.get("invoiced_minor", 0) + b2.get("not_invoiced_minor", 0) + b2.get("packs_minor", 0)
          == settle(this_m)["outstanding_total_minor"], str(b2))


def sc_month_end_splits_the_invoice_by_coach(s, fx):
    """ONE INVOICE PER COACH (owner, 2026-11-15, from the 2026-12-01 run). A client's month used to
    be one invoice covering court hire AND every coach's lessons, so filtering invoices by coach
    showed club charges as the coach's (R1,320 of court hire on Razeena's July invoice under
    Allon), and a part-payment settled the oldest charge whoever it belonged to. With the club's
    switch on, month-end issues one invoice per coach plus one for the club's own charges, each
    for its own amount and each carrying only its own brought-forward."""
    print("\n# Month-end: one invoice per coach, one for the club")
    from billing import invoicing as INVs
    import datetime as _dt

    tz_now = s.execute(text("SELECT now() AT TIME ZONE 'Africa/Johannesburg'")).scalar()
    prev = tz_now.replace(day=1) - _dt.timedelta(days=1)
    prev_m = prev.strftime("%Y-%m")
    day = datetime(prev.year, prev.month, 14, 10, 0, tzinfo=JHB)

    lesson = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.coach_uid, role="club_admin",
                              booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                              starts_at=iso(day), ends_at=iso(day + timedelta(hours=1)),
                              settlement_mode="monthly_account", booked_for_user_id=fx.member,
                              allow_past=True)["booking"]["order_id"]
    court = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.coach_uid, role="club_admin", booked_for_user_id=fx.member,
                             booking_type="court", resource_id=fx.courts[0],
                             starts_at=iso(day + timedelta(hours=3)), ends_at=iso(day + timedelta(hours=4)),
                             settlement_mode="at_court", allow_past=True)["booking"]["order_id"]
    amt = {o: int(_order(s, o)["amount_minor"]) for o in (lesson, court)}

    s.execute(text("UPDATE club.policy SET invoice_per_coach = true WHERE club_id = :c"), {"c": fx.club_id})
    res = INVs.issue_statement_invoice(s, club_id=fx.club_id, user_id=fx.member, period_label=prev_m,
                                       scope_to_period=True)
    docs = res.get("invoices") or []
    mine = [d for d in docs if lesson in d.get("order_ids", [])]
    club = [d for d in docs if court in d.get("order_ids", [])]
    check("the switch on -> the coach's lesson and the club's court hire are on DIFFERENT invoices",
          len(mine) == 1 and len(club) == 1 and mine[0]["invoice_id"] != club[0]["invoice_id"],
          str([(d.get("label"), d.get("order_ids")) for d in docs]))
    check("...each invoice is for its own amount",
          bool(mine and club) and mine[0]["total_minor"] == amt[lesson] and club[0]["total_minor"] == amt[court],
          f"{[d.get('total_minor') for d in docs]} vs {amt}")
    check("...and says whose it is",
          bool(mine and club) and (mine[0].get("label") or "").startswith("Coaching with")
          and club[0].get("label") == "Club charges",
          str([d.get("label") for d in docs]))
    check("...the coach's invoice carries no club charge",
          bool(mine) and court not in mine[0].get("order_ids", []), str(mine))
    again = INVs.issue_statement_invoice(s, club_id=fx.club_id, user_id=fx.member, period_label=prev_m,
                                         scope_to_period=True)
    check("a second month-end run issues nothing new", not again.get("ok"), str(again))
    s.execute(text("UPDATE club.policy SET invoice_per_coach = NULL WHERE club_id = :c"), {"c": fx.club_id})


def sc_coach_earnings_carries_the_settlement(s, fx):
    """ONE coach money screen: the P&L carries the settlement, and a payout credits the month it's FOR.

    Club earnings answered "what did we earn" and the Coach statement answered "what do I pay him" —
    two screens on two date bases, and closing a month meant reconciling them by hand. One showed a
    coach's July collections as R9,610 while the other showed R20,700, because a per-coach read of
    billing.payment cannot see a 'Pay all' wrapper's payment while the splits can. Both right,
    neither complete.

    The settlement now rides on revenue_coach_pnl, so admin and coach read the SAME numbers from the
    SAME call. And a payout is credited to the month it SETTLES (`coach_payout.period_label`), not
    the day the cash moved — July's commission is paid in early August, and counting it in August
    left July permanently unsettled while August carried a credit belonging elsewhere."""
    print("\n# The coach P&L carries the settlement, and a payout credits the month it settles")
    from admin import repositories as AR3
    from billing import commission as CM3
    import datetime as _dt

    tz_now = s.execute(text("SELECT now() AT TIME ZONE 'Africa/Johannesburg'")).scalar()
    this_m = tz_now.strftime("%Y-%m")
    prev = (tz_now.replace(day=1) - _dt.timedelta(days=1))
    prev_m = prev.strftime("%Y-%m")

    pnl = AR3.revenue_coach_pnl(s, club_id=fx.club_id, coach_user_id=str(fx.coach_uid),
                                month=this_m)
    check("the P&L carries a settlement block", pnl.get("settlement") is not None, str(pnl.keys()))
    check("...and the ledger behind it", "ledger" in pnl)
    check("...and the sessions work log", "sessions" in pnl)
    for k in ("club_held_minor", "coach_held_minor", "total_collected_minor", "net_minor",
              "due_now_minor"):
        check(f"settlement carries {k}", k in (pnl["settlement"] or {}), str(pnl.get("settlement")))

    # A COACH IS SETTLED ON THE MONTH HE WORKED, NOT THE MONTH THE CASH LANDED. Invoicing on the
    # 1st for the month just ended means an on-account client pays in the FOLLOWING month — under a
    # cash-dated settlement every coach's pay slid a month, and they would open July and find it
    # nearly empty. Commission is still only ever computed on money ALREADY COLLECTED, so the club
    # never fronts a coach; the attribution moved, not the cash rule.
    lesson_at = prev.strftime("%Y-%m-15")
    oid = s.execute(text('INSERT INTO billing."order" (club_id,user_id,amount_minor,currency_code,'
                         "settlement_mode,status,service_date) "
                         "VALUES (:c,:u,60000,'ZAR','monthly_account','open',CAST(:d AS date)) "
                         "RETURNING id"),
                    {"c": fx.club_id, "u": fx.member, "d": lesson_at}).scalar_one()
    lid = s.execute(text("INSERT INTO billing.order_line (order_id,club_id,description,qty,"
                         "amount_minor) VALUES (:o,:c,'lesson',1,60000) RETURNING id"),
                    {"o": str(oid), "c": fx.club_id}).scalar_one()
    # The client pays THIS month for LAST month's lesson — the exact case that used to disappear.
    pay = s.execute(text("INSERT INTO billing.payment (club_id,order_id,provider,direction,status,"
                         "amount_minor,currency_code) VALUES (:c,:o,'yoco','charge','succeeded',"
                         "60000,'ZAR') RETURNING id"), {"c": fx.club_id, "o": str(oid)}).scalar_one()
    split_id = s.execute(
        text("INSERT INTO billing.commission_split (club_id,payment_id,order_line_id,"
             "coach_user_id,party_type,basis,gross_minor,commission_pct,amount_minor,"
             "occurred_at) VALUES (:c,:p,:l,:u,'owner','lesson_commission',60000,30,18000,"
             "now()) RETURNING id"),
        {"c": fx.club_id, "p": str(pay), "l": str(lid), "u": fx.coach_uid}).scalar_one()
    # The real path (record_split_for_order) posts the split AND its ledger entry together — a
    # club-held collection books +coach_net. The fixture has to do both or `reconciles` correctly
    # reports the drift, which is exactly what it caught the first time this ran.
    s.execute(text("INSERT INTO billing.coach_ledger (club_id,coach_user_id,entry_type,"
                   "amount_minor,currency,ref_type,ref_id) "
                   "VALUES (:c,:u,'commission_earning',42000,'ZAR','split',:r)"),
              {"c": fx.club_id, "u": fx.coach_uid, "r": str(split_id)})
    prev_work = CM3.coach_settlement(s, club_id=fx.club_id, coach_user_id=str(fx.coach_uid),
                                     month=prev_m)["settlement"]
    this_work = CM3.coach_settlement(s, club_id=fx.club_id, coach_user_id=str(fx.coach_uid),
                                     month=this_m)["settlement"]
    check("last month's LESSON settles in last month, though paid this month",
          prev_work["total_collected_minor"] == 60000, str(prev_work["total_collected_minor"]))
    check("...and does NOT land in the month the cash arrived",
          this_work["total_collected_minor"] == 0, str(this_work["total_collected_minor"]))
    check("...with the club's cut on it", prev_work["commission_minor"] == 18000,
          str(prev_work["commission_minor"]))
    check("...and the ledger ties on the same basis", prev_work["reconciles"] is True,
          f'net={prev_work["net_minor"]} ledger={prev_work.get("ledger_for_month_minor")}')

    # THE STATEMENT IS A RUNNING ACCOUNT: opening + this month - paid out = closing, and one month's
    # closing IS the next month's opening. Without it an unpaid balance from an earlier month was
    # invisible on later statements, and the all-time figure that stood in for it included LATER
    # months — September's statement showed October's money.
    check("a month closes at its opening plus its own movement",
          prev_work["closing_minor"] == prev_work["opening_minor"] + prev_work["due_now_minor"],
          f'{prev_work.get("opening_minor")} + {prev_work.get("due_now_minor")} != {prev_work.get("closing_minor")}')
    check("the UNPAID R420 of last month is carried into this month's opening balance",
          this_work["opening_minor"] == prev_work["closing_minor"]
          and prev_work["closing_minor"] - prev_work["opening_minor"] == 42000,
          f'prev closing={prev_work.get("closing_minor")} this opening={this_work.get("opening_minor")}')
    check("...so this month closes still owing it (nothing new, nothing paid)",
          this_work["closing_minor"] == this_work["opening_minor"] + this_work["due_now_minor"],
          str(this_work.get("closing_minor")))

    # A PAYOUT CREDITS THE MONTH IT SETTLES. Record one NOW (this month) but label it for LAST month.
    CM3.record_coach_payout(s, club_id=fx.club_id, coach_user_id=str(fx.coach_uid),
                            amount_minor=50000, direction="club_to_coach", method="eft",
                            reference="prior month commission", period_label=prev_m)
    prev_st = CM3.coach_settlement(s, club_id=fx.club_id, coach_user_id=str(fx.coach_uid),
                                   month=prev_m)
    this_st = CM3.coach_settlement(s, club_id=fx.club_id, coach_user_id=str(fx.coach_uid),
                                   month=this_m)
    check("the payout lands in the month it is FOR, not the month it was paid",
          prev_st["ledger"]["payouts_minor"] != 0, str(prev_st["ledger"]["payouts_minor"]))
    check("...and does NOT land in the month the cash moved",
          this_st["ledger"]["payouts_minor"] == 0, str(this_st["ledger"]["payouts_minor"]))
    check("...so the settled month's DUE NOW drops by what was paid",
          prev_st["settlement"]["due_now_minor"] == prev_st["settlement"]["net_minor"] - 50000,
          f'{prev_st["settlement"]["due_now_minor"]} vs {prev_st["settlement"]["net_minor"]}')

    # An UNLABELLED payout must keep the old behaviour — nothing already recorded may move.
    CM3.record_coach_payout(s, club_id=fx.club_id, coach_user_id=str(fx.coach_uid),
                            amount_minor=10000, direction="club_to_coach", method="eft",
                            reference="no period")
    again = CM3.coach_settlement(s, club_id=fx.club_id, coach_user_id=str(fx.coach_uid),
                                 month=this_m)
    check("an UNLABELLED payout still lands by its date",
          again["ledger"]["payouts_minor"] == -10000, str(again["ledger"]["payouts_minor"]))

    # AND THE SCREEN THAT RECORDS ONE MUST SUPPLY THE LABEL. Everything above passed for weeks while
    # the engine was never given a period: the Record-payout modal didn't ask, so every real payout
    # was unlabelled and fell back to the day the cash moved. An owner paid a coach R9,607 against
    # July's "DUE TO THE COACH NOW", the credit landed in August, and July still read R9,607 due —
    # one more click from paying it twice. A rule the engine honours but no caller exercises is not
    # implemented, so assert the WRITE PATH here, next to the behaviour it feeds.
    import pathlib
    js = (pathlib.Path(__file__).resolve().parents[1]
          / "frontend" / "js" / "admin_app.js").read_text(encoding="utf-8")
    modal_src = js[js.index("function recordPayoutModal"):]
    modal_src = modal_src[:modal_src.index("\n  function ", 1)]   # to the next top-level function
    check("the Record-payout modal sends a period_label", "period_label:" in modal_src)
    check("...defaulted to the MONTH being viewed, not today",
          "pnl.month" in modal_src, "the month on the card must prefill it")
    check("...and offers the month's due-now, not the all-time balance",
          "due_now_minor" in modal_src, "prefilling the all-time balance over-pays a month")


def sc_one_active_price_per_duration(s, fx):
    """A service may not carry two active prices for the same duration.

    `pricing.price_for` resolves the exact duration and then tie-breaks on `amount_minor ASC`, so a
    second active row does NOT offer a choice — the cheaper one silently becomes the price, for
    ever, and the dearer row is decorative. Production ran a coach on 60min R0.00 beside 60min
    R600.00 and billed R12,680 of coaching at nothing. Five weeks after that was written down, TWO
    more pairs were still live (R550 vs R700, R350 vs R400) quietly discounting every lesson,
    because nothing in the code was wrong — the DATA was, so no gate could catch it. Refusing the
    duplicate at creation is what closes it."""
    print("\n# One active price per (service, duration) — the cheaper row silently wins")
    from admin import repositories as AR

    prod = s.execute(text("INSERT INTO billing.product (club_id,kind,name,active) "
                          "VALUES (:c,'lesson','Dup guard',true) RETURNING id"),
                     {"c": fx.club_id}).scalar_one()
    first = AR.create_price(s, club_id=fx.club_id, product_id=str(prod),
                            amount_minor=70000, duration_minutes=60)
    check("the first price for a duration is created", first and not first.get("error"), str(first))

    dupe = AR.create_price(s, club_id=fx.club_id, product_id=str(prod),
                           amount_minor=55000, duration_minutes=60)
    check("a SECOND active price for 60min is refused",
          isinstance(dupe, dict) and dupe.get("error") == "DURATION_ALREADY_PRICED", str(dupe))

    # AND THE EDIT PATH, which walked straight around the guard for as long as it existed. Both
    # doors reach the identical end state — two active rows for one length, cheaper silently wins —
    # so refusing only at creation was a speed bump, not a guard.
    ninety = AR.create_price(s, club_id=fx.club_id, product_id=str(prod),
                             amount_minor=90000, duration_minutes=90)
    check("a 90min price is fine beside the 60", ninety and not ninety.get("error"), str(ninety))
    moved = AR.patch_price(s, club_id=fx.club_id, price_id=str(ninety["id"]),
                           duration_minutes=60)
    check("MOVING the 90min row onto 60 is refused too",
          isinstance(moved, dict) and moved.get("error") == "DURATION_ALREADY_PRICED", str(moved))
    check("...and the row is untouched by the refusal",
          AR._get_price(s, club_id=fx.club_id,
                        price_id=str(ninety["id"]))["duration_minutes"] == 90)

    # The editor's Remove/re-add loop is the other door: retire the 60, add a new 60, then try to
    # bring the old one back. Retiring is always allowed — it cannot create a clash.
    AR.patch_price(s, club_id=fx.club_id, price_id=str(first["id"]), status="retired")
    replacement = AR.create_price(s, club_id=fx.club_id, product_id=str(prod),
                                  amount_minor=65000, duration_minutes=60)
    check("a replacement 60min price is allowed once the old one is retired",
          replacement and not replacement.get("error"), str(replacement))
    revived = AR.patch_price(s, club_id=fx.club_id, price_id=str(first["id"]), status="active")
    check("RE-ACTIVATING the retired 60min beside it is refused",
          isinstance(revived, dict) and revived.get("error") == "DURATION_ALREADY_PRICED",
          str(revived))
    check("...and retiring is still always allowed (it can never clash)",
          not (AR.patch_price(s, club_id=fx.club_id, price_id=str(replacement["id"]),
                              status="retired") or {}).get("error"))
    check("...and it says what already prices that duration",
          dupe.get("existing_amount_minor") == 70000, str(dupe))
    n = s.execute(text("SELECT count(*) FROM billing.price WHERE product_id=:p AND active"),
                  {"p": str(prod)}).scalar()
    check("still exactly ONE active price", n == 1, f"{n} active prices")

    # A DIFFERENT duration is a different variation — the guard must not block a real rate card.
    other = AR.create_price(s, club_id=fx.club_id, product_id=str(prod),
                            amount_minor=40000, duration_minutes=30)
    check("a different duration is still allowed", other and not other.get("error"), str(other))

    # RETIRE then re-add is the supported way to replace a price (Remove sets active=false).
    s.execute(text("UPDATE billing.price SET active=false, status='retired' "
                   "WHERE product_id=:p AND duration_minutes=60"), {"p": str(prod)})
    again = AR.create_price(s, club_id=fx.club_id, product_id=str(prod),
                            amount_minor=75000, duration_minutes=60)
    check("after retiring the old one, the replacement IS allowed",
          again and not again.get("error"), str(again))
    from diary import pricing as PR
    live = PR.price_for(s, club_id=fx.club_id, kind="lesson", duration_minutes=60,
                        product_id=str(prod))
    check("...and the live price is the new one, not the retired one",
          live and live.get("amount_minor") == 75000, str(live))


def sc_a_rent_coach_lesson_raises_no_club_charge(s, fx):
    """A coach on a RENT agreement bills their own clients — the club must raise no charge.

    Four coaches at NextPoint pay monthly rent and invoice their clients directly. They hold their
    slots by booking lessons against THEMSELVES, and nothing read coach_agreement when deciding
    whether to bill — so each of those bookings raised a real client debt against the coach for
    their own work. R68,000 of phantom "outstanding" accumulated across four accounts, had to be
    voided by hand, and made every People and earnings figure untrustworthy until it was.

    The BOOKING is untouched — coach and court still reserved, still in the diary and in
    utilisation. Only the money stops."""
    print("\n# A rent coach's lesson raises no club charge (they bill their own clients)")
    from billing import commission as CM2

    check("a coach with no agreement is 'commission' (nothing changes by default)",
          CM2.coach_billing_model(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) == "commission")

    # Commission coach: the lesson bills, exactly as before.
    r1 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                          booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                          starts_at=iso(at(fx, 8)), ends_at=iso(at(fx, 9)),
                          settlement_mode="at_court")
    check("commission coach still raises a charge", bool(r1.get("booking", {}).get("order_id")),
          str(r1.get("booking", {}).get("order_id")))

    # Put the coach on RENT — through the SAME repo the Setup screen calls, so the screen and the
    # booking engine cannot drift apart.
    from admin import repositories as AR2
    AR2.upsert_agreement(s, club_id=fx.club_id, coach_user_id=str(fx.coach_uid),
                         rent_minor=500000, billing_model="rent")
    check("the agreement reads back as rent",
          AR2.get_agreement(s, club_id=fx.club_id,
                            coach_user_id=str(fx.coach_uid))["billing_model"] == "rent")
    check("now resolves as rent",
          CM2.coach_billing_model(s, club_id=fx.club_id, coach_user_id=fx.coach_uid) == "rent")

    # The coach books AGAINST HIMSELF — this is the case that was billing him for his own work.
    r2 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.coach_uid, role="coach",
                          booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                          starts_at=iso(at(fx, 10)), ends_at=iso(at(fx, 11)),
                          settlement_mode="at_court")
    bk2 = r2.get("booking", {})
    check("a rent coach's lesson raises NO order", not bk2.get("order_id"), str(bk2.get("order_id")))
    check("...but the booking is real and CONFIRMED", bk2.get("status") == "confirmed",
          str(bk2.get("status")))
    check("...and it still holds the coach (the slot is genuinely taken)",
          B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                           booking_type="lesson", resource_id=fx.coach_res,
                           coach_user_id=fx.coach_uid,
                           starts_at=iso(at(fx, 10)), ends_at=iso(at(fx, 11)),
                           settlement_mode="at_court").get("error") is not None)

    # NARROW BY DESIGN: booking a NAMED CLIENT still bills. "Never bill a rent coach's lessons"
    # would mean the club stops billing a real member while the coach invoices them directly —
    # nobody billed. Only the self-booking is skipped.
    rc = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.coach_uid, role="coach",
                          booked_for_user_id=fx.member, booking_type="lesson",
                          resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                          starts_at=iso(at(fx, 14)), ends_at=iso(at(fx, 15)),
                          settlement_mode="at_court")
    check("a rent coach booking a NAMED CLIENT still bills that client",
          bool(rc.get("booking", {}).get("order_id")), str(rc.get("booking", {})))

    # A COACH BOOKS LESSONS, NEVER COURTS — the "court for a mate" hole.
    cc = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.coach_uid, role="coach",
                          booking_type="court", resource_id=fx.courts[1],
                          starts_at=iso(at(fx, 16)), ends_at=iso(at(fx, 17)),
                          settlement_mode="at_court")
    check("a coach cannot book a raw court", cc.get("error") == "COACH_CANNOT_BOOK_COURT", str(cc))
    ac = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="club_admin",
                          booked_for_user_id=fx.member, booking_type="court",
                          resource_id=fx.courts[1],
                          starts_at=iso(at(fx, 16)), ends_at=iso(at(fx, 17)),
                          settlement_mode="at_court")
    check("...but an ADMIN still can (for anyone, including a coach)", ac.get("ok") is True, str(ac))

    # THE TRAP: an ONLINE settlement would have inserted the row HELD, and a hold with no order
    # behind it awaits a payment that can never arrive and lazy-expires under the coach.
    r3 = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.coach_uid, role="coach",
                          booking_type="lesson", resource_id=fx.coach_res, coach_user_id=fx.coach_uid,
                          starts_at=iso(at(fx, 12)), ends_at=iso(at(fx, 13)),
                          settlement_mode="online")
    bk3 = r3.get("booking", {})
    check("an ONLINE rent lesson is confirmed, never left held with nothing to pay",
          bk3.get("status") == "confirmed" and not bk3.get("order_id"),
          f"{bk3.get('status')} / {bk3.get('order_id')}")
    check("...and no checkout is offered", not r3.get("checkout"))

    # THE WHOLE POINT: nothing lands on the COACH's own statement. He booked two lessons against
    # himself; neither may appear as a debt against him.
    his = s.execute(text('SELECT count(*), COALESCE(sum(amount_minor),0) '
                         'FROM billing."order" WHERE club_id=:c AND user_id=:u '
                         "AND status IN ('open','awaiting_payment')"),
                    {"c": fx.club_id, "u": fx.coach_uid}).one()
    check("the COACH owes the club nothing for his own lessons", his[0] == 0 and his[1] == 0,
          f"{his[0]} orders / {his[1]} minor")


def sc_bulk_void_cancels_charges_not_just_the_document(s, fx):
    """Cancelling a wrongly-billed client means voiding the CHARGES — the invoice is only paper.

    Voiding an invoice cancels the DOCUMENT and deliberately leaves every charge owed (an invoice
    renders over live orders; it is never a second debt store). An owner voided one for R12,680, saw
    the balance unchanged, and reasonably read it as a bug. The real cleanup is per-charge, and a
    live account carried 73 of them across two months — so it has to be one action, and it has to
    keep every consequence the single-void path owns."""
    print("\n# Bulk void cancels the CHARGES (voiding the invoice only cancels the paper)")
    from billing import statement as ST3, invoicing as INV5

    ids = []
    for i in range(4):
        oid = s.execute(text('INSERT INTO billing."order" (club_id,user_id,amount_minor,'
                             "currency_code,settlement_mode,status,service_date) "
                             "VALUES (:c,:u,25000,'ZAR','monthly_account','open',CAST(:d AS date)) "
                             "RETURNING id"),
                        {"c": fx.club_id, "u": fx.member, "d": f"2026-04-{10 + i:02d}"}).scalar_one()
        s.execute(text("INSERT INTO billing.order_line (order_id,club_id,description,qty,"
                       "amount_minor) VALUES (:o,:c,'Lesson',1,25000)"),
                  {"o": str(oid), "c": fx.club_id})
        ids.append(str(oid))

    inv = INV5.issue_invoice(s, club_id=fx.club_id, user_id=fx.member, order_ids=ids,
                             kind="statement")
    before = ST3.statement(s, club_id=fx.club_id, user_id=fx.member)["total_owed_minor"]
    check("R1,000 owed before", before >= 100000, str(before))

    # VOID MEANS CANCEL (owner decision 2026-08-08). It used to void the DOCUMENT only and leave
    # every charge owed — technically right, since an invoice renders over live orders, and it read
    # as a bug: an invoice for R12,680 voided, balance unchanged. One word must not mean two things.
    keep = INV5.void_invoice(s, club_id=fx.club_id, invoice_id=inv["invoice_id"], cascade=False)
    after_doc = ST3.statement(s, club_id=fx.club_id, user_id=fx.member)["total_owed_minor"]
    check("cascade=False still voids the DOCUMENT only (the re-issue path)",
          after_doc == before and keep.get("charges_voided") == 0, f"{before} -> {after_doc}")

    # ...and the DEFAULT cancels the charges with it.
    inv_b = INV5.issue_invoice(s, club_id=fx.club_id, user_id=fx.member, order_ids=ids,
                               kind="statement")
    res_v = INV5.void_invoice(s, club_id=fx.club_id, invoice_id=inv_b["invoice_id"])
    after_cascade = ST3.statement(s, club_id=fx.club_id, user_id=fx.member)["total_owed_minor"]
    check("voiding an invoice CANCELS its charges by default",
          res_v.get("charges_voided") == 4 and after_cascade == before - 100000,
          f"{res_v} / {before} -> {after_cascade}")

    # Rebuild the four charges the rest of this scenario needs.
    ids = []
    for i in range(4):
        oid = s.execute(text('INSERT INTO billing."order" (club_id,user_id,amount_minor,'
                             "currency_code,settlement_mode,status,service_date) "
                             "VALUES (:c,:u,25000,'ZAR','monthly_account','open',CAST(:d AS date)) "
                             "RETURNING id"),
                        {"c": fx.club_id, "u": fx.member, "d": f"2026-04-{20 + i:02d}"}).scalar_one()
        s.execute(text("INSERT INTO billing.order_line (order_id,club_id,description,qty,"
                       "amount_minor) VALUES (:o,:c,'Lesson',1,25000)"),
                  {"o": str(oid), "c": fx.club_id})
        ids.append(str(oid))

    # The preview must show what the bulk void would take.
    prev = ST3.client_open_charges(s, club_id=fx.club_id, user_id=fx.member, period_label="2026-04")
    check("preview finds the 4 April charges", len(prev) == 4, str(len(prev)))

    res = ST3.void_client_charges(s, club_id=fx.club_id, user_id=fx.member,
                                  period_label="2026-04", reason="coach test account")
    check("bulk void cancels all 4", res["voided"] == 4 and res["amount_minor"] == 100000, str(res))
    check("...and the reason is recorded, not thrown away",
          s.execute(text('SELECT void_reason FROM billing."order" WHERE id=:o'),
                    {"o": ids[0]}).scalar() == "coach test account")
    after = ST3.statement(s, club_id=fx.club_id, user_id=fx.member)["total_owed_minor"]
    check("the April debt is gone", after == before - 100000, f"{before} -> {after}")

    # PERIOD SCOPE is real: a charge from another month must survive.
    other = s.execute(text('INSERT INTO billing."order" (club_id,user_id,amount_minor,currency_code,'
                           "settlement_mode,status,service_date) "
                           "VALUES (:c,:u,44000,'ZAR','monthly_account','open','2026-05-11') "
                           "RETURNING id"), {"c": fx.club_id, "u": fx.member}).scalar_one()
    s.execute(text("INSERT INTO billing.order_line (order_id,club_id,description,qty,amount_minor) "
                   "VALUES (:o,:c,'May lesson',1,44000)"), {"o": str(other), "c": fx.club_id})
    ST3.void_client_charges(s, club_id=fx.club_id, user_id=fx.member, period_label="2026-04")
    check("a charge OUTSIDE the period is untouched",
          _order(s, str(other))["status"] == "open")

    # A PAID charge is never cancelled — that is the refund path's business.
    paid = s.execute(text('INSERT INTO billing."order" (club_id,user_id,amount_minor,currency_code,'
                          "settlement_mode,status,service_date) "
                          "VALUES (:c,:u,30000,'ZAR','monthly_account','paid','2026-06-02') "
                          "RETURNING id"), {"c": fx.club_id, "u": fx.member}).scalar_one()
    ST3.void_client_charges(s, club_id=fx.club_id, user_id=fx.member)
    check("a PAID charge is never bulk-voided", _order(s, str(paid))["status"] == "paid")


def sc_abandoned_purchases_expire_by_themselves(s, fx):
    """An abandoned pack/membership checkout expires like an abandoned booking hold — and a late
    payment can still settle it.

    Lazy expiry is driven by expired BOOKING rows, so it cleans up an abandoned court/lesson order
    and voids it. A pack or membership has NO booking, so nothing ever swept those: they sat
    'awaiting_payment' for ever and were reported as outstanding. R43,960 of July 2026's "outstanding"
    was exactly this — and none of it collectable, because a pack is granted ON PAYMENT.

    Voiding must not lose a late payment: Yoco retries for 72h and reconcile sweeps 100 days, so the
    void is recorded as 'abandoned_purchase', which order_void_is_recoverable treats exactly like a
    lapsed booking hold."""
    print("\n# Abandoned pack/membership purchases expire by themselves (and stay recoverable)")
    from billing import statement as ST2
    from billing.events import order_void_is_recoverable

    plan = BN.create_plan(s, club_id=fx.club_id, service_kind="lesson", sessions_count=10,
                          price_minor=500000, duration_minutes=60, coach_user_id=fx.coach_uid,
                          label="10 lessons")
    o = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member,
                               bundle_plan_id=plan["id"], settlement_mode="online")
    oid = o["order_id"]

    n = ST2.release_abandoned_purchases(s, club_id=fx.club_id, user_id=fx.member)
    check("an IN-FLIGHT checkout is never swept", n == 0 and _order(s, oid)["status"] == "awaiting_payment")

    # Age it past the window.
    s.execute(text('UPDATE billing."order" SET created_at = now() - interval \'5 days\' '
                   "WHERE id = :o"), {"o": oid})
    n = ST2.release_abandoned_purchases(s, club_id=fx.club_id, user_id=fx.member)
    check("an ABANDONED one is voided", n == 1 and _order(s, oid)["status"] == "void",
          f"{n} / {_order(s, oid)['status']}")
    check("...and recorded as abandoned, not an admin decision",
          s.execute(text('SELECT void_reason FROM billing."order" WHERE id=:o'),
                    {"o": oid}).scalar() == "abandoned_purchase")
    check("a LATE payment may still settle it", order_void_is_recoverable(s, oid) is True)

    # An ADMIN void stays untouchable — the marker must not be handed out to everything.
    o2 = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member,
                                bundle_plan_id=plan["id"], settlement_mode="online")
    ST2.void_order(s, club_id=fx.club_id, order_id=o2["order_id"], reason="admin cancelled the sale")
    check("an ADMIN void is NOT recoverable",
          order_void_is_recoverable(s, o2["order_id"]) is False)

    # Money already taken is never swept, whatever its age.
    o3 = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member,
                                bundle_plan_id=plan["id"], settlement_mode="online")
    apply_payment_event(
        NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=o3["order_id"],
                               provider_payment_id="p_abandon_guard", amount_minor=500000,
                               currency="ZAR", status="succeeded", direction="charge",
                               club_id=str(fx.club_id), user_id=str(fx.member), raw={"t": 1}),
        session=s)
    s.execute(text('UPDATE billing."order" SET created_at = now() - interval \'9 days\' '
                   "WHERE id = :o"), {"o": o3["order_id"]})
    ST2.release_abandoned_purchases(s, club_id=fx.club_id, user_id=fx.member)
    check("a PAID order is never swept", _order(s, o3["order_id"])["status"] == "paid")


def sc_partial_payment_leaves_the_invoice_open(s, fx):
    """A part payment settles whole lines, oldest first, and the invoice stays open for the rest.

    "Full closes the invoice, partial leaves it open" — with the debt model intact. An ORDER is
    never part-settled: one debt = one order settled once, which is exactly why record_desk_payment
    refuses a short amount. So a part payment clears whole lines and the remainder stays owed, and
    the document derives "Partially paid" from its own orders rather than storing a second figure
    that could disagree. Money that cannot fill the next line is REPORTED, never silently absorbed."""
    print("\n# A part payment settles whole lines and leaves the invoice open")
    from billing import invoicing as INV4

    ids = []
    for i, amt in enumerate((50000, 30000, 20000)):        # R500, R300, R200 — oldest first
        # DISTINCT service dates: the allocation orders by DELIVERY date, and all three rows are
        # inserted in one transaction where created_at is identical for each.
        oid = s.execute(text('INSERT INTO billing."order" (club_id,user_id,amount_minor,'
                             "currency_code,settlement_mode,status,service_date) "
                             "VALUES (:c,:u,:a,'ZAR','monthly_account','open',"
                             "        CAST(:d AS date)) RETURNING id"),
                        {"c": fx.club_id, "u": fx.member, "a": amt,
                         "d": f"2026-05-{10 + i:02d}"}).scalar_one()
        s.execute(text("INSERT INTO billing.order_line (order_id,club_id,description,qty,"
                       "amount_minor) VALUES (:o,:c,:d,1,:a)"),
                  {"o": str(oid), "c": fx.club_id, "d": f"Lesson {i + 1}", "a": amt})
        ids.append(str(oid))
    inv = INV4.issue_invoice(s, club_id=fx.club_id, user_id=fx.member, order_ids=ids,
                             kind="statement")
    check("invoice totals R1,000", inv["total_minor"] == 100000, str(inv["total_minor"]))

    # Pay R800 of R1,000 → clears the R500 and R300 lines, leaves the R200.
    part = INV4.mark_invoice_paid(s, club_id=fx.club_id, invoice_id=inv["invoice_id"],
                                  provider="eft", reference="PART1", amount_minor=80000)
    check("two whole lines settled", part["settled"] == 2, str(part))
    check("collected exactly what was paid", part["collected_minor"] == 80000, str(part))
    check("R200 still outstanding", part["outstanding_minor"] == 20000, str(part))
    check("not marked fully paid", part["fully_paid"] is False, str(part))
    check("nothing left unallocated", part["unallocated_minor"] == 0, str(part))

    doc = INV4.build_invoice_document(s, invoice_id=inv["invoice_id"])
    check("the DOCUMENT reads 'Partially paid'", doc["status_label"] == "Partially paid",
          doc["status_label"])
    check("...deriving R800 paid / R200 outstanding",
          doc["paid_minor"] == 80000 and doc["outstanding_minor"] == 20000,
          f'{doc["paid_minor"]}/{doc["outstanding_minor"]}')
    settled_lines = [l for l in doc["lines"] if l["settled"]]
    check("and says WHICH lines are settled", len(settled_lines) == 2,
          str([(l["description"], l["state"]) for l in doc["lines"]]))

    # An amount that cannot fill the next line is reported, never silently absorbed.
    odd = INV4.mark_invoice_paid(s, club_id=fx.club_id, invoice_id=inv["invoice_id"],
                                 provider="cash", amount_minor=5000)
    check("R50 against a R200 line settles nothing", odd["settled"] == 0, str(odd))
    check("...and is reported back as unallocated", odd["unallocated_minor"] == 5000, str(odd))

    # Paying the rest closes it.
    rest = INV4.mark_invoice_paid(s, club_id=fx.club_id, invoice_id=inv["invoice_id"],
                                  provider="eft", reference="PART2", amount_minor=20000)
    check("the last line settles", rest["settled"] == 1 and rest["fully_paid"], str(rest))
    doc2 = INV4.build_invoice_document(s, invoice_id=inv["invoice_id"])
    check("the DOCUMENT now reads 'Paid'", doc2["status_label"] == "Paid", doc2["status_label"])

    # WRITE-OFF closes a line without money, and the document must say so rather than show it unpaid.
    w = s.execute(text('INSERT INTO billing."order" (club_id,user_id,amount_minor,currency_code,'
                       "settlement_mode,status) VALUES (:c,:u,15000,'ZAR','monthly_account','open') "
                       "RETURNING id"), {"c": fx.club_id, "u": fx.member}).scalar_one()
    s.execute(text("INSERT INTO billing.order_line (order_id,club_id,description,qty,amount_minor) "
                   "VALUES (:o,:c,'Goodwill lesson',1,15000)"), {"o": str(w), "c": fx.club_id})
    inv2 = INV4.issue_invoice(s, club_id=fx.club_id, user_id=fx.member, order_ids=[str(w)],
                              kind="statement")
    ST.void_order(s, club_id=fx.club_id, order_id=str(w), write_off=True, reason="goodwill")
    doc3 = INV4.build_invoice_document(s, invoice_id=inv2["invoice_id"])
    check("a written-off line is flagged, not left looking unpaid",
          doc3["lines"][0]["written_off"] is True, str(doc3["lines"][0]))
    check("...and the invoice owes nothing", doc3["outstanding_minor"] == 0,
          str(doc3["outstanding_minor"]))
    # A fully written-off invoice must not read "Paid" — nobody paid anything.
    check("...and reads Cancelled, never Paid", doc3["status_label"] == "Cancelled",
          doc3["status_label"])
    check("...with the write-off shown as the adjustment",
          doc3["adjustments_minor"] == 15000 and doc3["billed_now_minor"] == 0, str(doc3))

    # A DISCOUNT APPLIED AFTER ISSUE MUST STILL RECONCILE ON THE PAGE. Line amounts freeze at issue
    # (an invoice is immutable) while paid/outstanding derive live, so discounting a charge later
    # left the document contradicting itself: total R600, paid R0, outstanding R500, and nothing
    # explaining the missing R100.
    d = s.execute(text('INSERT INTO billing."order" (club_id,user_id,amount_minor,currency_code,'
                       "settlement_mode,status) VALUES (:c,:u,60000,'ZAR','monthly_account','open') "
                       "RETURNING id"), {"c": fx.club_id, "u": fx.member}).scalar_one()
    s.execute(text("INSERT INTO billing.order_line (order_id,club_id,description,qty,amount_minor) "
                   "VALUES (:o,:c,'Lesson',1,60000)"), {"o": str(d), "c": fx.club_id})
    inv3 = INV4.issue_invoice(s, club_id=fx.club_id, user_id=fx.member, order_ids=[str(d)],
                              kind="statement")
    ST.discount_order(s, club_id=fx.club_id, order_id=str(d), discount_minor=10000,
                      reason="goodwill")
    doc4 = INV4.build_invoice_document(s, invoice_id=inv3["invoice_id"])
    check("the frozen line still shows what was issued", doc4["lines"][0]["amount_minor"] == 60000)
    check("...the adjustment names the discount", doc4["adjustments_minor"] == 10000, str(doc4))
    check("...and the page RECONCILES: total - adjustments = paid + outstanding",
          doc4["billed_now_minor"] == doc4["paid_minor"] + doc4["outstanding_minor"],
          f'{doc4["billed_now_minor"]} vs {doc4["paid_minor"]}+{doc4["outstanding_minor"]}')


def sc_a_court_used_without_a_booking_is_found_and_charged_once(s, fx):
    """THE COURT AUDIT. A lesson a coach never enters is the one thing the diary has no row for, so a
    reviewer records what he SAW on court: a booked session is verified (or marked not seen), and a
    court in use with no booking becomes an 'unbooked' entry. The month-end recon puts booked and seen
    side by side, and an ADMIN can charge the R500 penalty — once, as a coach-ledger adjustment dated
    on the day it happened, so it reaches the coach's statement with no second money store."""
    print("\n# Court audit: verify a booked session, record an UNBOOKED one, charge the penalty once")
    from admin import timesheet as TS

    if not s.execute(text("SELECT 1 FROM iam.coach_profile WHERE club_id = :c AND user_id = :u"),
                     {"c": fx.club_id, "u": fx.coach_uid}).first():
        s.execute(text("INSERT INTO iam.coach_profile (club_id, user_id) VALUES (:c, :u)"),
                  {"c": fx.club_id, "u": fx.coach_uid})
    yday = (datetime.now(JHB) - timedelta(days=1)).date()
    day, month = yday.isoformat(), yday.strftime("%Y-%m")
    start = datetime(yday.year, yday.month, yday.day, 8, 0, tzinfo=JHB)
    bid = s.execute(
        text("INSERT INTO diary.booking (club_id, booking_type, resource_id, coach_user_id, starts_at, "
             "ends_at, status, booked_by_user_id) VALUES (:c, 'lesson', :r, :u, :s, :e, 'completed', :m) "
             "RETURNING id"),
        {"c": fx.club_id, "r": fx.coach_res, "u": fx.coach_uid, "s": start,
         "e": start + timedelta(hours=1), "m": fx.member}).scalar_one()

    # ---- access: an admin always; anyone else only once an admin lists them ------------------
    check("an ordinary member may NOT audit",
          not TS.can_audit(s, club_id=fx.club_id, user_id=fx.member, role="member"))
    check("an admin always may", TS.can_audit(s, club_id=fx.club_id, user_id=fx.member, role="club_admin"))
    TS.set_auditor(s, club_id=fx.club_id, user_id=fx.member, allowed=True)
    check("a listed reviewer may — without becoming an admin",
          TS.can_audit(s, club_id=fx.club_id, user_id=fx.member, role="coach"))

    # ---- a BOOKED session: seen, or not ----------------------------------------------------
    d = TS.day(s, club_id=fx.club_id, coach_user_id=fx.coach_uid, date=day)
    mine = [x for x in d["sessions"] if x["ref_id"] == str(bid)]
    check("the booked lesson shows on the coach's day, not yet reviewed",
          len(mine) == 1 and mine[0]["verdict"] is None, str(d["sessions"]))
    TS.set_verdict(s, club_id=fx.club_id, kind="lesson", ref_id=bid, verdict="verified")
    TS.set_verdict(s, club_id=fx.club_id, kind="lesson", ref_id=bid, verdict="not_seen")
    d = TS.day(s, club_id=fx.club_id, coach_user_id=fx.coach_uid, date=day)
    check("re-marking REPLACES the verdict (one per session, never stacked)",
          [x["verdict"] for x in d["sessions"] if x["ref_id"] == str(bid)] == ["not_seen"]
          and s.execute(text("SELECT count(*) FROM diary.timesheet_entry WHERE booking_id = :b"),
                        {"b": bid}).scalar() == 1)
    check("a session of ANOTHER club can't be marked",
          TS.set_verdict(s, club_id="00000000-0000-0000-0000-000000000000", kind="lesson",
                         ref_id=bid, verdict="verified").get("error") == "NOT_FOUND")

    # ---- court use with NO booking ---------------------------------------------------------
    clash = TS.add_unbooked(s, club_id=fx.club_id, coach_user_id=fx.coach_uid, date=day,
                            start_time="08:30", duration_minutes=60)
    check("time he DID book is refused as 'unbooked' (verify it instead — no false penalty)",
          clash.get("error") == "ALREADY_BOOKED", str(clash))
    future = TS.add_unbooked(s, club_id=fx.club_id, coach_user_id=fx.coach_uid,
                             date=(datetime.now(JHB) + timedelta(days=2)).date().isoformat(),
                             start_time="10:00", duration_minutes=60)
    check("court use can't be recorded before it happens", future.get("error") == "IN_THE_FUTURE", str(future))
    ub = TS.add_unbooked(s, club_id=fx.club_id, coach_user_id=fx.coach_uid, date=day,
                         start_time="11:00", duration_minutes=90, note="seen on camera 2")
    check("an unbooked 90 minutes is recorded", ub.get("ok"), str(ub))

    r = TS.recon(s, club_id=fx.club_id, month=month)
    row = next((c for c in r["coaches"] if c["coach_user_id"] == str(fx.coach_uid)), {})
    check("the recon counts it: 1 unbooked, 90 min, penalty still pending",
          row.get("unbooked") == 1 and row.get("unbooked_minutes") == 90
          and row.get("penalties_pending") == 1 and row.get("penalties_minor") == 0, str(row))
    check("...beside the booked work and its verdict", row.get("booked", 0) >= 1 and row.get("not_seen") == 1,
          str(row))

    # ---- the penalty: ONCE, on the coach's ledger, in the month it happened ----------------
    def _ledger():
        return int(s.execute(text("SELECT COALESCE(SUM(amount_minor),0) FROM billing.coach_ledger "
                                  "WHERE club_id = :c AND coach_user_id = :u AND ref_type = 'timesheet'"),
                             {"c": fx.club_id, "u": fx.coach_uid}).scalar())
    before = CM.coach_settlement(s, club_id=fx.club_id, coach_user_id=str(fx.coach_uid),
                                 month=month)["settlement"]["due_now_minor"]
    p1 = TS.charge_penalty(s, club_id=fx.club_id, entry_id=ub["id"])
    p2 = TS.charge_penalty(s, club_id=fx.club_id, entry_id=ub["id"])
    check("the penalty is R500, owed BY the coach", p1.get("penalty_minor") == 50000 and _ledger() == -50000,
          f"{p1} ledger={_ledger()}")
    check("a second click charges nothing more", p2.get("already") is True and _ledger() == -50000, str(p2))
    after = CM.coach_settlement(s, club_id=fx.club_id, coach_user_id=str(fx.coach_uid),
                                month=month)["settlement"]["due_now_minor"]
    check("...and it comes off what he is due for THAT month", after == before - 50000, f"{before} -> {after}")
    check("a charged entry can no longer be removed",
          TS.remove_unbooked(s, club_id=fx.club_id, entry_id=ub["id"]).get("error") == "PENALTY_CHARGED")
    r2 = TS.recon(s, club_id=fx.club_id, month=month)
    row2 = next((c for c in r2["coaches"] if c["coach_user_id"] == str(fx.coach_uid)), {})
    check("the recon shows it charged, nothing pending",
          row2.get("penalties_minor") == 50000 and row2.get("penalties_pending") == 0, str(row2))


def sc_an_invoice_can_be_found_by_its_number_without_knowing_the_client(s, fx):
    """An EFT arrives quoting an invoice NUMBER and nothing else. The only invoice list was the one
    on a client's own record — so to receipt it the owner first had to know whose it was, which is
    exactly what the bank line doesn't say. list_invoices is ONE reader for both shapes: a client's
    (user_id given, unchanged) and the club's (no user_id — Money -> Invoices), searchable by number
    or name, narrowed to what still wants money. Marking it paid from there is the SAME core."""
    print("\n# Receipting queue: find an invoice by NUMBER across the club, then mark it paid")
    from billing import invoicing as INVQ

    def _owed(amount):
        oid = s.execute(text('INSERT INTO billing."order" (club_id,user_id,amount_minor,'
                             "currency_code,settlement_mode,status) "
                             "VALUES (:c,:u,:a,'ZAR','monthly_account','open') RETURNING id"),
                        {"c": fx.club_id, "u": fx.member, "a": amount}).scalar_one()
        s.execute(text("INSERT INTO billing.order_line (order_id,club_id,description,qty,"
                       "amount_minor) VALUES (:o,:c,'Lesson',1,:a)"),
                  {"o": str(oid), "c": fx.club_id, "a": amount})
        return str(oid)

    a = INVQ.issue_invoice(s, club_id=fx.club_id, user_id=fx.member, order_ids=[_owed(30000)])
    b = INVQ.issue_invoice(s, club_id=fx.club_id, user_id=fx.member, order_ids=[_owed(45000)])
    check("two invoices issued", a.get("ok") and b.get("ok"), f"{a} {b}")
    num_b = b["invoice_number"]

    club = INVQ.list_invoices(s, club_id=fx.club_id, unpaid_only=True)
    ids = {x["invoice_id"] for x in club}
    check("the club-wide list (no client given) holds both", {a["invoice_id"], b["invoice_id"]} <= ids,
          f"{len(club)} rows")
    row_b = next((x for x in club if x["invoice_id"] == b["invoice_id"]), {})
    check("...each row says WHOSE it is", row_b.get("user_id") == str(fx.member)
          and bool(row_b.get("client_name")), str(row_b.get("client_name")))
    check("...and carries the orders it still wants paid", len(row_b.get("open_order_ids") or []) == 1,
          str(row_b.get("open_order_ids")))
    check("...and a coaches list (empty here — these charges belong to no lesson or class)",
          row_b.get("coaches") == [], str(row_b.get("coaches")))

    hit = INVQ.list_invoices(s, club_id=fx.club_id, q=num_b)
    check("searching the NUMBER finds exactly that invoice",
          [x["invoice_id"] for x in hit] == [b["invoice_id"]], str([x["number"] for x in hit]))
    check("a number that doesn't exist finds nothing",
          INVQ.list_invoices(s, club_id=fx.club_id, q="NO-SUCH-INVOICE-9999") == [])
    email = s.execute(text('SELECT email FROM iam."user" WHERE id = :u'), {"u": fx.member}).scalar()
    by_client = {x["invoice_id"] for x in INVQ.list_invoices(s, club_id=fx.club_id, q=email)}
    check("searching the client finds theirs", {a["invoice_id"], b["invoice_id"]} <= by_client)
    check("another club sees none of it",
          INVQ.list_invoices(s, club_id="00000000-0000-0000-0000-000000000000", q=num_b) == [])

    # Receipt it from the queue — the same core the client record uses — and it leaves the queue.
    paid = INVQ.mark_invoice_paid(s, club_id=fx.club_id, invoice_id=b["invoice_id"],
                                  provider="eft", reference=num_b)
    check("marked paid from the queue", paid.get("fully_paid"), str(paid))
    after = {x["invoice_id"] for x in INVQ.list_invoices(s, club_id=fx.club_id, unpaid_only=True)}
    check("a paid invoice drops out of 'unpaid'", b["invoice_id"] not in after)
    check("...while the unpaid one stays", a["invoice_id"] in after)
    everything = {x["invoice_id"]: x for x in INVQ.list_invoices(s, club_id=fx.club_id)}
    check("...and 'all' still shows it, as Paid",
          (everything.get(b["invoice_id"]) or {}).get("status_label") == "Paid",
          str((everything.get(b["invoice_id"]) or {}).get("status_label")))
    mine = INVQ.list_invoices(s, club_id=fx.club_id, user_id=fx.member)
    check("the client's own list is unchanged by all this (same reader)",
          {a["invoice_id"], b["invoice_id"]} <= {x["invoice_id"] for x in mine})

    # A CANCELLED DEBT IS NOT A RECEIVABLE. Every way a charge stops being owed without money
    # arriving must take its invoice off the queue — and must not then read as "Paid".
    from billing.statement import void_order as _void
    o_void, o_woff, o_doc, o_half_a, o_half_b = (_owed(10000), _owed(11000), _owed(12000),
                                                 _owed(13000), _owed(14000))
    inv = {k: INVQ.issue_invoice(s, club_id=fx.club_id, user_id=fx.member, order_ids=ids)
           for k, ids in (("void", [o_void]), ("woff", [o_woff]), ("doc", [o_doc]),
                          ("half", [o_half_a, o_half_b]))}
    _void(s, club_id=fx.club_id, order_id=o_void)
    _void(s, club_id=fx.club_id, order_id=o_woff, write_off=True)
    INVQ.void_invoice(s, club_id=fx.club_id, invoice_id=inv["doc"]["invoice_id"])
    _void(s, club_id=fx.club_id, order_id=o_half_a)          # one line cancelled, one still owed
    queue = {x["invoice_id"]: x for x in INVQ.list_invoices(s, club_id=fx.club_id, unpaid_only=True)}
    for k, why in (("void", "its charge was VOIDED"), ("woff", "its charge was WRITTEN OFF"),
                   ("doc", "the invoice itself was voided")):
        check(f"an invoice leaves the queue when {why}", inv[k]["invoice_id"] not in queue)
    half = queue.get(inv["half"]["invoice_id"]) or {}
    check("a half-cancelled invoice stays, owing only the live line",
          half.get("outstanding_minor") == 14000, str(half.get("outstanding_minor")))
    check("...and is 'Unpaid', not 'Partially paid' — nothing was PAID",
          half.get("status_label") == "Unpaid", str(half.get("status_label")))
    full = {x["invoice_id"]: x["status_label"] for x in INVQ.list_invoices(s, club_id=fx.club_id)}
    check("a voided charge reads 'Cancelled', never 'Paid'",
          full.get(inv["void"]["invoice_id"]) == "Cancelled", str(full.get(inv["void"]["invoice_id"])))
    check("a written-off charge reads 'Cancelled', never 'Paid'",
          full.get(inv["woff"]["invoice_id"]) == "Cancelled", str(full.get(inv["woff"]["invoice_id"])))
    check("a voided document reads 'Void'", full.get(inv["doc"]["invoice_id"]) == "Void")


def sc_one_payment_one_receipt(s, fx):
    """Settling a multi-line invoice sends ONE receipt, not one per line.

    mark_invoice_paid loops every order the invoice covers and calls record_desk_payment on each;
    each emits payment_succeeded, and the notification engine turned each of those into an email. A
    12-lesson month therefore sent the client TWELVE "Booking confirmed" emails for ONE EFT, and the
    owner had to receipt each payment by hand. The events must all still fire (usage feed, Klaviyo,
    the offline-conversion recorder read them) — only the client-facing noise stops, so the
    suppression lives in notifications.deliver, not at the producer."""
    print("\n# One payment, one receipt (a multi-line invoice settles with ONE email)")
    from billing import invoicing as INV3
    from marketing_crm import notifications as NT

    ids = []
    for i in range(4):
        oid = s.execute(text('INSERT INTO billing."order" (club_id,user_id,amount_minor,'
                             "currency_code,settlement_mode,status) "
                             "VALUES (:c,:u,20000,'ZAR','monthly_account','open') RETURNING id"),
                        {"c": fx.club_id, "u": fx.member}).scalar_one()
        s.execute(text("INSERT INTO billing.order_line (order_id,club_id,description,qty,"
                       "amount_minor) VALUES (:o,:c,:d,1,20000)"),
                  {"o": str(oid), "c": fx.club_id, "d": f"Lesson {i + 1}"})
        ids.append(str(oid))

    res = INV3.issue_invoice(s, club_id=fx.club_id, user_id=fx.member, order_ids=ids,
                             kind="statement")
    check("invoice covers 4 lines", res.get("ok") and res["total_minor"] == 80000, str(res))

    with _EmitRecorder() as rec:
        paid = INV3.mark_invoice_paid(s, club_id=fx.club_id, invoice_id=res["invoice_id"],
                                      provider="eft", reference="FNB123")
        succeeded = rec.of("payment_succeeded")
        receipts = rec.of("invoice_paid")
    check("all 4 orders settled", paid.get("settled") == 4, str(paid))
    check("the batch reports what it collected", paid.get("collected_minor") == 80000, str(paid))
    check("every order still emits payment_succeeded (the feed is intact)",
          len(succeeded) == 4, f"got {len(succeeded)}")
    check("...each naming its settlement batch",
          all(e.get("settlement_batch") == res["invoice_id"] for e in succeeded),
          str([e.get("settlement_batch") for e in succeeded]))
    check("exactly ONE receipt event", len(receipts) == 1, f"got {len(receipts)}")
    check("...stating the FULL amount, which no single order knows",
          receipts and receipts[0].get("amount_minor") == 80000, str(receipts))
    check("...and how many lines it covered", receipts and receipts[0].get("lines") == 4)

    # The suppression must live in the NOTIFIER (so the event still reaches the CRM/ads feed), and
    # it must be the BATCH KEY doing it — not some unrelated reason the notification was dropped.
    payload = dict(succeeded[0])
    batched = NT.deliver(s, club_id=fx.club_id, user_id=fx.member,
                         kind="payment_succeeded", ctx=payload)
    check("a batched payment produces NO client notification", batched is None, str(batched))
    payload.pop("settlement_batch", None)
    lone = NT.deliver(s, club_id=fx.club_id, user_id=fx.member,
                      kind="payment_succeeded", ctx=payload)
    check("...while the SAME payment without a batch still notifies (it is the batch key)",
          lone is not None, str(lone))

    # A double-click settles nothing more and must not re-send the receipt.
    with _EmitRecorder() as rec2:
        again = INV3.mark_invoice_paid(s, club_id=fx.club_id, invoice_id=res["invoice_id"],
                                       provider="eft", reference="FNB123")
        check("a re-click settles nothing", again.get("settled") in (0, None), str(again))
        check("...and sends no second receipt", len(rec2.of("invoice_paid")) == 0)


def sc_buy_click_never_mints_a_duplicate_debt(s, fx):
    """Tapping "Buy" twice must RE-OFFER the same unpaid order, not raise a second debt.

    Production carried FIVE identical R5,000 pack orders for one member on one day (and five pending
    wallets behind them): create_bundle_order/create_membership_order INSERTed unconditionally, with
    no reuse guard — the same defect as the documented Yoco one, except the duplicate is a DEBT, not
    a checkout. R43,960 of July's "outstanding" was this, and it is not even collectable: a pack is
    granted ON PAYMENT, so an unpaid cluster means the member owns nothing and owes nothing. It was
    a failed sale being reported as a receivable."""
    print("\n# A repeated 'Buy' re-offers the SAME unpaid order (packs AND memberships)")
    plan = BN.create_plan(s, club_id=fx.club_id, service_kind="lesson", sessions_count=10,
                          price_minor=500000, duration_minutes=60, coach_user_id=fx.coach_uid,
                          label="10 lessons")

    o1 = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member,
                                bundle_plan_id=plan["id"], settlement_mode="online")
    o2 = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member,
                                bundle_plan_id=plan["id"], settlement_mode="online")
    check("2nd Buy returns the SAME order", o1["order_id"] == o2["order_id"],
          f"{o1['order_id']} vs {o2['order_id']}")
    check("2nd Buy is flagged reused", o2.get("reused") is True)
    n = s.execute(text('SELECT count(*) FROM billing."order" WHERE club_id=:c AND user_id=:u '
                       "AND status='awaiting_payment'"), {"c": fx.club_id, "u": fx.member}).scalar()
    check("ONE debt, not two", n == 1, f"{n} awaiting_payment orders")
    w = s.execute(text("SELECT count(*) FROM billing.token_wallet WHERE order_id=:o"),
                  {"o": o1["order_id"]}).scalar()
    check("ONE pending wallet behind it", w == 1, f"{w} wallets")

    # A DIFFERENT pack is a different purchase — reuse must not collapse two real intents into one.
    other = BN.create_plan(s, club_id=fx.club_id, service_kind="lesson", sessions_count=5,
                           price_minor=275000, duration_minutes=60, coach_user_id=fx.coach_uid,
                           label="5 lessons")
    o3 = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member,
                                bundle_plan_id=other["id"], settlement_mode="online")
    check("a DIFFERENT pack still raises its own order", o3["order_id"] != o1["order_id"])

    # An OWED (at_court) purchase is a real debt and activates immediately — never re-offered, or a
    # second pack would be handed out for one payment.
    o4 = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member,
                                bundle_plan_id=plan["id"], settlement_mode="at_court")
    o5 = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member,
                                bundle_plan_id=plan["id"], settlement_mode="at_court")
    check("an OWED purchase is never reused (two real packs)", o4["order_id"] != o5["order_id"])
    check("...and both granted their wallet", o4.get("activated") and o5.get("activated"))

    # Once the member PAYS, the next Buy is a genuine second purchase.
    apply_payment_event(
        NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=o1["order_id"],
                               provider_payment_id="p_dupe_guard_1", amount_minor=500000,
                               currency="ZAR", status="succeeded", direction="charge",
                               club_id=str(fx.club_id), user_id=str(fx.member), raw={"t": 1}),
        session=s)
    o6 = BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member,
                                bundle_plan_id=plan["id"], settlement_mode="online")
    check("after payment, a new Buy raises a NEW order", o6["order_id"] != o1["order_id"])

    # MEMBERSHIP takes the identical path — one process, not two behaviours.
    prod = s.execute(text("INSERT INTO billing.product (club_id,kind,name) "
                          "VALUES (:c,'membership','Dup test') RETURNING id"),
                     {"c": fx.club_id}).scalar_one()
    pr = s.execute(text("INSERT INTO billing.price (club_id,product_id,audience,amount_minor,"
                        "currency_code,unit,term_months,label,active,status) "
                        "VALUES (:c,:p,'any',132000,'ZAR','per_month',1,'Unlimited',true,'active') "
                        "RETURNING id"), {"c": fx.club_id, "p": prod}).scalar_one()
    m1 = MB.create_membership_order(s, club_id=fx.club_id, user_id=fx.member,
                                    price_id=str(pr), settlement_mode="online")
    m2 = MB.create_membership_order(s, club_id=fx.club_id, user_id=fx.member,
                                    price_id=str(pr), settlement_mode="online")
    check("membership: 2nd Buy returns the SAME order", m1["order_id"] == m2["order_id"])
    subs = s.execute(text("SELECT count(*) FROM billing.membership_subscription WHERE order_id=:o"),
                     {"o": m1["order_id"]}).scalar()
    check("membership: ONE placeholder subscription", subs == 1, f"{subs} subscriptions")


# ---------------------------------------------------------------------------
# SEAT MONEY — the community seat rule, seen from the BILLING side.
#
# The seat rule's whole claim is that it invents no debt store: a seat raises a real
# billing."order" through the existing interface, and therefore reaches the client statement,
# Client-360, month-end and Club earnings "with no extra work". That claim had never been asserted
# from this harness — before 2026-08-11 the word "seat" appeared here twice, incidentally. Every
# seat scenario lived in the DIARY harness, which proves the split ARITHMETIC and says nothing
# about whether the money then reconciles anywhere a human actually looks.
# ---------------------------------------------------------------------------

def _seat_club_on(s, fx, *, pct=50, rounding="up_10"):
    from community import repositories as crepo
    crepo.save_settings(s, club_id=fx.club_id,
                        fields={"community_enabled": True, "seat_rule_enforced": True,
                                "seat_share_pct": pct, "seat_rounding": rounding})


def _member_is_covered(s, fx):
    """Give the fixture member a live membership.

    Without this their OWN seat is un-covered and billed a share as well — correct behaviour (two
    PAYG players pay a share each) but not what these scenarios are about. They are about a MEMBER
    plus a guest: the member covered, the whole charge on the guest. That is the leak the seat rule
    exists to close, and it is only visible when the member really is covered."""
    s.execute(text("INSERT INTO billing.membership_subscription (club_id, user_id, status, provider, "
                   "current_period_end) VALUES (:c,:u,'active','manual', CURRENT_DATE + 30)"),
              {"c": fx.club_id, "u": fx.member})


def _court_is_desk_paid(s, fx):
    """Put the court on desk terms for a seat scenario.

    A seat billed ONLINE sits at `awaiting_payment`, which the statement fold EXCLUDES on purpose —
    an abandoned checkout is not a debt, and counting it would put money on a client's statement
    that nobody ever agreed to owe. To assert that a seat debt REACHES the statement it has to be a
    real owed debt, which is the at-court/monthly path."""
    # CSV text, not text[] — a list here stores something that matches no mode, and the court
    # quietly stays on whatever it had.
    s.execute(text("UPDATE billing.product SET payment_modes = :m WHERE id = :p"),
              {"m": "at_court", "p": str(fx.court_product)})


def _game_with_a_guest(s, fx, guest, *, hour=9, settlement="at_court"):
    """A member's court booking, opened as a game, with `guest` in the second seat and the seat
    money applied. Returns the booking id."""
    from community import seats as CS
    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="court", resource_id=fx.courts[0],
                         settlement_mode=settlement,
                         starts_at=iso(at(fx, hour)), ends_at=iso(at(fx, hour + 1)),
                         seats=2, play_format="singles", visibility="open")
    if not r.get("ok"):
        raise AssertionError("fixture booking failed: %s" % (r,))
    bid = r["booking"]["id"]
    s.execute(text("INSERT INTO diary.booking_party (booking_id, club_id, user_id, party_role, "
                   "       seat_status, joined_at) VALUES (:b,:c,:u,'player','held',now())"),
              {"b": str(bid), "c": str(fx.club_id), "u": str(guest)})
    CS.apply_seat_orders(s, club_id=fx.club_id, booking_id=bid)
    return bid


def _seat_orders(s, bid):
    return [dict(r) for r in s.execute(
        text('SELECT bp.user_id, o.user_id AS order_user_id, bp.share_minor, bp.covered, '
             '       o.id AS order_id, o.amount_minor, o.settlement_mode, o.status '
             '  FROM diary.booking_party bp '
             '  JOIN billing."order" o ON o.id = bp.order_id WHERE bp.booking_id = :b'),
        {"b": str(bid)}).mappings().all()]


def _reconciles(f):
    """The ONE identity every money screen in the platform agrees on:

        Billed - Discount - Written-off = Invoiced = Paid + Outstanding + Refunded

    The REFUNDED term is easy to leave off and this assertion originally did, which made a correct
    fold look broken the moment money went back: a fully refunded order reports billed 8000,
    invoiced 8000, paid 0, outstanding 0 — because status 'refunded' is deliberately in NEITHER the
    paid nor the outstanding bucket. `CRMUI.statementFold` has always known this; it computes
    `reversed = billed - paid - owe` and prints "... refunded or written off this month" precisely
    so the reader is not left with a puzzle. Assert what the platform actually reconciles on, or a
    scenario becomes an argument for "fixing" code that is right."""
    return (int(f["billed_minor"]) - int(f["discount_minor"]) - int(f["written_off_minor"])
            == int(f["invoiced_minor"])
            and int(f["invoiced_minor"]) == int(f["paid_minor"]) + int(f["outstanding_minor"])
                                            + int(f["refunded_minor"]))


def sc_a_seat_debt_reaches_the_statement_and_the_fold_reconciles(s, fx):
    """A SEAT IS A DEBT LIKE ANY OTHER — and the fold it lands in still balances.

    This is the load-bearing claim of the whole seat rule: seats raise real orders through the
    existing interface, so they appear on the client statement and in Client-360 with no new code.
    A claim that has never been asserted is a hope. It is asserted here against the ONE identity
    every money screen reconciles on:

        Billed - Discount - Written-off = Invoiced = Paid + Outstanding

    If a seat order ever lands outside that identity the client's own statement stops adding up and
    the admin cockpit quietly disagrees with it — a failure that looks like a rounding argument
    until somebody reconciles a month by hand."""
    print("\n# a guest's seat is a real debt: it reaches the statement and the 360 fold balances")
    from client360.repositories import _statement_fold
    _seat_club_on(s, fx)
    _member_is_covered(s, fx)
    _court_is_desk_paid(s, fx)
    guest = _mk_user(s, "seat_guest@bill.test", "Guesty")

    bid = _game_with_a_guest(s, fx, guest, hour=9)
    rows = _seat_orders(s, bid)
    charged = [r for r in rows if not r["covered"]]
    check("exactly ONE seat is charged — the member's own is covered by their membership",
          len(charged) == 1, str(rows))
    check("...for ONE SHARE - R80 (50% of R150, rounded up to R10)",
          bool(charged) and int(charged[0]["amount_minor"]) == 8000, str(rows))
    # Assert the ORDER's owner, not the SEAT's. The seat is the guest's by construction, so
    # comparing bp.user_id proves nothing; who the debt BELONGS TO is o.user_id, and that is the
    # whole question — a share billed to the member who booked would recreate the very leak.
    check("...and the DEBT belongs to the guest, not to the member who booked",
          bool(charged) and str(charged[0]["order_user_id"]) == str(guest), str(rows))

    fold = _statement_fold(s, club_id=fx.club_id, user_id=guest)
    check("the seat is BILLED on the guest's own statement",
          int(fold["billed_minor"]) == 8000, str(fold))
    check("...and it is OUTSTANDING, not silently settled",
          int(fold["outstanding_minor"]) == 8000, str(fold))
    check("THE FOLD RECONCILES: billed - discount - written off = invoiced = paid + outstanding",
          _reconciles(fold), str(fold))


def sc_refunding_a_seat_restores_the_split(s, fx):
    """A REFUNDED SEAT MUST NOT LEAVE A PHANTOM PAYER — one of the two scenarios this lane has owed
    since it was built.

    A seat paid and then refunded is, commercially, a seat nobody has paid for. If the refund leaves
    the ORDER looking paid, the client's statement claims money they no longer hold and the club's
    collected figure counts cash it has given back. Both are silent, and both are the kind of thing
    only discovered when a month is reconciled by hand."""
    print("\n# refunding a seat: the money goes back and the statement follows it")
    from client360.repositories import _statement_fold
    _seat_club_on(s, fx)
    _member_is_covered(s, fx)
    _court_is_desk_paid(s, fx)
    guest = _mk_user(s, "seat_refund@bill.test", "Refundy")

    bid = _game_with_a_guest(s, fx, guest, hour=11)
    charged = [r for r in _seat_orders(s, bid) if not r["covered"]]
    check("the guest owes one share",
          len(charged) == 1 and int(charged[0]["amount_minor"]) == 8000, str(charged))
    oid = charged[0]["order_id"]

    # An at-court seat is settled at the desk — the same path a club actually uses, and the one
    # every gateway funnels through.
    O.record_desk_payment(s, club_id=fx.club_id, order_id=oid, amount_minor=8000,
                          provider="cash", provider_payment_id="RCPT-SEAT-1", user_id=guest)
    check("the seat is PAID", _order(s, oid)["status"] == "paid", str(_order(s, oid)))
    paid_fold = _statement_fold(s, club_id=fx.club_id, user_id=guest)
    check("...and the guest's statement shows it paid with nothing outstanding",
          int(paid_fold["paid_minor"]) == 8000 and int(paid_fold["outstanding_minor"]) == 0,
          str(paid_fold))

    apply_payment_event(NormalizedPaymentEvent(
        provider="cash", kind="refunded", order_ref=str(oid),
        provider_payment_id="rf_seat_1", amount_minor=8000, currency="ZAR",
        status="succeeded", direction="refund", club_id=str(fx.club_id),
        user_id=str(guest)), session=s)

    after = _order(s, oid)
    check("the order is no longer PAID once the money went back",
          after["status"] != "paid", str(after))
    fold = _statement_fold(s, club_id=fx.club_id, user_id=guest)
    check("THE FOLD STILL RECONCILES after the refund (the refunded term carries it)",
          _reconciles(fold), str(fold))
    check("...and the money shows as REFUNDED, not quietly dropped",
          int(fold["refunded_minor"]) == 8000, str(fold))
    check("...and the statement does not still claim the refunded money as paid",
          int(fold["paid_minor"]) == 0, str(fold))


def sc_a_collapsed_seat_respects_the_courts_payment_modes(s, fx):
    """A CARD-ONLY COURT CANNOT COLLAPSE INTO AN UNPAYABLE DEBT — the second owed scenario.

    At the cutoff an unfilled seat becomes the booker's to pay for. That charge has to be payable BY
    THE RULES OF THE SERVICE IT BELONGS TO: on a court sold online-only, raising an `at_court` debt
    creates money the club has no way to collect and the member has no way to settle. It would sit
    on the statement forever, and it is exactly the shape `billing.bundles.allowed_purchase_modes`
    was written to prevent for packs.

    Deliberately strict about which mode is FORBIDDEN and loose about which is chosen: the club may
    reasonably decide the collapse is online, or refuse it outright, but it may never be a desk debt
    on a service that has no desk."""
    print("\n# a collapsed seat on a card-only court is never an unpayable at-court debt")
    from community import seats as CS
    _seat_club_on(s, fx)
    s.execute(text("UPDATE billing.product SET payment_modes = :m WHERE id = :p"),
              {"m": "online", "p": str(fx.court_product)})

    r = B.create_booking(s, club_id=fx.club_id, booked_by_user_id=fx.member, role="member",
                         booking_type="court", resource_id=fx.courts[0],
                         settlement_mode="online",
                         starts_at=iso(at(fx, 13)), ends_at=iso(at(fx, 14)),
                         seats=2, play_format="singles", visibility="open")
    check("the game is created on a card-only court", r.get("ok"), str(r))
    bid = r["booking"]["id"]

    res = CS.collapse_open_seats(s, club_id=fx.club_id, booking_id=bid,
                                 now=at(fx, 13) - timedelta(minutes=30))
    modes = [str(x["settlement_mode"]) for x in _seat_orders(s, bid)]
    check("no collapsed seat is billed AT COURT on a card-only service",
          "at_court" not in modes, "collapse=%s modes=%s" % (res, modes))
    check("...so nothing was raised that the member has no way to settle",
          all(m in ("online", "membership_covered") for m in modes), "modes=%s" % (modes,))


def sc_each_club_is_paid_into_its_own_yoco_account(s, fx):
    print("\n# Each club's card money goes into ITS OWN Yoco account — and a club with none FAILS CLOSED")
    # With a second club on the platform, one global YOCO_SECRET_KEY meant club B's customers paid
    # into club A's bank account. Keys are now per club (Render env, suffixed by slug); the default
    # club keeps the original names. A club with no keys must be REFUSED, never quietly charged
    # through the default club's account — that fallback is the whole bug.
    import base64, hashlib, hmac as _hmac, json as _json, os as _os, time as _time
    from yoco_billing import credentials as CR, client as YC, adapter as YA, routes as YR
    slug = s.execute(text("SELECT slug FROM club.club WHERE id = :c"), {"c": fx.club_id}).scalar()
    CR._SLUG_BY_CLUB[str(fx.club_id)] = slug      # scratch club is uncommitted: prime the cache
    sec_var, hook_var = CR.env_names(slug)
    saved = {k: _os.environ.get(k) for k in ("YOCO_SECRET_KEY", "YOCO_WEBHOOK_SECRET", sec_var, hook_var)}
    try:
        _os.environ["YOCO_SECRET_KEY"] = "sk_default_club"
        _os.environ["YOCO_WEBHOOK_SECRET"] = "whsec_" + base64.b64encode(b"default-hook").decode()
        _os.environ.pop(sec_var, None)
        _os.environ.pop(hook_var, None)
        try:
            YC._headers(fx.club_id)
            refused = False
        except YC.YocoError:
            refused = True
        check("a club with no keys of its own is REFUSED, not charged via the default account", refused)

        _os.environ[sec_var] = "sk_this_club"
        auth = YC._headers(fx.club_id)["Authorization"]
        check("with its own keys set, the club is charged through ITS account",
              auth == "Bearer sk_this_club", auth)
        check("the default club's env names are unchanged (NextPoint's live keys don't move)",
              CR.env_names(CR.default_club_slug()) == ("YOCO_SECRET_KEY", "YOCO_WEBHOOK_SECRET"))

        # A webhook is verified with the secret of the club whose URL received it.
        raw_key = b"this-club-hook"
        _os.environ[hook_var] = "whsec_" + base64.b64encode(raw_key).decode()
        body = _json.dumps({"type": "payment.succeeded", "payload": {}}).encode()
        wid, wts = "msg_1", str(int(_time.time()))
        sig = base64.b64encode(_hmac.new(raw_key, f"{wid}.{wts}.".encode() + body,
                                         hashlib.sha256).digest()).decode()

        class _Req:
            headers = {"webhook-id": wid, "webhook-timestamp": wts, "webhook-signature": "v1," + sig}
            def get_data(self):
                return body
        gw = YA.YocoGateway()
        check("its webhook verifies on its OWN url", gw.verify_webhook(_Req(), club_slug=slug))
        check("...and NOT on the default club's url (other secret)", not gw.verify_webhook(_Req()))

        # A correctly-signed event can only settle orders of the club that signed it.
        other = s.execute(text("INSERT INTO club.club (slug, name) VALUES (:s,'Other') RETURNING id"),
                          {"s": slug + "-other"}).scalar_one()
        plan = BN.create_plan(s, club_id=fx.club_id, service_kind="lesson", sessions_count=2,
                              price_minor=20000, duration_minutes=60, coach_user_id=fx.coach_uid, label="own-yoco")
        oid = str(BN.create_bundle_order(s, club_id=fx.club_id, user_id=fx.member,
                                         bundle_plan_id=plan["id"], settlement_mode="online")["order_id"])
        ev_ok = NormalizedPaymentEvent(provider="yoco", kind="charge_succeeded", order_ref=oid,
                                       provider_payment_id="p_x", amount_minor=20000, currency="ZAR",
                                       status="succeeded", direction="charge", club_id=None, raw={})
        check("an event for this club's own order is accepted",
              not YR._event_belongs_elsewhere(s, ev_ok, str(fx.club_id)))
        check("the same event arriving on ANOTHER club's account is refused",
              YR._event_belongs_elsewhere(s, ev_ok, str(other)))
    finally:
        for k, v in saved.items():
            if v is None:
                _os.environ.pop(k, None)
            else:
                _os.environ[k] = v
        CR._SLUG_BY_CLUB.pop(str(fx.club_id), None)


SCENARIOS = [
    sc_each_club_is_paid_into_its_own_yoco_account,
    sc_a_seat_debt_reaches_the_statement_and_the_fold_reconciles,
    sc_refunding_a_seat_restores_the_split,
    sc_a_collapsed_seat_respects_the_courts_payment_modes,
    sc_view_as_a_member_is_read_only,
    sc_the_client_account_reads_month_by_month,
    sc_a_desk_payment_recorded_in_error_can_be_undone,
    sc_coach_earnings_carries_the_settlement,
    sc_the_coach_card_follows_the_owners_formula,
    sc_over_the_hours_bar_the_commission_drops,
    sc_month_end_splits_the_invoice_by_coach,
    sc_one_active_price_per_duration,
    sc_a_rent_coach_lesson_raises_no_club_charge,
    sc_bulk_void_cancels_charges_not_just_the_document,
    sc_abandoned_purchases_expire_by_themselves,
    sc_partial_payment_leaves_the_invoice_open,
    sc_one_payment_one_receipt,
    sc_an_invoice_can_be_found_by_its_number_without_knowing_the_client,
    sc_a_court_used_without_a_booking_is_found_and_charged_once,
    sc_an_invoice_covers_its_own_month,
    sc_a_month_swept_early_can_still_be_closed,
    sc_buy_click_never_mints_a_duplicate_debt,
    sc_club_earnings_agrees_with_the_coach_statement,
    sc_statement_survives_a_refund,
    sc_settlement_says_what_the_money_was,
    sc_only_yoco_and_eft_reach_the_club,
    sc_coach_settlement_statement,
    sc_the_coach_statement_email_is_the_coachs_own_month,
    sc_service_editor_child_ownership,
    sc_removed_variation_stays_removed,
    sc_confirmation_email_block,
    sc_email_payment_status_not_racy,
    sc_membership_started_emit,
    sc_promo_discount,
    sc_promo_eligibility,
    sc_promo_unique_codes,
    sc_promo_bonus_grants,
    sc_ledger_direction_follows_who_holds_the_cash,
    sc_signup_trial_is_a_tier_level_flag,
    sc_plan_reports_the_cap_the_server_will_enforce,
    sc_refund_finds_the_checkout_that_holds_the_money,
    sc_refund_refuses_an_order_never_paid_by_card,
    sc_refund_retry_is_not_poisoned_by_the_idempotency_key,
    sc_partial_refund_reaches_yoco_as_a_partial,
    sc_pack_autodraw_guardrail,
    sc_reconcile_activates_pack,
    sc_reconcile_guard_activates_pack,
    sc_purchase_transaction_record,
    sc_online_class_confirms_on_payment,
    sc_pack_respects_service_payment_mode,
    sc_admin_invoice,
    sc_activity_summary,
    sc_pack_service_isolation,
    sc_coach_payout,
    sc_month_end_sweep,
    sc_month_end_resumable,
    sc_payment_cannot_reopen_a_closed_debt,
    sc_refund_request_visibility,
    sc_invoice_lines_are_itemised,
    sc_desk_amount_guard,
    sc_partial_refund_state,
    sc_coach_scoped_pricing,
    sc_service_selection,
    sc_pack_credits_coach,
    sc_per_service_packs,
    sc_class_scoped_pricing,
    sc_class_pack_coach,
    sc_class_commission_parity,
    sc_cancel_fee_and_paid_resize,
    sc_lesson_reschedule_court_reassign,
    sc_covered_reschedule_guard,
    sc_settlement_guards,
    sc_online_only,
    sc_offplatform_reconcile,
    sc_onbehalf_token,
    sc_payment_preference,
    sc_person_360,
    sc_admin_event_story,
    sc_court_utilisation,
    sc_sales_by_day,
    sc_settlement_at_court,
    sc_settlement_online,
    sc_settlement_monthly,
    sc_commission,
    sc_tokens,
    sc_wallet_adjust,
    sc_order_discount,
    sc_membership,
    sc_membership_purchase,
    sc_trial_guard,
    sc_refund_request,
    sc_refund_clawback,
    sc_membership_cancel_voids_order,
    sc_dispute_routing,
    sc_client_by_service,
    sc_client_month_end,
    sc_lockstep_desk_pay,
    sc_void_clears_arrears,
    sc_settlement_refund_clawback,
    sc_abandoned_reclaim_on_read,
    sc_booking_story,
    sc_cancel_voids_order,
    sc_phantom_cleanup,
    sc_coach_event_story,
    sc_transaction_log,
]


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    # The CRM event feed writes core.usage_event in its own tx (can't see our uncommitted scratch
    # club). We test the money engines here, not the feed — stub diary.events.emit to a no-op.
    import diary.events
    diary.events.emit = lambda *a, **k: False
    # apply_payment_event emits payment_succeeded via marketing_crm.tracking (its OWN tx → FK on
    # the uncommitted scratch club). Guarded already, but stub it to keep the output clean.
    try:
        import marketing_crm.tracking as _mt
        for _n in ("emit", "track"):
            if hasattr(_mt, _n):
                setattr(_mt, _n, lambda *a, **k: None)
    except Exception:
        pass
    s = Session(get_engine())
    try:
        fx = setup(s)
        print(f"Scratch billing club {fx.club_id} · test day {fx.target}")
        for scenario in SCENARIOS:
            sp = s.begin_nested()
            try:
                scenario(s, fx)
            except Exception as e:
                check(f"{scenario.__name__} raised", False, repr(e))
            finally:
                if sp.is_active:
                    sp.rollback()
    finally:
        s.rollback()
        s.close()
    passed = sum(1 for _, ok, _ in _RESULTS if ok)
    total = len(_RESULTS)
    print(f"\n{'='*60}\n{passed}/{total} checks passed")
    for n, ok, d in _RESULTS:
        if not ok:
            print(f"  - FAIL: {n}  {d}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

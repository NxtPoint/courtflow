# diary/booking_request.py — the rules a booking REQUEST obeys before it reaches create_booking,
# shared by the member app's route (diary/routes.py) and the public API (api_v1/). These used to live
# inside the route, which meant a second front door would have had to copy them — and a copy drifts.
#
#   member_by_email / addable_player_uid / service_max_clients / extra_players
#       who may be added as an extra player on a slot (a squad lesson's clients, a court's playmates)
#   add_child_for
#       staff add a child to a client's account (their clients do not use the app)
#   foreign_player
#       who the owner may name as the booking's PRIMARY player (themselves, or their own child)
#   apply_min_profile
#       the first-booking "confirm your details" rule (Client-360 Step 4)

import logging

from sqlalchemy import text

from db import session_scope

log = logging.getLogger("diary.booking_request")


def member_by_email(session, club_id, email):
    """Resolve an email to an iam.user that has ANY membership in this club (case-
    insensitive). Returns the user id (str) or None. Club-scoped — we never resolve a user
    who isn't a member of the actor's club."""
    if not email:
        return None
    row = session.execute(
        text("SELECT u.id FROM iam.user u "
             "JOIN iam.membership m ON m.user_id = u.id AND m.club_id = :c "
             "WHERE lower(u.email) = lower(:e) LIMIT 1"),
        {"c": club_id, "e": email.strip()},
    ).mappings().first()
    return str(row["id"]) if row else None


def service_max_clients(session, club_id, product_id):
    """How many clients a service (billing.product) allows on one slot — 1 for a normal private
    lesson, >1 for a semi-private / squad. Club-scoped; defaults to 1 (no product → private)."""
    if not product_id:
        return 1
    row = session.execute(
        text("SELECT COALESCE(max_clients, 1) AS mc FROM billing.product "
             "WHERE id = :p AND club_id = :c"),
        {"p": str(product_id), "c": club_id},
    ).scalar()
    try:
        return max(1, int(row or 1))
    except (TypeError, ValueError):
        return 1


def addable_player_uid(session, club_id, uid, *, owner_uid, is_staff):
    """Validate an extra PLAYER before billing them. Returns the uid (str) if allowed, else None.
    Allowed: a club MEMBER (adult with their own account) — anyone may add one (they get their own
    bill) — OR a DEPENDENT (child): staff may add any in-club child; a member may add only their OWN.
    Blocks a member from dumping a bill on an arbitrary account by posting a raw user_id."""
    if not uid:
        return None
    uid = str(uid)
    if session.execute(
        text("SELECT 1 FROM iam.membership WHERE club_id = :c AND user_id = :u LIMIT 1"),
        {"c": club_id, "u": uid}).first():
        return uid
    guardian = session.execute(
        text("SELECT guardian_user_id FROM iam.dependent WHERE club_id = :c AND dependent_user_id = :u "
             "AND is_active = true LIMIT 1"), {"c": club_id, "u": uid}).scalar()
    if guardian and (is_staff or str(guardian) == str(owner_uid)):
        return uid
    return None


def foreign_player(session, club_id, parties, *, owner_uid):
    """The first `player` party that names somebody the booking's OWNER may not put on court as
    THEIR player, or None when every one is fine.

    The PRIMARY player of a booking is billed to its owner, so the only people an owner can name are
    themselves and their OWN active dependents. This is what lets a parent's account book a lesson
    for a child — and what lets STAFF do the same on a parent's behalf (the owner is then the parent,
    never the coach): without it a coach booking a family's semi-private had no way to say "the
    player is the child", so the parent silently took the first seat and only ONE child fitted.
    Guest parties carry no user_id and are not this function's business."""
    for party in parties or []:
        if not isinstance(party, dict) or party.get("party_role") != "player":
            continue
        uid = party.get("user_id")
        if not uid or str(uid) == str(owner_uid):
            continue
        guardian = session.execute(
            text("SELECT guardian_user_id FROM iam.dependent WHERE club_id = :c "
                 "AND dependent_user_id = :u AND is_active = true LIMIT 1"),
            {"c": club_id, "u": str(uid)}).scalar()
        if not guardian or str(guardian) != str(owner_uid):
            return str(uid)
    return None


def _same_name_elsewhere(session, club_id, guardian_user_id, first, surname):
    """Someone with this first name + surname already at the club on ANOTHER account: a member with
    their own account, or another parent's child. Returns a short description, or None."""
    if not surname:
        return None
    row = session.execute(text(
        "SELECT NULLIF(TRIM(CONCAT_WS(' ', g.first_name, g.surname)), '') AS parent, u.email "
        "FROM iam.user u "
        "LEFT JOIN iam.dependent d ON d.dependent_user_id = u.id AND d.is_active = true "
        "LEFT JOIN iam.user g ON g.id = d.guardian_user_id "
        "WHERE lower(TRIM(COALESCE(u.first_name,''))) = lower(:f) "
        "  AND lower(TRIM(COALESCE(u.surname,''))) = lower(:s) "
        "  AND (d.guardian_user_id IS NULL OR d.guardian_user_id <> :g) "
        "  AND ((d.club_id = :c) OR (d.id IS NULL AND EXISTS ("
        "        SELECT 1 FROM iam.membership m WHERE m.user_id = u.id AND m.club_id = :c))) "
        "LIMIT 1"),
        {"f": first, "s": surname, "g": str(guardian_user_id), "c": str(club_id)}).mappings().first()
    if not row:
        return None
    return ("on %s's account" % row["parent"]) if row["parent"] else "with their own account"


def add_child_for(session, *, club_id, guardian_user_id, first_name, surname=None, force=False):
    """STAFF add a child to a CLIENT's account. Most of a coach's clients never open the app — he books
    for them — so a child who was not already on the parent's account could not be booked at all: only
    the parent could add one, from an app they do not use.

    The child sits UNDER the parent (no login, no email) and bills to them. The parent must be a real
    member of THIS club and an account holder, not somebody's child. IDEMPOTENT on the name: adding
    "Sam" twice returns the Sam already there, so a second tap — or a second coach — cannot leave a
    family with duplicate children. Returns {ok, dependent, existed} or {ok: False, error, status}."""
    from iam import repositories as iam_repo
    first = " ".join((first_name or "").split())
    sn = " ".join((surname or "").split()) or None
    if not first or len(first) > 60 or (sn and len(sn) > 60):
        return {"ok": False, "error": "VALIDATION", "status": 422,
                "message": "Enter the child's first name."}
    if not session.execute(text("SELECT 1 FROM iam.membership WHERE club_id = :c AND user_id = :u"),
                           {"c": str(club_id), "u": str(guardian_user_id)}).first():
        return {"ok": False, "error": "MEMBER_NOT_FOUND", "status": 404,
                "message": "That client isn't a member of this club."}
    if iam_repo.guardian_user_id_for(session, str(guardian_user_id)):
        return {"ok": False, "error": "NOT_AN_ACCOUNT_HOLDER", "status": 422,
                "message": "A child can only be added to a parent's account."}
    existing = session.execute(
        text("SELECT id, dependent_user_id, first_name, surname FROM iam.dependent "
             "WHERE club_id = :c AND guardian_user_id = :g AND is_active = true "
             "  AND lower(first_name) = lower(:f) "
             "  AND lower(COALESCE(surname, '')) = lower(COALESCE(CAST(:sn AS text), '')) LIMIT 1"),
        {"c": str(club_id), "g": str(guardian_user_id), "f": first, "sn": sn}).mappings().first()
    # NOT ANOTHER FAMILY'S CHILD (2026-12-10). On a class, this button was the only way to add a
    # player, so a coach booking a squad on one parent's account created the other families' kids as
    # THAT parent's children, and every seat billed to that parent. A copy of a child the club already
    # has is refused; the booking screen offers "+ Add a member" for them instead. `force` is for a
    # genuinely different child who happens to share the name.
    if not existing and not force:
        where = _same_name_elsewhere(session, club_id, guardian_user_id, first, sn)
        if where:
            return {"ok": False, "error": "ALREADY_AT_CLUB", "status": 409,
                    "message": ("%s %s is already at the club %s. Add them with \"+ Add a member\" "
                                "instead, so they are billed to their own family." % (first, sn, where))}
    row = existing or iam_repo.create_dependent(
        session, club_id=str(club_id), guardian_user_id=str(guardian_user_id),
        first_name=first, surname=sn)
    return {"ok": True, "existed": bool(existing),
            "dependent": {"id": str(row["id"]), "dependent_user_id": str(row["dependent_user_id"]),
                          "first_name": row["first_name"], "surname": row["surname"]}}


def extra_players(session, p, body, *, owner_uid, is_staff):
    """The validated extra players for a booking request (`body['extra_clients']`): member emails,
    member user_ids, or a DEPENDENT's user_id — each through addable_player_uid.

    SQUAD LESSON: per-head clients, capped at the service's max_clients - 1.
    COURT: the named playmates (the seat step), capped at seats - 1. This used to be read for
    lessons only, so every name a member put on a court was silently dropped before community.seats
    saw it — the game showed one player and, with the seat rule on, the friends would never have been
    billed their share."""
    raw = body.get("extra_clients") or []
    btype = body.get("booking_type")
    if not raw or btype not in ("lesson", "court"):
        return []
    out = []
    for item in raw:
        if isinstance(item, str) and "@" in item:
            uid = member_by_email(session, p.club_id, item.strip())
        elif isinstance(item, dict):
            uid = item.get("user_id") or member_by_email(session, p.club_id,
                                                         (item.get("email") or "").strip())
        else:
            uid = item
        uid = addable_player_uid(session, p.club_id, uid, owner_uid=owner_uid, is_staff=is_staff)
        if uid:
            out.append(uid)
    if btype == "lesson":
        cap = max(0, service_max_clients(session, p.club_id, body.get("product_id")) - 1)
    else:   # a court seats the booker + (seats - 1) named players
        try:
            cap = max(0, int(body.get("seats") or 2) - 1)
        except (TypeError, ValueError):
            cap = 1
    return out[:cap]


def apply_min_profile(p, body):
    """Client-360 Step 4 — minimum-data capture at the first booking. For a SELF-booking member
    (staff + on-behalf are exempt), persist any name/surname/cell supplied, sync the CRM satellite,
    record a marketing opt-in if ticked, then return the list of fields STILL missing ([] = proceed).
    See docs/specs/CLIENT-360-CRM-PLAN.md §10 Step 4. Runs in its own transaction: the details are
    kept even if the booking that follows is refused."""
    from iam import repositories as iam_repo
    from iam.validation import missing_min_fields
    if p.role != "member":
        return []
    supplied = {k: (body.get(k) or "").strip() for k in ("first_name", "surname", "phone")}
    supplied = {k: v for k, v in supplied.items() if v}
    opted_in = str(body.get("marketing_opt_in")).lower() in ("1", "true", "yes", "on")
    with session_scope() as s:
        if supplied:
            iam_repo.patch_profile(s, user_id=p.user_id, fields=supplied)
            try:  # keep the CRM satellite in step (best-effort — never blocks the booking)
                prof = iam_repo.get_profile(s, user_id=p.user_id)
                from core.repositories.persons import link_person_for_user
                link_person_for_user(
                    s, iam_user_id=p.user_id, club_id=p.club_id, email=prof.get("email"),
                    first_name=prof.get("first_name"), surname=prof.get("surname"),
                    phone=prof.get("phone"))
            except Exception:
                log.debug("satellite sync at booking skipped (benign)", exc_info=False)
        if opted_in and p.email:  # marketing opt-in ticked in the "confirm your details" step
            try:
                from marketing_crm.consent.blueprint import grant_marketing_consent
                grant_marketing_consent(s, email=p.email, club_id=p.club_id, source="first_booking")
            except Exception:
                log.debug("marketing consent record skipped (benign)", exc_info=False)
        prof = iam_repo.get_profile(s, user_id=p.user_id)
    if opted_in and p.email:  # after commit: sync + subscribe to the Klaviyo marketing list
        try:
            from marketing_crm.crm_sync import sync as _crm
            _crm.subscribe_member(p.email, club_id=p.club_id)
        except Exception:
            log.debug("subscribe_member skipped (benign)", exc_info=False)
    return missing_min_fields(prof or {})

# SCENARIOS — what the three harnesses actually guard

The scenario harnesses ARE the test suite (there is no pytest). This file is the **coverage
catalogue**: what each lane already proves, so you can tell at a glance whether the rule you are
about to change is guarded — and by which `sc_…`.

- **You do not need this file to run the gate.** The gate is `python -m scripts.test_all`; the
  commands, the current green baseline and the "no per-test filter" rule live in
  [`CLAUDE.md` § Gates](../../CLAUDE.md).
- **"Guarded by `sc_…`" anywhere in the docs names a function in one of these three files** —
  `grep -rn "def sc_the_name" scripts/` to read the war story it encodes.
- Each harness builds its own scratch club inside one transaction, runs every `sc_*` in its own
  SAVEPOINT, and **always rolls back**. Current green baseline:
  **booking 876 / billing 819 / statement 67** (109 / 105 / 12 `sc_*` functions).
- The **war stories** — why each rule exists and what it cost in production — are in
  [`GOTCHAS.md`](GOTCHAS.md). This file is the index of what is *covered*; that one is *why*.

---

## `test_booking_scenarios` — the diary (83 scenarios)

**OVER HTTP (2026-09-24) — `_api(s, email, method, path, json, headers)`** sends a real request through
Flask's test client with a real signed JWT; `db.use_session_for_tests` routes the request's
`session_scope()` through the harness session so it sees the scratch club and rolls back with it. The
Flask app is built in `main()` BEFORE the harness transaction (its boot DDL would otherwise wait on it
forever). Use it for anything whose rule lives in a ROUTE: `sc_the_public_api_books_a_court_end_to_end`
(v1 contract: error shape, idempotency, own-bookings-only, 404-not-403),
`sc_the_public_api_card_checkout_goes_to_the_clubs_own_provider` (return_url allow-list, the club's own
account, the booking's own amount) and `sc_the_booking_route_keeps_a_courts_named_playmates`, and `sc_the_public_api_quotes_moves_and_knows_the_member` (`/me`, a quote that keeps and announces nothing, a move that obeys the member court rules). `sc_a_coach_publishes_himself_by_finishing_his_profile` (photo + bio = public; nothing private leaves; the owner edits any coach, a coach only himself).

**A MEMBER'S COURT BOOKING OBEYS THE RULES THE SCREEN USED TO ENFORCE**
(`sc_a_member_court_booking_obeys_the_rules_the_screen_used_to_enforce`) — a member booking a court
for themselves is refused outside its published hours (`OUTSIDE_OPENING_HOURS`), over time-off
(`COURT_BLOCKED`) and for a length the club doesn't sell (`DURATION_NOT_OFFERED`); staff are exempt;
`resource_id="any"` makes the server pick an open, free court of the service (`NO_COURT_AVAILABLE`
when none). Scenarios that book evenings or fresh courts call `_open_all_courts` first.

**A SECOND CLUB GETS NONE OF THE HOME CLUB'S PLATFORM SETTINGS**
(`sc_a_second_club_gets_none_of_the_home_clubs_platform_settings`) — `TRANSACTIONAL_BCC`, the Klaviyo
account and `SIGNUP_TRIAL_DAYS` apply to the home club only (`club/home.py`); another club's emails
are not copied to NextPoint, its customers never reach NextPoint's Klaviyo, and it gives no free week
unless `club.policy.signup_trial_days` says so.

**AN OUTSIDE LOGIN NEVER BECOMES SOMEONE ELSE** (`sc_an_outside_login_never_becomes_someone_else`) —
a Ten-Fifty5 login is keyed by (issuer, sub) in `iam.user_identity`, needs a VERIFIED email to link
or create, never overwrites a person's own `clerk_user_id`, and acts only in clubs that list its
issuer in `club.policy.accepted_login_issuers` (the confinement itself is `python -m auth.selftest`).

Double-book, lesson coach∩court, off-peak per-slot pricing, lifecycle,
**court→service allocation** (per-service courts + pricing), **classes reserve N courts** (held +
conflict guard + auto-repick) + editable, online class seat held → lazy-expired on abandonment →
waitlister promoted (paid seat never expired), cancel-after-start refused, unpriced booking refused,
PEAK court pricing (shown == charged), membership entitlement caps (duration / courts-per-day → PAYG) +
clay-court exclusion, configurable trial inherits its tier's caps, equipment hire (one order / no
double-bill + time-based availability, single ball machine can't double-book, cancel voids the add-on),
coach back-capture of a PAST lesson (staff-only `allow_past`, resource resolved from `coach_user_id`).

**SEMI-PRIVATE (squad) lessons** — per-head billing (one owed order per client), add-a-player-later,
a parent's kids bill the guardian, a member can't add a stranger / another family's child, cancel
voids every head, and **staff booking on a parent's behalf can put BOTH children on it** — the child
is named as the player, so the parent is not a third head
(`sc_staff_can_book_a_familys_semi_private_for_both_children`). **A coach manages a client's class seat** — takes them out until the class ends, discounts or writes
off the charge, re-books them with a live coaching line, and re-schedules a cancelled class at its own
time (`sc_a_coach_can_manage_a_clients_class_seat`). **Staff add a client's child** and book them at once, idempotent on the name, billed to the parent
(`sc_a_coach_can_add_a_clients_child_and_book_them`). A class squad bills each child to their OWN family, and "+ Add a child" refuses to copy another family's child (`sc_a_class_squad_bills_each_child_to_their_own_family`). Every squad player who holds a matching pack draws it — booked together or added later — and cancel gives each pack back (`sc_a_squad_player_with_a_pack_draws_the_pack_not_a_charge`). A coach sees every player's charge on his lesson and pays one from the client's pack, or removes it, himself — another coach is refused, and cancel still gives the session back (`sc_a_coach_fixes_his_own_charges`). **The coaches' contract** (lesson back-capture reopened to a coach for his OWN lessons 2026-12-11) — a coach cannot capture a lesson or class seat once it has started, cannot
cancel or move a lesson once it has ended (but may cancel one still running), and an admin still can
(`sc_a_coach_cannot_rewrite_a_lesson_once_it_is_over`, `sc_backcapture_past_lesson`). **One checkout for several players on
one account** — two children on a semi-private AND on a class, each with their own seat and order,
paid by ONE card charge that confirms every seat; an abandoned checkout voids every head; a late
payment is flagged, not kept (`sc_one_checkout_pays_for_several_players_on_one_account`). A card-only SERVICE refuses pay-at-court on the booking; a class enrolment is
payment-gated (no free seat via `membership_covered`/free, card-only class refuses pay-at-court).

**RESCHEDULE CAN MOVE THE COURT** — a court booking's own resource; a lesson keeps the coach and its
held-court row moves; a busy target refuses with `COURT_NOT_AVAILABLE`; re-picking the SAME court
doesn't block itself. **COACH PREFERRED COURT** honoured when free → falls back when busy (never
blocks a lesson) → an explicit court still wins.

**CLASS PAYMENT STATE** — the roster FLAGS an unpaid seat (`unpaid` + `payment_label`, never a bare
"Enrolled"); CHECK-IN settles a held online seat into a real owed debt (an `awaiting_payment` order
is invisible to statement/month-end/invoicing and the sweep only matches `'enrolled'`, so marking
attendance used to strand it forever); promotion treats a VOIDED `order_id` as NOT-billed (a stale id
used to hand out a FREE class); and a LATE payment RE-INSTATES a swept seat — but never overbooks a
full class (that logs a refund case).

**CLASS PRICE SURVIVES A SERVICE RENAME** — a class resolves its service through
`diary.resource.product_id` (the DURABLE link, set at `create_class_type` and boot-backfilled), never
a name join; an orphaned class REFUSES with `PRICE_NOT_CONFIGURED` rather than billing another class's
rate, and a retired price variation can never enrol at R0.

**THE SEAT RULE** (`community/`, 2026-08-09/10 — see [COMMUNITY-ENGINE.md](COMMUNITY-ENGINE.md)) — every
player not covered by a membership pays a SHARE of the court, so one membership can no longer cover a
second player who never pays. A share is a **fixed fraction** of the court price (default 50%, rounded),
NOT a division of the fee — so it never moves when someone else joins, leaves or turns out to be a member
(`sc_a_seat_share_is_a_fixed_fraction_of_the_court`) · a member + a non-member puts one share on the
non-member and re-applying mints no second debt (`sc_member_plus_guest_bills_the_guest_in_full`) · two
PAYG players owe a share each and the court is NOT confirmable until BOTH settle
(`sc_two_payg_split_and_both_must_settle`) · an unfilled OPEN seat collapses onto the holder for one
share, closes the game, and **collapses only once however often the hourly sweep re-runs**
(`sc_open_seat_collapses_onto_the_holder_at_cutoff`) · the quoted share is **frozen per game**, so a
mid-flight change to the club's rate or a late joiner never re-prices anyone
(`sc_the_quoted_share_is_frozen_for_the_life_of_the_game`) · and with `seat_rule_enforced=false` a court
booking behaves exactly as it always has, raising no seat orders at all
(`sc_seat_rule_off_changes_nothing`).

**THE SEAT RULE, THROUGH THE LIVE BOOKING PATH** — `create_booking` seats the court and bills the
guest on ONE call, the holder's own order is RE-PRICED to their share instead of being joined by a
second debt (`sc_seat_rule_bills_through_create_booking` — billing the member the full fee AND the
guest a share would double-charge the club's own member) · a paid seat does NOT confirm a court whose
other seat is still unpaid, and the first payment locks the split
(`sc_seat_rule_holds_the_court_until_every_seat_settles`) · cancelling voids EVERY seat's debt so
nobody is left owing for a game that never happened (`sc_cancelling_a_game_voids_every_seat_debt`) ·
and a member whose term has lapsed by the day of the game is simply an un-covered seat who pays like
anyone else (`sc_an_expired_membership_is_an_uncovered_seat` — coverage is a property of the SEAT at
that moment, not of the person).

**FIND A GAME — the flows** — an invited friend gets the free week ONCE: a re-invite RE-SENDS rather
than minting a second one, a second invite grants nothing, and an existing member (the shape every
imported Wix user has) is never trialed (`sc_invited_friend_is_trialed_once_only` — the free week IS
the existing 7-day trial, so there is no second free-play mechanism to police) · joining an open game
takes the seat AND raises that player's own debt, and a third player is refused
(`sc_joining_an_open_game_bills_the_new_seat`) · leaving voids and detaches the unpaid share while
the host's own covered seat is untouched, and **the host cannot leave their own booking** — that is a
cancel (`sc_leaving_a_game_frees_the_seat_and_the_debt`) · the hourly sweep collapses an unfilled seat
exactly once and raises no second charge (`sc_open_game_sweep_collapses_and_is_idempotent`) · and
**no community read carries an email**, a member is not discoverable until they opt in, and the viewer
is shown nobody's amount but their own (`sc_community_reads_never_leak_contact_details`).

**FIND A GAME — intent and level** — a game carries `play_intent` (social / practice / competitive),
which is a SEPARATE axis from `play_format`: the latter is a money field that sets the seat count, so
conflating them would mean "I just want a relaxed hit" could only be said by changing how many people
share the fee. Filtering the feed to social returns the social game and not the competitive one, and an
unknown intent is discarded rather than stored (`sc_a_game_says_what_kind_of_tennis_it_is`) · the feed
DEFAULTS to games around the caller's own level but **degrades to everything** for a member who has not
set one — an empty feed reads as "no games here" rather than "tell us your level"
(`sc_the_feed_defaults_to_games_around_my_level`).

**FIND A GAME — chat, results, matching and the sweep** — match chat is readable and postable ONLY by
the players in that game, a stranger is refused both, and the join is recorded as a system line on the
timeline (`sc_match_chat_is_private_to_the_players` — the chat is why no community read has to carry a
phone number, so a stranger reading it would give away exactly what the API refused) · a result is a
CLAIM until someone else confirms it: you cannot self-confirm, a re-report WITHDRAWS the previous
confirmation, and there is only ever one result row per game
(`sc_a_result_needs_someone_else_to_confirm_it`) · matching is deterministic and level-led, the quiz
floors at 1.0 and never self-awards Elite (`sc_matching_puts_the_right_level_first`) · and the sweep
nudges an unpaid seat ONCE however often it runs, releases it only when the pay-by window lapses, and
**never releases the host's own seat** — that would cancel their booking
(`sc_the_sweep_reminds_then_releases_an_unpaid_seat`).

**FIND A GAME — the owner's side** — the seat rule can be switched on, its timings saved (and an absurd one clamped), the games list shows what is still owed, the dashboard counts the unpaid seats, and a coach's level correction overwrites a self-rating and is recorded as an ASSESSMENT rather than a self-declaration (`sc_the_seat_rule_can_be_switched_on_without_sql` — a money rule with no switch is a money rule nobody turns on, which is how the entitlement caps sat inert for weeks).

---

## `test_billing_scenarios` — money (93 scenarios)

Settlement modes, commission, tokens, membership (offline + per-tier), refunds + clawback, dispute
routing, void/lockstep, event stories, two-tier pricing, cancel/resize guards, **wallet adjust/expire**,
general order discount, 7-day-trial grant guard, lesson + class pack coach-linking, class↔coach
commission parity, per-service packs (product-aware draw), desk-payment amount guard, partial-refund
state, coach payout nets the ledger, month-end sweep idempotent, pack service-isolation (assign +
buy-wizard coach/product scoping), admin ad-hoc invoice (service×qty + fee − discount, tamper-proof), **the court audit** (a booked session verified or marked not seen, a court used with NO booking recorded, the R500 penalty charged ONCE as a coach-ledger adjustment in the month it happened — `sc_a_court_used_without_a_booking_is_found_and_charged_once`), **the receipting queue** (an invoice
found by NUMBER across the club, marked paid, drops out of "unpaid" —
`sc_an_invoice_can_be_found_by_its_number_without_knowing_the_client`),
client activity-summary (counts / minutes / by-service / by-week), **the coach month-end statement email** (`sc_the_coach_statement_email_is_the_coachs_own_month` — a coach is never copied on a CLIENT's consolidated invoice, which spans several coaches and that client's whole account; they get their OWN month instead. Pins the three properties that make it safe: no other coach's client can appear on the block, a coach with no month is not emailed at all, and it is idempotent per (club, coach, period) because the sweep is resumable).

**EACH CLUB IS PAID INTO ITS OWN YOCO ACCOUNT** (`sc_each_club_is_paid_into_its_own_yoco_account`) —
a club with no keys of its own is REFUSED, never charged through the default club's account; a webhook
verifies only on its own club's URL; a correctly-signed event cannot settle another club's order.

A pack respects its **SERVICE's** payment rule (a card-only pack is card-only — no at-court fallback
that grants it unpaid). **PAID PACK NEVER BYPASSED** — an owed-mode booking auto-draws a matching pack.
**RECONCILE ACTIVATES the pack/wallet** (behavioural GUARD — reconcile must call `activate_purchase`,
not just mark paid).

**PROMOTIONS** — a redeemed code discounts the ONE order (asserted: no second debt row + coach-arrears
lockstep + `original_amount_minor` was→now); `validate()` writes nothing; `amount_off` clamps at the
total; reverse frees the usage slot; every refusal by ERROR CODE (window / scope / min-spend /
per-customer + global caps / first-time / stacking / paid-order); unique per-recipient codes
(single-use, own cap not the shared one, revoke, recipient-bound). The **bonus REPLAY GUARDS** —
`bonus_period` 3+1 and `bonus_units` "buy 10 get 12" grant exactly once on BOTH the online (at
activation) and offline (at redemption) paths, and a replayed activation/grant does NOT re-add them.

**`membership_started` fires ONCE** per real activation (online + offline) carrying the email, never on
a replay, and NEVER on the 7-day trial (a `_EmitRecorder` context manager swaps the stubbed
`marketing_crm.tracking.emit` for a recorder — late binding is what makes that work).

**REVENUE-LEAK HARDENING** (2026-07-27, +43 checks) — a membership is judged on the BOOKING'S date not
today (book past your expiry → PAYG, never a locked-in R0); one coach can't be in two places
(court↔lesson↔class both ways, a class's many court-holds excepted); a member's 2nd CONCURRENT covered
court is PAYG (the booking still succeeds); equipment obeys its OWN `payment_modes` and HOLDS the
booking when the resolved method is online (unpayable → refused); club-default caps reach EVERY
membership incl. the price-less trial (and a NULL-cap tier no longer wipes a capped one); and a
waitlist promotion into a card-only class is HELD pending payment with the confirmation deferred
(never `class_enrolled` on an unpaid seat); and **a class moves as a SERIES**
(`sc_a_class_moves_as_a_series_not_one_week_at_a_time` — the regular time changes once instead of
twelve times. Pins that later occurrences take the new TIME OF DAY and keep their own DATES (a term
must not collapse onto one afternoon), that a session BEFORE the one moved is history and untouched,
that rosters survive, and that a single-occurrence move still moves only one).

---

## `test_statement_reconciliation` — the statement folds (12 scenarios)

No double-count, pay-all-once, part-settle, reclaim, membership-covered R0 never owed, void/write-off,
arrears↔orders lockstep, **discount reprices one debt**.

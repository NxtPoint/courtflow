// booking.js — the full-screen member booking flow (client-journey redesign, Phase 1, increment 3.5).
//
// Replaces BOTH the old multi-step wizard (book.js) and the quick-book popup sheet (quickbook.js)
// with ONE full-screen surface, on /book. Best-of-both per the owner's brief:
//   • a month CALENDAR to pick the day (today preselected, so the common path stays ~2 taps),
//   • DURATION chosen INLINE as chips right above the time grid (never its own screen) — changing
//     duration re-prices the times live,
//   • a service switch (Court / Lesson / Class) so you never bounce back to the dashboard,
//   • a clean Confirm view (summary + Who's-playing + optional guest + payment, auto-skipped free).
//
// The booking/money path is UNCHANGED — same APIs, same online seam, server is the source of truth:
//   durations (lesson coach_id=coach_user_id), availability (kind=coach, coach_id=resource id),
//   classes, createBooking/enrol, res.order_id||res.booking.order_id → Pay.startYocoCheckout,
//   covered-court free-skip, token-wallet auto-apply, dependents/guests, NO_TOKEN / 409 recovery.
(function () {
  var UI, el;

  var ctx = {
    loaded: false, principal: null,
    billing: { online_enabled: false, currency: "ZAR", provider: "manual" },
    dependents: [], walletsByKind: {}, plan: null, coaches: [], courts: [], policy: null,
  };
  var st = null;
  var container = null;

  function qs(params) {
    var parts = [];
    Object.keys(params || {}).forEach(function (k) {
      var v = params[k];
      if (v !== undefined && v !== null && v !== "") parts.push(encodeURIComponent(k) + "=" + encodeURIComponent(v));
    });
    return parts.length ? ("?" + parts.join("&")) : "";
  }
  function fetchDurations(q) { return window.TFAuth.apiJSON("/api/diary/durations" + qs(q)); }

  async function ensureCtx(principal, onBehalf) {
    ctx.principal = principal;
    // Reload when the mode changes (a coach app is always on-behalf; the client app never is — but
    // guard anyway so the same module is safe if ever reused within one page).
    if (ctx.loaded && ctx._onBehalf === !!onBehalf) return;
    ctx._onBehalf = !!onBehalf;
    ctx.dependents = []; ctx.walletsByKind = {}; ctx.plan = null;
    try { ctx.billing = await window.API.billingConfig(principal.club_id); } catch (e) {}
    // Dependents / prepaid wallets / membership are the SUBJECT's (self). On-behalf we don't have the
    // client's — token is matched server-side (NO_TOKEN if none) and membership coverage isn't offered.
    if (!onBehalf) {
      try { ctx.dependents = (await window.API.dependents()).dependents || []; } catch (e) {}
      try {
        var wr = await window.TFAuth.apiJSON("/api/billing/bundles/wallets");
        (wr.wallets || []).forEach(function (w) {
          (ctx.walletsByKind[w.service_kind] = ctx.walletsByKind[w.service_kind] || []).push(w);
        });
      } catch (e) {}
      try { ctx.plan = await window.TFAuth.apiJSON("/api/me/plan"); } catch (e) { ctx.plan = null; }
    }
    try {
      var rs = (await window.API.resources()).resources || [];
      // Only offer coaches who can actually be booked: active, with weekly hours set
      // (has_hours), and accepting bookings (is_bookable). A coach missing any of these has no
      // bookable availability, so we never present them. Absent flags → keep (backward-safe).
      ctx.coaches = rs.filter(function (r) {
        return r.kind === "coach" && r.is_active && r.has_hours !== false && r.is_bookable !== false;
      });
      ctx.courts = rs.filter(function (r) { return r.kind === "court" && r.is_active; });
    } catch (e) {}
    // Equipment hire (ball machine / racquets / balls) — offered as an add-on on a court booking.
    // Loaded unscoped here (no service or slot chosen yet); refreshEquipmentForSlot() re-fetches it
    // scoped to the CHOSEN court service + time once we reach the confirm step.
    try { ctx.equipment = (await window.TFAuth.apiJSON("/api/diary/equipment")).equipment || []; } catch (e) { ctx.equipment = []; }
    // Community switches — decides whether the court flow offers a "Who's playing?" step. Guarded
    // like every other ctx load: if the lane is absent or the call fails we simply don't offer it,
    // which is exactly today's behaviour.
    try { ctx.community = await window.TFAuth.apiJSON("/api/community/config"); } catch (e) { ctx.community = null; }
    ctx.policy = (principal && principal.policy) || null;
    ctx.loaded = true;
  }

  // ---- coverage / settlement helpers (identical to the proven booking logic) -
  function bookingServiceKind() { return st.type === "lesson" ? "lesson" : (st.type === "class" ? "class" : "court"); }
  function membershipWindow() { return ctx.plan && ctx.plan.membership_window; }
  function withinWindow(d, w) {
    if (!w || !d) return true;
    var iso = ((d.getDay() + 6) % 7) + 1;
    if (w.days && w.days.length && w.days.indexOf(iso) < 0) return false;
    var mod = d.getHours() * 60 + d.getMinutes();
    if (w.start_min != null && mod < w.start_min) return false;
    if (w.end_min != null && mod >= w.end_min) return false;
    return true;
  }
  function courtCovered() {
    if (st.type !== "court" || !st.membershipCovered) return false;
    // The server already priced the selected slot per its membership window — covered iff it's R0.
    // (Falls back to the client window check only if a slot somehow lacks a price.)
    if (st.slot && st.slot.price != null) return st.slot.price === 0;
    var w = membershipWindow();
    if (!w) return true;
    var start = st.slot && st.slot.start ? new Date(st.slot.start) : null;
    return start ? withinWindow(start, w) : false;
  }
  function coveredLabel() {
    return (ctx.plan && ctx.plan.is_trial) ? "Free this week · R0" : "Covered by your membership · R0";
  }
  function walletMinutesLeft(w) { return (w.minutes_remaining != null) ? w.minutes_remaining : (w.tokens_remaining || 0) * 60; }
  function chosenCoachUserId() {
    // A class carries its OWN coach (class packs are coach-scoped, matching the backend enrol draw) —
    // resolve it FIRST so a held class pack presents as "token", exactly like a lesson pack. This must
    // sit ABOVE the lesson guard below (it previously sat under it = dead code, so class packs never showed).
    if (st.type === "class") return (st.selClass && st.selClass.coach_user_id) || null;
    if (st.type !== "lesson") return null;
    // On-behalf: the coach books their OWN lessons — always price/schedule/book against that coach id,
    // even if they aren't in the bookable-coaches list (so the rate card + times are always theirs).
    if (st.coachLock) return st.coachLock;
    if (st.selCoach !== "ANY" && st.selCoach && st.selCoach.coach_user_id) return st.selCoach.coach_user_id;
    return (st.slot && st.slot.coach_user_id) || null;
  }
  // The SPECIFIC service (billing.product) the booking is for — a lesson/court carries it on the chosen
  // service, a class on the session. Packs are per-service, so the checkout must match on it (mirrors the
  // server draw's product predicate); without it a coach's Private pack showed as covering a Semi-private
  // booking → "covered · R0" then a NO_TOKEN at confirm.
  function chosenProductId() {
    if (st.type === "class") return (st.selClass && st.selClass.product_id) || null;
    return (st.selService && st.selService.product_id) || null;
  }
  // A wallet matches the chosen product when: it's unscoped (legacy NULL product), OR we don't yet know
  // the product, OR they're equal. Same shape as the server's (product_id IS NULL OR chosen IS NULL OR =).
  function walletMatchesProduct(w, prod) {
    return !(w.product_id != null && prod != null && String(w.product_id) !== String(prod));
  }
  function matchTokenWallet() {
    var wallets = ctx.walletsByKind[bookingServiceKind()] || [];
    var coach = chosenCoachUserId();
    var prod = chosenProductId();
    var hit = wallets.filter(function (w) {
      if (w.status !== "active" || walletMinutesLeft(w) <= 0) return false;
      if (w.coach_user_id != null && coach != null && String(w.coach_user_id) !== String(coach)) return false;
      if (w.coach_user_id != null && coach == null) return false;
      if (!walletMatchesProduct(w, prod)) return false;   // per-service: don't offer service X's pack for Y
      return true;
    }).sort(function (a, b) {
      var ax = a.expires_at || "9999", bx = b.expires_at || "9999";
      return ax < bx ? -1 : (ax > bx ? 1 : walletMinutesLeft(a) - walletMinutesLeft(b));
    })[0] || null;
    st.tokenWallet = hit;
    return hit;
  }
  function walletSessionsLeft(w) {
    var n = (w.sessions_remaining != null) ? w.sessions_remaining : (w.tokens_remaining || 0);
    return Math.round(n * 10) / 10;
  }
  function payModes() {
    // Only offer modes the club's policy actually allows (mirrors the backend _settlement_allowed
    // guard, surfaced via /api/billing/config) so the picker can never present a mode that would be
    // rejected at checkout. membership_covered is never a manual option (auto-applied when free).
    var modes = [];
    if (ctx.billing.allow_at_court !== false) modes.push("at_court");
    if (ctx.billing.allow_monthly !== false) modes.push("monthly_account");
    if (!st.skipOnline && ctx.billing.online_enabled && modes.indexOf("online") < 0) modes.push("online");
    if (st.onBehalf) {
      // Staff override: collect at court / account — no Yoco. An online-only service preference does
      // NOT restrict staff (owner's decision). If the CLIENT holds a pack with this coach, offer it
      // FIRST (default) so we draw their prepaid pack instead of raising a new charge.
      if (onBehalfMatchWallet() && modes.indexOf("token") < 0) modes.unshift("token");
      return modes.filter(function (m) { return m === "token" || UI.SETTLEMENT[m]; });
    }
    // Per-service payment preference: keep only the methods THIS service offers (token = the
    // member's own prepaid pack, always allowed; null = no per-service restriction).
    if (st.paymentModes) modes = modes.filter(function (m) { return st.paymentModes.indexOf(m) >= 0; });
    if (matchTokenWallet() && modes.indexOf("token") < 0) modes.unshift("token");
    return modes.filter(function (m) { return m === "token" || UI.SETTLEMENT[m]; });
  }
  // On-behalf: match a pack the CLIENT holds with THIS coach (loaded via opts.loadPackages). When
  // one exists we default to it and DRAW it down (no new charge) instead of raising a fresh order.
  function onBehalfMatchWallet() {
    if (!st.onBehalf) return null;
    // Match a pack of the RIGHT kind: a lesson pack for a lesson (coach-scoped), a class pack for a
    // class (coach-agnostic). Never offer a lesson pack to pay for a class (would NO_TOKEN).
    var kind = st.type === "lesson" ? "lesson" : (st.type === "class" ? "class" : null);
    if (!kind) return null;
    var coach = st.type === "lesson" ? chosenCoachUserId() : null;
    var prod = chosenProductId();
    var hit = (st.clientWallets || []).filter(function (w) {
      if (w.service_kind && w.service_kind !== kind) return false;
      if (w.status !== "active") return false;
      if ((w.minutes_remaining || 0) <= 0 && (w.sessions_remaining || 0) <= 0) return false;
      if (coach != null && w.coach_user_id != null && String(w.coach_user_id) !== String(coach)) return false;
      if (!walletMatchesProduct(w, prod)) return false;   // per-service: service X's pack can't cover Y
      return true;
    })[0] || null;
    st.tokenWallet = hit;
    return hit;
  }
  function tokenChipMeta() {
    var w = st.tokenWallet, mine = st.onBehalf ? "their pack" : "your pack";
    if (!w) return { label: "Use " + mine, hint: "" };
    return { label: "Covered by " + mine,
             hint: walletSessionsLeft(w) + " of " + (w.tokens_total || 0) + " sessions left · this booking is free" };
  }
  function priceLabel() {
    if (st.settlement === "token" && st.tokenWallet) return "Covered by your pack · R0";
    if (courtCovered()) return coveredLabel();
    // Lessons price by the chosen SERVICE's duration (fixed) — never the availability slot price
    // (which can't distinguish a coach's multiple services). Courts keep the per-slot price (covered).
    var minor = (st.type !== "lesson" && st.slot && st.slot.price != null) ? st.slot.price : st.selDurationPrice;
    // A class has no slot and no duration choice — its price is the session's own. (This read "—"
    // on every class confirmation, so a parent saw a total with no price beside it.)
    if (st.type === "class" && st.selClass) minor = st.selClass.price_minor != null ? st.selClass.price_minor : st.selClass.price;
    return minor != null ? UI.money(minor, ctx.billing.currency) : "—";
  }

  // ---- data loads ------------------------------------------------------------
  async function loadDurations() {
    // Lessons: pick a COACH → their SERVICES (Private / Semi-private), each with its OWN durations +
    // rate card (a coach can offer several; merging them showed the wrong price).
    if (st.type === "lesson") { await loadLessonServices(); return; }
    // Courts: pick a court SERVICE (Hardcourt / Clay …), each with its OWN courts + rate card.
    if (st.type === "court") { await loadCourtServices(); return; }
    var q = { kind: st.type, audience: "member" };
    try {
      var r = await fetchDurations(q);
      st.durations = r.durations || [];
      st.membershipCovered = !!r.membership_covered;
      st.paymentModes = r.payment_modes || null;   // per-service payment preference (null = all)
    } catch (e) { st.durations = []; st.membershipCovered = false; st.paymentModes = null; }
    applyDurationSelection();
  }
  async function loadCourtServices() {
    st.services = [];
    try { st.services = (await window.TFAuth.apiJSON("/api/diary/services" + qs({ kind: "court", audience: "member" }))).services || []; } catch (e) { st.services = []; }
    var keep = st.selService && st.services.filter(function (x) { return x.product_id === st.selService.product_id; })[0];
    st.selService = keep || st.services[0] || null;
    await loadCourtDurations();
  }
  async function loadCourtDurations() {
    // Court durations + membership-coverage for the CHOSEN court service (product_id scopes the rate
    // card; keeps "Covered by your membership" for members — courts are the only membership-covered kind).
    var q = { kind: "court", audience: "member" };
    if (st.selService && st.selService.product_id) q.product_id = st.selService.product_id;
    try {
      var r = await fetchDurations(q);
      st.durations = r.durations || [];
      st.membershipCovered = !!r.membership_covered;
      st.paymentModes = r.payment_modes || null;
    } catch (e) { st.durations = []; st.membershipCovered = false; st.paymentModes = null; }
    applyDurationSelection();
  }
  async function loadLessonServices() {
    var cid = chosenCoachUserId();
    st.services = [];
    if (cid) {
      try { st.services = (await window.TFAuth.apiJSON("/api/diary/services" + qs({ kind: "lesson", coach_id: cid, audience: "member" }))).services || []; } catch (e) { st.services = []; }
    }
    var keep = st.selService && st.services.filter(function (x) { return x.product_id === st.selService.product_id; })[0];
    st.selService = keep || st.services[0] || null;
    applyServiceDurations();
    await loadOnBehalfPackages(cid);   // detect the client's pack WITH this coach (draw, not new charge)
  }
  function applyServiceDurations() {
    var svc = st.selService;
    st.durations = (svc && svc.durations) || [];
    st.paymentModes = (svc && svc.payment_modes) || null;
    st.membershipCovered = false;   // a lesson is never membership-covered
    applyDurationSelection();
  }
  function applyDurationSelection() {
    // SILENT membership cap: a member never sees a court duration longer than their membership covers (a
    // longer booking would just be PAYG) — so the limit is never felt. Court hire only; the server enforces
    // the same cap authoritatively. If EVERY configured duration exceeds the cap, keep them all (so the
    // court stays bookable at PAYG rather than becoming un-bookable).
    var cap = (st.type === "court" && ctx.plan && ctx.plan.max_covered_minutes) ? ctx.plan.max_covered_minutes : null;
    if (cap && st.durations.length) {
      var within = st.durations.filter(function (d) { return d.duration_minutes <= cap; });
      if (within.length) st.durations = within;
    }
    if (st.durations.length) {
      var keep = st.durations.filter(function (x) { return x.duration_minutes === st.selDuration; })[0];
      if (!keep) { st.selDuration = st.durations[0].duration_minutes; st.selDurationPrice = st.durations[0].amount_minor; }
      else { st.selDurationPrice = keep.amount_minor; }
    } else { st.selDuration = null; st.selDurationPrice = null; }
  }

  function slotCacheKey() {
    var parts = [st.type, UI.dateKey(st.day), "d" + (st.selDuration || "")];
    if (st.type === "lesson") parts.push(st.selCoach === "ANY" ? "anycoach" : st.selCoach.id);
    if (st.type === "court" && st.selService) parts.push("svc" + (st.selService.product_id || ""));
    parts.push(st.selCourt === "ANY" ? "anycourt" : st.selCourt.id);
    return parts.join("|");
  }
  async function loadSlots() {
    var box = document.getElementById("bk-slots"); if (!box) return;
    if (st.type === "class") { loadClasses(); return; }
    // BACK-CAPTURE (lesson/court): a past day has no availability slots, so let staff TYPE the time the
    // session took place instead of picking from a grid. Classes fall through (past sessions are listable).
    if (st.backdate) { renderBackdateTime(); return; }
    if (st.type === "lesson" && !chosenCoachUserId()) { box.className = ""; UI.clear(box); box.appendChild(el("div", { class: "cf-empty", text: "Choose a coach to see their available times." })); return; }
    if (!st.durations.length) { box.className = ""; UI.clear(box); box.appendChild(el("div", { class: "cf-empty", text: "This service isn't priced yet — please contact the club." })); return; }
    var ck = slotCacheKey();
    if (st.slotsCache[ck]) { renderSlots(st.slotsCache[ck]); return; }
    box.className = "cf-loading"; box.textContent = "Finding times…";
    var dk = UI.dateKey(st.day);
    var q = { date_from: dk, date_to: dk, audience: "member" };
    if (st.selDuration) q.duration = st.selDuration;
    if (st.type === "lesson") {
      q.kind = "coach";
      // The availability API filters by coach_user_id (diary/routes.py), so send the coach's
      // USER id — not the resource id. (Bug: sending .id matched no resource → zero lesson slots
      // for a specific coach. loadDurations + createBooking already use coach_user_id.)
      var _cid = chosenCoachUserId(); if (_cid) q.coach_id = _cid; else q.any = "1";
    } else {
      q.kind = "court";
      if (st.selService && st.selService.product_id) q.product_id = st.selService.product_id;
      if (st.selCourt === "ANY") q.any = "1";
      else if (st.selCourt && st.selCourt.id) q.resource_id = st.selCourt.id;
    }
    try {
      var r = await window.API.availability(q);
      st.slotsCache[ck] = r.slots || [];
      if (slotCacheKey() === ck) renderSlots(st.slotsCache[ck]);
    } catch (e) { box.className = ""; UI.clear(box); box.appendChild(el("div", { class: "cf-empty", text: UI.errMsg(e) })); }
  }
  // A coach back-capturing a past class sees only the classes HE runs — the server refuses anyone
  // else's once it has started (diary.classes.enrol), so listing them would only offer a dead end.
  function coachBackcapture() { return !!(st.backdate && st.coachLock); }
  function ownClassesOnly(list) {
    if (!coachBackcapture()) return list;
    return list.filter(function (c) { return String(c.coach_user_id) === String(st.coachLock); });
  }
  async function loadClasses() {
    var box = document.getElementById("bk-slots"); if (!box) return;
    var dk = UI.dateKey(st.day), ck = "class|" + dk;
    if (st.slotsCache[ck]) { renderClasses(st.slotsCache[ck]); return; }
    box.className = "cf-loading"; box.textContent = "Finding classes…";
    try {
      var r = await window.API.classes({ date_from: dk, date_to: dk });
      st.slotsCache[ck] = ownClassesOnly(r.classes || []);
      if (UI.dateKey(st.day) === dk) renderClasses(st.slotsCache[ck]);
    } catch (e) { box.className = ""; UI.clear(box); box.appendChild(el("div", { class: "cf-empty", text: UI.errMsg(e) })); }
  }

  // ---- class filter (pick a class → see which days it runs) ------------------
  // Fetch the WHOLE visible month's sessions once so a member can filter by class type and the calendar
  // can mark the days it's offered — instead of clicking each day to hunt for a class.
  async function loadMonthClasses() {
    var m = st.calMonth || startOfMonth(new Date());
    var key = m.getFullYear() + "-" + m.getMonth();
    if (st._monthKey === key) return;
    st._monthKey = key;
    var today = new Date(); today.setHours(0, 0, 0, 0);
    var mStart = new Date(m.getFullYear(), m.getMonth(), 1);
    // Normal flow floors to today (no past sessions); BACK-CAPTURE needs the month's PAST sessions too.
    var from = UI.dateKey((!st.backdate && mStart < today) ? today : mStart);
    var to = UI.dateKey(new Date(m.getFullYear(), m.getMonth() + 1, 0));
    try { st.monthClasses = ownClassesOnly((await window.API.classes({ date_from: from, date_to: to })).classes || []); }
    catch (e) { st.monthClasses = []; }
  }
  function classTypes() {
    var by = {}, out = [];
    (st.monthClasses || []).forEach(function (c) {
      var k = String(c.resource_id || c.class_name);
      if (!by[k]) { by[k] = 1; out.push({ id: k, name: c.class_name || "Class" }); }
    });
    return out.sort(function (a, b) { return (a.name || "").localeCompare(b.name || ""); });
  }
  function classDays() {   // dateKeys that have a class matching the current filter
    var days = {};
    (st.monthClasses || []).forEach(function (c) {
      if (st.classFilter && String(c.resource_id) !== String(st.classFilter)) return;
      days[UI.dateKey(new Date(c.starts_at))] = true;
    });
    return days;
  }
  function renderClassFilter() {
    var box = document.getElementById("bk-classfilter"); if (!box) return; UI.clear(box);
    var types = classTypes();
    box.appendChild(el("div", { class: "cf-pref-h", style: "margin-bottom:8px", text: "Which class?" }));
    var sel = el("select", { class: "cf-select", style: "max-width:360px", onchange: function (ev) {
      st.classFilter = ev.target.value || null;
      // Jump to the first upcoming day this class runs, so the list isn't empty on the current day.
      var days = Object.keys(classDays()).sort();
      if (days.length && days.indexOf(UI.dateKey(st.day)) < 0) st.day = new Date(days[0] + "T00:00:00");
      st.selClass = null; renderCalendar(); loadClasses(); refreshSummary();
    } });
    sel.appendChild(el("option", { value: "", text: "All classes", selected: !st.classFilter ? "selected" : null }));
    types.forEach(function (t) {
      sel.appendChild(el("option", { value: t.id, text: t.name, selected: String(st.classFilter) === String(t.id) ? "selected" : null }));
    });
    box.appendChild(sel);
    box.appendChild(el("div", { class: "cf-muted cf-tiny", style: "margin-top:6px",
      text: types.length ? "Days with your class are dotted on the calendar." : "No classes scheduled this month." }));
  }
  async function refreshClassMonth() {   // fetch the month, then paint the filter + calendar markers
    await loadMonthClasses();
    renderClassFilter();
    renderCalendar();
  }

  // ---- schedule render -------------------------------------------------------
  var TITLES = { court: "Book a court", lesson: "Book a lesson", class: "Attend a class" };

  function render() {
    UI.clear(container);
    if (st.view === "confirm") renderConfirm(); else renderSchedule();
  }

  function serviceSwitch() {
    var seg = el("div", { class: "cf-segment", style: "max-width:420px" });
    // BACK-CAPTURE logs coach time only (lesson/class) — a past court hire has no coach to credit and
    // "any court" carries no resource to attribute, so the Court tab is hidden while back-dating.
    // A COACH back-captures CLASSES only (the coaches' contract: a lesson is never captured after it
    // started; a class he runs is — players turn up unbooked). Admin back-capture keeps both.
    // (2026-12-11: a coach may log his own past LESSON again — the owner's call.)
    var opts = st.backdate ? [["lesson", "Lesson"], ["class", "Class"]]
                           : [["court", "Court"], ["lesson", "Lesson"], ["class", "Class"]];
    opts.forEach(function (s) {
      seg.appendChild(el("button", { type: "button", class: st.type === s[0] ? "on" : "", text: s[1],
        onclick: function () { switchService(s[0]); } }));
    });
    return seg;
  }
  async function switchService(type) {
    if (type === st.type) return;
    st.type = type; st.slot = null; st.selClass = null; st.selCoach = "ANY"; st.selCourt = "ANY";
    st.selDuration = null; st.selDurationPrice = null; st.durations = []; st.slotsCache = {};
    if (st.coachLock && type === "lesson") {
      st.selCoach = ctx.coaches.filter(function (c) { return String(c.coach_user_id) === String(st.coachLock); })[0] || "ANY";
    }
    if (!st.onBehalf) { try { history.replaceState(null, "", "/book/" + type); } catch (e) {} }
    if (type !== "class") await loadDurations();
    // On-behalf class: load the client's CLASS packs (coach-agnostic) so we can auto-draw one.
    else if (st.onBehalf) await loadOnBehalfPackages(null);
    render();
  }
  // The staff "booking on behalf of …" banner (+ back to the coach/admin app). Client flow: null.
  function onBehalfBanner() {
    if (!st.onBehalf) return null;
    return el("div", { class: "cf-card", style: "padding:10px 14px;margin-bottom:12px;display:flex;align-items:center;gap:10px;background:var(--green-050,#eef7f1);border:1px solid #cfe4d8" }, [
      el("span", { style: "font-size:1.1rem", text: "👤" }),
      el("div", { style: "flex:1" }, [
        el("div", { style: "font-weight:700;font-size:.9rem", text: "Booking for " + (st.onBehalf.name || st.onBehalf.email || "a client") }),
        el("div", { class: "cf-muted cf-tiny", text: "They'll be notified; collect payment at court, from their pack, or on their account." }),
      ]),
      st.backTo ? el("a", { class: "cf-btn cf-btn-sm cf-btn-ghost", href: st.backTo, text: "Cancel" }) : null,
    ].filter(Boolean));
  }

  function renderSchedule() {
    var banner = onBehalfBanner();
    if (banner) container.appendChild(banner);
    container.appendChild(el("div", { class: "cf-row", style: "justify-content:space-between;align-items:center;margin-bottom:14px" }, [
      el("h1", { text: st.backdate ? "Log a past session" : (st.onBehalf ? "Book a client in" : "Book"), style: "margin:0" }),
      serviceSwitch(),
    ]));
    // BACK-CAPTURE: a note so it's unmistakable this bills the client + credits the coach for a session
    // that ALREADY happened (no calendar hold; a past date is expected).
    if (st.backdate) container.appendChild(el("div", { class: "cf-note", style: "margin-bottom:14px;background:#fff6e6;border:1px solid #f0d9a8;border-radius:10px;padding:10px 12px;font-size:.85rem" },
      [el("strong", { text: "Capturing a past session. " }),
       el("span", { text: "Pick the day it took place — the client is billed and you're credited, but nothing is held on the calendar." })]));

    // LESSON: choose the coach (+ service) FIRST — rates are per-coach and the available times depend on the
    // coach, so picking a time then hunting for a coach reads backwards. Full-width card above the calendar.
    if (st.type === "lesson") {
      container.appendChild(el("div", { class: "cf-card", style: "margin-bottom:14px" }, [
        el("div", { class: "cf-pref-h", style: "margin-bottom:10px", text: "Choose your coach" }),
        pickerControl(),
      ]));
    }
    // CLASS: a "Which class?" filter above the calendar — picking one dots the days it runs (below) and
    // filters the day list, so members don't click every day hunting for a class. Populated by refreshClassMonth().
    if (st.type === "class") {
      container.appendChild(el("div", { class: "cf-card", style: "margin-bottom:14px", id: "bk-classfilter" }));
    }
    // COURT: choose the court (service + specific court) FIRST — the SAME resource-first order as a lesson
    // (coach) or a class (filter), so you always pick WHERE before WHEN. The court picker used to sit in the
    // 3rd column, so picking a time jumped to confirm before you'd chosen a court; it's now a top card.
    if (st.type === "court") {
      container.appendChild(el("div", { class: "cf-card", style: "margin-bottom:14px" }, [
        el("div", { class: "cf-pref-h", style: "margin-bottom:10px", text: "Choose your court" }),
        pickerControl(),
      ]));
    }

    var cols = [ el("div", { class: "cf-sched-col" }, [ el("div", { class: "cf-sched-h", text: "When" }), el("div", { id: "bk-cal" }) ]) ];

    if (st.type === "class") {
      cols.push(el("div", { class: "cf-sched-col" }, [ el("div", { class: "cf-mid-h cf-muted", text: "Pick a class" }), el("div", { id: "bk-slots", class: "cf-loading", text: "Finding classes…" }) ]));
      cols.push(el("div", { class: "cf-sched-col" }, [ el("div", { class: "cf-pref-h", text: "Your booking" }), summaryBox() ]));
    } else {
      cols.push(el("div", { class: "cf-sched-col" }, [
        el("div", { class: "cf-mid-h cf-muted", text: "How long?" }),
        el("div", { id: "bk-dur", class: "cf-durchips" }),
        el("div", { class: "cf-mid-h cf-muted", style: "margin-top:14px", text: "Pick a time" }),
        el("div", { id: "bk-slots", class: "cf-loading", text: "Finding times…" }),
      ]));
      // Column 3 is just the running summary now — BOTH court and lesson pick their resource (court /
      // coach) in the full-width card at the top, so the order reads WHERE → how long → WHEN everywhere.
      cols.push(el("div", { class: "cf-sched-col" }, [el("div", { class: "cf-pref-h", text: "Your booking" }), summaryBox()]));
    }

    container.appendChild(el("div", { class: "cf-card cf-sched-card" }, [ el("div", { class: "cf-sched" }, cols) ]));
    renderCalendar();
    if (st.type !== "class") renderDurations();
    loadSlots();
    if (st.type === "class") refreshClassMonth();   // paint the filter + calendar dots for the month
  }

  function pickerControl() {
    if (st.type === "lesson") {
      var fields = [];
      // COACH FIRST (services + rates are per-coach, so no 'Any coach' for lessons). On-behalf locks it.
      if (st.coachLock) {
        var lockedName = (st.selCoach !== "ANY" && st.selCoach.name) || "You";
        fields.push(el("div", { class: "cf-field" }, [ el("label", { text: "Coach" }),
          el("div", { class: "cf-select", style: "display:flex;align-items:center;background:var(--canvas,#f1f4ef)", text: lockedName }) ]));
      } else {
        var coachSel = el("select", { class: "cf-select", onchange: async function (ev) {
          st.selCoach = ctx.coaches.filter(function (c) { return c.id === ev.target.value; })[0] || "ANY";
          // Reset the court too so the NEW coach's preferred court re-defaults (else the previous
          // coach's court would stick).
          st.selCourt = "ANY";
          st.selService = null; st.slot = null; st.slotsCache = {}; await loadDurations(); render();
        } });
        if (st.selCoach === "ANY") coachSel.appendChild(el("option", { value: "", text: "Choose a coach…", selected: "selected" }));
        ctx.coaches.forEach(function (c) {
          coachSel.appendChild(el("option", { value: c.id, text: c.name || "Coach",
            selected: (st.selCoach !== "ANY" && st.selCoach.id === c.id) ? "selected" : null }));
        });
        fields.push(el("div", { class: "cf-field" }, [ el("label", { text: "Coach" }), coachSel ]));
      }
      // COURT — STAFF ONLY. The standing rule is that a client picks the COACH and the club allocates
      // the court, so a self-booking member never sees this. A coach/admin booking on-behalf does get
      // it, defaulted to the coach's preferred court (coaches asked to stop their lessons scattering);
      // leaving it on "Club allocates" keeps the server's preferred-then-first-free pick.
      if (st.onBehalf || st.coachLock) {
        var lCourt = el("select", { class: "cf-select", onchange: function (ev) {
          var v = ev.target.value;
          st.selCourt = v ? (ctx.courts.filter(function (c) { return c.id === v; })[0] || "ANY") : "ANY";
          refreshSummary();
        } });
        lCourt.appendChild(el("option", { value: "", text: "Club allocates (coach's preferred court)" }));
        ctx.courts.forEach(function (c) {
          lCourt.appendChild(el("option", { value: c.id, text: c.name || "Court",
            selected: (st.selCourt !== "ANY" && st.selCourt.id === c.id) ? "selected" : null }));
        });
        // Default to THIS coach's preference on first render so the common case is one tap. Read
        // straight off the selected coach resource (the resources API carries it) — no extra state
        // to drift when the coach changes.
        var prefId = (st.selCoach !== "ANY" && st.selCoach && st.selCoach.preferred_court_resource_id) || null;
        if (st.selCourt === "ANY" && prefId) {
          var pref = ctx.courts.filter(function (c) { return String(c.id) === String(prefId); })[0];
          if (pref) { st.selCourt = pref; lCourt.value = String(pref.id); }
        }
        fields.push(el("div", { class: "cf-field" }, [ el("label", { text: "Court" }), lCourt ]));
      }
      // SERVICE (Private / Semi-private …) — a dropdown when the coach offers several; else the one.
      if (st.services && st.services.length > 1) {
        var svcSel = el("select", { class: "cf-select", onchange: function (ev) {
          st.selService = st.services.filter(function (x) { return x.product_id === ev.target.value; })[0] || null;
          st.slot = null; st.slotsCache = {}; applyServiceDurations(); render();
        } });
        st.services.forEach(function (sv) {
          svcSel.appendChild(el("option", { value: sv.product_id, text: sv.name,
            selected: (st.selService && st.selService.product_id === sv.product_id) ? "selected" : null }));
        });
        fields.push(el("div", { class: "cf-field" }, [ el("label", { text: "Service" }), svcSel ]));
      } else if (st.selService) {
        fields.push(el("div", { class: "cf-field" }, [ el("label", { text: "Service" }),
          el("div", { class: "cf-select", style: "background:var(--canvas,#f1f4ef)", text: st.selService.name }) ]));
      }
      fields.push(el("div", { class: "cf-pref-note", text: "We'll reserve a court for the lesson." }));
      return el("div", {}, fields);
    }
    // COURT: pick the court SERVICE (Hardcourt / Clay …) when the club runs several, then a court
    // WITHIN that service (the dropdown is filtered to the service's allocated courts).
    var courtFields = [];
    if (st.services && st.services.length > 1) {
      var csvcSel = el("select", { class: "cf-select", onchange: async function (ev) {
        st.selService = st.services.filter(function (x) { return x.product_id === ev.target.value; })[0] || null;
        st.selCourt = "ANY"; st.slot = null; st.slotsCache = {};
        await loadCourtDurations(); render();
      } });
      st.services.forEach(function (sv) {
        csvcSel.appendChild(el("option", { value: sv.product_id, text: sv.name,
          selected: (st.selService && st.selService.product_id === sv.product_id) ? "selected" : null }));
      });
      courtFields.push(el("div", { class: "cf-field" }, [ el("label", { text: "Court type" }), csvcSel ]));
    }
    var svcId = st.selService && st.selService.product_id;
    var svcCourts = ctx.courts.filter(function (c) { return !svcId || String(c.product_id || "") === String(svcId); });
    var courtSel = el("select", { class: "cf-select", onchange: function (ev) {
      var v = ev.target.value;
      st.selCourt = v === "ANY" ? "ANY" : ctx.courts.filter(function (c) { return c.id === v; })[0] || "ANY";
      st.slot = null; st.slotsCache = {}; loadSlots(); refreshSummary();
    } });
    courtSel.appendChild(el("option", { value: "ANY", text: "Any available court", selected: st.selCourt === "ANY" ? "selected" : null }));
    svcCourts.forEach(function (c) {
      courtSel.appendChild(el("option", { value: c.id, text: c.name || "Court",
        selected: (st.selCourt !== "ANY" && st.selCourt.id === c.id) ? "selected" : null }));
    });
    courtFields.push(el("div", { class: "cf-field" }, (st.services && st.services.length > 1) ? [ el("label", { text: "Court" }), courtSel ] : [ courtSel ]));
    return el("div", {}, courtFields);
  }

  function renderDurations() {
    var box = document.getElementById("bk-dur"); if (!box) return; UI.clear(box);
    if (!st.durations.length) { box.appendChild(el("span", { class: "cf-muted cf-tiny", text: "—" })); return; }
    // "covered" on the duration chip only when the membership covers ANY time (no window). With an
    // off-peak window, coverage depends on the slot time, so show the price and let the slots show "free".
    var fullyCovered = st.type === "court" && st.membershipCovered && !membershipWindow();
    st.durations.forEach(function (d) {
      var sel = d.duration_minutes === st.selDuration;
      var priceTxt = fullyCovered ? "covered"
        : (d.amount_minor != null ? UI.money(d.amount_minor, ctx.billing.currency) : "");
      box.appendChild(el("button", { type: "button", class: "cf-durchip" + (sel ? " sel" : ""), onclick: function () {
        st.selDuration = d.duration_minutes; st.selDurationPrice = d.amount_minor; st.slot = null;
        renderDurations(); loadSlots(); refreshSummary();
      } }, [
        el("span", { text: d.duration_minutes + " min" }),
        priceTxt ? el("small", { text: priceTxt }) : null,
      ].filter(Boolean)));
    });
  }

  function renderSlots(slots) {
    var box = document.getElementById("bk-slots"); if (!box) return;
    box.className = ""; UI.clear(box);
    if (!slots.length) {
      box.appendChild(el("div", { class: "cf-empty", text: "No free times this day — try another day" + (st.type === "court" ? ", or 'Any available court'." : ".") }));
      return;
    }
    var grid = el("div", { class: "cf-timeblocks" });
    slots.forEach(function (sl) {
      // The server prices each slot PER-SLOT (0 only inside the membership window; peak slots keep
      // their PAYG price), so "free" is simply price === 0 for a covered court — no client guess.
      var covered = st.type === "court" && st.membershipCovered && sl.price === 0;
      // Lessons show the SERVICE's fixed duration price (the slot price can't tell a coach's services
      // apart); courts show the per-slot price (0 inside a membership window).
      var slPrice = st.type === "lesson" ? st.selDurationPrice : sl.price;
      var kids = [ el("span", { class: "cf-tb-time", text: UI.fmtTime(sl.start) }) ];
      if (covered) kids.push(el("span", { class: "cf-tb-price", text: "free" }));
      else if (slPrice != null) kids.push(el("span", { class: "cf-tb-price", text: UI.money(slPrice, ctx.billing.currency) }));
      grid.appendChild(el("button", { class: "cf-timeblock", type: "button",
        onclick: function () { st.slot = sl; st.view = "confirm"; render(); } }, kids));
    });
    box.appendChild(grid);
  }
  // BACK-CAPTURE time entry (lesson/court): the coach/admin types the time the session happened, then we
  // synthesise st.slot (start/end/resource) so the confirm + createBooking path is IDENTICAL to a live book —
  // just with allow_past. The coach resource id may be null when the coach has no weekly hours; the server
  // resolves it from coach_user_id (see create_booking's back-capture fallback).
  function renderBackdateTime() {
    var box = document.getElementById("bk-slots"); if (!box) return;
    box.className = ""; UI.clear(box);
    if (st.type === "lesson" && !chosenCoachUserId()) {
      box.appendChild(el("div", { class: "cf-empty", text: "Choose a coach to log their lesson." })); return; }
    if (!st.selDuration) {
      box.appendChild(el("div", { class: "cf-empty", text: "Pick how long the session was first." })); return; }
    var timeInp = el("input", { class: "cf-select", type: "time", step: "900", value: st._btime || "17:00",
      style: "max-width:150px", onchange: function (e) { st._btime = e.target.value; } });
    var go = el("button", { class: "cf-btn cf-btn-primary", type: "button", text: "Log this time →", onclick: function () {
      var t = (timeInp.value || st._btime || "17:00"); st._btime = t;
      var hm = t.split(":"); var start = new Date(st.day);
      start.setHours(parseInt(hm[0], 10) || 0, parseInt(hm[1], 10) || 0, 0, 0);
      var end = new Date(start.getTime() + (st.selDuration || 60) * 60000);
      st.slot = { start: start.toISOString(), end: end.toISOString(),
        resource_id: (st.selCoach && st.selCoach.id) || null, court_resource_id: null,
        coach_user_id: chosenCoachUserId(), price: st.selDurationPrice };
      st.view = "confirm"; render();
    } });
    box.appendChild(el("div", { class: "cf-stack", style: "display:flex;flex-direction:column;gap:10px" }, [
      el("div", { class: "cf-muted cf-tiny", text: "When did it take place on " + UI.fmtDate(st.day) + "?" }),
      timeInp, go,
    ]));
  }

  function renderClasses(classes) {
    var box = document.getElementById("bk-slots"); if (!box) return;
    box.className = ""; UI.clear(box);
    // Honour the class-type filter (if the member picked one above) so only that class's sessions show.
    if (st.classFilter) classes = (classes || []).filter(function (c) { return String(c.resource_id) === String(st.classFilter); });
    if (!classes.length) { box.appendChild(el("div", { class: "cf-empty", text: "No classes this day — pick a highlighted day on the calendar." })); return; }
    var list = el("div", { class: "cf-list" });
    // A one-line hint so it's unmistakable the rows ARE the action (a member read the list as info and
    // hunted for a missing "Book" button). Each row also carries a "Book ›" cue on the right.
    list.appendChild(el("div", { class: "cf-muted cf-tiny", style: "margin:0 2px 6px", text: "Tap a class to continue to payment" }));
    classes.forEach(function (c) {
      var full = c.spots_left === 0;
      var priceMinor = c.price_minor != null ? c.price_minor : c.price;
      var sub = UI.fmtTime(c.starts_at) + "–" + UI.fmtTime(c.ends_at);
      if (c.spots_left != null) sub += full ? " · Full" : " · " + c.spots_left + " spots left";
      if (priceMinor != null) sub += " · " + UI.money(priceMinor, ctx.billing.currency);
      list.appendChild(el("div", { class: "cf-item cf-item-tap", onclick: function () {
        st.selClass = c;
        // Honour the class SERVICE's payment preference (loadDurations is skipped for classes, so this is
        // the only place st.paymentModes is set) — otherwise the checkout offers every club method even when
        // the class is configured online-only. CSV → array; null/empty = no per-service restriction.
        st.paymentModes = (c.payment_modes ? String(c.payment_modes).split(",").map(function (m) { return m.trim(); }).filter(Boolean) : null);
        st.view = "confirm"; render();
      } }, [
        el("span", { class: "cf-chip class", text: full ? "waitlist" : "class" }),
        el("div", { class: "cf-item-main" }, [
          el("div", { class: "cf-item-t", text: c.class_name || "Class" }),
          el("div", { class: "cf-item-s", text: sub }),
        ]),
        // The explicit call-to-action so the row reads as a button, not just a fact.
        el("span", { class: "cf-book-cue", text: (full ? "Join waitlist" : "Book") + " ›" }),
      ]));
    });
    box.appendChild(list);
  }

  // ---- month calendar --------------------------------------------------------
  function startOfMonth(d) { return new Date(d.getFullYear(), d.getMonth(), 1); }
  function renderCalendar() {
    var box = document.getElementById("bk-cal"); if (!box) return; UI.clear(box);
    var m = st.calMonth || startOfMonth(new Date()); st.calMonth = m;
    var today = new Date(); today.setHours(0, 0, 0, 0);
    var maxDay = UI.addDays(today, (ctx.policy && ctx.policy.booking_window_days) || 14); maxDay.setHours(0, 0, 0, 0);
    var curMonth = startOfMonth(today);

    // On a class booking the month nav also re-fetches that month's sessions (drives the filter + dots).
    function goMonth(delta) {
      st.calMonth = new Date(m.getFullYear(), m.getMonth() + delta, 1);
      if (st.type === "class") refreshClassMonth(); else renderCalendar();
    }
    // BACK-CAPTURE walks BACKWARD in time, so the prev arrow is always live and the "next" stops at
    // the current month (you can't log a FUTURE session). The normal flow is the reverse.
    var prevOff = !st.backdate && m.getFullYear() === curMonth.getFullYear() && m.getMonth() === curMonth.getMonth();
    var nextOff = st.backdate && m.getFullYear() === curMonth.getFullYear() && m.getMonth() === curMonth.getMonth();
    var nav = el("div", { class: "cf-cal-nav" }, [
      el("button", { class: "cf-cal-navbtn", type: "button", text: "‹", disabled: prevOff ? "disabled" : null,
        onclick: function () { if (prevOff) return; goMonth(-1); } }),
      el("div", { class: "cf-cal-title", text: m.toLocaleDateString("en-ZA", { month: "long", year: "numeric", timeZone: UI.CLUB_TZ }) }),
      el("button", { class: "cf-cal-navbtn", type: "button", text: "›", disabled: nextOff ? "disabled" : null,
        onclick: function () { if (nextOff) return; goMonth(1); } }),
    ]);
    box.appendChild(nav);

    // Class bookings: mark the days that have a class (matching the filter) with a dot.
    var cdays = (st.type === "class") ? classDays() : {};

    var dow = el("div", { class: "cf-cal-dow" });
    ["S", "M", "T", "W", "T", "F", "S"].forEach(function (d) { dow.appendChild(el("span", { text: d })); });
    box.appendChild(dow);

    var grid = el("div", { class: "cf-cal-grid" });
    for (var i = 0; i < m.getDay(); i++) grid.appendChild(el("div", { class: "cf-cal-pad" }));
    var daysIn = new Date(m.getFullYear(), m.getMonth() + 1, 0).getDate();
    for (var day = 1; day <= daysIn; day++) {
      (function (dd) {
        dd.setHours(0, 0, 0, 0);
        // Normal: today → booking-window. BACK-CAPTURE: any past day up to (and incl.) today, never the future.
        var off = st.backdate ? (dd > today) : (dd < today || dd > maxDay);
        var sel = UI.dateKey(dd) === UI.dateKey(st.day);
        var hasClass = !!cdays[UI.dateKey(dd)];
        // CLASS mode: fade days with NO class so the dotted (class) days stand out — the dot alone was
        // easy to miss. Selected/off days keep their own styling.
        var dim = st.type === "class" && !off && !sel && !hasClass;
        grid.appendChild(el("button", { type: "button", class: "cf-cal-day" + (off ? " off" : "") + (sel ? " sel" : "") + (dim ? " noclass" : ""),
          disabled: off ? "disabled" : null,
          onclick: function () { if (off) return; st.day = dd; st.slot = null; st.selClass = null; renderCalendar(); loadSlots(); refreshSummary(); } }, [
          el("span", { class: "cf-cal-dnum", text: String(day) }),
          hasClass ? el("span", { class: "cf-cal-dot" }) : null,
        ].filter(Boolean)));
      })(new Date(m.getFullYear(), m.getMonth(), day));
    }
    box.appendChild(grid);
  }

  // ---- summary (schedule col3) ----------------------------------------------
  function summaryRows() {
    var rows = [["What", TITLES[st.type]]];
    if (st.type !== "class") {
      if (st.type === "lesson") {
        if (st.selService) rows.push(["Service", st.selService.name]);
        rows.push(["Coach", st.coachLock ? "You" : (st.selCoach !== "ANY" ? (st.selCoach.name || "Coach") : "Any coach")]);
      }
      else rows.push(["Court", st.selCourt !== "ANY" ? (st.selCourt.name || "Court") : (st.slot && st.slot.resource_name) || "Any court"]);
      rows.push(["Duration", (st.selDuration || "—") + " min"]);
      rows.push(["When", st.slot ? UI.fmtRange(st.slot.start, st.slot.end) : (UI.fmtDate(st.day) + " · pick a time")]);
    } else {
      rows.push(["Class", st.selClass ? (st.selClass.class_name || "Class") : "Pick a class"]);
      rows.push(["When", st.selClass ? UI.fmtRange(st.selClass.starts_at, st.selClass.ends_at) : UI.fmtDate(st.day)]);
    }
    rows.push(["Price", priceLabel()]);
    // Several players on one account: say how many, and what they come to together.
    if (multiPlayer() && who().length > 1) {
      rows.push(["Players", String(who().length)]);
      var each = (st.type === "lesson") ? st.selDurationPrice
        : (st.selClass ? (st.selClass.price_minor != null ? st.selClass.price_minor : st.selClass.price) : null);
      if (each != null && st.settlement !== "token") rows.push(["Total", UI.money(each * who().length, ctx.billing && ctx.billing.currency)]);
    }
    // Equipment add-ons (court) as their own lines + a Total when any are chosen, so the client sees the
    // added fees (the court can be covered/free while the equipment is still a flat charge).
    if (st.type === "court" && st.addonQty) {
      var equipMinor = 0, courtMinor = (st.slot && st.slot.price != null) ? st.slot.price : (st.selDurationPrice || 0);
      (ctx.equipment || []).forEach(function (it) {
        var q = st.addonQty[it.id] || 0;
        if (q > 0 && it.amount_minor != null) {
          equipMinor += it.amount_minor * q;
          rows.push(["+ " + it.name + (q > 1 ? " ×" + q : ""), UI.money(it.amount_minor * q, ctx.billing && ctx.billing.currency)]);
        }
      });
      if (equipMinor > 0) rows.push(["Total", UI.money((courtMinor || 0) + equipMinor, ctx.billing && ctx.billing.currency)]);
    }
    return rows;
  }
  function summaryBox() {
    var box = el("div", { class: "cf-svc-details", id: "bk-summary" });
    summaryRows().forEach(function (r) {
      box.appendChild(el("div", { class: "cf-svc-row" }, [ el("span", { class: "cf-svc-k", text: r[0] }), el("span", { class: "cf-svc-v", text: r[1] == null ? "—" : String(r[1]) }) ]));
    });
    return box;
  }
  function refreshSummary() {
    var old = document.getElementById("bk-summary"); if (!old || !old.parentNode) return;
    old.parentNode.replaceChild(summaryBox(), old);
  }

  // ---- confirm view (full-screen card) --------------------------------------
  // Equipment add-ons (court bookings only). Qty steppers per item, clamped to what the club owns; the
  // server re-checks time-based availability (a single ball machine can't double-book) and bills each as a
  // flat line on THIS booking's order. Selections live in st.addonQty {resource_id -> qty}.
  function equipmentSection() {
    var items = (st.type === "court") ? (ctx.equipment || []).filter(function (e) { return e.active !== false; }) : [];
    if (!items.length) return null;
    st.addonQty = st.addonQty || {};
    var sec = el("div", { class: "cf-confirm-sec" }, [
      el("h3", { text: "Add equipment" }),
      el("p", { class: "cf-muted cf-tiny", text: "Hire gear with your court — added to this booking." }),
    ]);
    items.forEach(function (it) {
      var priceTxt = it.amount_minor != null ? UI.money(it.amount_minor, ctx.billing && ctx.billing.currency) : "";
      // Clamp to what is ACTUALLY free for this slot when we know it (`available`), not to what the
      // club owns — otherwise a client can pick 4 racquets that are already out and only be refused
      // at confirm. Falls back to `quantity` before the scoped fetch lands.
      var cap = (it.available != null) ? it.available : (it.quantity || 1);
      var qEl = el("span", { style: "min-width:26px;text-align:center;font-weight:700", text: String(st.addonQty[it.id] || 0) });
      var minus = el("button", { class: "cf-btn cf-btn-sm", type: "button", text: "–" });
      var plus = el("button", { class: "cf-btn cf-btn-sm", type: "button", text: "+" });
      plus.disabled = (st.addonQty[it.id] || 0) >= cap;
      if (cap <= 0) { priceTxt += " · none free for this time"; }
      function set(n) { st.addonQty[it.id] = Math.max(0, Math.min(n, cap)); renderConfirm(); }
      minus.addEventListener("click", function () { set((st.addonQty[it.id] || 0) - 1); });
      plus.addEventListener("click", function () { set((st.addonQty[it.id] || 0) + 1); });
      sec.appendChild(el("div", { class: "cf-row", style: "gap:10px;align-items:center;justify-content:space-between;margin-top:8px" }, [
        el("div", {}, [el("div", { style: "font-weight:600", text: it.name }),
          el("div", { class: "cf-muted cf-tiny", text: priceTxt + (it.feature_on_home ? " · featured" : "") })]),
        el("div", { class: "cf-row", style: "gap:8px;align-items:center" }, [minus, qEl, plus]),
      ]));
    });
    return sec;
  }

  // "Save with a plan" nudge (client self-book only): when a member is PAYING for a single session and
  // isn't already covered/on a pack, gently offer the plan page — so they can buy a membership/pack once
  // instead of entering a card every time. Purely a link; never blocks the booking.
  function saveWithPlanNudge() {
    if (st.onBehalf || !st.plansHref) return null;
    if (courtCovered() || st.settlement === "token") return null;   // already free / drawing a pack
    if (["online", "at_court", "monthly_account"].indexOf(st.settlement) < 0) return null;
    // Offer PAYG session packs FIRST (they're the priority), then memberships — a slight, deliberate bias
    // toward packs. Lessons/classes are pack-only (membership coverage is court-only, so we don't dangle one).
    var msg = st.type === "court"
      ? "Play often? Grab a court pack — pay once, then just book. Or go free on the courts with a membership."
      : (st.type === "class"
        ? "Coming back? A class pack saves paying for every session."
        : "Regular lessons? A lesson pack saves paying for every session.");
    return el("div", { class: "cf-confirm-sec", style: "background:var(--green-050,#eef7f1);border:1px solid #cfe4d8;border-radius:12px;padding:12px 14px" }, [
      el("div", { class: "cf-row", style: "gap:10px;align-items:center;justify-content:space-between;flex-wrap:wrap" }, [
        el("div", { style: "flex:1;min-width:170px" }, [
          el("div", { style: "font-weight:700", text: "Save with a plan" }),
          el("div", { class: "cf-muted cf-tiny", text: msg }),
        ]),
        el("button", { class: "cf-btn cf-btn-sm", type: "button", text: "See plans", onclick: function () {
          // Open the buy-wizard AS AN OVERLAY (keeps the booking intact), SCOPED to this exact coach +
          // service — so a lesson shows only THIS coach's packs for THIS service, not every coach's.
          if (window.PlanWizard && window.PlanWizard.open) {
            window.PlanWizard.open({ forKind: st.type, coachId: chosenCoachUserId(), productId: chosenProductId() });
          } else { location.hash = st.plansHref + "/" + st.type; }
        } }),
      ]),
    ]);
  }

  // Re-fetch equipment SCOPED to the chosen court service + slot: which items are offered on THIS
  // service, and how many of each are actually free for THIS window. Fire-and-forget — a failure
  // leaves the unscoped list in place (the server re-checks both on submit either way), so the flow
  // never stalls on it. Guarded against re-entry so it runs once per slot.
  async function refreshEquipmentForSlot() {
    if (st.type !== "court" || !st.slot) return;
    var key = [(st.selService && st.selService.product_id) || "", st.slot.starts_at, st.slot.ends_at].join("|");
    if (st.equipKey === key) return;
    st.equipKey = key;
    var qs = "?starts=" + encodeURIComponent(st.slot.starts_at) + "&ends=" + encodeURIComponent(st.slot.ends_at);
    if (st.selService && st.selService.product_id) qs += "&court_product_id=" + encodeURIComponent(st.selService.product_id);
    try {
      var r = await window.TFAuth.apiJSON("/api/diary/equipment" + qs);
      ctx.equipment = r.equipment || [];
      // Drop any selection that this service doesn't offer / can't supply for this slot.
      var byId = {}; ctx.equipment.forEach(function (e) { byId[e.id] = e; });
      Object.keys(st.addonQty || {}).forEach(function (id) {
        var it = byId[id];
        var cap = it ? (it.available != null ? it.available : (it.quantity || 0)) : 0;
        if (st.addonQty[id] > cap) st.addonQty[id] = cap;
      });
      if (st.view === "confirm") renderConfirm();
    } catch (e) { /* keep the unscoped list; the server is the authority on submit */ }
  }

  function renderConfirm() {
    refreshEquipmentForSlot();
    var free = courtCovered();
    var modes = payModes();
    if (free) st.settlement = "membership_covered";
    else if (modes.indexOf(st.settlement) < 0) st.settlement = modes[0] || "at_court";
    // A pack-holder defaults to DRAWING the pack ("Covered by your pack") — mirrors the on-behalf flow
    // so a self-booking member sees the pack selected instead of an owed method. Once only
    // (st.tokenDefaulted) so they can still switch to another method. Belt-and-braces only: the SERVER
    // now auto-draws a matching pack even if an owed method is sent, so this can't cause a double-charge.
    if (!free && !st.tokenDefaulted && matchTokenWallet() && modes.indexOf("token") >= 0) {
      st.settlement = "token"; st.tokenDefaulted = true;
    }

    var card = el("div", { class: "cf-card", style: "max-width:560px;margin:0 auto" });
    card.appendChild(el("button", { class: "cf-sheet-back", type: "button", text: "‹ Back to edit",
      onclick: function () { st.view = "schedule"; render(); } }));
    card.appendChild(el("h2", { text: "Confirm your booking" }));

    var sm = el("div", { class: "cf-summary" });
    summaryRows().forEach(function (r) {
      sm.appendChild(el("div", { class: "cf-summary-row" }, [ el("span", { class: "cf-summary-k", text: r[0] }), el("span", { class: "cf-summary-v", text: r[1] == null ? "—" : String(r[1]) }) ]));
    });
    card.appendChild(sm);

    // On-behalf: only a LESSON asks who's playing (start() loads the client's kids for lessons only).
    if (multiPlayer() || (ctx.dependents && ctx.dependents.length && (!st.onBehalf || st.type === "lesson"))) card.appendChild(playerSection());

    // Semi-private (squad) lesson: add fellow PLAYERS who each get their own bill (not a free guest).
    var squad = squadSection();
    if (squad) card.appendChild(squad);

    // COURT: who's on the court, under the seat rule. Same shape as the squad section above — and for
    // the same reason: a player who isn't covered gets their OWN bill, never a free ride on the
    // booker's membership.
    var players = playersSection();
    if (players) card.appendChild(players);

    // On-behalf: the client IS the booked party (posted via for_email) — no self player/guest step.
    // A semi-private lesson uses the squad section above (billable partners), not the free-guest step.
    // The free-guest step is ALSO suppressed once the seat rule is on: an unbilled "guest" is exactly
    // the leak the seat rule closes, so offering both on one screen would contradict itself.
    if (st.type !== "class" && !st.onBehalf && !isSemiPrivate() && !seatStepOn()) {
      var gName = el("input", { class: "cf-input", placeholder: "Guest name", value: (st.guest && st.guest.name) || "" });
      var gEmail = el("input", { class: "cf-input", type: "email", placeholder: "Guest email (optional)", value: (st.guest && st.guest.email) || "" });
      st._gName = gName; st._gEmail = gEmail;
      card.appendChild(el("div", { class: "cf-confirm-sec" }, [
        el("h3", { text: "Playing with a guest?" }),
        el("p", { class: "cf-muted cf-tiny", text: "Optional — leave blank for a solo booking." }),
        el("div", { class: "cf-grid cf-grid-2" }, [
          el("div", { class: "cf-field" }, [ el("label", { text: "Guest name" }), gName ]),
          el("div", { class: "cf-field" }, [ el("label", { text: "Guest email" }), gEmail ]),
        ]),
      ]));
    } else { st._gName = null; st._gEmail = null; }

    var equip = equipmentSection();
    if (equip) card.appendChild(equip);

    if (free) {
      var trial = ctx.plan && ctx.plan.is_trial;
      card.appendChild(freePanel(trial ? "Free court on your 7 Day Trial Period." : "Covered by your membership — free.",
        trial && ctx.plan.trial_days_left != null
          ? ("7 Day Trial Period — " + ctx.plan.trial_days_left + " day" + (ctx.plan.trial_days_left === 1 ? "" : "s") + " left (courts only)")
          : "No charge for this court."));
    } else if (st.settlement === "token" && !st.showPayOptions) {
      var w = st.tokenWallet, whose = st.onBehalf ? "their" : "your";
      card.appendChild(freePanel("Free with " + whose + " pack.", w ? (walletSessionsLeft(w) + " of " + (w.tokens_total || 0) + " sessions left in " + whose + " pack") : null));
      card.appendChild(el("p", { style: "text-align:center;margin-top:8px" }, [
        el("a", { href: "#", class: "cf-muted cf-tiny", text: "Pay another way instead", onclick: function (ev) { ev.preventDefault(); st.showPayOptions = true; renderConfirm(); } }),
      ]));
    } else if (modes.length <= 1) {
      // One way to pay → no choice to present (the rule). Online → the button says "Confirm & pay";
      // a single offline method → just show what it is.
      var only = modes[0] || "at_court";
      if (only !== "online" && UI.SETTLEMENT[only]) {
        card.appendChild(el("div", { class: "cf-confirm-sec" }, [
          el("h3", { text: "Payment" }),
          el("p", { class: "cf-muted cf-tiny", text: UI.SETTLEMENT[only].label + " — " + (UI.SETTLEMENT[only].hint || "") }),
        ]));
      }
    } else {
      card.appendChild(el("div", { class: "cf-confirm-sec" }, [ el("h3", { text: "How would you like to pay?" }), settlementBlocks(modes) ]));
    }

    var nudge = saveWithPlanNudge();
    if (nudge) card.appendChild(nudge);

    // Promo code — only when there's something to pay (a covered / pack-drawn / on-behalf booking has no
    // payable amount for a member to discount). Applied to the order after it's created, before payment.
    if (!courtCovered() && !st.tokenWallet && !st.onBehalf) {
      var promoIn = el("input", { class: "cf-input", placeholder: "Promo code (optional)", value: st.promoCode || "" });
      promoIn.addEventListener("input", function () { st.promoCode = promoIn.value.trim(); });
      card.appendChild(el("div", { class: "cf-confirm-sec" }, [
        el("label", { class: "cf-tiny cf-muted", text: "Have a promo code?" }), promoIn ]));
    }

    var btn = el("button", { class: "cf-btn cf-btn-primary cf-btn-lg cf-btn-block", type: "button", style: "margin-top:16px", text: confirmLabel() });
    btn.addEventListener("click", function () { submit(btn); });
    card.appendChild(btn);

    UI.clear(container);
    var cb = onBehalfBanner(); if (cb) container.appendChild(cb);
    container.appendChild(card);
  }

  function confirmLabel() {
    if (st.type === "class") return (st.selClass && st.selClass.spots_left === 0) ? "Join the waitlist" : "Confirm enrolment";
    if (!courtCovered() && st.settlement === "online") return "Confirm & pay";
    return "Confirm booking";
  }
  function playerName(d) { return ((d.first_name || "") + " " + (d.surname || "")).trim() || "Child"; }
  // ---- WHO'S PLAYING — ONE process for every session that is not private -----------------------
  // A class or a semi-private can take SEVERAL players from ONE account: tick the account holder
  // and/or any of their children. Each ticked player gets their own place and their own line on the
  // bill, and they are paid for together in ONE checkout (see submit). Children always sit UNDER the
  // account — no login, no second email. A private lesson or a court keeps the single choice below.
  function multiPlayer() { return st.type === "class" || isSemiPrivate(); }
  function holderLabel() { return st.onBehalf ? (st.onBehalf.name || "The client") : "Myself"; }
  // The ticked players: the account holder first ("ME"), then children in the order they are listed.
  function who() {
    var w = st.who || ["ME"];
    var ids = (ctx.dependents || []).map(function (d) { return d.dependent_user_id; });
    return (w.indexOf("ME") >= 0 ? ["ME"] : []).concat(ids.filter(function (id) { return w.indexOf(id) >= 0; }));
  }
  function playerCap() {
    if (isSemiPrivate()) return Math.max(1, (parseInt(st.selService.max_clients, 10) || 1) - (st.squad || []).length);
    return 99;   // a class is capped by its own capacity — the server seats or waitlists each player
  }
  function playersChecklist() {
    var picked = who(), cap = playerCap();
    var sec = el("div", { class: "cf-confirm-sec" }, [el("h3", { text: "Who's playing?" })]);
    sec.appendChild(el("p", { class: "cf-muted cf-tiny",
      text: "Tick everyone who is coming. Each player has their own place" + (st.onBehalf ? "." : " — you pay for them together, once.") }));
    var list = el("div", { class: "cf-list" });
    function row(id, label) {
      var box = el("input", { type: "checkbox" });
      box.checked = picked.indexOf(id) >= 0;
      box.addEventListener("change", function () {
        var now = who().filter(function (x) { return x !== id; });
        if (box.checked) {
          if (now.length >= cap) {
            box.checked = false;
            UI.toast("This session takes " + (cap === 1 ? "one more player" : cap + " players") + " at most.", "warn"); return;
          }
          now.push(id);
        }
        if (!now.length) { box.checked = true; UI.toast("At least one player has to be coming.", "warn"); return; }
        st.who = now; renderConfirm();
      });
      list.appendChild(el("label", { class: "cf-item", style: "cursor:pointer;gap:10px" }, [
        box, el("div", { class: "cf-item-main" }, [el("div", { class: "cf-item-t", text: label })]) ]));
    }
    row("ME", holderLabel());
    (ctx.dependents || []).forEach(function (d) { row(d.dependent_user_id, playerName(d)); });
    sec.appendChild(list);
    // The parent can add a child — and so can STAFF booking for them: most of a coach's clients never
    // open the app, so a child who was not already on the account could not be booked at all.
    if (!st.onBehalf || st.onBehalf.user_id) {
      sec.appendChild(el("button", { class: "cf-btn cf-btn-sm", type: "button", style: "margin-top:8px",
        text: "+ Add a child", onclick: addChildModal }));
    }
    return sec;
  }
  // Add a child WITHOUT leaving the booking: they sit under the parent's account and are ticked.
  function addChildModal() {
    var m = UI.modal("Add a child", {});
    m.body.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 10px;font-size:.85rem",
      text: st.onBehalf
        ? "The child is added to " + (st.onBehalf.name || "the client") + "'s account — no separate login or email. Their lessons are billed to the parent."
        : "Children sit under your account — no separate login or email. You book and pay for them from here." }));
    var fn = el("input", { class: "cf-input", placeholder: "First name" });
    var sn = el("input", { class: "cf-input", placeholder: "Surname (optional)" });
    var go = el("button", { class: "cf-btn cf-btn-primary", text: "Add" });
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "First name" }), fn]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Surname" }), sn]));
    m.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:12px" },
      [el("button", { class: "cf-btn", text: "Cancel", onclick: m.close }), go]));
    go.addEventListener("click", async function () {
      var first = fn.value.trim();
      if (!first) { UI.toast("First name is required.", "warn"); return; }
      go.disabled = true;
      try {
        var before = (ctx.dependents || []).map(function (d) { return d.dependent_user_id; });
        var kid = { first_name: first, surname: sn.value.trim() || null };
        if (st.onBehalf) {
          try { await window.API.addDependentFor(st.onBehalf.user_id, kid); }
          catch (e) {
            if (!(e && e.body && e.body.error === "ALREADY_AT_CLUB")) throw e;
            var msg = UI.errMsg(e) + "\n\nOnly continue if this is a DIFFERENT child with the same name.";
            if (!window.confirm(msg)) { go.disabled = false; return; }
            await window.API.addDependentFor(st.onBehalf.user_id, Object.assign({ force: true }, kid));
          }
          await loadClientKids(st.onBehalf);
        }
        else { await window.API.addDependent(kid); ctx.dependents = (await window.API.dependents()).dependents || []; }
        var added = ctx.dependents.filter(function (d) { return before.indexOf(d.dependent_user_id) < 0; })[0];
        if (added && who().length < playerCap()) st.who = who().concat([added.dependent_user_id]);
        m.close(); renderConfirm();
      } catch (e) { go.disabled = false; UI.toast(UI.errMsg(e), "error"); }
    });
  }
  function playerSection() {
    if (multiPlayer()) return playersChecklist();
    var sel = el("select", { class: "cf-select", onchange: function (ev) {
      var v = ev.target.value;
      st.player = v === "ME" ? null : ctx.dependents.filter(function (d) { return d.dependent_user_id === v; })[0] || null;
      // The first player can't also be an extra one — drop them from the squad if they were added.
      if (st.player && st.squad) {
        st.squad = st.squad.filter(function (x) { return !(x.payload && x.payload.user_id === st.player.dependent_user_id); });
      }
      if (isSemiPrivate()) renderConfirm();
    } });
    sel.appendChild(el("option", { value: "ME", text: st.onBehalf ? (st.onBehalf.name || "The client") : "Myself",
      selected: st.player ? null : "selected" }));
    ctx.dependents.forEach(function (d) {
      sel.appendChild(el("option", { value: d.dependent_user_id, text: playerName(d),
        selected: (st.player && st.player.dependent_user_id === d.dependent_user_id) ? "selected" : null }));
    });
    return el("div", { class: "cf-confirm-sec" }, [ el("h3", { text: "Who's playing?" }), el("div", { class: "cf-field" }, [ el("label", { text: "Player" }), sel ]) ]);
  }
  function freePanel(title, sub) {
    return el("div", { class: "cf-confirm-sec" }, [
      el("div", { style: "display:flex;gap:12px;align-items:center;padding:14px 16px;border-radius:12px;background:var(--green-050);border:1px solid #cfe4d8" }, [
        el("span", { style: "font-size:1.4rem;line-height:1;color:var(--green)", text: "✓" }),
        el("div", {}, [ el("div", { style: "font-weight:800", text: title }), sub ? el("div", { class: "cf-muted cf-tiny", text: sub }) : null ].filter(Boolean)),
      ]),
    ]);
  }
  function settlementBlocks(modes) {
    var wrap = el("div", { class: "cf-settlechips" });
    modes.forEach(function (m) {
      var meta = m === "token" ? tokenChipMeta() : UI.SETTLEMENT[m];
      if (!meta) return;
      wrap.appendChild(el("button", { type: "button", class: "cf-settlechip" + (st.settlement === m ? " sel" : ""),
        onclick: function () { st.settlement = m; renderConfirm(); } }, [
        el("span", { class: "cf-settlechip-t", text: meta.label }),
        el("span", { class: "cf-settlechip-s", text: meta.hint }),
      ]));
    });
    return wrap;
  }
  function isSemiPrivate() {
    return st.type === "lesson" && st.selService && (parseInt(st.selService.max_clients, 10) || 1) > 1;
  }
  // Players from ANOTHER account (a different family sharing the lesson). Players on THIS account
  // are ticked under "Who's playing?" above — so this step no longer lists the booker's own children.
  function squadPickerConfig() {
    var picked = (st.squad || []).map(function (x) { return x.payload && x.payload.user_id; }).filter(Boolean);
    return {
      // Staff → the member search; a self-booking member → the other member's email.
      searchFn: st.onBehalf ? function (q) { return window.API.searchBookingMembers(q); } : null,
      excludeIds: picked.concat(who().filter(function (x) { return x !== "ME"; })),
      toast: "Added to the booking.",
      onSubmit: function (payload, label) {
        // A class seat is enrolled by account, so a typed email cannot be used — pick from the list.
        if (classSquad() && !(payload && payload.user_id)) {
          UI.toast("Pick the player from the search results.", "warn");
          return false;
        }
        st.squad = st.squad || [];
        st.squad.push({ payload: payload, name: label || (payload && payload.email) || "Player" });
        renderConfirm();
        return true;
      },
    };
  }
  // A CLASS squad booked by STAFF takes players from other families too (2026-12-10). Without this
  // step "+ Add a child" was the only way to add a player, so a coach booking a squad on one parent's
  // account created the other families' kids as THAT parent's children — and every seat billed to
  // that parent. Each player added here is enrolled on their OWN account and billed to their own
  // family (diary.classes.enrol resolves a child's guardian).
  function classSquad() { return st.type === "class" && !!st.onBehalf && !!st.onBehalf.user_id; }
  function squadSection() {
    if (!isSemiPrivate() && !classSquad()) return null;
    if (!st.squad) st.squad = [];
    var room = classSquad() ? 99
      : (parseInt(st.selService.max_clients, 10) || 1) - who().length - st.squad.length;
    if (room < 1 && !st.squad.length) return null;
    var sec = el("div", { class: "cf-confirm-sec" });
    sec.appendChild(el("h3", { text: classSquad() ? "Players from other families" : "Sharing with another member?" }));
    sec.appendChild(el("p", { class: "cf-muted cf-tiny",
      text: classSquad()
        ? "Add members (or other parents' children) joining this class. Each is billed to their own family, never to " + (st.onBehalf.name || "this client") + "."
        : "Someone on a DIFFERENT account can share this lesson. They get their own bill, settled separately." }));
    var list = el("div", { class: "cf-list" });
    st.squad.forEach(function (item, i) {
      list.appendChild(el("div", { class: "cf-item" }, [
        el("div", { class: "cf-item-main" }, [el("div", { class: "cf-item-t", text: item.name })]),
        el("span", { class: "cf-spacer" }),
        el("button", { class: "cf-btn cf-btn-sm cf-btn-danger", type: "button", text: "Remove",
          onclick: function () { st.squad.splice(i, 1); renderConfirm(); } }),
      ]));
    });
    if (st.squad.length) sec.appendChild(list);
    if (room >= 1) {
      sec.appendChild(el("button", { class: "cf-btn cf-btn-sm", type: "button", style: "margin-top:8px",
        text: "+ Add a member", onclick: function () { window.CRMUI.addLessonPlayerModal(squadPickerConfig()); } }));
    }
    return sec;
  }
  // ---- WHO'S PLAYING (court bookings, community lane) -------------------------
  // The seat rule means a court's price is split among the players who are NOT covered by a
  // membership. So the booking flow has to ask who is on the court — and it has to be honest that an
  // unfilled seat becomes the booker's to pay for, because that charge lands at the cutoff whether or
  // not anyone read the screen.
  //
  // Only offered when the club has actually switched the rule on (ctx.community.seat_rule_enforced).
  // Otherwise create_booking ignores seats entirely and collecting them would be a lie.
  // TWO SWITCHES, TWO JOBS. `community_enabled` is what makes a court booking a GAME you can put a
  // name or an open seat on; `seat_rule_enforced` is what makes those seats cost money. Gating the
  // whole step on the money switch meant a club running only the community half could not post a game
  // at all — the feed was empty by construction. Found by a real booking, on the first try.
  function communityOn() {
    return !!(ctx.community && ctx.community.community_enabled && st.type === "court");
  }
  function seatRuleOn() {
    return !!(ctx.community && ctx.community.seat_rule_enforced && st.type === "court");
  }
  function seatStepOn() { return communityOn() || seatRuleOn(); }
  function seatsForFormat(fmt) {
    var m = (ctx.community && ctx.community.seats_by_format) || { singles: 2, doubles: 4, practice: 1 };
    return m[fmt] || 2;
  }
  function playersPickerConfig() {
    var picked = (st.players || []).map(function (x) { return x.payload && x.payload.user_id; }).filter(Boolean);
    return {
      excludeIds: picked,
      searchFn: (st.onBehalf || st.coachLock) ? function (q) { return window.API.searchMembers(q); } : null,
      toast: false,
      onSubmit: function (payload, label) {
        st.players = st.players || [];
        st.players.push({ payload: payload, name: label || (payload && payload.email) || "Player" });
        renderConfirm();
        return true;
      },
    };
  }
  function playersSection() {
    if (!seatStepOn()) return null;
    if (!st.players) st.players = [];
    if (!st.playFormat) st.playFormat = "singles";
    var total = seatsForFormat(st.playFormat);
    var named = st.players.length + 1;                 // + the booker
    var open = Math.max(0, total - named);

    var sec = el("div", { class: "cf-confirm-sec" });
    sec.appendChild(el("h3", { text: "Who's playing?" }));

    var fmtRow = el("div", { class: "cf-row", style: "gap:8px;margin-bottom:8px" });
    ["singles", "doubles", "practice"].forEach(function (f) {
      var b = el("button", {
        type: "button",
        class: "cf-btn cf-btn-sm" + (st.playFormat === f ? " cf-btn-primary" : ""),
        text: f === "practice" ? "On my own" : (f.charAt(0).toUpperCase() + f.slice(1)),
      });
      b.addEventListener("click", function () {
        st.playFormat = f;
        if (f === "practice") st.players = [];
        renderConfirm();
      });
      fmtRow.appendChild(b);
    });
    sec.appendChild(fmtRow);

    // HIT OR MATCH — its own question, because singles/doubles above is a SEAT COUNT (it sets how
    // the court fee splits) and says nothing about what the players actually want. Tomo put it
    // plainly: "some people want to go out and just hit, and not play a match. some want to play a
    // match and never hit." Turning up to the wrong one of those spoils a session as surely as
    // playing someone three levels above you, and it is the one thing a stranger cannot guess.
    //
    // The ladder runs hit -> friendly match -> competitive match, so the two poles Tomo named sit at
    // the ends and the middle is a real option rather than a shrug. (Note the collision: playFormat
    // 'practice' means ON MY OWN, a seat count of one; playIntent 'practice' means a hit with
    // somebody. Different axes, same word, and only the first one is about money.)
    if (st.playFormat !== "practice") {
      sec.appendChild(el("p", { class: "cf-muted cf-tiny", style: "margin:4px 0 4px",
        text: "What kind of tennis?" }));
      var intentRow = el("div", { style: "display:flex;flex-direction:column;gap:6px;margin-bottom:8px" });
      window.CFIntent.OPTIONS.forEach(function (o) {
        var on = st.playIntent === o.key;
        var b = el("button", { type: "button",
          class: "cf-btn cf-btn-sm" + (on ? " cf-btn-primary" : ""),
          style: "text-align:left;justify-content:flex-start" }, [
          el("span", { text: o.label }),
          el("span", { class: on ? "cf-tiny" : "cf-muted cf-tiny", style: "margin-left:8px",
            text: o.hint }),
        ]);
        b.addEventListener("click", function () {
          st.playIntent = on ? null : o.key; renderConfirm();
        });
        intentRow.appendChild(b);
      });
      sec.appendChild(intentRow);
      // REQUIRED only when the game goes out to STRANGERS. Booking with a named friend, the two of
      // you already settled this between yourselves and a forced tap is pure friction; posting an
      // open game, leaving it blank is exactly the mismatch this field exists to prevent — and it
      // is why Tomo's own first game showed no intent at all.
      if (needsIntent()) {
        sec.appendChild(el("p", { class: "cf-tiny", style: "margin:0 0 8px;color:#946017",
          text: "Pick one so members know what they're joining." }));
      }
    }

    if (st.playFormat !== "practice") {
      var list = el("div", { class: "cf-list" });
      st.players.forEach(function (item, i) {
        list.appendChild(el("div", { class: "cf-item" }, [
          el("div", { class: "cf-item-main" }, [el("div", { class: "cf-item-t", text: item.name })]),
          el("span", { class: "cf-spacer" }),
          el("button", { class: "cf-btn cf-btn-sm cf-btn-danger", type: "button", text: "Remove",
            onclick: function () { st.players.splice(i, 1); renderConfirm(); } }),
        ]));
      });
      sec.appendChild(list);
      if (open > 0) {
        sec.appendChild(el("button", { class: "cf-btn cf-btn-sm", type: "button", style: "margin-top:8px",
          text: "+ Add a player",
          onclick: function () { window.CRMUI.addLessonPlayerModal(playersPickerConfig()); } }));
        var openLbl = el("label", { class: "cf-row", style: "gap:8px;align-items:center;cursor:pointer;margin-top:10px" });
        var cb = el("input", { type: "checkbox" });
        cb.checked = st.openGame !== false;
        cb.addEventListener("change", function () { st.openGame = cb.checked; });
        openLbl.appendChild(cb);
        openLbl.appendChild(el("span", { text: seatRuleOn()
          ? " Let another member take the spare seat"
          : " Post this as an open game other members can join" }));
        sec.appendChild(openLbl);
      }
    }

    // The honest sentence. A member who reads nothing else on this screen should still know that an
    // empty seat is theirs to pay for if nobody takes it.
    // The note must match what will ACTUALLY happen. With the money rule off nobody is charged a
    // share and no unfilled seat is ever billed, so promising either would be a lie the member finds
    // out about later — which is the failure this sentence exists to prevent in the first place.
    var note;
    if (!seatRuleOn()) {
      note = st.playFormat === "practice"
        ? "You'll be charged for the court as usual."
        : (open > 0
          ? "You're booking the court as usual. Leaving a seat open lets another member join you — "
            + "nobody is charged a share."
          : "You're booking the court as usual. Whoever you add can see the game and message you here.");
    } else {
      note = st.playFormat === "practice"
        ? "You'll be charged for the court."
        : (open > 0
          ? "Members play on their membership. Anyone who isn't a member pays a share of the court. "
            + "If the spare seat isn't taken by a few hours before you play, that share is added to your bill."
          : "Members play on their membership. Anyone who isn't a member pays their own share — "
            + "the court is confirmed once everyone has paid.");
    }
    sec.appendChild(el("p", { class: "cf-muted cf-tiny", style: "margin-top:8px", text: note }));
    return sec;
  }

  function captureGuest() {
    if (st.type !== "class" && st._gName) {
      var n = st._gName.value.trim(), em = st._gEmail.value.trim();
      st.guest = n ? { name: n, email: em } : null;
    }
  }

  // ---- submit ----------------------------------------------------------------
  // An OPEN game with no stated intent is the one blank that strands a stranger. Private bookings
  // are untouched — this asks nothing of the member who already knows who they are playing.
  function needsIntent() {
    return seatStepOn() && st.type === "court" && st.playFormat !== "practice"
        && st.openGame !== false && !st.playIntent;
  }

  async function submit(btn) {
    if (needsIntent()) {
      UI.toast("Choose a hit or a match first — it's what members filter on.", "warn");
      return;
    }
    // Never send more players than the service takes — the server would drop the extra one silently.
    if (isSemiPrivate() && who().length + (st.squad || []).length > (parseInt(st.selService.max_clients, 10) || 1)) {
      UI.toast("This lesson takes " + st.selService.max_clients + " players at most — untick someone.", "warn");
      return;
    }
    captureGuest();
    btn.disabled = true; btn.textContent = "Booking…";
    try {
      var res, playerDepId = st.player && st.player.dependent_user_id;
      if (st.type === "class") {
        if (st.onBehalf && !st.onBehalf.user_id) {
          // A class needs a member account, so a walk-in guest (no user_id) can't be enrolled here.
          btn.disabled = false; btn.textContent = confirmLabel();
          UI.toast("A class booking needs a member account — pick a member, not a guest.", "warn"); return;
        }
        // ONE SEAT PER TICKED PLAYER, each its own enrolment + order (so one child can be cancelled
        // or refunded alone). Sequential: the server seats or waitlists each against live capacity.
        var payIds = [], players = multiPlayer() ? who() : [playerDepId || "ME"];
        for (var pi = 0; pi < players.length; pi++) {
          var enrolBody = { settlement_mode: st.settlement, audience: "member" };
          if (players[pi] !== "ME") enrolBody.dependent_user_id = players[pi];
          mergeProfileFields(enrolBody);   // Client-360 Step 4: carry captured name/surname/cell
          // Staff on-behalf: enrol the CLIENT (or the client's child) — the route honours user_id.
          if (st.onBehalf) enrolBody.user_id = st.onBehalf.user_id;
          res = await window.API.enrol(st.selClass.id, enrolBody);
          var enrolOrderId = res.order_id || (res.enrolment && res.enrolment.order_id);
          if (enrolOrderId && payIds.indexOf(enrolOrderId) < 0) payIds.push(enrolOrderId);
        }
        // Players from OTHER families: each enrolled on their own account and owed by their own family
        // (settled at the desk / on their invoice — one card cannot pay for two families).
        if (classSquad()) {
          var extras = (st.squad || []).map(function (x) { return x.payload && x.payload.user_id; }).filter(Boolean);
          for (var xi = 0; xi < extras.length; xi++) {
            await window.API.enrol(st.selClass.id, { settlement_mode: "at_court", audience: "member", user_id: extras[xi] });
          }
        }
        // SAME paywall as court/lesson: an online seat is held until its charge lands — drive the
        // client to Yoco instead of silently confirming an unpaid seat. Several seats go through ONE
        // checkout. Staff on-behalf (skipOnline) collect at court / pack / account.
        if (!st.skipOnline && st.settlement === "online" && payIds.length) {
          if (window.Pay) { await payTogether(payIds); return; }
          UI.toast("Couldn't open the payment page — please refresh and try again.", "error"); return;
        }
        if (res.checkout && res.checkout.redirect_url) { location.href = res.checkout.redirect_url; return; }
        success("class", res); return;
      }
      var parties = [];
      // Non-private: the ticked players. The first is THE player (the account holder unless only
      // children are coming); the rest ride as extra heads on the same account.
      var extraSame = [];
      if (multiPlayer()) {
        var ticked = who();
        playerDepId = ticked[0] !== "ME" ? ticked[0] : null;
        extraSame = ticked.slice(1).map(function (id) { return { user_id: id }; });
      }
      if (playerDepId) parties.push({ party_role: "player", user_id: playerDepId });
      if (st.guest) {
        parties.push({ party_role: "host", user_id: ctx.principal.user_id });
        parties.push({ party_role: "guest", guest_name: st.guest.name, guest_email: st.guest.email || null });
      }
      var body = {
        booking_type: st.type === "lesson" ? "lesson" : "court",
        starts_at: st.slot.start, ends_at: st.slot.end,
        settlement_mode: st.settlement, parties: parties, audience: "member",
      };
      // On-behalf: the server resolves for_email → booked_for_user_id (a member) or a walk-in guest;
      // the booking auto-confirms and no self parties are sent.
      // The one party staff may set is the client's OWN child as the player (server-validated).
      if (st.onBehalf) { body.parties = (playerDepId && st.type === "lesson") ? [{ party_role: "player", user_id: playerDepId }] : [];
        body.for_email = st.onBehalf.email || undefined;
        if (!body.for_email && st.onBehalf.name) body.for_guest_name = st.onBehalf.name; }
      // BACK-CAPTURE: authorise the past-slot on the server (route re-checks staff role + on-behalf).
      if (st.backdate) body.allow_past = true;
      if (st.type === "lesson") {
        body.coach_user_id = (st.selCoach !== "ANY" && st.selCoach.coach_user_id) || st.coachLock || null;
        if (st.selService) body.product_id = st.selService.product_id;   // charge the CHOSEN service exactly
        body.resource_id = st.slot.resource_id;
        body.court_resource_id = (st.selCourt !== "ANY" && st.selCourt.id) || st.slot.court_resource_id || null;
        // Semi-private (squad): fellow players (members or a parent's kids), each billed their own
        // order (server validates + caps at max_clients). Send the picked {user_id}|{email} payloads.
        if (isSemiPrivate()) {
          var squad = extraSame.concat((st.squad || []).map(function (x) { return x.payload; }).filter(Boolean));
          if (squad.length) body.extra_clients = squad;
          // Heads on THIS account ride the booker's card payment — one checkout for all of them.
          if (extraSame.length && !st.skipOnline && st.settlement === "online") body.group_checkout = true;
        }
      } else {
        body.resource_id = st.slot.resource_id;
        if (st.selService && st.selService.product_id) body.product_id = st.selService.product_id;  // the CHOSEN court service → priced exactly
        // Equipment add-ons (ball machine / racquets) ride this booking's order (one order, one payment).
        if (st.addonQty) {
          var addons = Object.keys(st.addonQty).filter(function (id) { return st.addonQty[id] > 0; })
            .map(function (id) { return { resource_id: id, qty: st.addonQty[id] }; });
          if (addons.length) body.addons = addons;
        }
        // THE SEAT RULE: who's on the court, and whether the spare seat is offered to the club.
        // Sent only when the club has the rule ON — otherwise the server ignores it and collecting
        // it would have been a lie. Every named player gets their OWN bill if they aren't covered.
        if (seatStepOn()) {
          body.play_format = st.playFormat || "singles";
          if (st.playIntent) body.play_intent = st.playIntent;
          body.seats = seatsForFormat(body.play_format);
          if (st.players && st.players.length) {
            var mates = st.players.map(function (x) { return x.payload; }).filter(Boolean);
            if (mates.length) body.extra_clients = mates;
          }
          var stillOpen = body.seats - ((st.players || []).length + 1);
          if (body.play_format !== "practice" && stillOpen > 0 && st.openGame !== false) {
            body.visibility = "open";
          }
        }
      }
      mergeProfileFields(body);   // Client-360 Step 4: carry captured name/surname/cell
      res = await window.API.createBooking(body);
      var orderId = res.order_id || (res.booking && res.booking.order_id);
      // Promo code (self-serve only): apply to the freshly-created order BEFORE payment. On an ONLINE
      // booking a bad code HALTS (the held booking + unpaid order lazy-expire) so no one is charged full
      // price; on an owed/at-court booking a bad code is a soft warning — the booking still stands.
      if (st.promoCode && orderId && !st.onBehalf) {
        var isOnline = (!st.skipOnline && st.settlement === "online");
        try {
          var pr = await window.TFAuth.apiJSON("/api/billing/promo/apply", { method: "POST", body: { order_id: orderId, code: st.promoCode } });
          if (pr && pr.ok) { UI.toast("Code applied — you saved " + UI.money(pr.discount_minor) + ".", "info"); }
          else {
            UI.toast((pr && pr.reason) || "That code couldn't be applied.", isOnline ? "error" : "warn");
            if (isOnline) { btn.disabled = false; btn.textContent = confirmLabel(); return; }
          }
        } catch (e3) {
          var pReason = (e3 && e3.body && (e3.body.reason || e3.body.promo_error)) || "That code couldn't be applied.";
          UI.toast(pReason, isOnline ? "error" : "warn");
          if (isOnline) { btn.disabled = false; btn.textContent = confirmLabel(); return; }
        }
      }
      // Staff on-behalf never goes to Yoco (they collect at court / pack / account).
      // `res.requires_payment` is the SERVER saying this booking is held pending a charge even though
      // we didn't pick "online" — a membership-covered court carrying card-only equipment still owes
      // real money. Without honouring it the booking sits held and lazy-expires while the member
      // thinks they're booked.
      if (!st.skipOnline && (st.settlement === "online" || res.requires_payment) && orderId) {
        if (window.Pay) { await payTogether((res.booking && res.booking.checkout_order_ids) || [orderId]); return; }
        UI.toast("Couldn't open the payment page — please refresh and try again.", "error"); return;
      }
      if (res.checkout && res.checkout.redirect_url) { location.href = res.checkout.redirect_url; return; }
      success(st.type, res);
    } catch (e) {
      btn.disabled = false; btn.textContent = confirmLabel();
      var code = (e && e.body && e.body.error) || "";
      if (code === "NO_TOKEN") {
        UI.toast("No matching session pack — please choose another way to pay.", "error");
        st.tokenWallet = null; st.showPayOptions = true;
        var fallback = payModes().filter(function (m) { return m !== "token"; });
        st.settlement = fallback[0] || "at_court";
        renderConfirm(); return;
      }
      if (e && (e.status === 409 || code === "SLOT_TAKEN")) {
        UI.toast("That slot was just taken — pick another.", "error");
        st.slot = null; st.slotsCache = {}; st.view = "schedule"; render(); return;
      }
      if (e && e.status === 422 && code === "profile_incomplete") {
        promptProfile(e.body && e.body.needs_profile, btn); return;
      }
      UI.toast(UI.errMsg(e), "error");
    }
  }

  // ONE CHECKOUT. One order goes straight to Yoco, as it always has. Several — a place for each of
  // a parent's children — are bundled by the SAME "Pay all" settlement the statement uses, so the
  // card is charged once and every seat is confirmed by that one payment.
  async function payTogether(orderIds) {
    if (orderIds.length === 1) return window.Pay.startYocoCheckout(orderIds[0]);
    var w = await window.API.payStatement({ order_ids: orderIds, seats: true });
    return window.Pay.startYocoCheckout(w.order_id);
  }

  // Client-360 Step 4: merge any captured minimum-profile fields into an outgoing booking body.
  function mergeProfileFields(o) {
    if (!st.profileFields) return o;
    ["first_name", "surname", "phone"].forEach(function (k) {
      if (st.profileFields[k]) o[k] = st.profileFields[k];
    });
    if (st.profileFields.marketing_opt_in != null) o.marketing_opt_in = st.profileFields.marketing_opt_in;
    return o;
  }

  // The server 422s a self-booking member whose profile lacks name/surname/cell. Collect the
  // missing fields at the committed moment (feels like onboarding, not a barrier), stash them on
  // state, and re-submit — the body now carries them, so the booking goes through.
  function promptProfile(needs, btn) {
    needs = (needs && needs.length) ? needs : [
      { field: "first_name", label: "First name" },
      { field: "surname", label: "Surname" },
      { field: "phone", label: "Cell number" },
    ];
    var m = UI.modal("Confirm your details", {});
    m.body.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 12px;font-size:.85rem",
      text: "One quick thing before we confirm — we use these to send your booking confirmation and reminders." }));
    var inputs = {};
    needs.forEach(function (n) {
      var inp = el("input", { class: "cf-input", placeholder: n.label,
        type: n.field === "phone" ? "tel" : "text" });
      inputs[n.field] = inp;
      m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: n.label }), inp]));
    });
    var optin = el("input", { type: "checkbox" });
    m.body.appendChild(el("label", { class: "cf-row", style: "gap:8px;align-items:center;margin-top:12px;font-size:.85rem;cursor:pointer" }, [
      optin, el("span", { text: "Keep me posted about club news, offers & events" }),
    ]));
    var go = el("button", { class: "cf-btn cf-btn-primary", text: "Save & continue" });
    m.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:12px" }, [
      el("button", { class: "cf-btn", text: "Cancel", onclick: m.close }), go,
    ]));
    go.addEventListener("click", function () {
      var vals = {}, ok = true;
      Object.keys(inputs).forEach(function (k) {
        var v = (inputs[k].value || "").trim(); if (!v) ok = false; vals[k] = v;
      });
      if (!ok) { UI.toast("Please fill in all the fields.", "warn"); return; }
      vals.marketing_opt_in = optin.checked;   // explicit opt-in (unticked by default — POPIA)
      st.profileFields = Object.assign(st.profileFields || {}, vals);
      m.close();
      submit(btn);   // re-submit; mergeProfileFields now attaches the captured fields
    });
  }

  function success(kind, res) {
    var stt = res.status || (res.booking && res.booking.status);
    var title, msg;
    if (kind === "class") {
      if (stt === "waitlisted") { title = "You're on the waitlist"; msg = "We'll email you the moment a spot opens."; }
      else { title = "You're enrolled!"; msg = "A confirmation email is on its way."; }
    } else if (stt === "held") { title = "Booking held"; msg = "We're holding your slot until payment completes."; }
    else { title = "You're booked!"; msg = "A confirmation email is on its way."; }
    // POSTING A GAME IS A DIFFERENT ACT FROM BOOKING A COURT, and the screen has to say so. The first
    // cut ended on the ordinary "You're booked!", so a member who had just published an open game to
    // the whole club got no acknowledgement that anything had happened — it "felt like a normal
    // booking", because on that screen it was indistinguishable from one.
    if (kind !== "class" && st.playFormat && st.playFormat !== "practice"
        && st.openGame !== false && seatStepOn()) {
      var seatsTotal = seatsForFormat(st.playFormat);
      var openSeats = Math.max(0, seatsTotal - ((st.players || []).length + 1));
      if (openSeats > 0 && stt !== "held") {
        title = "Your game is posted";
        msg = "Court booked, and " + (openSeats === 1 ? "a seat is" : openSeats + " seats are")
            + " open for another member to take. You'll be notified when someone joins — "
            + "you can message them here once they do.";
      }
    }
    if (st.onBehalf) {
      title = "Booked for " + (st.onBehalf.name || st.onBehalf.email || "your client");
      msg = "They've been notified. Collect payment at court, from their pack, or on their account.";
    }

    // Google Ads + GA4 conversion: a completed self-booking teaches Ads to bid toward REAL bookings,
    // not just calls. Skip staff on-behalf, and skip 'held' (online awaiting-payment → the conversion
    // fires on payment return instead). cfConversion is a no-op until GOOGLE_ADS_CONVERSIONS maps
    // 'booking'; cfTrack fires the GA4 event regardless. Never breaks the success screen.
    if (!st.onBehalf && stt !== "held") {
      try {
        if (window.cfTrack) window.cfTrack("booking_completed", { kind: kind, currency: "ZAR" });
        if (window.cfConversion) window.cfConversion("booking", { currency: "ZAR" });
      } catch (e) { /* ignore */ }
    }

    var detail = el("div", { class: "cf-summary cf-success-detail" });
    summaryRows().forEach(function (r) {
      detail.appendChild(el("div", { class: "cf-summary-row" }, [ el("span", { class: "cf-summary-k", text: r[0] }), el("span", { class: "cf-summary-v", text: r[1] == null ? "—" : String(r[1]) }) ]));
    });
    UI.clear(container);
    container.appendChild(el("div", { class: "cf-card cf-success", style: "max-width:480px;margin:0 auto" }, [
      el("div", { class: "cf-success-tick", text: "✓" }),
      el("h2", { class: "cf-success-h", text: title }),
      el("p", { class: "cf-muted", text: msg }),
      detail,
      el("div", { class: "cf-row cf-success-actions", style: "margin-top:16px" }, [
        st.onBehalf
          ? el("button", { class: "cf-btn cf-btn-primary cf-btn-lg", type: "button", text: "Done", onclick: function () { if (st.onDone) st.onDone(); else if (st.backTo) location.hash = st.backTo; } })
          : el("a", { class: "cf-btn cf-btn-primary cf-btn-lg", href: window.Client ? "#/bookings" : "/my.html", text: "View my bookings" }),
        el("button", { class: "cf-btn cf-btn-ghost cf-btn-lg", type: "button", text: st.onBehalf ? "Book another" : "Book another", onclick: function () {
          st.slot = null; st.selClass = null; st.view = "schedule"; st.showPayOptions = false; render();
        } }),
      ]),
    ]));
  }

  // THE CLIENT'S OWN CHILDREN, for staff booking on their behalf (matched on guardian_user_id — a
  // name or email match alone would also return another family's).
  async function loadClientKids(client) {
    ctx.dependents = [];
    if (!(client && client.user_id && client.email)) return;
    try {
      var kr = await window.API.searchBookingMembers(client.email);
      ctx.dependents = ((kr && kr.results) || []).filter(function (it) {
        return it.kind === "dependent" && String(it.guardian_user_id) === String(client.user_id);
      }).map(function (it) { return { dependent_user_id: it.user_id, first_name: it.name, surname: "" }; });
    } catch (e) { ctx.dependents = []; }
  }

  // ---- public API ------------------------------------------------------------
  var ALLOWED = { court: 1, lesson: 1, class: 1 };
  // start(principal, service[, opts]). opts (ONLY for staff on-behalf; omit for the client flow — the
  // client path is unchanged): { onBehalf: {name, email}, coachLock: coach_user_id, backTo: '#/route' }.
  //   onBehalf  → book FOR this client (posts for_email); no Yoco (staff collect at court/token/later),
  //               no self dependents/wallets/membership, an "on behalf of …" banner.
  //   coachLock → lock the lesson to this coach (their own client) and hide the coach picker.
  //   backTo    → hash route to return to when done (the coach/admin app).
  async function start(principal, service, opts) {
    opts = opts || {};
    UI = window.UI; el = UI.el;
    container = document.getElementById("cf-main");
    if (!container) return;
    await ensureCtx(principal, opts.onBehalf);
    var type = ALLOWED[service] ? service : "court";
    // On-behalf LESSON: load THIS client's own children so staff can say WHO is playing. Without it
    // the parent silently took the first seat of a semi-private — billed for a lesson they never
    // played, and leaving room for only ONE of their kids. Reloaded every start (the client changes).
    if (opts.onBehalf) {
      ctx.dependents = [];
      if (type === "lesson" || type === "class") await loadClientKids(opts.onBehalf);
    }
    st = {
      type: type, calMonth: startOfMonth(new Date()), day: new Date(),
      durations: [], selDuration: null, selDurationPrice: null, membershipCovered: false,
      addonQty: {},   // equipment hire selections {resource_id -> qty} (court add-ons)
      classFilter: null, monthClasses: [], _monthKey: null,   // class-type filter + month-wide sessions
      selCoach: "ANY", selCourt: "ANY", slot: null, selClass: null, player: null, guest: null,
      settlement: "at_court", tokenWallet: null, showPayOptions: false, slotsCache: {},
      view: "schedule", _gName: null, _gEmail: null,
      services: [], selService: null,
      onBehalf: opts.onBehalf || null, coachLock: opts.coachLock || null,
      backdate: !!opts.backdate, _btime: null,   // BACK-CAPTURE: log a lesson/class that already happened
      backTo: opts.backTo || null, onDone: opts.onDone || null, skipOnline: !!opts.onBehalf,
      plansHref: opts.plansHref || null,   // client self-book: link the confirm-step "buy a plan" nudge
      clientWallets: [], loadPackagesFn: opts.loadPackages || null,
    };
    // Featured equipment (a client-Home hero tile): pre-add the item so it's on the booking from the start.
    if (opts.featureEquipment && type === "court") st.addonQty[opts.featureEquipment] = 1;
    // Coach booking their OWN client: preselect + lock the coach.
    if (st.coachLock && type === "lesson") {
      st.selCoach = ctx.coaches.filter(function (c) {
        return String(c.coach_user_id) === String(st.coachLock);
      })[0] || "ANY";
    }
    // Package auto-detection happens in loadLessonServices (once a coach is resolved) — the coach may
    // be picked in the widget (admin on-behalf), so we can't know it up front.
    if (type !== "class") await loadDurations();
    render();
  }
  // On-behalf: fetch the client's packs WITH the resolved coach; if they hold one, DEFAULT to drawing
  // it (auto-route to their prepaid pack instead of raising a new charge). Server does the precise draw.
  async function loadOnBehalfPackages(coachId) {
    st.clientWallets = [];
    if (!(st.onBehalf && st.onBehalf.user_id && coachId && typeof st.loadPackagesFn === "function")) return;
    try { st.clientWallets = (await st.loadPackagesFn(st.onBehalf.user_id, coachId)) || []; } catch (e) { st.clientWallets = []; }
    if (onBehalfMatchWallet()) st.settlement = "token";
  }

  window.BookFlow = { start: start };
})();
